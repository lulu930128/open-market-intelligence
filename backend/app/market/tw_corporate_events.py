from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
import tempfile
from threading import RLock
from time import monotonic, sleep
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.config import settings
from app.market.providers.tw_corporate_events import (
    MOPS_CONFERENCE_URL,
    MOPS_PROVIDER,
    MopsConferenceBatch,
    TPEX_EX_DIVIDEND_HISTORY_URL,
    TPEX_EX_DIVIDEND_URL,
    TPEX_PROVIDER,
    TWSE_EX_DIVIDEND_HISTORY_URL,
    TWSE_EX_DIVIDEND_URL,
    TWSE_PROVIDER,
    twse_empty_ex_dividend_report,
    TWSE_DELISTING_URL,
    TPEX_DELISTING_URL,
    PRICE_REFERENCE_REPORTS,
    PRICE_REFERENCE_PUBLISHED_START,
    fetch_price_reference_history,
    fetch_venue_delistings,
    fetch_mops_conference_history,
    fetch_mops_conferences,
    fetch_tpex_ex_dividend_history,
    fetch_tpex_ex_dividends,
    fetch_twse_ex_dividend_history,
    fetch_twse_ex_dividends,
)
from app.market.trading_calendar import latest_completed_taiwan_session_date
from app.observability.provider_health import record_provider_event
from app.observability.provider_http import provider_http_failure
from app.runtime_lock import ProcessFileLock


logger = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = 1
ANALYSIS_PRICE_ALGORITHM = "tw.analysis.reference_ratio.v3"
EVENT_REQUIREMENT_CONTRACT = "tw.corporate.family_requirements.v1"
_PRICE_EVENTS = frozenset({"ex_dividend", "capital_reduction", "price_basis_change"})


def _event_family(item):
    return item.get("subtype") or item.get("event_type")


def _missing_input(kind, family, start, end, operation, **details):
    return {"input": kind, "family": family, "from_date": str(start) if start is not None else None,
            "to_date": str(end) if end is not None else None, "operation": operation, **details}


def _family_coverage(evidence, start, end):
    coverage = {}
    for family in evidence.get("required_families", ()):
        windows = sorted((max(start, w["start_date"]), min(end, w["end_date"]))
                         for w in evidence.get("windows", ()) if w.get("complete") is True
                         and family in w.get("event_types", ())
                         and w["start_date"] <= end and w["end_date"] >= start)
        joined = []
        for lo, hi in windows:
            if joined and (lo - joined[-1][1]).days <= 1:
                joined[-1] = (joined[-1][0], max(joined[-1][1], hi))
            else:
                joined.append((lo, hi))
        cursor, gaps = start, []
        for lo, hi in joined:
            if cursor < lo:
                gaps.append((cursor, lo - timedelta(days=1)))
            cursor = hi + timedelta(days=1)
        if cursor <= end:
            gaps.append((cursor, end))
        def ranges(bounds):
            return [{"from_date": str(lo), "to_date": str(hi)} for lo, hi in bounds]
        coverage[family] = {"status": "complete" if not gaps else "partial" if joined else "missing",
                            "covered_ranges": ranges(joined), "gaps": ranges(gaps)}
    return coverage


def _coverage_inputs(coverage, venue=None):
    for family, status in coverage.items():
        published = PRICE_REFERENCE_PUBLISHED_START.get((venue, family), date.min)
        for gap in status["gaps"]:
            start, end = (_parse_date(gap[key]) for key in ("from_date", "to_date"))
            if start < published:
                yield _missing_input("family_coverage", family, start, min(end, published - timedelta(days=1)),
                    None, reason="OFFICIAL_REFERENCE_REPORT_BEFORE_ARCHIVE_START", official_from=str(published))
            if end >= published:
                yield _missing_input("family_coverage", family, max(start, published), end, "annual_" + family)


def _event_issues(evidence, start, end, families):
    result = []
    for issue in evidence.get("scoped_issues", ()):
        lo, hi = (_parse_date(issue.get(name)) for name in ("from_date", "to_date"))
        if ((issue["family"] in families or issue.get("event_type") in families)
              and issue["input"] != "unqualified_window" and (lo is None or lo <= end) and (hi is None or hi >= start)):
            result.append({**issue, "from_date": str(max(start, lo or start)), "to_date": str(min(end, hi or end))})
    return result


def _issue_semantics(issue):
    return {name: issue[name] for name in ("input", "family", "event_type", "from_date", "to_date",
            "effective_date", "previous_trade_date", "operation", "reason", "official_from", "event_types",
            "checked_reference_report_types") if name in issue}


def _dependency_digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _event_semantics(item):
    return {name: item.get(name) for name in ("event_type", "subtype", "start_date", "end_date",
            "status", "title", "cash_dividend", "stock_dividend_ratio", "adjustment_inputs")}


def _event_decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() else None
    except (InvalidOperation, ValueError):
        return None

def _has_actual_terms(item):
    if _official_pair(item):
        return True
    inputs = item.get("adjustment_inputs") or {}
    cash = _event_decimal(item.get("cash_dividend"))
    bonus = _event_decimal(inputs.get("bonus_ratio", item.get("stock_dividend_ratio")))
    rights = _event_decimal(inputs.get("rights_ratio"))
    subscription = _event_decimal(inputs.get("subscription_price"))
    if cash is None or cash < 0:
        return False
    if item.get("title") == "除息":
        return bonus in {None, 0} and rights in {None, 0}
    return (bonus is not None and bonus >= 0 and rights is not None and rights >= 0
            and (rights == 0 or subscription is not None and subscription >= 0))


def _known_price_events(evidence, start, end):
    selected = [{**item, "start_date": event_day} for item in evidence["events"]
                if item.get("event_type") in _PRICE_EVENTS
                and (event_day := _parse_date(item.get("start_date"))) and start < event_day <= end]
    reference_groups = {(item["start_date"], _event_family(item)) for item in selected if item.get("adjustment_inputs")}
    labels = {"除息": {"cash"}, "除權": {"rights"}, "除權息": {"cash", "rights"}}
    actual_terms = {}
    for item in selected:
        if (item.get("event_type") == "ex_dividend" and item.get("timing_status") == "actual"
                and _has_actual_terms(item) and item["lineage"].raw_receipt_id):
            actual_terms.setdefault(item["start_date"], []).append(labels.get(item.get("title"), set()))

    def superseded_forecast(item):
        terms = labels.get(item.get("title"))
        return (item.get("event_type") == "ex_dividend" and item.get("timing_status") == "scheduled"
                and terms and any(terms <= actual for actual in actual_terms.get(item["start_date"], ())))

    return [item for item in selected if not (
        item.get("notice_only") and (item["start_date"], _event_family(item)) in reference_groups
        or superseded_forecast(item))]


def _official_pair(event):
    inputs = event.get("adjustment_inputs") or {}
    try:
        preclose = Decimal(str(inputs.get("preclose")))
        reference = Decimal(str(inputs.get("reference_price")))
        return (preclose, reference) if all(v.is_finite() and v > 0 for v in (preclose, reference)) else None
    except (ValueError, InvalidOperation):
        return None


def taiwan_analysis_event_history(*, instrument, start: date, anchor: date, available_at: datetime, cache_path=None):
    """Read the official evidence needed by one actual method interval."""
    evidence = read_taiwan_instrument_event_evidence(instrument=instrument, available_at=available_at, path=cache_path)
    if start > anchor:
        raise ValueError("invalid analysis event interval")
    coverage = _family_coverage(evidence, start + timedelta(days=1), anchor) if start < anchor else {}
    checked = [family for family, value in coverage.items() if value["status"] == "complete"]
    selected = _known_price_events(evidence, start, anchor)
    notices = [item for item in evidence["events"] if item.get("event_type") in {"suspension", "resume"}
               and item["end_date"] >= start and item["start_date"] <= anchor]
    status_issues = taiwan_historical_status_inputs(evidence, start=start, end=anchor)
    issues = _event_issues(evidence, start + timedelta(days=1), anchor,
                           {*coverage, *_PRICE_EVENTS}) if start < anchor else []
    semantic = {"contract": EVENT_REQUIREMENT_CONTRACT, "instrument": instrument.model_dump(mode="json"),
                "start": start, "anchor": anchor, "coverage": coverage,
                "events": _semantic_rows(_event_semantics(item) for item in selected),
                "notices": _semantic_rows(_event_semantics(item) for item in notices),
                "issues": _semantic_rows(_issue_semantics(item) for item in (*issues, *status_issues))}
    ex_required = instrument.venue in {"TWSE", "TPEX"} and instrument.instrument_type in {"stock", "etf"}
    ex_complete = (start == anchor or not ex_required
                   or coverage.get("ex_dividend", {}).get("status") == "complete")
    return {"event_contract_version": EVENT_REQUIREMENT_CONTRACT, "results": [
                {**item, "lineage": item["lineage"].model_dump(mode="json")} for item in selected],
            "coverage_start": start if ex_complete else None, "coverage_end": anchor if ex_complete else None,
            "result_complete": ex_complete, "coverage_evidence_status": "current" if ex_complete else "missing",
            "family_coverage": coverage, "unresolved_events": issues,
            "missing_inputs": [*_coverage_inputs(coverage, instrument.venue), *issues], "dependency_fingerprint": _dependency_digest(semantic),
            "instrument_evidence_invalid": bool(issues), "trading_status_events": notices,
            "trading_status_issues": status_issues,
            "checked_reference_report_types": sorted(set(checked) - {"ex_dividend"}),
            "missing_price_basis_event_types": sorted(set(coverage) - set(checked) - {"ex_dividend"}) if start < anchor else []}

def _same_notice_transition(halt, resume, day):
    return (resume.get("event_type") == "resume" and resume.get("start_date") == day
            and ((halt.get("announcement_number") and halt["announcement_number"] == resume.get("announcement_number"))
                 or (halt.get("transition_id") and halt["transition_id"] == resume.get("transition_id"))))


def adjust_taiwan_daily_analysis_prices(bars, *, history, anchor: date):
    """Backward reference-ratio view of daily prices, BEFORE period aggregation.

    Raw observations are immutable. Volume/turnover remain their original units.
    Pure cash is proved by the official '除息' label, not by a missing ratio.
    Composite events need explicit inputs or an official reference/preclose pair.
    Any unresolved required event leaves this view unadjusted and unusable.
    """
    from app.market.trading_calendar import previous_taiwan_trading_day


    ordered = tuple(bars)
    first = ordered[0].start_at.astimezone(TAIWAN_TZ).date() if ordered else anchor
    coverage = ("complete" if history.get("coverage_evidence_status", history.get("cache_status")) == "current"
        and _parse_date(history.get("coverage_start")) is not None
        and _parse_date(history.get("coverage_end")) is not None
        and _parse_date(history["coverage_start"]) <= first
        and _parse_date(history["coverage_end"]) >= anchor
        and history.get("result_complete") is not False else "partial")
    missing_inputs = list(history.get("missing_inputs", ()))
    unresolved, factors = list(history.get("unresolved_events", ())), {}
    disputed = set()
    if any(bar.interval != "1d" or bar.price_basis != "raw" or bar.derivation_kind == ANALYSIS_PRICE_ALGORITHM for bar in ordered):
        unresolved.append({"reason": "ANALYSIS_REQUIRES_RAW_DAILY_INPUT"})
    by_date = {bar.start_at.astimezone(TAIWAN_TZ).date(): bar for bar in ordered}
    for event in history.get("results") or ():
        day = _parse_date(event.get("start_date"))
        if day is None or not first < day <= anchor:
            continue
        reason = None
        inputs = event.get("adjustment_inputs") or {}
        family = _event_family(event)
        previous_day = previous_taiwan_trading_day(day, include_value=False)
        notices = history.get("trading_status_events", ())
        halt_qualified = not any(i.get("family") == "suspension" and i["from_date"] <= str(previous_day) <= i["to_date"]
                                   for i in history.get("trading_status_issues", ()))
        halt_spans = {(n["start_date"], n["end_date"]) for n in notices if halt_qualified and n.get("status") == "suspended"
                      and n["start_date"] <= previous_day <= n["end_date"] < day
                      and (family in {"capital_reduction", "par_change", "etf_split_or_reverse", "etf_split", "etf_reverse_split"}
                           and inputs.get("preclose") is not None
                           or any(_same_notice_transition(n, resume, day) for resume in notices))}
        if len(halt_spans) == 1:
            first_halt, _ = next(iter(halt_spans))
            previous_day = previous_taiwan_trading_day(first_halt, include_value=False)
            if any(previous_day < observed < day for observed in by_date):
                reason = "OFFICIAL_SUSPENSION_PRICE_CONFLICT"
        elif len(halt_spans) > 1:
            reason = "OFFICIAL_SUSPENSION_INTERVAL_CONFLICT"
        previous = by_date.get(previous_day)
        if previous is not None and (previous.instrument != ordered[0].instrument or previous.price_basis != "raw"):
            previous = None
        canonical_preclose = _event_decimal(previous.close_price) if previous else None
        official_preclose = _event_decimal(inputs.get("preclose"))
        reference = _event_decimal(inputs.get("reference_price"))
        pair = official_preclose is not None and official_preclose > 0 and reference is not None and reference > 0
        preclose = official_preclose if pair else canonical_preclose
        cash = _event_decimal(event.get("cash_dividend"))
        bonus = _event_decimal(inputs.get("bonus_ratio", event.get("stock_dividend_ratio")))
        rights = _event_decimal(inputs.get("rights_ratio"))
        subscription = _event_decimal(inputs.get("subscription_price"))
        if reason:
            pass
        elif event.get("event_type") not in _PRICE_EVENTS:
            reason = "UNSUPPORTED_PRICE_BASIS_EVENT"
        elif inputs.get("preclose") is not None and (official_preclose is None or official_preclose <= 0):
            reason = "INVALID_OFFICIAL_PRECLOSE"
        elif inputs.get("reference_price") is not None and (reference is None or reference <= 0):
            reason = "INVALID_ADJUSTMENT_REFERENCE"
        elif official_preclose is not None and canonical_preclose is not None and canonical_preclose != official_preclose:
            reason = "OFFICIAL_PRECLOSE_CONFLICT"
        elif pair:
            pass
        elif event.get("event_type") != "ex_dividend":
            reason = "EVENT_ADJUSTMENT_INPUTS_MISSING"
        elif preclose is None or preclose <= 0:
            reason = "EVENT_PREVIOUS_CANONICAL_CLOSE_MISSING"
        elif event.get("title") == "除息" and cash is not None:
            if (bonus is not None and bonus != 0) or (rights is not None and rights != 0):
                reason = "CASH_ONLY_EVENT_TERMS_CONFLICT"
            else:
                reference = preclose - cash
        elif cash is not None and bonus is not None and rights is not None and (rights == 0 or subscription is not None):
            if min(cash, bonus, rights) < 0 or subscription is not None and subscription < 0:
                reason = "INVALID_EVENT_TERMS"
            else:
                reference = (preclose - cash + (subscription * rights if rights else 0)) / (1 + bonus + rights)
        else:
            reason = "EVENT_ADJUSTMENT_INPUTS_MISSING"
        if cash is not None and cash < 0:
            reason = "INVALID_EVENT_TERMS"
        if reason is None and (reference is None or reference <= 0):
            reason = "INVALID_ADJUSTMENT_REFERENCE"
        if reason:
            if reason == "EVENT_PREVIOUS_CANONICAL_CLOSE_MISSING":
                status_gaps = [i for i in history.get("trading_status_issues", ())
                               if i["from_date"] <= str(previous_day) <= i["to_date"]]
                if status_gaps:
                    missing_inputs.extend(status_gaps)
                    unresolved.extend(status_gaps)
                    disputed.add(day)
                    continue
                gap = _missing_input("previous_canonical_close", family, previous_day, previous_day, "daily_backfill")
            else:
                operation = ("corporate_event_refresh" if family == "ex_dividend"
                    else "annual_" + family if family in history.get("family_coverage", {})
                    else "instrument_event_refresh" if event.get("market") == "TWSE" else None)
                gap = _missing_input("event_adjustment_inputs", family, day, day, operation)
            issue = {**gap, "event_id": event.get("event_id"), "effective_date": str(day), "reason": reason,
                     **({"previous_trade_date": str(previous_day)} if gap["input"] == "previous_canonical_close" else {})}
            unresolved.append(issue)
            missing_inputs.append(issue)
            disputed.add(day)
            continue
        factor = reference / preclose
        receipt = {"event_id": event.get("event_id"), "family": family, "effective_date": str(day),
            "previous_canonical_trade_date": str(previous_day) if previous else None,
            "preclose": str(preclose), "reference_price": str(reference), "factor": str(factor),
            "cash_dividend": str(cash) if cash is not None else None,
            "stock_dividend_ratio": str(bonus) if bonus is not None else None,
            "source": event.get("source_name") or event.get("source"), "lineage": event.get("lineage")}
        if day in factors and factors[day][0] != factor:
            issue = _missing_input("conflicting_event_factors", family, day, day, None,
                                   effective_date=str(day), reason="CONFLICTING_EVENT_FACTORS")
            unresolved.append(issue)
            missing_inputs.append(issue)
            disputed.add(day)
        else:
            factors[day] = (factor, receipt)
    if coverage != "complete":
        unresolved.append({"reason": "CORPORATE_ACTION_COVERAGE_INCOMPLETE"})
    if missing_types := history.get("missing_price_basis_event_types"):
        coverage = "partial"
        unresolved.append({"reason": "PRICE_BASIS_EVENT_COVERAGE_MISSING", "event_types": missing_types,
                           "checked_reference_report_types": history.get("checked_reference_report_types", [])})
    coverage_start = _parse_date(history.get("coverage_start"))
    coverage_end = _parse_date(history.get("coverage_end"))
    coverage_gaps = []
    if (coverage_start is None or coverage_end is None or coverage_start > coverage_end
            or history.get("coverage_evidence_status", history.get("cache_status")) != "current"
            or history.get("result_complete") is False):
        coverage_gaps.append({"from_date": str(first), "to_date": str(anchor)})
    else:
        if first < coverage_start:
            coverage_gaps.append({"from_date": str(first), "to_date": str(min(anchor, coverage_start - timedelta(days=1)))})
        if anchor > coverage_end:
            coverage_gaps.append({"from_date": str(max(first, coverage_end + timedelta(days=1))), "to_date": str(anchor)})
    receipts = [factors[day][1] for day in sorted(factors) if day not in disputed and not any(
        issue.get("from_date") and issue.get("to_date") and issue["from_date"] <= str(day) <= issue["to_date"]
        for issue in history.get("unresolved_events", ()))]
    raw_basis = ("raw_unadjusted" if all(bar.price_basis == "raw" for bar in ordered)
                 else "adjusted_input" if all(bar.price_basis == "adjusted" for bar in ordered) else "mixed_input")
    basis = {"algorithm_version": ANALYSIS_PRICE_ALGORITHM, "requested_price_basis": "completed_reference_adjusted",
        "price_basis": raw_basis,
        "anchor_trade_date": str(anchor), "status": "partial" if unresolved else "ready",
        "required_from": str(first), "required_to": str(anchor),
        "coverage_gaps": coverage_gaps,
        "coverage_status": coverage, "adjustment_applied": False,
        "coverage_start": str(history.get("coverage_start")) if history.get("coverage_start") else None,
        "coverage_end": str(history.get("coverage_end")) if history.get("coverage_end") else None,
        "adjustment_method": "backward_reference_ratio", "event_factors": receipts,
        "unresolved": unresolved, "volume_basis": "raw_shares", "turnover_basis": "raw_traded_value"}
    known_unresolved = [issue for issue in unresolved if issue.get("input")]
    basis.update(adjustment_needed=bool(factors) or bool(unresolved),
                 adjustment_status="unresolved" if unresolved else "not_required",
                 event_contract_version=history.get("event_contract_version", EVENT_REQUIREMENT_CONTRACT),
                 family_coverage=history.get("family_coverage", {}),
                 unresolved_events=known_unresolved, missing_inputs=missing_inputs)
    # Changes to receipt identities or check times are not semantic dependencies.
    semantic = {**basis, "history_dependency": history.get("dependency_fingerprint"),
                "event_factors": [{key: value for key, value in receipt.items() if key not in {
                    "lineage", "event_id", "source"}} for receipt in receipts]}
    for field in ("unresolved", "unresolved_events", "missing_inputs"):
        semantic[field] = _semantic_rows(_issue_semantics(item) for item in semantic[field])
    basis["revision"] = basis["dependency_fingerprint"] = _dependency_digest(semantic)
    if unresolved:
        return ordered, basis
    adjusted = apply_taiwan_analysis_factors(ordered, basis=basis)
    basis["adjustment_applied"] = any(new is not old for new, old in zip(adjusted, ordered))
    basis["adjustment_needed"] = basis["adjustment_applied"]
    if basis["adjustment_applied"]:
        basis.update(price_basis="completed_reference_adjusted", adjustment_status="applied")
    return adjusted, basis


def apply_taiwan_analysis_factors(bars, *, basis):
    """Reuse the owner's frozen factors for a short cache-only price window."""
    from app.market_data.contracts import AuthorityClass
    ordered = tuple(bars)
    if basis.get("status") != "ready" or any(bar.price_basis != "raw" or bar.interval != "1d" for bar in ordered):
        raise ValueError("Analysis factors require resolved raw daily inputs")
    adjusted = []
    factors = [(date.fromisoformat(event["effective_date"]), Decimal(event["factor"]))
               for event in basis["event_factors"]]
    if factors:
        anchor = date.fromisoformat(basis["anchor_trade_date"])
        if any(not value.is_finite() or value <= 0 or effective > anchor for effective, value in factors):
            raise ValueError("Invalid frozen analysis factor")
    for bar in ordered:
        day = bar.start_at.astimezone(TAIWAN_TZ).date()
        factor = Decimal(1)
        for effective, value in factors:
            if day < effective:
                factor *= value
        if factor == 1:
            adjusted.append(bar)
            continue
        lineage = bar.lineage.model_copy(update={"authority": AuthorityClass.DERIVED,
            "component_content_hashes": tuple(dict.fromkeys((*bar.lineage.component_content_hashes,
                bar.lineage.content_hash or sha256(bar.model_dump_json().encode()).hexdigest()))),
            "content_hash": sha256((str(bar.lineage.content_hash) + basis["revision"] + str(factor)).encode()).hexdigest(),
            "materialization_version": ANALYSIS_PRICE_ALGORITHM})
        adjusted.append(bar.model_copy(update={**{key: getattr(bar, key) * factor for key in (
            "open_price", "high_price", "low_price", "close_price")}, "price_basis": "adjusted",
            "price_change": None, "lineage": lineage, "derivation_kind": ANALYSIS_PRICE_ALGORITHM,
            "limitations": (*bar.limitations, "ANALYSIS_OHLC_ADJUSTED_VOLUME_AND_TURNOVER_RAW")}))
    return tuple(adjusted)
TAIWAN_TZ = ZoneInfo("Asia/Taipei")
PROVIDER_CONFIG = {
    "tpex_daily_suspensions": {"provider": TPEX_PROVIDER, "market": "TPEX", "archive": True,
        "source": "TPEx 停止交易資訊", "event_types": ["suspension"],
        "source_url": "https://www.tpex.org.tw/www/zh-tw/afterTrading/chtm"},
    "tpex_capital_suspensions": {"provider": TPEX_PROVIDER, "market": "TPEX", "archive": True,
        "source": "TPEx 減資預告表", "event_types": ["suspension"],
        "source_url": "https://www.tpex.org.tw/www/zh-tw/bulletin/decap"},
    "twse_delisting": {"provider": TWSE_PROVIDER, "market": "TWSE", "source": "TWSE 終止上市公司",
        "source_url": TWSE_DELISTING_URL, "event_types": ["delisting"], "archive": True},
    "tpex_delisting": {"provider": TPEX_PROVIDER, "market": "TPEX", "source": "TPEx 終止上櫃公司",
        "source_url": TPEX_DELISTING_URL, "event_types": ["delisting"], "archive": True},
    "twse_instrument_history": {
        "event_types": ["suspension", "resume", "ex_dividend", "capital_reduction", "price_basis_change"],
        "provider": TWSE_PROVIDER, "market": "TWSE", "archive": True,
        "source": "TWSE official instrument lifecycle announcements",
        "source_url": "https://www.twse.com.tw/en/announcement/announcement/list.html",
    },
    "tpex_instrument_history": {
        "event_types": ["suspension", "resume", "ex_dividend", "capital_reduction", "price_basis_change"],
        "provider": TPEX_PROVIDER, "market": "TPEX", "archive": True,
        "source": "TPEx official instrument lifecycle",
        "source_url": "https://www.tpex.org.tw/zh-tw/announce/market/reduction/reference.html",
    },
    "twse_ex_dividend": {
        "event_types": ["ex_dividend"],
        "provider": TWSE_PROVIDER,
        "market": "TWSE",
        "source": "TWSE 上市股票除權除息預告表",
        "source_url": TWSE_EX_DIVIDEND_URL,
    },
    "tpex_ex_dividend": {
        "event_types": ["ex_dividend"],
        "provider": TPEX_PROVIDER,
        "market": "TPEX",
        "source": "TPEx 上櫃股票除權除息預告表",
        "source_url": TPEX_EX_DIVIDEND_URL,
    },
    "mops_conference": {
        "event_types": ["investor_conference", "financial_report"],
        "provider": MOPS_PROVIDER,
        "market": "TWSE,TPEX",
        "source": "MOPS 法人說明會一覽表",
        "source_url": MOPS_CONFERENCE_URL,
    },
    "twse_ex_dividend_history": {
        "event_types": ["ex_dividend"],
        "provider": TWSE_PROVIDER,
        "market": "TWSE",
        "source": "TWSE 除權除息計算結果表",
        "source_url": TWSE_EX_DIVIDEND_HISTORY_URL,
        "archive": True,
    },
    "tpex_ex_dividend_history": {
        "event_types": ["ex_dividend"],
        "provider": TPEX_PROVIDER,
        "market": "TPEX",
        "source": "TPEx 除權除息計算結果表",
        "source_url": TPEX_EX_DIVIDEND_HISTORY_URL,
        "archive": True,
    },
    "mops_conference_history": {
        "event_types": ["investor_conference", "financial_report"],
        "provider": MOPS_PROVIDER,
        "market": "TWSE,TPEX",
        "source": "MOPS 法人說明會歷史資料",
        "source_url": MOPS_CONFERENCE_URL,
        "archive": True,
    },
}

CURRENT_PROVIDER_KEYS = (
    "twse_ex_dividend",
    "tpex_ex_dividend",
    "mops_conference",
)
HISTORY_PROVIDER_KEYS = (
    "twse_ex_dividend_history",
    "tpex_ex_dividend_history",
    "mops_conference_history",
)
STOCK_REMINDER_EVENT_TYPES = frozenset(
    {"ex_dividend", "financial_report", "investor_conference"}
)

_CACHE_LOCK = RLock()
_INSTRUMENT_REFRESH_LOCK = RLock()
INSTRUMENT_LIST_REUSE_AGE = timedelta(minutes=30)
HISTORY_COVERAGE_CONTRACT = "tw.corporate.checked_range.v2"
_CACHE_STATE: dict[str, Any] | None = None
_CACHE_PATH: Path | None = None
_CACHE_MTIME_NS: int | None = None
_SEMANTIC_CUTOFFS: tuple[datetime, ...] | None = None
_SEMANTIC_REVISIONS: dict[tuple[str, ...], tuple[tuple[int, tuple[str, ...]], str]] = {}
# Only coordinate concurrent misses for identical evidence. Never hold the
# file/cache lock while hashing, or share work across PIT or snapshot changes.
_PROJECTING = {}


def _empty_cache() -> dict[str, Any]:
    return {
        "schema_version": CACHE_SCHEMA_VERSION,
        "updated_at": None,
        "providers": {},
    }


def _resolved_path(path: Path | None = None) -> Path:
    configured = getattr(
        settings,
        "tw_corporate_event_cache_path",
        Path("data") / "tw_corporate_events.json",
    )
    return Path(path or configured).expanduser().resolve()


def _resolved_mops_max_attempts() -> int:
    return max(
        1,
        min(
            int(getattr(settings, "tw_corporate_event_mops_max_attempts", 2)),
            3,
        ),
    )


def invalidate_taiwan_corporate_event_cache() -> None:
    global _CACHE_STATE, _CACHE_PATH, _CACHE_MTIME_NS, _SEMANTIC_CUTOFFS
    with _CACHE_LOCK:
        _CACHE_STATE = None
        _CACHE_PATH = None
        _CACHE_MTIME_NS = None
        _SEMANTIC_CUTOFFS = None
        _SEMANTIC_REVISIONS.clear()


def _validated_cache(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return _empty_cache()
    if payload.get("schema_version") != CACHE_SCHEMA_VERSION:
        return _empty_cache()
    if not isinstance(payload.get("providers"), dict):
        return _empty_cache()
    return payload


def taiwan_corporate_event_revision() -> str:
    """Content revision of the persisted cache; no acquisition or mutation."""
    payload = read_taiwan_corporate_event_cache()
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def _receipt_body_valid(raw):
    return (isinstance(raw, dict) and isinstance(raw.get("raw_text"), str)
            and sha256(raw["raw_text"].encode("utf-8")).hexdigest() == raw.get("content_hash"))


def _instrument_receipts(provider, items=None):
    if items is None:
        items = [*provider.get("entries", []), *provider.get("evidence_windows", []), *provider.get("superseded_items", [])]
    referenced = {item.get("lineage", {}).get("raw_receipt_id")
                  for item in items
                  if isinstance(item, dict) and isinstance(item.get("lineage"), dict)}
    return {raw.get("receipt_id"): raw for raw in provider.get("raw_receipts", [])
            if isinstance(raw, dict) and raw.get("receipt_id") in referenced and _receipt_body_valid(raw)}


def _qualified_instrument_item(item, receipts, *, venue, cutoff):
    """The same receipt/PIT qualification for readers and derived revisions."""
    from urllib.parse import urlparse
    from app.market_data.contracts import AuthorityClass, SourceLineage
    selected_at = _parse_datetime(item.get("selected_at"))
    if selected_at and selected_at > cutoff:
        raise ValueError("event revision unavailable at cutoff")
    lineage = SourceLineage.model_validate(item.get("lineage"))
    raw = receipts.get(lineage.raw_receipt_id)
    domains = {"TWSE": {"www.twse.com.tw", "wwwc.twse.com.tw"}, "TPEX": {"www.tpex.org.tw"}}
    if (not raw or lineage.authority is not AuthorityClass.EXCHANGE
        or raw["content_hash"] != lineage.content_hash
        or urlparse(raw.get("url", "")).hostname not in domains.get(venue, set())
        or lineage.fetched_at is None or lineage.fetched_at > cutoff
        or _parse_datetime(raw.get("fetched_at")) != lineage.fetched_at):
        raise ValueError("unqualified event receipt")
    first, last = _parse_date(item.get("start_date")), _parse_date(item.get("end_date"))
    if first is None or last is None or last < first:
        raise ValueError("invalid event interval")
    return {**item, "start_date": first, "end_date": last, "lineage": lineage}


def _semantic_rows(rows):
    # Receipt-derived IDs, duplicate observations and ordering are not new facts.
    return sorted({json.dumps(row, sort_keys=True, separators=(",", ":"), default=str) for row in rows})


def _semantic_receipt_cutoffs(payload):
    times = set()
    for provider in (payload.get("providers") or {}).values():
        if not isinstance(provider, dict):
            continue
        times.add(_parse_datetime(provider.get("fetched_at")))
        for field, timestamp in (("raw_receipts", "fetched_at"), ("entries", "selected_at"),
                                 ("evidence_windows", "selected_at")):
            items = provider.get(field)
            if isinstance(items, (list, tuple)):
                times.update(_parse_datetime(item[timestamp]) for item in items
                             if isinstance(item, dict) and item.get(timestamp))
    times.discard(None)
    return tuple(sorted(times))


def _semantic_providers(payload, event_types):
    for key, provider in (payload.get("providers") or {}).items():
        if (event_types and not key.endswith("_instrument_history")
                and not event_types.intersection(PROVIDER_CONFIG.get(key, {}).get("event_types", []))):
            continue
        if isinstance(provider, dict) and not any(provider.get(name) for name in (
                "entries", "evidence_windows", "coverage_start", "coverage_end", "coverage_years", "failed_years"
        )) and (key.endswith(("_instrument_history", "_suspensions")) or not provider.get("fetched_at")):
            continue
        yield key, provider


def taiwan_corporate_event_semantic_revision(*, cache_path: Path | None = None,
                                          available_at: datetime | None = None,
                                          event_types: set[str] | None = None) -> str:
    """Hash the exact evidence visible at cutoff for the current cache snapshot."""
    global _SEMANTIC_CUTOFFS
    cutoff = (available_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = read_taiwan_corporate_event_cache(path=cache_path)
    selected = dict(_semantic_providers(payload, event_types))
    archive_status = {key: _provider_cache_status(provider, now=cutoff, archive=True)["coverage_evidence_status"]
                      for key, provider in selected.items() if key in HISTORY_PROVIDER_KEYS and isinstance(provider, dict)}
    scope = tuple(selected)
    cutoffs = None
    with _CACHE_LOCK:
        if payload is _CACHE_STATE:
            if _SEMANTIC_CUTOFFS is None:
                _SEMANTIC_CUTOFFS = _semantic_receipt_cutoffs(payload)
            cutoffs = _SEMANTIC_CUTOFFS
            # Qualified lineage has the Raw's fetched_at. Receipt and selected-at
            # visibility use <= cutoff; freshness uses the actual cutoff above.
            temporal_key = (bisect_right(cutoffs, cutoff), tuple(archive_status.values()))
            hit = _SEMANTIC_REVISIONS.get(scope)
            if hit is not None and hit[0] == temporal_key:
                return hit[1]
            key = (id(payload), scope, temporal_key)
            lock = _PROJECTING.setdefault(key, RLock())
    if cutoffs is None:
        return _project_semantic_revision(selected, cutoff, archive_status)
    try:
        with lock:
            with _CACHE_LOCK:
                hit = _SEMANTIC_REVISIONS.get(scope)
                if (payload is _CACHE_STATE and cutoffs is _SEMANTIC_CUTOFFS
                        and hit is not None and hit[0] == temporal_key):
                    return hit[1]
            revision = _project_semantic_revision(selected, cutoff, archive_status)
            with _CACHE_LOCK:
                if payload is _CACHE_STATE and cutoffs is _SEMANTIC_CUTOFFS:
                    _SEMANTIC_REVISIONS[scope] = (temporal_key, revision)
            return revision
    finally:
        with _CACHE_LOCK:
            if _PROJECTING.get(key) is lock:
                del _PROJECTING[key]


def _project_semantic_revision(selected, cutoff, archive_status):
    providers = {}
    for key, provider in selected.items():
        if not isinstance(provider, dict):
            providers[key] = {"invalid_provider": provider}
            continue
        entries = provider.get("entries") or []
        windows = provider.get("evidence_windows") or []
        coverage = {name: provider[name] for name in (
            "coverage_start", "coverage_end", "coverage_years", "failed_years") if provider.get(name)}
        instrument = key.endswith(("_instrument_history", "_suspensions"))
        projected = {name: provider.get(name) for name in (
            "provider", "market", "source", "source_url", "archive", "authority", "official")}
        projected.update(coverage)
        raw_events = key.endswith("_ex_dividend_history") and provider.get("raw_receipts")
        if instrument or raw_events:
            receipts = _instrument_receipts(provider)
            facts = []
            for item in [*entries, *windows]:
                if not isinstance(item, dict):
                    facts.append({"invalid_item": item})
                    continue
                if raw_events and not item.get("lineage") and not item.get("adjustment_inputs"):
                    facts.append(item)
                    continue
                try:
                    _qualified_instrument_item(item, receipts, venue=provider.get("market"), cutoff=cutoff)
                    qualified = True
                except (TypeError, ValueError):
                    qualified = False
                lineage = item.get("lineage")
                # event_at and semantic lineage fields (provider/source/authority/
                # contract/degradation) remain dependencies; transport receipt
                # identity/time is represented by its actual qualification above.
                semantic_lineage = {name: value for name, value in lineage.items() if name not in {
                    "fetched_at", "received_at", "raw_receipt_id", "content_hash", "observation_id", "cache_hit"
                }} if isinstance(lineage, dict) else lineage
                semantic_item = {name: value for name, value in item.items()
                                 if name not in {"lineage", "event_id", "window_id", "selected_at", "superseded_at"}}
                if (isinstance(semantic_item.get("event_types"), list)
                        and all(isinstance(kind, str) for kind in semantic_item["event_types"])):
                    semantic_item["event_types"] = sorted(set(semantic_item["event_types"]))
                facts.append({**semantic_item,
                              "kind": "window" if "window_id" in item else "event",
                              "lineage": semantic_lineage, "qualified": qualified})
            projected["evidence"] = _semantic_rows(facts)
            if raw_events:
                windows = {(r.get("date_from"), r.get("date_to")) for r in provider["raw_receipts"]
                    if isinstance(r, dict) and r.get("complete") is True and isinstance(r.get("url"), str)
                    and r["url"].partition("?")[0] == PROVIDER_CONFIG[key]["source_url"]
                    and (when := _parse_datetime(r.get("fetched_at"))) and when <= cutoff
                    and isinstance(r.get("raw_text"), str) and sha256(r["raw_text"].encode()).hexdigest() == r.get("content_hash")}
                projected["dated_report_windows"] = _semantic_rows(windows)
        if not instrument:
            if not raw_events:
                projected["entries"] = _semantic_rows(entries)
            fetched = _parse_datetime(provider.get("fetched_at"))
            projected["receipt_available"] = fetched is not None and fetched <= cutoff
            if key in HISTORY_PROVIDER_KEYS:
                # Structure depends on qualified retained evidence, separately
                # from the latest acquisition failure/attempt diagnostics.
                projected["history_coverage_status"] = archive_status[key]
                projected["partial_success"] = bool(provider.get("partial_success"))
                projected["successful_windows"] = sorted(set(provider.get("successful_windows") or []))
                projected["failure_scopes"] = _semantic_rows([
                    {name: detail.get(name) for name in ("market", "window")}
                    for detail in provider.get("last_failure_details") or []])
        providers[key] = projected
    return sha256(json.dumps({"version": "tw.corporate.semantic.v2", "providers": providers},
        sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def refresh_taiwan_instrument_event_history(
    *, instrument, start_date: date, end_date: date, timeout_seconds: int = 20,
    cache_path: Path | None = None, unresolved_session: bool = False, max_external_calls: int | None = None,
) -> dict[str, Any]:
    # Acquisition is serialized only inside this owner; cache reads never join
    # this lock or acquire providers. The existing persisted receipt is shared.
    started = monotonic()
    if not _INSTRUMENT_REFRESH_LOCK.acquire(timeout=max(0, timeout_seconds)):
        return {"status": "unresolved", "reason": "INSTRUMENT_EVENT_OWNER_BUSY",
                "error_type": "TimeoutError", "request_count": 0}
    try:
        remaining = timeout_seconds - (monotonic() - started)
        if remaining <= 0:
            return {"status": "unresolved", "reason": "INSTRUMENT_EVENT_OWNER_BUSY",
                    "error_type": "TimeoutError", "request_count": 0}
        return _refresh_taiwan_instrument_event_history(instrument=instrument,
            start_date=start_date, end_date=end_date, timeout_seconds=remaining, cache_path=cache_path,
            unresolved_session=unresolved_session, max_external_calls=max_external_calls)
    finally:
        _INSTRUMENT_REFRESH_LOCK.release()


def _refresh_taiwan_instrument_event_history(
    *, instrument, start_date: date, end_date: date, timeout_seconds: int,
    cache_path: Path | None, unresolved_session: bool = False, max_external_calls: int | None = None,
) -> dict[str, Any]:
    """Acquire or replay through the existing instrument event Writer."""
    from urllib.parse import parse_qs, urlsplit
    from app.market.providers.tw_trading_status import (
        fetch_taiwan_instrument_events, fetch_twse_dated_suspensions, parse_taiwan_instrument_event_receipt,
        TWSE_ANNOUNCEMENTS_URL, TWSE_ANNOUNCEMENTS_REPORT, TWSE_DATED_ANNOUNCEMENTS)
    from app.market.trading_calendar import (
        has_taiwan_calendar_year, next_taiwan_trading_day, previous_taiwan_trading_day,
    )
    if not 0 <= (end_date - start_date).days <= 366:
        raise ValueError("instrument event history exceeds bounded 366-day window")
    key = {"TWSE": "twse_instrument_history", "TPEX": "tpex_instrument_history"}.get(instrument.venue)
    if key is None:
        return {"status": "unresolved", "reason": "UNSUPPORTED_INSTRUMENT_EVENT_MARKET"}
    attempted = datetime.now(timezone.utc)
    previous = (read_taiwan_corporate_event_cache(path=cache_path).get("providers") or {}).get(key) or {}
    if unresolved_session:
        if instrument.venue != "TWSE" or start_date != end_date:
            raise ValueError("TWSE_SINGLE_SESSION_REQUIRED")
        if taiwan_session_suspensions({instrument.symbol: "TWSE"}, end_date,
                                      available_at=attempted, cache_path=cache_path):
            return {"status": "skipped_current", "request_count": 0}
        window = _next_twse_notice_window(previous, instrument.symbol, end_date, attempted)
        if window is None:
            return {"status": "unresolved", "reason": "OFFICIAL_SUSPENSION_NOT_PROVEN", "request_count": 0}
        part = fetch_twse_dated_suspensions(instrument=instrument, start_date=window[0],
            end_date=window[1], timeout_seconds=timeout_seconds, max_external_calls=max_external_calls)
        _write_refresh(updates={key: {**part, "merge_instrument_evidence": True}}, errors={},
                       attempted_at=attempted, path=cache_path)
        resolved = taiwan_session_suspensions({instrument.symbol: "TWSE"}, end_date,
            available_at=datetime.now(timezone.utc), cache_path=cache_path)
        return {"status": "success" if resolved else "unresolved", "request_count": part["request_count"],
                "reason": None if resolved else "OFFICIAL_SUSPENSION_NOT_PROVEN"}
    evidence = read_taiwan_instrument_event_evidence(instrument=instrument, available_at=attempted, path=cache_path)
    events = evidence["events"]
    basis_events = [e for e in events if e.get("event_type") in _PRICE_EVENTS - {"ex_dividend"}]
    basis_days = {e["start_date"] for e in basis_events
                  if e.get("adjustment_inputs") and start_date <= e["start_date"] <= end_date}
    departures = {e["start_date"] for e in events if e.get("event_type") == "delisting"
                  and not e.get("announcement_number") and start_date <= e["start_date"] <= end_date}
    departures -= {e["start_date"] for e in events if e.get("event_type") == "delisting" and e.get("announcement_number")}
    damage_start = previous_taiwan_trading_day(start_date, include_value=False) if basis_days else start_date
    damaged = {i.get("receipt_id") for i in _event_issues(evidence, damage_start, end_date,
                {*_PRICE_EVENTS, "suspension", "resume", "delisting"}) if i["input"] == "event_receipt"}
    status_gaps = [issue for issue in taiwan_historical_status_inputs(evidence, start=start_date, end=end_date)
                   if issue["input"] == "event_receipt"]
    damaged_status_receipts = {issue.get("receipt_id") for issue in status_gaps if issue.get("receipt_id")}
    # A qualified company action on the next verified session can point to an
    # earlier halt announcement. Only that announcement can prove the interval.
    following_basis = last_session = None
    following_candidates = {e["start_date"] for e in basis_events
                            if e["start_date"] > end_date and _official_pair(e)}
    if instrument.venue == "TWSE" and following_candidates and has_taiwan_calendar_year(end_date.year):
        following = next_taiwan_trading_day(end_date)
        if following in following_candidates and has_taiwan_calendar_year(following.year):
            last_session = previous_taiwan_trading_day(end_date)
            if start_date <= last_session:
                following_basis = following
                basis_days.add(following)

    def resumed_days(items):
        days = set()
        for item in items:
            if item["event_type"] != "resume":
                continue
            day = _parse_date(item["start_date"])
            if following_basis is None or day != following_basis or any(
                halt["event_type"] == "suspension"
                and _parse_date(halt["start_date"]) <= last_session <= _parse_date(halt["end_date"])
                and _same_notice_transition(halt, item, item["start_date"]) for halt in items
            ):
                days.add(day)
        return days

    wanted_resumes = basis_days - resumed_days(events)
    lists = {TWSE_ANNOUNCEMENTS_URL, TWSE_ANNOUNCEMENTS_REPORT}
    batch = None
    for raw in sorted(previous.get("raw_receipts", ()), key=lambda r: str(_receipt_checked_at(previous, r)), reverse=True):
        checked = _receipt_checked_at(previous, raw)
        repair = raw.get("receipt_id") in damaged
        if (raw.get("url") not in lists or checked is None or
                (not repair and not timedelta(0) <= attempted - checked < INSTRUMENT_LIST_REUSE_AGE)):
            continue
        try:
            parsed = parse_taiwan_instrument_event_receipt(instrument=instrument,
                start_date=start_date, end_date=end_date, receipt=raw)
        except (TypeError, ValueError, KeyError):
            continue
        # A positive-only list with no match cannot repair the named old receipt.
        if damaged and not (parsed["entries"] or parsed["scoped_issues"]):
            continue
        if repair or (not departures and wanted_resumes <= resumed_days(parsed["entries"])):
            batch = {**parsed, "acquisition_reused": True}
            break
    try:
        wanted = wanted_resumes | departures
        if batch is None and instrument.venue == "TWSE" and (wanted or status_gaps):
            # Date the requests by publication, not by effective date. Check
            # the preceding calendar window when the current one has no match.
            first_year = min(start_date, min(wanted, default=start_date)).year
            batches = []
            began = monotonic()
            for year in range(end_date.year, first_year - 2, -1):
                lower, upper = date(year, 1, 1), min(end_date, date(year, 12, 31))
                cached = next((raw for raw in previous.get("raw_receipts", ()) if
                    raw.get("url", "").partition("?")[0] == TWSE_DATED_ANNOUNCEMENTS and _receipt_body_valid(raw)
                    and (checked := _receipt_checked_at(previous, raw))
                    and timedelta(0) <= attempted - checked < INSTRUMENT_LIST_REUSE_AGE
                    and parse_qs(urlsplit(raw["url"]).query).get("startDate") == [lower.strftime("%Y%m%d")]
                    and parse_qs(urlsplit(raw["url"]).query).get("endDate") == [upper.strftime("%Y%m%d")]
                    and parse_qs(urlsplit(raw["url"]).query).get("keyword") == [instrument.symbol]), None)
                if cached:
                    continue
                remaining = timeout_seconds - (monotonic() - began)
                part = fetch_twse_dated_suspensions(instrument=instrument, start_date=lower,
                    end_date=upper, timeout_seconds=remaining)
                if part.get("raw_receipts"):
                    _write_refresh(updates={key: {**part, "merge_instrument_evidence": True,
                        "damaged_status_receipts": damaged_status_receipts}}, errors={},
                                   attempted_at=attempted, path=cache_path)
                    if status_gaps:
                        refreshed = read_taiwan_instrument_event_evidence(instrument=instrument,
                            available_at=datetime.now(timezone.utc), path=cache_path)
                        status_gaps = taiwan_historical_status_inputs(refreshed, start=start_date, end=end_date)
                batches.append(part)
                wanted -= resumed_days(part["entries"]) | {_parse_date(e["start_date"]) for e in part["entries"]
                           if e["event_type"] == "delisting" and _parse_date(e["start_date"]) != following_basis}
                if not wanted and not status_gaps:
                    break
            return {"status": "unresolved" if wanted or status_gaps else "success",
                "reason": ("OFFICIAL_HISTORICAL_STATUS_NOTICE_NOT_RESOLVED" if status_gaps
                           else "OFFICIAL_DELISTING_NOTICE_NOT_RESOLVED" if wanted & departures
                           else "OFFICIAL_RESUMPTION_NOTICE_NOT_RESOLVED") if wanted or status_gaps else None,
                "request_count": sum(part["request_count"] for part in batches),
                "acquisition_reused": not batches,
                "event_count": sum(len(part["entries"]) for part in batches)}
        if batch is None:
            batch = fetch_taiwan_instrument_events(instrument=instrument, start_date=start_date,
                        end_date=end_date, timeout_seconds=timeout_seconds)
    except Exception as error:
        logger.exception("Instrument event acquisition failed market=%s symbol=%s", instrument.venue, instrument.symbol)
        detail = {"provider": key, "market": instrument.venue, "stock_id": instrument.symbol,
                  "date_from": start_date.isoformat(), "date_to": end_date.isoformat(),
                  "window": f"{start_date.isoformat()}/{end_date.isoformat()}",
                  "stage": "instrument_event_fetch", "exception_type": type(error).__name__}
        _write_refresh(updates={}, errors={key: type(error).__name__}, error_details={key: [detail]},
                       attempted_at=attempted, path=cache_path)
        failure = provider_http_failure(error)
        return {"status": "unresolved", "reason": "OFFICIAL_INSTRUMENT_HISTORY_ACQUISITION_FAILED",
                "error_type": type(error).__name__,
                "provider_failure": failure.diagnostic_fields() if failure else None}
    known = {item["event_id"]: item for item in previous.get("entries", ())}
    changed = any(known.get(item["event_id"]) != _json_entry(item) for item in batch.get("entries", ()))
    if batch.get("raw_receipts") and (not batch.get("acquisition_reused") or changed or batch.get("scoped_issues")):
        _write_refresh(updates={key: {**batch, "merge_instrument_evidence": True}}, errors={},
                       attempted_at=attempted, path=cache_path)
    return {name: value for name, value in batch.items() if name not in {"entries", "raw_receipts", "evidence_windows"}} | {
        "event_count": len(batch.get("entries", ()))}


def refresh_taiwan_delistings(*, expected_date: date, cache_path=None):
    """Refresh official dated venue departures through the stock-master refresh owner."""
    output = {}
    for venue in ("TWSE", "TPEX"):
        key = venue.lower() + "_delisting"
        attempted = datetime.now(timezone.utc)
        previous = (read_taiwan_corporate_event_cache(path=cache_path).get("providers") or {}).get(key, {})
        fetched = _parse_datetime(previous.get("fetched_at") if venue == "TWSE" else
                                  (previous.get("annual_attempt_at") or {}).get(str(expected_date.year)))
        if (fetched and fetched.astimezone(TAIWAN_TZ).date() == attempted.astimezone(TAIWAN_TZ).date()
                and not previous.get("last_error")):
            output[venue] = {"status": "skipped_current", "request_count": 0}
            continue
        try:
            batch = fetch_venue_delistings(venue=venue, year=expected_date.year,
                timeout_seconds=settings.tw_corporate_event_http_timeout_seconds)
            _write_refresh(updates={key: {**batch, "replace_delisting_year": expected_date.year}},
                           errors={}, attempted_at=attempted, path=cache_path)
            output[venue] = {"status": "success", "event_count": len(batch["entries"]),
                "request_count": batch["request_count"], "receipt_ids": [r["receipt_id"] for r in batch["raw_receipts"]]}
        except Exception as exc:
            logger.exception("Official delisting report failed for %s", venue)
            _write_refresh(updates={}, errors={key: type(exc).__name__}, attempted_at=attempted, path=cache_path)
            output[venue] = {"status": "error", "error_type": type(exc).__name__}
    from app.market.providers.tw_trading_status import fetch_tpex_status_report
    for kind in ("daily", "capital"):
        key = f"tpex_{kind}_suspensions"
        if kind == "daily":
            output[key] = refresh_tpex_daily_status(expected_date, timeout_seconds=settings.tw_corporate_event_http_timeout_seconds,
                                                    cache_path=cache_path)
            continue
        attempted = datetime.now(timezone.utc)
        previous = read_taiwan_corporate_event_cache(path=cache_path).get("providers", {}).get(key, {})
        if (_parse_date(previous.get("report_day")) or date.min) >= expected_date and not previous.get("last_error"):
            output[key] = {"status": "skipped_current", "request_count": 0}
            continue
        try:
            batch = fetch_tpex_status_report(kind, settings.tw_corporate_event_http_timeout_seconds)
            _write_refresh(updates={key: {**batch, "replace_status_report": kind}},
                           errors={}, attempted_at=attempted, path=cache_path)
            output[key] = {"status": "success" if _parse_date(batch["report_day"]) >= expected_date else "partial",
                           "report_day": batch["report_day"], "event_count": len(batch["entries"]),
                           "request_count": 1, "receipt_ids": [r["receipt_id"] for r in batch["raw_receipts"]]}
        except Exception as exc:
            logger.exception("TPEx %s trading status acquisition failed", kind)
            _write_refresh(updates={}, errors={key: type(exc).__name__}, attempted_at=attempted, path=cache_path)
            output[key] = {"status": "error", "error_type": type(exc).__name__}
    return output


def _dated_tpex_status_receipt(day, *, cache_path=None, complete_after=None):
    from app.market.providers.tw_trading_status import TPEX_STATUS_REPORTS
    provider = read_taiwan_corporate_event_cache(path=cache_path).get("providers", {}).get("tpex_daily_suspensions", {})
    for raw in provider.get("raw_receipts", ()):
        if (not isinstance(raw, dict) or raw.get("report_day") != day.isoformat()
                or not isinstance(raw.get("url"), str)
                or raw["url"].partition("?")[0] != TPEX_STATUS_REPORTS["daily"]):
            continue
        fetched = _receipt_checked_at(provider, raw)
        if (fetched and (complete_after is None or fetched >= complete_after) and isinstance(raw.get("raw_text"), str)
                and sha256(raw["raw_text"].encode()).hexdigest() == raw.get("content_hash")):
            try:
                body = json.loads(raw["raw_text"])
            except ValueError:
                continue
            if isinstance(body, dict) and body.get("date") == day.strftime("%Y%m%d") and body.get("stat") == "ok":
                return raw.get("receipt_id")
    return None


def refresh_tpex_daily_status(day, *, timeout_seconds, cache_path=None, complete_after=None):
    from app.market.providers.tw_trading_status import fetch_tpex_status_report
    from app.market.trading_calendar import is_taiwan_trading_day
    if not is_taiwan_trading_day(day):
        return {"status": "not_applicable", "request_count": 0, "reason": "MARKET_CLOSED", "report_day": day.isoformat()}
    key = "tpex_daily_suspensions"
    prior = _dated_tpex_status_receipt(day, cache_path=cache_path, complete_after=complete_after)
    if prior:
        return {"status": "skipped_current", "request_count": 0, "receipt_ids": [prior], "report_day": day.isoformat()}
    attempted = datetime.now(timezone.utc)
    try:
        batch = fetch_tpex_status_report("daily", timeout_seconds, trade_date=day)
        _write_refresh(updates={key: {**batch, "replace_status_report": "daily"}},
                       errors={}, attempted_at=attempted, path=cache_path)
    except Exception as exc:
        logger.exception("TPEx dated trading status failed for %s", day)
        _write_refresh(updates={}, errors={key: type(exc).__name__}, attempted_at=attempted, path=cache_path)
        return {"status": "error", "request_count": 1, "error_type": type(exc).__name__, "report_day": day.isoformat()}
    return {"status": "success", "request_count": 1, "event_count": len(batch["entries"]),
            "report_day": day.isoformat(), "receipt_ids": [batch["raw_receipts"][0]["receipt_id"]]}


def _next_twse_notice_window(provider, symbol, day, now):
    """Look for the *publication*, possibly in the preceding year.

    A checked list avoids repeating the same acquisition. It does not prove
    a suspension or a negative status. Only the original detail does that.
    """
    from urllib.parse import parse_qs, urlsplit
    from app.market.providers.tw_trading_status import TWSE_DATED_ANNOUNCEMENTS
    from app.market.taiwan_rules import taiwan_daily_price_release_at
    for year in (day.year, day.year - 1):
        start, end = date(year, 1, 1), min(day, date(year, 12, 31))
        for raw in provider.get("raw_receipts", ()):
            if raw.get("url", "").partition("?")[0] != TWSE_DATED_ANNOUNCEMENTS:
                continue
            params = parse_qs(urlsplit(raw["url"]).query)
            if (params.get("keyword") == [symbol] and params.get("startDate") == [start.strftime("%Y%m%d")]
                    and params.get("endDate") == [end.strftime("%Y%m%d")] and raw.get("complete") is not False
                    and _receipt_body_valid(raw) and (checked := _receipt_checked_at(provider, raw))
                    and taiwan_daily_price_release_at(day) <= checked <= now):
                break
        else:
            return start, end
    return None


def twse_unresolved_status_due(symbols, day, *, available_at, cache_path=None):
    if not symbols:
        return ()
    provider = read_taiwan_corporate_event_cache(path=cache_path)["providers"].get("twse_instrument_history", {})
    return tuple(sorted(symbol for symbol in symbols if _next_twse_notice_window(provider, symbol, day, available_at)))


def taiwan_session_suspensions(symbol_venues, trade_date, *, available_at, cache_path=None):
    """Positive whole-session evidence for unresolved EOD symbols in one cache read."""
    if not symbol_venues:
        return {}
    providers = read_taiwan_corporate_event_cache(path=cache_path).get("providers", {})
    suspended, resumed = {}, set()
    for key, provider in providers.items():
        if not key.endswith(("_suspensions", "_instrument_history")):
            continue
        selected = [e for e in provider.get("entries", []) if e.get("event_type") in ("suspension", "resume")
                    and e.get("stock_id") in symbol_venues and symbol_venues[e["stock_id"]] == e.get("market")
                    and e.get("start_date", "") <= trade_date.isoformat() <= e.get("end_date", "")]
        receipts = _instrument_receipts(provider, selected)
        for item in selected:
            try:
                event = _qualified_instrument_item(item, receipts, venue=item["market"], cutoff=available_at)
            except (TypeError, ValueError):
                continue
            code = event["stock_id"]
            if event["event_type"] == "resume":
                resumed.add(code)
            elif event.get("status") == "suspended":
                suspended[code] = {"venue": event["market"], "trade_date": trade_date.isoformat(),
                    "symbol": code, "scope": "regular_board_lot_ohlc", "reason": "OFFICIAL_SUSPENSION",
                    "receipt_id": event["lineage"].raw_receipt_id, "sha256": event["lineage"].content_hash,
                    "start_date": event["start_date"].isoformat(), "end_date": event["end_date"].isoformat()}
    return {code: proof for code, proof in suspended.items() if code not in resumed}


def taiwan_delisting_evidence(*, trade_date: date, available_at: datetime, cache_path=None):
    """Positive, receipt-backed venue departures visible at the caller's cutoff."""
    providers = read_taiwan_corporate_event_cache(path=cache_path).get("providers", {})
    result = {}
    for venue in ("TWSE", "TPEX"):
        provider = providers.get(venue.lower() + "_delisting", {})
        receipts = _instrument_receipts(provider)
        for item in provider.get("entries", []):
            if item.get("event_type") != "delisting" or item.get("market") != venue:
                continue
            try:
                event = _qualified_instrument_item(item, receipts, venue=venue, cutoff=available_at)
            except (TypeError, ValueError):
                continue
            key = venue, event["stock_id"]
            if (event["start_date"] <= trade_date and
                    (key not in result or result[key]["start_date"] < event["start_date"])):
                result[key] = event
    return result


def _qualified_ex_dividend_receipt(raw, venue, *, first, last, fetched_at):
    if (raw.get("market") != venue or not first or not last or first > last or not fetched_at
            or str(raw.get("url", "")).partition("?")[0] != PROVIDER_CONFIG[venue.lower() + "_ex_dividend_history"]["source_url"]
            or not _receipt_body_valid(raw)):
        return False
    if raw.get("complete") is True and raw.get("scope_proof") != "twse_empty_request":
        return True
    if venue != "TWSE":
        return False
    try:
        report = json.loads(raw["raw_text"])
    except ValueError:
        return False
    return twse_empty_ex_dividend_report(report, first=first, last=last, url=raw["url"], fetched_at=fetched_at)


def _ex_dividend_windows(provider, instrument, cutoff):
    """Read retained checked date ranges, keeping the legacy annual proof seam."""
    venue = instrument.venue
    key = venue.lower() + "_ex_dividend_history"
    failed = {str(year) for year in provider.get("failed_years", ())}
    fetched = _parse_datetime(provider.get("coverage_fetched_at") or provider.get("fetched_at"))
    first, last = (_parse_date(provider.get(k)) for k in ("coverage_start", "coverage_end"))
    raws = provider.get("raw_receipts", ())
    if first and last and fetched and fetched <= cutoff:
        for year in provider.get("coverage_years", ()):
            if str(year) in failed or not str(year).isdigit() or not 1 <= int(year) <= 9999:
                continue
            attempt = _parse_datetime((provider.get("annual_attempt_at") or {}).get(str(year))) or fetched
            lo = max(first, date(int(year), 1, 1))
            hi = min(last, date(int(year), 12, 31))
            has_raw = any(raw.get("market") == venue and raw.get("date_from", "") <= str(lo)
                          and raw.get("date_to", "") >= str(hi) for raw in raws)
            if lo <= hi and attempt <= cutoff and not has_raw:
                yield {"start_date": lo, "end_date": hi, "event_types": ["ex_dividend"], "complete": True}

    for raw in raws:
        when = _parse_datetime(raw.get("fetched_at"))
        lo, hi = _parse_date(raw.get("date_from")), _parse_date(raw.get("date_to"))
        if when and when <= cutoff and _qualified_ex_dividend_receipt(raw, venue, first=lo, last=hi, fetched_at=when):
            from app.market_data.contracts import SourceLineage
            yield {"start_date": lo, "end_date": hi, "event_types": ["ex_dividend"], "complete": True,
                   "lineage": SourceLineage(provider=PROVIDER_CONFIG[key]["provider"], source=key,
                       authority="exchange", raw_receipt_id=raw["receipt_id"], content_hash=raw["content_hash"],
                       fetched_at=when)}


def read_taiwan_instrument_event_evidence(*, instrument, available_at: datetime, path: Path | None = None):
    """Read validated official events/windows from the sole corporate-event cache."""
    from app.market_data.contracts import AuthorityClass, SourceLineage
    # Stock and ETF corporate actions do not apply to the price index itself.
    if instrument.instrument_type == "index":
        return {"instrument": instrument, "required_families": (), "events": (),
                "windows": (), "scoped_issues": (), "limitations": ()}
    cache = read_taiwan_corporate_event_cache(path=path)
    events, windows, issues = [], [], []
    cutoff = available_at.astimezone(timezone.utc)
    venue = instrument.venue
    required = ()
    if venue in {"TWSE", "TPEX"} and instrument.instrument_type in {"stock", "etf"}:
        required = ("ex_dividend", *(family for market, family in PRICE_REFERENCE_REPORTS
            if market == venue and family.startswith("etf_") == (instrument.instrument_type == "etf")))

    def qualified(item, receipts, *, window=False):
        raw_lineage = item.get("lineage") or {}
        when = _parse_datetime(raw_lineage.get("fetched_at")) if isinstance(raw_lineage, dict) else None
        selected_at = _parse_datetime(item.get("selected_at")) or when
        retired_at = _parse_datetime(item.get("superseded_at"))
        if (selected_at and selected_at > cutoff) or (retired_at and retired_at <= cutoff):
            return
        try:
            normalized = _qualified_instrument_item(item, receipts, venue=venue, cutoff=cutoff)
        except (TypeError, ValueError):
            for family in item.get("event_types", ()) if window else (_event_family(item),):
                operation = ("annual_" + family if family in required and (window or item.get("subtype"))
                             else "corporate_event_refresh" if family == "ex_dividend"
                             else "instrument_event_refresh" if venue == "TWSE" else None)
                issues.append(_missing_input("unqualified_window" if window else "event_receipt",
                    family, item.get("start_date"), item.get("end_date"), operation,
                    event_type=item.get("event_type"), event_id=item.get("event_id"), receipt_id=raw_lineage.get("raw_receipt_id")
                    if isinstance(raw_lineage, dict) else None, reason="INSTRUMENT_EVENT_EVIDENCE_INVALID"))
        else:
            (windows if window else events).append(normalized)

    for key, provider in (cache.get("providers") or {}).items():
        if not isinstance(provider, dict) or venue not in str(provider.get("market", "")).split(","):
            continue
        if key.endswith(("_instrument_history", "_suspensions", "_delisting")):
            selected = []
            for item in (*provider.get("entries", ()), *provider.get("evidence_windows", ()),
                         *provider.get("superseded_items", ())):
                if not isinstance(item, dict) or item.get("market") != venue:
                    continue
                venue_window = ("window_id" in item and (item.get("scope"), instrument.instrument_type) in
                                {("venue_ordinary_stocks", "stock"), ("venue_etfs", "etf")})
                if item.get("stock_id") == instrument.symbol or venue_window:
                    selected.append(item)
            receipts = _instrument_receipts(provider, selected)
            for item in selected:
                qualified(item, receipts, window="window_id" in item)
            issues.extend(item for item in provider.get("scoped_issues", ())
                          if item.get("stock_id") == instrument.symbol
                          and (when := _parse_datetime(item.get("observed_at"))) and when <= cutoff
                          and ((resolved := _parse_datetime(item.get("resolved_at"))) is None or cutoff < resolved))
        elif "ex_dividend" in key:
            if key.endswith("_history"):
                windows.extend(_ex_dividend_windows(provider, instrument, cutoff))
            fetched = _parse_datetime(provider.get("fetched_at"))
            selected = [item for item in (*provider.get("entries", ()), *provider.get("superseded_items", ()))
                        if item.get("stock_id") == instrument.symbol and item.get("market") in {None, venue}]
            receipts = _instrument_receipts(provider, selected)
            for item in selected:
                event_day = _parse_date(item.get("start_date"))
                if item.get("lineage") or item.get("adjustment_inputs"):
                    qualified(item, receipts)
                elif (event_day and (selected_at := _parse_datetime(item.get("selected_at")) or fetched)
                      and selected_at <= cutoff
                      and ((retired_at := _parse_datetime(item.get("superseded_at"))) is None or cutoff < retired_at)):
                    # Existing annual materializations predate raw receipt retention.
                    # A legacy positive is retained, with its original provenance.
                    events.append({**item, "start_date": event_day, "end_date": event_day,
                        "event_type": "ex_dividend", "lineage": SourceLineage(
                            provider=provider.get("provider", "official"), source=key,
                            authority=AuthorityClass.EXCHANGE, fetched_at=selected_at,
                            content_hash=_dependency_digest(_event_semantics(item)))})
    return {"instrument": instrument, "required_families": required, "events": tuple(events),
            "windows": tuple(windows), "scoped_issues": tuple(issues),
            "limitations": tuple(dict.fromkeys(issue["reason"] for issue in issues))}


def taiwan_historical_status_inputs(evidence, *, start: date, end: date):
    return _event_issues(evidence, start, end, {"suspension", "resume", "delisting"})


def resolve_taiwan_historical_status(evidence, *, instrument, trade_date: date):
    from app.market_data.contracts import TradingStatusObservation
    unresolved_types = {item.get("event_type") or item["family"] for item in
                        taiwan_historical_status_inputs(evidence, start=trade_date, end=trade_date)}
    return tuple(TradingStatusObservation(instrument=instrument, lineage=item["lineage"],
        official=True, status="delisted" if item.get("event_type") == "delisting" else item["status"],
        effective_at=datetime.combine(item["start_date"], datetime.min.time(), tzinfo=TAIWAN_TZ),
        reason=f"Official instrument event: {item['event_type']}")
        for item in evidence["events"] if (item.get("event_type") == "delisting" or
            (item.get("event_type") in {"suspension", "resume"}
             and item.get("status") in {"suspended", "halted", "tradable", "unknown"}))
        and item["start_date"] <= trade_date <= item["end_date"]
        and item["event_type"] not in unresolved_types)


def _price_basis_window_coverage(evidence, start: date, end: date):
    """Join overlapping or adjacent checked ranges separately for each event family."""
    windows = sorted((item for item in evidence.get("windows", ()) if item.get("complete") is True
                      and item["end_date"] >= start and item["start_date"] <= end),
                     key=lambda item: item["start_date"])
    through = {}
    for item in windows:
        for kind in item.get("event_types", ()):
            cursor = through.get(kind, start - timedelta(days=1))
            if (item["start_date"] - cursor).days <= 1:
                through[kind] = max(cursor, item["end_date"])
    return {kind for kind, last in through.items() if last >= end}, windows


def _refresh_price_reference_archives(*, start, end, available_at, timeout_seconds, cache_path, fetch,
                                      venue_family=None, force=False):
    """Use the existing shared venue reports, selecting only uncovered/stale scopes."""
    results = []
    providers = read_taiwan_corporate_event_cache(path=cache_path).get("providers", {})
    current_year = available_at.astimezone(TAIWAN_TZ).year
    reuse_age = timedelta(days=max(1, int(getattr(settings, "tw_corporate_event_history_refresh_days", 7))))
    for venue in ("TWSE", "TPEX"):
        key = venue.lower() + "_instrument_history"
        provider = providers.get(key, {})
        receipts = _instrument_receipts(provider)
        pending = {"entries": [], "raw_receipts": [], "evidence_windows": []}
        checked = []
        for item in provider.get("evidence_windows", ()):
            if item.get("scope") not in {"venue_ordinary_stocks", "venue_etfs"} or not item.get("complete"):
                continue
            try:
                checked.append(_qualified_instrument_item(item, receipts, venue=venue, cutoff=available_at))
            except (ValueError, TypeError):
                continue
        for market, family in PRICE_REFERENCE_REPORTS:
            if venue != market or venue_family is not None and venue_family != (venue, family):
                continue
            for year in range(start.year, end.year + 1):
                first = max(date(year, 1, 1), start, PRICE_REFERENCE_PUBLISHED_START.get((venue, family), date.min))
                last = min(date(year, 12, 31), end)
                if first > last:
                    continue
                windows = [] if force else [w for w in checked if year != current_year or
                    timedelta(0) <= available_at - _receipt_checked_at(provider, receipts[w["lineage"].raw_receipt_id]) < reuse_age]
                coverage = _family_coverage({"required_families": (family,), "windows": windows}, first, last)[family]
                # Recheck the requested current-year scope as a whole on extension/staleness
                # so a correction to an earlier row can be observed at the same time.
                gaps = coverage["gaps"]
                if gaps and year == current_year:
                    gaps = [{"from_date": str(first), "to_date": str(last)}]
                for gap in gaps:
                    lower, upper = (_parse_date(gap[k]) for k in ("from_date", "to_date"))
                    outcome = dict(venue=venue, family=family, **gap)
                    try:
                        batch = fetch(venue=venue, family=family, date_from=lower, date_to=upper,
                                      timeout_seconds=timeout_seconds)
                        for field, rows in pending.items():
                            rows.extend(batch[field])
                        outcome.update(status="success", events=len(batch["entries"]),
                                       receipt_ids=[raw["receipt_id"] for raw in batch["raw_receipts"]])
                    except Exception as error:
                        logger.warning("Price reference archive %s %s %s..%s: %s",
                                       venue, family, lower, upper, type(error).__name__)
                        failure = provider_http_failure(error)
                        if failure:
                            outcome.update(failure.diagnostic_fields())
                        outcome.update(status="unresolved", error_type=type(error).__name__,
                                       reason=str(error) if isinstance(error, ValueError) else type(error).__name__)
                    results.append(outcome)
        if pending["raw_receipts"]:
            _write_refresh(updates={key: {**pending, "request_count": len(pending["raw_receipts"]),
                                         "merge_instrument_evidence": True}},
                           errors={}, attempted_at=datetime.now(timezone.utc), path=cache_path)
    return results


def refresh_taiwan_annual_basis_report(*, venue, family, end, timeout_seconds, cache_path=None,
                                       date_from=None, force=False):
    """Acquire a scoped report through the original annual Owner."""
    start = date_from or date(end.year, 1, 1)
    if start.year != end.year or start > end:
        raise ValueError("INVALID_ANNUAL_REPAIR_WINDOW")
    with _INSTRUMENT_REFRESH_LOCK:
        if family == "ex_dividend":
            key = venue.lower() + "_ex_dividend_history"
            outcome = backfill_taiwan_corporate_event_history(provider=key, report_window=(end.year, end),
                force=force, timeout_seconds=timeout_seconds, cache_path=cache_path)
            item = outcome["results"][key]
            failure = next((detail for detail in item.get("failure_details", ())
                            if detail.get("stage") != "cache_persistence"), None)
            return {**item, "family": family, "acquisition_reused": item["request_count"] == 0,
                    **({"error_type": item.get("error_type", failure["exception_type"]),
                        "provider_failure": failure} if failure else {})}
        if (venue, family) not in PRICE_REFERENCE_REPORTS:
            raise ValueError("Unsupported annual reference report")
        reports = _refresh_price_reference_archives(start=start, end=end, force=force,
            available_at=datetime.now(timezone.utc), timeout_seconds=timeout_seconds, cache_path=cache_path,
            fetch=fetch_price_reference_history, venue_family=(venue, family))
        errors = [r for r in reports if r["status"] != "success"]
        return {"status": "error" if errors else "success", "request_count": len(reports),
            "acquisition_reused": not reports, "family": family, "reports": reports,
            "error_type": errors[0].get("error_type") if errors else None,
            "failure_details": errors,
            "provider_failure": next((r for r in errors if r.get("http_status_code") is not None), None)}


def daily_price_basis_reader(evidence):
    """Reuse only constant, gap-free price bases inside one immutable PIT read.

    Every complete window starts/ends a partition. Every event day is its own
    partition. An interval crossing a boundary always goes through the full
    resolver, including weekends and overlapping corrections.
    """
    from bisect import bisect_right

    boundaries = set()
    for window in evidence.get("windows", ()):
        if window.get("complete") is True:
            boundaries.update((window["start_date"].toordinal(), window["end_date"].toordinal() + 1))
    for event in evidence.get("events", ()):
        if (day := _parse_date(event.get("start_date"))) is not None:
            boundaries.update((day.toordinal(), day.toordinal() + 1))
    edges = sorted(boundaries)
    stable = {}

    def read(*, prior_date, trade_date):
        start = prior_date.toordinal() + 1
        partition = bisect_right(edges, start)
        within = (not evidence.get("scoped_issues")
                  and partition == bisect_right(edges, trade_date.toordinal()))
        if within and partition in stable:
            return stable[partition]
        result = resolve_taiwan_price_basis(evidence, prior_date=prior_date, trade_date=trade_date)
        if (within and result.status == "unchanged" and result.coverage == "complete"
                and not result.missing_inputs):
            stable[partition] = result
        return result

    return read


def resolve_taiwan_price_basis(evidence, *, prior_date: date, trade_date: date):
    from app.market.tw_daily_day_state import TaiwanPriceBasis
    changed = _known_price_events(evidence, prior_date, trade_date)
    checked, windows = _price_basis_window_coverage(evidence, prior_date + timedelta(days=1), trade_date)
    # Coverage for each family only depends on the same overlapping complete
    # windows. Do not rescan years of out-of-range evidence once per family.
    coverage = _family_coverage({**evidence, "windows": windows}, prior_date + timedelta(days=1), trade_date)
    scoped = _event_issues(evidence, prior_date + timedelta(days=1), trade_date, {*coverage, *_PRICE_EVENTS})
    # Compatibility for callers passing the old pre-resolved evidence shape.
    required = set(coverage) if "required_families" in evidence else _PRICE_EVENTS
    complete = bool(required) and required <= checked and not scoped
    event_day_prices = [(item.get("adjustment_inputs") or {}) for item in changed
                        if item["start_date"] == trade_date and item["lineage"].raw_receipt_id
                        and item["lineage"].content_hash]
    references = {_event_decimal(values.get("reference_price")) for values in event_day_prices}
    precloses = {_event_decimal(values.get("preclose")) for values in event_day_prices
                 if values.get("preclose") is not None}
    reference = next(iter(references)) if len(references) == 1 else None
    can_derive = (changed and len(event_day_prices) == len(changed) and reference is not None and reference > 0
                  and len(precloses - {None}) <= 1 and not scoped)
    reference = reference if can_derive else None
    instrument = evidence.get("instrument")
    gaps = [*_coverage_inputs(coverage, instrument.venue if instrument else None), *scoped]
    if changed and reference is None:
        for item in changed:
            family = _event_family(item)
            gaps.append(_missing_input("event_day_reference", family, item["start_date"], item["start_date"],
                "corporate_event_refresh" if family == "ex_dividend" else "annual_" + family if family in required
                else "instrument_event_refresh" if item.get("market") == "TWSE" else None,
                event_id=item.get("event_id")))
    return TaiwanPriceBasis(status="changed" if changed or scoped else "unchanged" if complete else "unknown",
        coverage="complete" if complete else "partial" if windows else "missing",
        reference_price=reference, reference_preclose=next(iter(precloses - {None}), None) if reference is not None else None,
        lineage=tuple(item["lineage"] for item in [*changed, *windows] if item.get("lineage")),
        limitations=() if complete else ("PRICE_BASIS_EVENT_COVERAGE_MISSING",),
        missing_inputs=tuple(gaps))


def refresh_taiwan_price_basis_events(*, instrument, start_date, end_date, timeout_seconds=20, cache_path=None):
    """Resolve precise event gaps through existing report and announcement entry points."""
    if not 0 <= (end_date - start_date).days <= 366:
        raise ValueError("price-basis event refresh exceeds bounded window")
    if not 0 < timeout_seconds <= 20:
        raise ValueError("price-basis event refresh timeout must be within 20 seconds")
    available = datetime.now(timezone.utc)
    history = taiwan_analysis_event_history(instrument=instrument, start=start_date - timedelta(days=1),
        anchor=end_date, available_at=available, cache_path=cache_path)
    operations = history["missing_inputs"]
    request_count = 0
    key = instrument.venue.lower() + "_ex_dividend_history"
    fetch = {"TWSE": fetch_twse_ex_dividend_history, "TPEX": fetch_tpex_ex_dividend_history}.get(instrument.venue)
    if fetch is None:
        return {"status": "unresolved", "reason": "UNSUPPORTED_INSTRUMENT_EVENT_MARKET", "request_count": 0}
    try:
        # Explicit short-range call also repairs older composite rows whose terms
        # were dropped. Annual callers use the venue/year entry point above.
        lower, upper = start_date, end_date
        non_dividend_coverage = [item for item in operations if item["operation"] and item["operation"].startswith("annual_")
                                 and item["family"] != "ex_dividend"]
        known_reference_gaps = [item for item in non_dividend_coverage if item["input"] == "event_receipt"]
        known_reference_gaps.extend(_missing_input("event_adjustment_inputs", _event_family(item),
            item["start_date"], item["start_date"], "annual_" + _event_family(item))
            for item in history["results"] if (instrument.venue, _event_family(item)) in PRICE_REFERENCE_REPORTS
            and not item.get("notice_only") and not _official_pair(item))
        bad_dividends = [i for i in history["unresolved_events"] if i["family"] == "ex_dividend"]
        missing_dividends = any(i["family"] == "ex_dividend" for i in operations)
        incomplete_actual = [item for item in history["results"] if item.get("event_type") == "ex_dividend"
                             and item.get("timing_status") != "scheduled"
                             and (item.get("timing_status") == "actual" or item.get("title") in {"除權", "除權息"})
                             and not _has_actual_terms(item)]
        forced_days = [i.get("from_date") for i in bad_dividends] + [i["start_date"] for i in incomplete_actual]
        if forced_days:
            day = min(_parse_date(value) or start_date for value in forced_days)
            return refresh_taiwan_annual_basis_report(venue=instrument.venue, family="ex_dividend",
                date_from=day, end=min(upper, date(day.year, 12, 31)), timeout_seconds=timeout_seconds,
                cache_path=cache_path, force=True)
        if known_reference_gaps:
            item = min(known_reference_gaps, key=lambda gap: gap["from_date"] or str(lower))
            day = _parse_date(item["from_date"]) or lower
            return refresh_taiwan_annual_basis_report(venue=instrument.venue, family=item["family"],
                date_from=day, end=min(upper, date(day.year, 12, 31)), timeout_seconds=timeout_seconds,
                cache_path=cache_path, force=True)
        dividend_provider = read_taiwan_corporate_event_cache(path=cache_path).get("providers", {}).get(key, {})
        checked_at = _parse_datetime(dividend_provider.get("coverage_fetched_at") or dividend_provider.get("fetched_at"))
        refresh_age = timedelta(days=max(1, int(settings.tw_corporate_event_history_refresh_days)))
        stale_legacy = checked_at is not None and available - checked_at >= refresh_age and not any(
            raw.get("complete") is True and _receipt_body_valid(raw) for raw in dividend_provider.get("raw_receipts", ()))
        if missing_dividends or stale_legacy:
            request_count += 1
            entries = fetch(date_from=lower, date_to=upper, timeout_seconds=timeout_seconds)
            raw = getattr(entries, "raw_receipt", None)
            if raw is not None or entries is not None:
                covered = raw is None or raw.get("complete") is True
                _write_refresh(updates={key: {"merge_entries": True, "entries": entries,
                    "raw_receipts": [raw] if raw else [], "request_count": 1,
                    "coverage_start": lower if covered else None, "coverage_end": upper if covered else None,
                    **({"replace_ex_day": str(lower)} if lower == upper and raw and raw["complete"] else {})}},
                    errors={}, attempted_at=available, path=cache_path)
            return {"status": "partial", "request_count": request_count, "event_count": len(entries),
                    "reason": "PRICE_BASIS_OTHER_EVENT_FAMILIES_NOT_COVERED"}
        if non_dividend_coverage:
            item = non_dividend_coverage[0]
            first = max(lower, _parse_date(item["from_date"]) or lower)
            end = min(upper, date(first.year, 12, 31), _parse_date(item["to_date"]) or upper)
            result = refresh_taiwan_annual_basis_report(venue=instrument.venue, family=item["family"],
                date_from=first, end=end, timeout_seconds=timeout_seconds, cache_path=cache_path,
                force=False)
            return {**result, "status": "partial" if result["status"] == "success" else result["status"]}
        if any(i["operation"] == "instrument_event_refresh" for i in operations) or (
            instrument.venue == "TWSE" and any(item.get("event_type") in _PRICE_EVENTS - {"ex_dividend"}
              and not any(n["event_type"] == "resume" and n["start_date"] == item["start_date"]
                          for n in history["trading_status_events"]) for item in history["results"])):
            return refresh_taiwan_instrument_event_history(instrument=instrument, start_date=start_date,
                end_date=end_date, timeout_seconds=timeout_seconds, cache_path=cache_path)
        return {"status": "success" if not operations else "unresolved", "request_count": 0,
                "acquisition_reused": True, "checked_families": history["checked_reference_report_types"],
                "missing_inputs": operations}
    except Exception as error:
        logger.exception("Price-basis corporate-event acquisition failed symbol=%s", instrument.symbol)
        detail = {"provider": key, "market": instrument.venue, "stock_id": instrument.symbol,
                  "date_from": start_date.isoformat(), "date_to": end_date.isoformat(),
                  "window": f"{start_date.isoformat()}/{end_date.isoformat()}",
                  "stage": "price_basis_event_fetch", "exception_type": type(error).__name__}
        _write_refresh(updates={}, errors={key: type(error).__name__}, error_details={key: [detail]},
                       attempted_at=available, path=cache_path)
        failure = provider_http_failure(error)
        return {"status": "unresolved", "reason": "CORPORATE_EVENT_ACQUISITION_FAILED",
                "request_count": request_count, "error_type": type(error).__name__,
                "provider_failure": failure.diagnostic_fields() if failure else None}


def _cache_mtime_ns(cache_path: Path) -> int | None:
    try:
        return cache_path.stat().st_mtime_ns
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning("Could not stat Taiwan corporate-event cache path=%s.", cache_path)
        return None


def _acquire_cache_file_lock(cache_path: Path) -> ProcessFileLock:
    lock = ProcessFileLock(cache_path.with_suffix(f"{cache_path.suffix}.lock"))
    if not lock.acquire(timeout_seconds=5):
        raise TimeoutError(f"Timed out waiting for Taiwan corporate-event cache lock: {cache_path}")
    return lock


def _cached_snapshot(cache_path: Path, mtime_ns: int | None) -> dict[str, Any] | None:
    if _CACHE_PATH == cache_path and _CACHE_MTIME_NS == mtime_ns:
        return _CACHE_STATE
    return None


def _read_cache_snapshot(cache_path: Path, mtime_ns: int | None) -> dict[str, Any]:
    """Called under _CACHE_LOCK, with the process file lock for a disk read."""
    global _CACHE_STATE, _CACHE_PATH, _CACHE_MTIME_NS, _SEMANTIC_CUTOFFS
    cached = _cached_snapshot(cache_path, mtime_ns)
    if cached is not None:
        return cached
    payload = _empty_cache()
    if mtime_ns is not None:
        try:
            payload = _validated_cache(json.loads(cache_path.read_text(encoding="utf-8")))
        except (OSError, UnicodeError, json.JSONDecodeError):
            logger.warning("Could not read Taiwan corporate-event cache path=%s.", cache_path, exc_info=True)
    _CACHE_STATE = payload
    _CACHE_PATH = cache_path
    _CACHE_MTIME_NS = mtime_ns
    _SEMANTIC_CUTOFFS = None
    _SEMANTIC_REVISIONS.clear()
    return payload


def read_taiwan_corporate_event_cache(
    *, path: Path | None = None
) -> dict[str, Any]:
    cache_path = _resolved_path(path)
    with _CACHE_LOCK:
        mtime_ns = _cache_mtime_ns(cache_path)
        if mtime_ns is None:
            return _read_cache_snapshot(cache_path, mtime_ns)
        cached = _cached_snapshot(cache_path, mtime_ns)
        if cached is not None:
            return cached

    # The disk path and Writer both take the process lock before _CACHE_LOCK.
    # Recheck the revision after waiting so a newer publish can be read safely.
    try:
        process_lock = _acquire_cache_file_lock(cache_path)
    except OSError:
        logger.warning("Could not lock Taiwan corporate-event cache for read path=%s.", cache_path, exc_info=True)
        return _empty_cache()
    try:
        with _CACHE_LOCK:
            return _read_cache_snapshot(cache_path, _cache_mtime_ns(cache_path))
    finally:
        process_lock.release()


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            # Encode in one pass. Pretty-printing millions of fragments under
            # the publication lock can exhaust the cold reader's lock budget.
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # The writer retains the process lock throughout staging and retries.
        # Switch the file and invalidate its in-process view under one lock.
        for attempt, delay in enumerate((0.02, 0.05, 0.1, None), start=1):
            try:
                with _CACHE_LOCK:
                    os.replace(temp_path, path)
                    temp_path = None
                    invalidate_taiwan_corporate_event_cache()
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in {5, 32, 33} or delay is None:
                    raise
                logger.warning("Taiwan corporate-event cache replacement busy attempt=%s winerror=%s",
                               attempt, exc.winerror)
                sleep(delay)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _json_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value.isoformat() if isinstance(value, (date, datetime)) else value
        for key, value in entry.items()
    }


def _merge_entry_coverage(
    previous: Mapping[str, Any], update: Mapping[str, Any], *, attempted_at: str,
) -> dict[str, Any]:
    """Keep the single verified interval separate from positive event retention.

    The legacy cache cannot represent disjoint intervals. Retain the previous
    interval in that case; events outside it remain positive evidence only.
    A bounded success cannot clear unresolved annual/failure qualification.
    """
    merged = dict(update)
    old_start, old_end = (_parse_date(previous.get(name)) for name in ("coverage_start", "coverage_end"))
    if (old_start is None or old_end is None or old_end < old_start
            or _parse_datetime(previous.get("fetched_at")) is None):
        return merged
    for name in ("coverage_years", "annual_attempt_at", "failed_years", "partial_success", "successful_windows",
                 "last_failure_details", "last_error"):
        if name in previous:
            merged[name] = previous[name]
    first, last = old_start, old_end
    new_start, new_end = (_parse_date(update.get(name)) for name in ("coverage_start", "coverage_end"))
    qualified = not any(previous.get(name) or update.get(name)
                        for name in ("failed_years", "partial_success", "last_error", "last_failure_details"))
    valid_new = new_start is not None and new_end is not None and new_start <= new_end
    if valid_new and qualified:
        if (new_start - old_end).days <= 1 and (old_start - new_end).days <= 1:
            first, last = min(old_start, new_start), max(old_end, new_end)
        else:
            merged["coverage_merge_reason"] = "DISCONTIGUOUS_COVERAGE_RETAINED"
    merged.update(coverage_start=first, coverage_end=last)
    # fetched_at remains the actual latest receipt cutoff. The oldest retained
    # coverage receipt separately prevents a narrow refresh rejuvenating it.
    merged["coverage_fetched_at"] = (
        attempted_at if valid_new and qualified and new_start <= first and new_end >= last
        else previous.get("coverage_fetched_at") or previous["fetched_at"]
    )
    return merged


def _merge_annual_event_results(previous, update, attempted_at):
    """Rebase the official years actually fetched onto the file under its lock."""
    attempts = dict(previous.get("annual_attempt_at") or {})
    checked = set(previous.get("coverage_years") or ())
    failed = set(previous.get("failed_years") or ())
    successful = set(update.get("coverage_years") or ())
    touched = {year for year in update["attempted_years"]
               if not attempts.get(str(year)) or attempted_at >= attempts[str(year)]}
    replaced = touched & successful
    entries = {row["event_id"]: row for row in previous.get("entries") or ()
               if (_parse_date(row.get("start_date")) or date.min).year not in replaced}
    for row in update.get("entries") or ():
        if (_parse_date(row.get("start_date")) or date.min).year in replaced:
            entries[row["event_id"]] = row
    attempts.update({str(year): attempted_at for year in touched})
    failures = (failed - replaced) | (touched - successful)
    updated = {**update, "annual_attempt_at": attempts, "entries": list(entries.values()),
               "coverage_years": sorted((checked - touched) | replaced),
               "failed_years": sorted(failures), "partial_success": bool(failures) and bool(replaced)}
    if previous.get("last_error") and failures - touched:
        updated["last_error"] = previous["last_error"]
        updated["last_failure_details"] = [
            *[detail for detail in previous.get("last_failure_details") or ()
              if str(detail.get("window")) not in {str(year) for year in touched}],
            *(update.get("last_failure_details") or ()),
        ]
    for field, choose in (("coverage_start", min), ("coverage_end", max)):
        bounds = [_parse_date(value) for value in (previous.get(field), update.get(field)) if value]
        if bounds:
            updated[field] = choose(bounds)
    return updated


def _receipt_scope(raw):
    from urllib.parse import parse_qsl, urlsplit
    url = urlsplit(raw["url"])
    return (url.scheme, url.netloc, url.path, tuple(sorted(parse_qsl(url.query))),
            raw.get("market"), raw.get("date_from"), raw.get("date_to"))


def _merge_immutable_receipts(previous, update):
    """Called only under the existing process and thread locks."""
    retained = {raw["receipt_id"]: raw for raw in previous.get("raw_receipts", ())
                if isinstance(raw, dict) and isinstance(raw.get("receipt_id"), str)}
    by_scope = {}
    for raw in retained.values():
        if _receipt_body_valid(raw) and _parse_datetime(raw.get("fetched_at")) and isinstance(raw.get("url"), str):
            by_scope.setdefault((_receipt_scope(raw), raw["content_hash"]), raw)
    checks = dict(previous.get("receipt_checks", {}))
    bindings = {}
    incoming = []
    for raw in update.get("raw_receipts", ()):
        if (not _receipt_body_valid(raw) or not _parse_datetime(raw.get("fetched_at"))
                or not isinstance(raw.get("url"), str) or not isinstance(raw.get("receipt_id"), str)):
            raise ValueError("INVALID_ACQUIRED_EVENT_RECEIPT")
        key = (_receipt_scope(raw), raw["content_hash"])
        original = by_scope.get(key)
        if original is None:
            original = dict(raw)
            if raw["receipt_id"] in retained:
                original["receipt_id"] = "tw.event.scope:" + _dependency_digest(key)
            by_scope[key] = original
            retained[original["receipt_id"]] = original
        receipt_id = original["receipt_id"]
        bindings[(raw["receipt_id"], _parse_datetime(raw["fetched_at"]).isoformat())] = original
        incoming.append(original)
        if not update.get("acquisition_reused") and raw.get("complete") is not False:
            when = _parse_datetime(raw["fetched_at"])
            checks[receipt_id] = max(when, _parse_datetime(checks.get(receipt_id)) or when).isoformat()

    rebound = {}
    for field in ("entries", "evidence_windows"):
        rebound[field] = []
        for item in update.get(field, ()):
            lineage = item.get("lineage") or {}
            when = _parse_datetime(lineage.get("fetched_at"))
            # Normalize Z versus +00:00 without treating them as different times.
            receipt = bindings.get((lineage.get("raw_receipt_id"), when.isoformat())) if when else None
            if receipt:
                item = {**item, "lineage": {**lineage, "raw_receipt_id": receipt["receipt_id"],
                                          "fetched_at": receipt["fetched_at"]}}
                if isinstance(item.get("event_id"), str) and item["event_id"].startswith(lineage["raw_receipt_id"] + ":"):
                    item["event_id"] = receipt["receipt_id"] + item["event_id"][len(lineage["raw_receipt_id"]):]
            rebound[field].append(item)
    return {**update, **rebound, "raw_receipts": incoming, "receipt_checks": checks}


def _receipt_checked_at(provider, raw):
    checked = _parse_datetime(provider.get("receipt_checks", {}).get(raw["receipt_id"]))
    return checked or _parse_datetime(raw.get("fetched_at"))


def _matches_damaged_dated_notice(old, current, receipt_ids):
    if (old.get("lineage") or {}).get("raw_receipt_id") not in receipt_ids:
        return False
    same_basis_notice = old.get("notice_only") and current.get("notice_only") and _event_family(old) == _event_family(current)
    if current.get("event_type") not in {"suspension", "resume", "delisting"} and not same_basis_notice:
        return False
    old_number = old.get("announcement_number")
    if not old_number:
        return all(old.get(key) == current.get(key) for key in ("start_date", "end_date", "status"))
    # TWSE's English archive shows the numeric reference, while the dated
    # Chinese archive includes the issuing unit prefix and the 號 suffix.
    official = re.fullmatch(r"臺證[^\d]*第([0-9]+)號", current.get("announcement_number") or "")
    return official is not None and old_number == official[1]


def _merge_reference_items(previous, update):
    """Authoritative successful reports supersede positives only in their own interval."""
    current = {field: {row[identity]: row for row in previous.get(field, ())}
               for field, identity in (("entries", "event_id"), ("evidence_windows", "window_id"))}
    retired = list(previous.get("superseded_items", ()))
    raw = {r["receipt_id"]: r for r in (*previous.get("raw_receipts", ()), *update.get("raw_receipts", ()))
           if isinstance(r, dict) and isinstance(r.get("receipt_id"), str)}
    reports = [w for w in update.get("evidence_windows", ()) if len(w["event_types"]) == 1
               and (w["market"], w["event_types"][0]) in PRICE_REFERENCE_REPORTS
               and w.get("scope") in {"venue_ordinary_stocks", "venue_etfs"}]
    for window in update.get("evidence_windows", ()):
        if window not in reports:
            current["evidence_windows"][window["window_id"]] = window
    for window in sorted(reports, key=lambda w: _receipt_checked_at(update, raw[w["lineage"]["raw_receipt_id"]])):
        ref = window["lineage"]["raw_receipt_id"]
        at = _receipt_checked_at(update, raw[ref])
        incoming = {item["event_id"]: item for item in update["entries"] if item["lineage"]["raw_receipt_id"] == ref}
        matching = [w for w in current["evidence_windows"].values() if w["event_types"] == window["event_types"]
                    and w.get("scope") == window.get("scope")]
        previous_at = max((_receipt_checked_at(previous, raw[w["lineage"]["raw_receipt_id"]]) for w in matching
                           if w["window_id"] == window["window_id"] and w["lineage"]["raw_receipt_id"] in raw),
                          default=None)
        if previous_at and previous_at > at:
            continue
        for event_id, item in list(current["entries"].items()):
            old_ref = item.get("lineage", {}).get("raw_receipt_id")
            if (_event_family(item) not in window["event_types"] or item.get("notice_only")
                    or not window["start_date"] <= item["start_date"] <= window["end_date"]
                    or not old_ref or old_ref == ref):
                continue
            newer = any(w["start_date"] <= item["start_date"] <= w["end_date"]
                        and w["lineage"]["raw_receipt_id"] in raw
                        and _receipt_checked_at(previous, raw[w["lineage"]["raw_receipt_id"]]) > at for w in matching)
            if not newer:
                retired.append({**current["entries"].pop(event_id), "superseded_at": at.isoformat()})
        for event_id, item in incoming.items():
            if any(w["start_date"] <= item["start_date"] <= w["end_date"] and w["lineage"]["raw_receipt_id"] in raw
                   and _receipt_checked_at(previous, raw[w["lineage"]["raw_receipt_id"]]) > at for w in matching):
                continue
            existing = current["entries"].get(event_id)
            if existing is None or {k: v for k, v in existing.items() if k != "selected_at"} != _json_entry(item):
                current["entries"][event_id] = {**item, "selected_at": at.isoformat()}
        old = current["evidence_windows"].get(window["window_id"])
        if old and old["lineage"]["raw_receipt_id"] != ref:
            retired.append({**old, "superseded_at": at.isoformat()})
        if not old or old["lineage"]["raw_receipt_id"] != ref:
            current["evidence_windows"][window["window_id"]] = {**window, "selected_at": at.isoformat()}

    report_refs = {window["lineage"]["raw_receipt_id"] for window in reports}
    damaged_status_receipts = update.get("damaged_status_receipts", ())
    for item in update.get("entries", ()):
        ref = (item.get("lineage") or {}).get("raw_receipt_id")
        if ref in report_refs:
            continue
        number = item.get("announcement_number")
        receipt = raw.get(ref)
        selected_at = _receipt_checked_at(update, receipt) if receipt else None
        if number and selected_at:
            same_notice = [old for old in current["entries"].values()
                           if all(old.get(key) == item.get(key) for key in ("stock_id", "market", "event_type"))
                           and (old.get("announcement_number") == number
                                or _matches_damaged_dated_notice(old, item, damaged_status_receipts))]
            if any((_parse_datetime(old.get("selected_at"))
                    or _parse_datetime((old.get("lineage") or {}).get("fetched_at")) or selected_at) > selected_at
                   for old in same_notice):
                continue
            same_fact = any(_event_semantics(old) == _event_semantics(item)
                            and old.get("transition_id") == item.get("transition_id")
                            and old.get("lineage") == item.get("lineage") for old in same_notice)
            if same_fact:
                continue
            revised = [old for old in same_notice if old["event_id"] != item["event_id"]
                       or (old.get("lineage") or {}).get("raw_receipt_id") != ref]
            for old in revised:
                retired.append({**current["entries"].pop(old["event_id"]), "superseded_at": selected_at.isoformat()})
            if revised:
                item = {**item, "selected_at": selected_at.isoformat()}
        current["entries"][item["event_id"]] = item

    def issue_identity(issue):
        return (issue.get("stock_id"), issue.get("announcement_number"),
                _dependency_digest(_issue_semantics(issue)))

    prior_issues = previous.get("scoped_issues", ())
    resolved = [issue for issue in prior_issues if issue.get("resolved_at")]
    active = {issue_identity(issue): issue for issue in prior_issues if not issue.get("resolved_at")}
    incoming_issues = {issue_identity(issue): issue for issue in update.get("scoped_issues", ())}
    for identity, issue in incoming_issues.items():
        at = _parse_datetime(issue["observed_at"])
        if not any(issue_identity(old) == identity and _parse_datetime(old["resolved_at"]) >= at for old in resolved):
            active.setdefault(identity, issue)
    for identity, issue in list(active.items()):
        if identity in incoming_issues or not issue.get("announcement_number"):
            continue
        selection_times = []
        for item in update.get("entries", ()):
            if (item.get("stock_id") == issue["stock_id"] and item.get("announcement_number") == issue["announcement_number"]
                    and item.get("event_type") == issue.get("event_type") and _event_family(item) == issue["family"]
                    and issue["from_date"] <= str(item["start_date"]) <= issue["to_date"]):
                receipt = raw.get((item.get("lineage") or {}).get("raw_receipt_id"))
                if receipt is not None:
                    checked_at = _receipt_checked_at(update, receipt)
                    if checked_at and checked_at > _parse_datetime(issue["observed_at"]):
                        selection_times.append(checked_at)
        if selection_times:
            resolved.append({**active.pop(identity), "resolved_at": min(selection_times).isoformat()})
    return {**update, **{field: list(items.values()) for field, items in current.items()},
            "raw_receipts": list(raw.values()), "superseded_items": retired,
            "scoped_issues": [*resolved, *active.values()]}



def _merge_dated_dividend_items(previous, update):
    def qualified(raw):
        venue = raw.get("market")
        return venue in {"TWSE", "TPEX"} and _qualified_ex_dividend_receipt(
            raw, venue, first=_parse_date(raw.get("date_from")), last=_parse_date(raw.get("date_to")),
            fetched_at=_parse_datetime(raw.get("fetched_at")))

    reports = [raw for raw in update.get("raw_receipts", ()) if qualified(raw)]
    if not reports:
        return update
    retained_reports = [raw for raw in previous.get("raw_receipts", ()) if qualified(raw)]
    prior_items = {item["event_id"]: item for item in previous.get("entries", ())}
    new_items = {item["event_id"]: _json_entry(item) for item in update.get("entries", ())}
    retired = list(previous.get("superseded_items", ()))
    for raw in reports:
        ref = raw["receipt_id"]
        at = _receipt_checked_at(update, raw)
        lo, hi = raw["date_from"], raw["date_to"]
        scoped = (set(prior_items) | set(new_items))
        for event_id in scoped:
            old = prior_items.get(event_id)
            candidate = new_items.get(event_id)
            item = candidate or old
            day = item.get("start_date") or ""
            if not lo <= day <= hi:
                continue
            if any(r["date_from"] <= day <= r["date_to"] and _receipt_checked_at(previous, r) > at
                   for r in retained_reports):
                if old is not None:
                    new_items[event_id] = old
                else:
                    new_items.pop(event_id, None)
                continue
            actual = ((candidate.get("lineage") or {}).get("raw_receipt_id") if candidate else None) == ref
            old_date = old.get("start_date") if old else None
            if not actual and candidate and candidate.get("lineage") and candidate != old:
                continue  # Another acquired scope supplies this row.
            if old_date and lo <= old_date <= hi:
                same = actual and {k: v for k, v in old.items() if k != "selected_at"} == candidate
                if same:
                    new_items[event_id] = old
                    continue
                retired.append({**old, "selected_at": old.get("selected_at") or previous.get("fetched_at"),
                                "superseded_at": at.isoformat()})
            if actual:
                new_items[event_id] = {**candidate, "selected_at": at.isoformat()}
            else:
                new_items.pop(event_id, None)
    return {**update, "entries": list(new_items.values()), "superseded_items": retired}


def _write_refresh(
    *,
    updates: Mapping[str, dict[str, Any]],
    errors: Mapping[str, str],
    attempted_at: datetime,
    path: Path | None = None,
    error_details: Mapping[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    cache_path = _resolved_path(path)
    process_lock = _acquire_cache_file_lock(cache_path)
    try:
        with _CACHE_LOCK:
            invalidate_taiwan_corporate_event_cache()
            payload = _read_cache_snapshot(cache_path, _cache_mtime_ns(cache_path))
            providers = dict(payload.get("providers") or {})
            attempted_text = attempted_at.astimezone(timezone.utc).isoformat()

            for provider_key, update in updates.items():
                config = PROVIDER_CONFIG[provider_key]
                previous = providers.get(provider_key) or {}
                carries_receipts = (update.get("merge_instrument_evidence") or provider_key.endswith("_ex_dividend_history")
                                    or "replace_status_report" in update or "replace_delisting_year" in update)
                if carries_receipts and update.get("raw_receipts"):
                    update = _merge_immutable_receipts(previous, update)
                if "replace_status_report" in update:
                    old = providers.get(provider_key) or {}
                    daily = update["replace_status_report"] == "daily"
                    report_day = update["report_day"]
                    new_at = _receipt_checked_at(update, update["raw_receipts"][0])
                    if daily and any(r.get("report_day") == report_day and _receipt_checked_at(old, r) > new_at
                                     for r in old.get("raw_receipts", ())):
                        continue
                    if not daily and (old.get("report_day", "") > report_day or
                            (old.get("report_day") == report_day and (_parse_datetime(old.get("fetched_at")) or attempted_at) > attempted_at)):
                        continue
                    retained = [item for item in old.get("entries", []) if daily and item.get("report_day") != report_day]
                    ids = {item["lineage"]["raw_receipt_id"] for item in retained}
                    update = {**update, "report_day": max(report_day, old.get("report_day") or report_day),
                        "entries": [*retained, *update["entries"]], "raw_receipts": list({
                            r["receipt_id"]: r for r in (*old.get("raw_receipts", ()), *update["raw_receipts"])
                            if r["receipt_id"] in ids or r.get("report_day") == report_day or daily
                        }.values())}
                if "replace_delisting_year" in update:
                    year = update["replace_delisting_year"]
                    old = providers.get(provider_key) or {}
                    prior_attempt = (old.get("annual_attempt_at", {}).get(str(year))
                                     if config["market"] == "TPEX" else old.get("fetched_at"))
                    if prior_attempt and _parse_datetime(prior_attempt) and _parse_datetime(prior_attempt) > attempted_at:
                        continue
                    retained = [e for e in old.get("entries", []) if config["market"] == "TPEX"
                                and _parse_date(e["start_date"]).year != year]
                    refs = {e["lineage"]["raw_receipt_id"] for e in retained}
                    update = {**update, "entries": [*retained, *update["entries"]],
                        "annual_attempt_at": {**old.get("annual_attempt_at", {}), str(year): attempted_text},
                        "coverage_years": sorted({year, *old.get("coverage_years", [])}),
                        "raw_receipts": [*(r for r in old.get("raw_receipts", []) if r["receipt_id"] in refs),
                                         *update["raw_receipts"]]}
                if "attempted_years" in update:
                    update = _merge_annual_event_results(previous, update, attempted_text)
                if update.get("merge_instrument_evidence"):
                    update = _merge_reference_items(previous, update)
                elif update.get("merge_entries"):
                    update = _merge_entry_coverage(previous, dict(update), attempted_at=attempted_text)
                    if day := update.get("replace_ex_day"):
                        if (previous.get("annual_attempt_at", {}).get(day[:4], "") > attempted_text or
                                any(r.get("complete") and r.get("date_from", "") <= day <= r.get("date_to", "")
                                    and _receipt_checked_at(previous, r) > attempted_at
                                    for r in previous.get("raw_receipts", ()))):
                            continue
                        previous = {**previous, "entries": [r for r in previous.get("entries", ())
                                    if r.get("start_date") != day]}
                    entries = {item["event_id"]: item for item in previous.get("entries", ())}
                    entries.update({item["event_id"]: item for item in update.get("entries", ())})
                    update["entries"] = list(entries.values())
                if provider_key.endswith("_ex_dividend_history"):
                    update = _merge_dated_dividend_items(providers.get(provider_key) or {}, update)
                    update["raw_receipts"] = list({r["receipt_id"]: r for r in [
                        *providers.get(provider_key, {}).get("raw_receipts", ()), *update.get("raw_receipts", ())]}.values())
                providers[provider_key] = {
                    **config,
                    "fetched_at": attempted_text,
                    "last_attempt_at": attempted_text,
                    "last_error": update.get("last_error"),
                    "last_failure_details": list(
                        update.get("last_failure_details") or []
                    ),
                    "partial_success": bool(update.get("partial_success", False)),
                    "successful_windows": list(update.get("successful_windows") or []),
                    "recovered_windows": list(update.get("recovered_windows") or []),
                    "retry_count": max(int(update.get("retry_count") or 0), 0),
                    "request_count": int(update.get("request_count") or 0),
                    "coverage_start": _json_entry(
                        {"value": update.get("coverage_start")}
                    )["value"],
                    "coverage_end": _json_entry(
                        {"value": update.get("coverage_end")}
                    )["value"],
                    "coverage_years": sorted(
                        {
                            int(year)
                            for year in update.get("coverage_years") or []
                        }
                    ),
                    "failed_years": sorted(
                        {
                            int(year)
                            for year in update.get("failed_years") or []
                        }
                    ),
                    "entries": [
                        _json_entry(entry) for entry in update.get("entries") or []
                    ],
                    **{name: update[name] for name in ("coverage_fetched_at", "coverage_merge_reason", "coverage_contract", "annual_attempt_at", "report_day") if name in update},
                    **{name: update.get(name, previous.get(name, default))
                       for name, default in (("receipt_checks", {}), ("superseded_items", []), ("scoped_issues", []))
                       if name in update or name in previous},
                    **({field: update.get(field, []) for field in ("raw_receipts", "evidence_windows")}
                       if update.get("merge_instrument_evidence") or "replace_delisting_year" in update
                       or "replace_status_report" in update or provider_key.endswith("_ex_dividend_history") else {}),
                }
                if update.get("acquisition_reused"):
                    # Reparsing does not renew freshness or heal a failed fetch.
                    for field in ("fetched_at", "last_attempt_at", "last_error", "last_failure_details",
                                  "partial_success", "request_count"):
                        providers[provider_key][field] = previous.get(field)

            for provider_key, error_message in errors.items():
                previous = providers.get(provider_key)
                entry = dict(previous) if isinstance(previous, dict) else {
                    **PROVIDER_CONFIG[provider_key],
                    "fetched_at": None,
                    "request_count": 0,
                    "coverage_start": None,
                    "coverage_end": None,
                    "entries": [],
                }
                entry["last_attempt_at"] = attempted_text
                entry["last_error"] = str(error_message).strip() or "Refresh failed."
                entry["last_failure_details"] = list(
                    (error_details or {}).get(provider_key) or []
                )
                bounded_failure = any(detail.get("stage") in {"price_basis_event_fetch", "instrument_event_fetch"}
                                      for detail in entry["last_failure_details"])
                if provider_key not in updates and not bounded_failure:
                    entry["partial_success"] = False
                    entry["successful_windows"] = []
                    entry["recovered_windows"] = []
                    entry["retry_count"] = 0
                providers[provider_key] = entry

            written = {
                "schema_version": CACHE_SCHEMA_VERSION,
                "updated_at": attempted_text,
                "providers": providers,
            }
        # The staged file is private. Warm readers can still use the committed
        # snapshot until replacement. Cold readers recheck under the process lock.
        _atomic_write(cache_path, written)
        with _CACHE_LOCK:
            return _read_cache_snapshot(cache_path, _cache_mtime_ns(cache_path))
    finally:
        process_lock.release()


def _parse_datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _mops_event_window_key(entry: Mapping[str, Any]) -> str | None:
    market = str(entry.get("market") or "").strip().upper()
    event_date = _parse_date(entry.get("start_date"))
    if not market or event_date is None:
        return None
    return f"{market}:{event_date.year}-{event_date.month:02d}"


def _merge_partial_mops_entries(
    batch: MopsConferenceBatch,
    *,
    previous_entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    failed_windows = {
        f"{failure.market.upper()}:{failure.window}"
        for failure in batch.failures
    }
    preserved = [
        entry
        for entry in previous_entries
        if _mops_event_window_key(entry) in failed_windows
    ]
    combined = {
        str(entry.get("event_id")): entry
        for entry in [*preserved, *batch.entries]
        if entry.get("event_id")
    }
    return sorted(
        combined.values(),
        key=lambda item: (
            _parse_date(item.get("start_date")) or date.max,
            str(item.get("start_time") or ""),
            str(item.get("stock_id") or ""),
            str(item.get("event_type") or ""),
        ),
    )


def _local_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(TAIWAN_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(TAIWAN_TZ)


def _failure_window_bounds(value: Any) -> tuple[date, date] | None:
    if isinstance(value, str) and "/" in value:
        lower, upper = (_parse_date(part) for part in value.split("/", 1))
        return (lower, upper) if lower and upper and lower <= upper else None
    match = re.fullmatch(r"(\d{4})(?:-(\d{2}))?", str(value or "").strip())
    if match is None:
        return None
    try:
        year = int(match.group(1))
        month_text = match.group(2)
        if month_text is None:
            return date(year, 1, 1), date(year, 12, 31)
        month = int(month_text)
        if month < 1 or month > 12:
            return None
        start = date(year, month, 1)
        if month == 12:
            end = date(year, 12, 31)
        else:
            end = date(year, month + 1, 1) - timedelta(days=1)
    except ValueError:
        return None
    return start, end


def _failure_detail_matches_scope(
    detail: Mapping[str, Any],
    *,
    requested_markets: set[str],
    date_from: date,
    date_to: date,
) -> bool:
    failure_markets = {
        part.strip().upper()
        for part in str(detail.get("market") or "").split(",")
        if part.strip()
    }
    if failure_markets and failure_markets.isdisjoint(requested_markets):
        return False
    bounds = _failure_window_bounds(detail.get("window"))
    if bounds is None:
        return True
    window_start, window_end = bounds
    return window_start <= date_to and window_end >= date_from


def _successful_windows_cover_scope(
    entry: Mapping[str, Any],
    *,
    requested_markets: set[str],
    date_from: date,
    date_to: date,
) -> bool:
    if date_to < date_from:
        return False
    coverage_start = _parse_date(entry.get("coverage_start"))
    coverage_end = _parse_date(entry.get("coverage_end"))
    if (
        coverage_start is None
        or coverage_end is None
        or coverage_start > date_from
        or coverage_end < date_to
    ):
        return False
    successful_windows = {
        str(item).strip().upper()
        for item in entry.get("successful_windows") or []
        if str(item).strip()
    }
    if not successful_windows:
        return False
    cursor = date(date_from.year, date_from.month, 1)
    final_month = date(date_to.year, date_to.month, 1)
    while cursor <= final_month:
        for market in requested_markets:
            monthly_window = f"{market}:{cursor.year}-{cursor.month:02d}"
            annual_window = f"{market}:{cursor.year}"
            if (
                monthly_window not in successful_windows
                and annual_window not in successful_windows
            ):
                return False
        cursor = (
            date(cursor.year + 1, 1, 1)
            if cursor.month == 12
            else date(cursor.year, cursor.month + 1, 1)
        )
    return True


def _failure_detail_summary(detail: Mapping[str, Any]) -> str:
    provider = str(detail.get("provider") or "provider").strip().upper()
    market = str(detail.get("market") or "all").strip()
    window = str(detail.get("window") or "all").strip()
    stage = str(detail.get("stage") or "provider").strip()
    exception_type = str(detail.get("exception_type") or "Error").strip()
    status = str(detail.get("status") or "error").strip()
    try:
        attempt_count = max(int(detail.get("attempt_count") or 1), 1)
    except (TypeError, ValueError):
        attempt_count = 1
    message = str(detail.get("message") or exception_type).strip()
    return (
        f"{provider}/{market}/{window}/{stage}：{exception_type}（{status}），"
        f"嘗試 {attempt_count} 次後仍失敗：{message}"
    )


def _provider_cache_status(
    entry: Any,
    *,
    now: datetime,
    archive: bool = False,
    require_annual_proof: bool = False,
    requested_markets: set[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    if not isinstance(entry, dict):
        return {
            "status": "missing",
            "coverage_evidence_status": "missing",
            "fetched_at": None,
            "last_attempt_at": None,
            "last_error": None,
            "warning": "尚無官方公司事件 cache。",
        }
    fetched_at = _parse_datetime(entry.get("fetched_at"))
    last_attempt_at = _parse_datetime(entry.get("last_attempt_at"))
    last_error = str(entry.get("last_error") or "").strip() or None
    last_failure_details = [
        dict(item)
        for item in entry.get("last_failure_details") or []
        if isinstance(item, dict)
    ]
    partial_success = bool(entry.get("partial_success"))
    normalized_requested_markets = {
        str(item).strip().upper()
        for item in requested_markets or set()
        if str(item).strip()
    }
    if (
        last_error
        and partial_success
        and last_failure_details
        and normalized_requested_markets
        and date_from is not None
        and date_to is not None
    ):
        matching_failures = [
            detail
            for detail in last_failure_details
            if _failure_detail_matches_scope(
                detail,
                requested_markets=normalized_requested_markets,
                date_from=date_from,
                date_to=date_to,
            )
        ]
        if matching_failures:
            last_failure_details = matching_failures
            last_error = "；".join(
                _failure_detail_summary(detail) for detail in matching_failures
            )
        elif _successful_windows_cover_scope(
            entry,
            requested_markets=normalized_requested_markets,
            date_from=date_from,
            date_to=date_to,
        ):
            last_error = None
            last_failure_details = []
            partial_success = False
        else:
            last_error = "成功更新窗口未完整涵蓋查詢範圍。"
            last_failure_details = []
    stale_hours = (
        max(
            int(
                getattr(
                    settings,
                    "tw_corporate_event_history_refresh_days",
                    7,
                )
            ),
            1,
        )
        * 24
        * 2
        if archive
        else max(
            int(getattr(settings, "tw_corporate_event_cache_stale_hours", 48)),
            1,
        )
    )
    coverage_fetched_at = (
        _parse_datetime(entry.get("coverage_fetched_at"))
        if archive and "coverage_fetched_at" in entry else fetched_at
    )
    age_seconds = (
        max(0, int((now.astimezone(timezone.utc) - coverage_fetched_at).total_seconds()))
        if coverage_fetched_at is not None
        else None
    )
    is_stale = age_seconds is None or age_seconds > stale_hours * 3600
    if fetched_at is None:
        status = "missing"
    elif last_error:
        status = "degraded"
    elif is_stale:
        status = "stale"
    else:
        status = "current"
    coverage_evidence_status = status
    if archive and last_error and not is_stale and coverage_fetched_at is not None:
        # A failed new attempt does not erase a recent fully checked archive.
        # Require explicit annual proof, not the min/max dates of positive events.
        # Failed/partial years and future receipts remain ineligible.
        coverage_start = _parse_date(entry.get("coverage_start"))
        coverage_end = _parse_date(entry.get("coverage_end"))
        checked_years = {str(year) for year in entry.get("coverage_years") or []}
        proof_start = date_from or coverage_start
        proof_end = date_to or coverage_end
        if (proof_start is not None and proof_end is not None and coverage_start is not None and coverage_end is not None
                and coverage_start <= proof_start <= proof_end <= coverage_end
                and coverage_fetched_at <= now.astimezone(timezone.utc)
                and fetched_at is not None and fetched_at <= now.astimezone(timezone.utc)
                and not entry.get("failed_years") and not entry.get("partial_success")
                and all(str(year) in checked_years for year in range(proof_start.year, proof_end.year + 1))):
            coverage_evidence_status = "current"
    unverified_years = []
    if require_annual_proof and date_from and date_to:
        checked = {str(year) for year in entry.get("coverage_years") or ()}
        failed = {str(year) for year in entry.get("failed_years") or ()}
        unverified_years = [year for year in range(date_from.year, date_to.year + 1)
                            if str(year) not in checked or str(year) in failed]
        if unverified_years and coverage_evidence_status == "current":
            coverage_evidence_status = "degraded"
    warning = None
    if last_error:
        warning = (
            f"官方公司事件部分更新失敗，已套用成功窗口並保留失敗窗口最近成功 cache：{last_error}"
            if partial_success
            else f"官方公司事件更新失敗，沿用最近成功 cache：{last_error}"
        )
    elif is_stale:
        warning = "官方公司事件 cache 已超過 freshness 門檻。"
    return {
        "status": status,
        "coverage_evidence_status": coverage_evidence_status,
        "unverified_years": unverified_years,
        "coverage_fetched_at": coverage_fetched_at,
        "fetched_at": fetched_at,
        "last_attempt_at": last_attempt_at,
        "last_error": last_error,
        "last_failure_details": last_failure_details,
        "partial_success": partial_success,
        "successful_windows": list(entry.get("successful_windows") or []),
        "recovered_windows": list(entry.get("recovered_windows") or []),
        "retry_count": max(int(entry.get("retry_count") or 0), 0),
        "coverage_merge_reason": entry.get("coverage_merge_reason"),
        "warning": warning,
    }


def _public_event(entry: Mapping[str, Any], *, as_of: date) -> dict[str, Any] | None:
    start_date = _parse_date(entry.get("start_date"))
    end_date = _parse_date(entry.get("end_date"))
    if start_date is None or end_date is None:
        return None
    if start_date <= as_of <= end_date:
        status = "today" if start_date == end_date else "ongoing"
        days_until = 0
    elif start_date > as_of:
        status = "upcoming"
        days_until = (start_date - as_of).days
    else:
        status = "past"
        days_until = (start_date - as_of).days
    return {
        **entry,
        "start_date": start_date,
        "end_date": end_date,
        "status": status,
        "days_until": days_until,
    }


def _provider_matches_market(provider_key: str, market: str | None) -> bool:
    normalized = str(market or "").strip().upper()
    if not normalized:
        return True
    configured = str(PROVIDER_CONFIG[provider_key]["market"])
    return normalized in {part.strip().upper() for part in configured.split(",")}


def list_taiwan_corporate_events(
    *,
    stock_id: str | None = None,
    market: str | None = None,
    stock_ids: set[str] | None = None,
    markets: set[str] | None = None,
    event_types: set[str] | None = None,
    financial_report_related: bool | None = None,
    event_statuses: set[str] | None = None,
    timing_statuses: set[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 500,
    offset: int = 0,
    sort_order: str = "asc",
    now: datetime | None = None,
    cache_path: Path | None = None,
    history_only: bool = False,
) -> dict[str, Any]:
    local_now = _local_now(now)
    as_of = local_now.date()
    start_filter = date_from or as_of
    end_filter = date_to or (as_of + timedelta(days=90))
    normalized_stock_id = str(stock_id or "").strip() or None
    normalized_market = str(market or "").strip().upper() or None
    normalized_stock_ids = {
        str(item).strip()
        for item in (stock_ids or set())
        if str(item).strip()
    }
    normalized_markets = {
        str(item).strip().upper()
        for item in (markets or set())
        if str(item).strip()
    }
    if normalized_stock_id:
        normalized_stock_ids = {normalized_stock_id}
    if normalized_market:
        normalized_markets = {normalized_market}
    normalized_types = {
        str(item).strip().lower() for item in (event_types or set()) if str(item).strip()
    }
    normalized_statuses = {
        str(item).strip().lower()
        for item in (event_statuses or set())
        if str(item).strip()
    }
    normalized_timing_statuses = {
        str(item).strip().lower()
        for item in (timing_statuses or set())
        if str(item).strip()
    }
    normalized_limit = max(1, min(int(limit), 1000))
    normalized_offset = max(0, min(int(offset), 5000))
    normalized_sort_order = (
        "desc" if str(sort_order or "asc").strip().lower() == "desc" else "asc"
    )
    cache = read_taiwan_corporate_event_cache(path=cache_path)
    providers = cache.get("providers") or {}
    results: list[dict[str, Any]] = []
    source_status: dict[str, dict[str, Any]] = {}

    if history_only or end_filter < as_of:
        provider_keys = HISTORY_PROVIDER_KEYS
    elif start_filter >= as_of:
        provider_keys = CURRENT_PROVIDER_KEYS
    else:
        provider_keys = (*CURRENT_PROVIDER_KEYS, *HISTORY_PROVIDER_KEYS)
    if normalized_types & {"suspension", "resume", "capital_reduction", "price_basis_change"}:
        provider_keys = (*provider_keys, "twse_instrument_history", "tpex_instrument_history")
    if "suspension" in normalized_types:
        provider_keys = (*provider_keys, "tpex_daily_suspensions", "tpex_capital_suspensions")

    for provider_key in provider_keys:
        config = PROVIDER_CONFIG[provider_key]
        if normalized_types and not normalized_types.intersection(config.get("event_types", normalized_types)):
            continue
        if normalized_markets and not any(
            _provider_matches_market(provider_key, requested_market)
            for requested_market in normalized_markets
        ):
            continue
        provider_entry = providers.get(provider_key)
        metadata = _provider_cache_status(
            provider_entry,
            now=local_now,
            archive=bool(config.get("archive")),
            require_annual_proof=provider_key.endswith("ex_dividend_history"),
            requested_markets=normalized_markets,
            date_from=start_filter,
            date_to=end_filter,
        )
        source_status[provider_key] = {
            **config,
            **metadata,
            "coverage_start": _parse_date(provider_entry.get("coverage_start"))
            if isinstance(provider_entry, dict)
            else None,
            "coverage_end": _parse_date(provider_entry.get("coverage_end"))
            if isinstance(provider_entry, dict)
            else None,
            "entry_count": len(provider_entry.get("entries") or [])
            if isinstance(provider_entry, dict)
            else 0,
        }
        if not isinstance(provider_entry, dict):
            continue
        for raw_entry in provider_entry.get("entries") or []:
            if not isinstance(raw_entry, dict):
                continue
            event = _public_event(raw_entry, as_of=as_of)
            if event is None:
                continue
            if (
                normalized_stock_ids
                and str(event.get("stock_id") or "") not in normalized_stock_ids
            ):
                continue
            if (
                normalized_markets
                and str(event.get("market") or "").upper()
                not in normalized_markets
            ):
                continue
            if normalized_types and str(event.get("event_type") or "").lower() not in normalized_types:
                continue
            if (
                financial_report_related is not None
                and bool(event.get("financial_report_related"))
                is not financial_report_related
            ):
                continue
            if (
                normalized_statuses
                and str(event.get("status") or "").lower()
                not in normalized_statuses
            ):
                continue
            if (
                normalized_timing_statuses
                and str(event.get("timing_status") or "").lower()
                not in normalized_timing_statuses
            ):
                continue
            if event["start_date"] < start_filter or event["start_date"] > end_filter:
                continue
            results.append(event)

    deduped: dict[tuple[str, ...], dict[str, Any]] = {}
    timing_priority = {"actual": 2, "scheduled": 1}
    for item in results:
        logical_key = (
            str(item.get("event_type") or ""),
            str(item.get("market") or ""),
            str(item.get("stock_id") or ""),
            str(item.get("start_date") or ""),
            str(item.get("end_date") or ""),
            str(item.get("start_time") or ""),
            str(item.get("title") or ""),
        )
        previous = deduped.get(logical_key)
        if previous is None or timing_priority.get(
            str(item.get("timing_status")), 0
        ) > timing_priority.get(str(previous.get("timing_status")), 0):
            deduped[logical_key] = item
    type_priority = {"financial_report": 0, "ex_dividend": 1, "investor_conference": 2}
    all_results = sorted(
        deduped.values(),
        key=lambda item: (
            item["start_date"],
            item.get("start_time") or "",
            type_priority.get(str(item.get("event_type")), 9),
            str(item.get("stock_id") or ""),
        ),
        reverse=normalized_sort_order == "desc",
    )
    sorted_results = all_results[
        normalized_offset : normalized_offset + normalized_limit
    ]
    warnings = [
        str(source["warning"])
        for source in source_status.values()
        if source.get("warning")
    ]
    return {
        "kind": "taiwan_corporate_events",
        "generated_at": local_now,
        "as_of": as_of,
        "date_from": start_filter,
        "date_to": end_filter,
        "stock_id": normalized_stock_id,
        "market": normalized_market,
        "stock_ids": sorted(normalized_stock_ids),
        "markets": sorted(normalized_markets),
        "event_types": sorted(normalized_types),
        "uncovered_event_types": sorted(normalized_types - {
            kind for key in source_status for kind in PROVIDER_CONFIG[key].get("event_types", [])
        }),
        "financial_report_related": financial_report_related,
        "event_statuses": sorted(normalized_statuses),
        "timing_statuses": sorted(normalized_timing_statuses),
        "offset": normalized_offset,
        "limit": normalized_limit,
        "sort_order": normalized_sort_order,
        "total_count": len(all_results),
        "result_count": len(sorted_results),
        "returned_count": len(sorted_results),
        "warning": "；".join(dict.fromkeys(warnings)) or None,
        "sources": source_status,
        "results": sorted_results,
    }


def get_taiwan_stock_event_summary(
    stock_id: str,
    *,
    market: str | None = None,
    reminder_days: int | None = None,
    max_results: int = 3,
    now: datetime | None = None,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    local_now = _local_now(now)
    days = max(
        int(
            reminder_days
            if reminder_days is not None
            else getattr(settings, "tw_corporate_event_reminder_days", 7)
        ),
        1,
    )
    listing = list_taiwan_corporate_events(
        stock_id=stock_id,
        market=market,
        event_types=set(STOCK_REMINDER_EVENT_TYPES),
        date_from=local_now.date(),
        date_to=local_now.date() + timedelta(days=days),
        limit=max(max_results, 1) * 3,
        now=local_now,
        cache_path=cache_path,
    )
    results = listing["results"][: max(1, min(max_results, 10))]
    status_rank = {"missing": 3, "degraded": 2, "stale": 1, "current": 0}
    statuses = [
        source.get("status", "missing") for source in listing["sources"].values()
    ]
    cache_status = max(statuses, key=lambda value: status_rank.get(str(value), 3)) if statuses else "missing"
    fetched_dates = [
        source.get("fetched_at")
        for source in listing["sources"].values()
        if source.get("fetched_at") is not None
    ]
    return {
        "stock_id": str(stock_id).strip(),
        "checked_at": local_now,
        "reminder_days": days,
        "cache_status": cache_status,
        "cache_fetched_at": min(fetched_dates) if fetched_dates else None,
        "warning": listing["warning"],
        "result_count": len(results),
        "results": results,
    }


def get_taiwan_stock_event_history(
    stock_id: str,
    *,
    market: str | None = None,
    years: int | None = None,
    max_results: int = 20,
    now: datetime | None = None,
    cache_path: Path | None = None,
    event_types: set[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    local_now = _local_now(now)
    history_years = max(
        min(
            int(
                years
                if years is not None
                else getattr(settings, "tw_corporate_event_history_years", 5)
            ),
            10,
        ),
        1,
    )
    date_to = min(date_to, latest_completed_taiwan_session_date(local_now)) if date_to else latest_completed_taiwan_session_date(local_now)
    date_from = date_from or date(date_to.year - history_years + 1, 1, 1)
    normalized_limit = max(1, min(max_results, 200))
    listing = list_taiwan_corporate_events(
        stock_id=stock_id,
        market=market,
        date_from=date_from,
        date_to=date_to,
        limit=normalized_limit,
        sort_order="desc",
        now=local_now,
        cache_path=cache_path,
        history_only=True,
        event_types=event_types,
    )
    results = list(listing["results"])
    status_rank = {"missing": 3, "degraded": 2, "stale": 1, "current": 0}
    statuses = [
        source.get("status", "missing") for source in listing["sources"].values()
    ]
    cache_status = (
        max(statuses, key=lambda value: status_rank.get(str(value), 3))
        if statuses
        else "missing"
    )
    if listing.get("uncovered_event_types"):
        cache_status = "missing"
    evidence_statuses = [source.get("coverage_evidence_status", source.get("status", "missing"))
                         for source in listing["sources"].values()]
    coverage_evidence_status = (
        max(evidence_statuses, key=lambda value: status_rank.get(str(value), 3))
        if evidence_statuses and not listing.get("uncovered_event_types") else "missing"
    )
    fetched_dates = [
        source.get("fetched_at")
        for source in listing["sources"].values()
        if source.get("fetched_at") is not None
    ]
    coverage_starts = [
        source.get("coverage_start")
        for source in listing["sources"].values()
        if source.get("coverage_start") is not None
    ]
    coverage_ends = [
        source.get("coverage_end")
        for source in listing["sources"].values()
        if source.get("coverage_end") is not None
    ]
    return {
        "stock_id": str(stock_id).strip(),
        "checked_at": local_now,
        "history_years": history_years,
        "cache_status": cache_status,
        "coverage_evidence_status": coverage_evidence_status,
        "cache_fetched_at": min(fetched_dates) if fetched_dates else None,
        "coverage_start": max(coverage_starts) if cache_status != "missing" and len(coverage_starts) == len(statuses) and coverage_starts else None,
        "coverage_end": min(coverage_ends) if cache_status != "missing" and len(coverage_ends) == len(statuses) and coverage_ends else None,
        "uncovered_event_types": listing.get("uncovered_event_types", []),
        "sources": listing["sources"],
        "event_types": sorted(event_types or []),
        "result_complete": listing["total_count"] == len(results),
        "warning": listing["warning"],
        "offset": 0,
        "limit": normalized_limit,
        "sort_order": "desc",
        "total_count": listing["total_count"],
        "result_count": len(results),
        "returned_count": len(results),
        "results": results,
    }


def _provider_error_detail(
    provider_key: str,
    error: BaseException,
) -> dict[str, Any]:
    config = PROVIDER_CONFIG[provider_key]
    failure = provider_http_failure(error)
    if failure is not None:
        target_parts = failure.context.target.rsplit(":", 1)
        return {
            "provider": config["provider"],
            "market": config["market"],
            "window": failure.context.target,
            "stage": target_parts[-1] if len(target_parts) == 2 else "request",
            "status": failure.status,
            "exception_type": failure.exception_type or type(error).__name__,
            "attempt_count": 1,
            "retryable": failure.status in {"error", "timeout"},
            "message": failure.error_message or str(error),
            "http_status_code": failure.http_status_code,
            "rate_limited": failure.rate_limited,
            "retry_after_seconds": failure.retry_after_seconds,
        }
    return {
        "provider": config["provider"],
        "market": config["market"],
        "window": "all",
        "stage": "provider",
        "status": "error",
        "exception_type": type(error).__name__,
        "attempt_count": 1,
        "retryable": False,
        "message": str(error).strip() or type(error).__name__,
        "http_status_code": None,
        "rate_limited": False,
        "retry_after_seconds": None,
    }


def _record_event(
    db: Session | None,
    *,
    provider_key: str,
    status: str,
    message: str,
    error: BaseException | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    if db is None:
        return
    config = PROVIDER_CONFIG[provider_key]
    failure = provider_http_failure(error) if error is not None else None
    try:
        record_provider_event(
            db,
            market="tw",
            provider=config["provider"],
            resource="corporate_events",
            target=config["market"],
            status=failure.status if failure is not None else status,
            event_type="corporate_event_refresh",
            http_status_code=failure.http_status_code if failure is not None else None,
            rate_limited=failure.rate_limited if failure is not None else False,
            retry_after_seconds=failure.retry_after_seconds if failure is not None else None,
            source_url=failure.source_url if failure is not None else config["source_url"],
            message=message,
            error_message=str(error) if error is not None else None,
            detail=detail,
        )
    except Exception:
        db.rollback()
        logger.warning(
            "Failed to record Taiwan corporate-event provider event provider=%s.",
            provider_key,
            exc_info=True,
        )


def refresh_taiwan_corporate_events(
    *,
    now: datetime | None = None,
    timeout_seconds: int | None = None,
    cache_path: Path | None = None,
    db: Session | None = None,
    fetch_provider: Callable[..., Any] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    if checkpoint is not None:
        checkpoint()
    started_at = now or datetime.now(timezone.utc)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    started_at = started_at.astimezone(timezone.utc)
    local_started = started_at.astimezone(TAIWAN_TZ)
    resolved_timeout = max(
        int(
            timeout_seconds
            or getattr(settings, "tw_corporate_event_http_timeout_seconds", 20)
        ),
        1,
    )
    month_count = max(
        min(int(getattr(settings, "tw_corporate_event_lookahead_months", 2)), 3),
        1,
    )
    mops_max_attempts = _resolved_mops_max_attempts()
    previous_cache = read_taiwan_corporate_event_cache(path=cache_path)
    previous_providers = previous_cache.get("providers") or {}
    updates: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    error_details: dict[str, list[dict[str, Any]]] = {}
    exceptions: dict[str, BaseException] = {}
    results: dict[str, dict[str, Any]] = {}

    for provider_key in CURRENT_PROVIDER_KEYS:
        if checkpoint is not None:
            checkpoint()
        request_count = 1
        try:
            if fetch_provider is not None:
                fetched = fetch_provider(
                    provider_key,
                    as_of=local_started.date(),
                    month_count=month_count,
                    timeout_seconds=resolved_timeout,
                    max_attempts=mops_max_attempts,
                )
            elif provider_key == "twse_ex_dividend":
                fetched = fetch_twse_ex_dividends(timeout_seconds=resolved_timeout)
            elif provider_key == "tpex_ex_dividend":
                fetched = fetch_tpex_ex_dividends(timeout_seconds=resolved_timeout)
            else:
                fetched = fetch_mops_conferences(
                    as_of=local_started.date(),
                    month_count=month_count,
                    timeout_seconds=resolved_timeout,
                    max_attempts=mops_max_attempts,
                    **({"checkpoint": checkpoint} if checkpoint is not None else {}),
                )

            if isinstance(fetched, MopsConferenceBatch):
                request_count = fetched.request_count
                if fetched.errors:
                    message = "; ".join(fetched.errors)
                    errors[provider_key] = message
                    exceptions[provider_key] = RuntimeError(message)
                    error_details[provider_key] = [
                        failure.to_dict() for failure in fetched.failures
                    ]
                    if fetched.successful_windows and fetched.failures:
                        previous = previous_providers.get(provider_key)
                        previous_entries = (
                            list(previous.get("entries") or [])
                            if isinstance(previous, dict)
                            else []
                        )
                        merged_entries = _merge_partial_mops_entries(
                            fetched,
                            previous_entries=previous_entries,
                        )
                        update = {
                            "entries": merged_entries,
                            "request_count": request_count,
                            "coverage_start": fetched.coverage_start,
                            "coverage_end": fetched.coverage_end,
                            "partial_success": True,
                            "successful_windows": fetched.successful_windows,
                            "recovered_windows": fetched.recovered_windows,
                            "retry_count": fetched.retry_count,
                            "last_failure_details": error_details[provider_key],
                        }
                        updates[provider_key] = update
                        results[provider_key] = {
                            "provider": PROVIDER_CONFIG[provider_key]["provider"],
                            "market": PROVIDER_CONFIG[provider_key]["market"],
                            "status": "partial",
                            "entry_count": len(merged_entries),
                            "request_count": request_count,
                            "retry_count": fetched.retry_count,
                            "successful_windows": fetched.successful_windows,
                            "recovered_windows": fetched.recovered_windows,
                            "failure_details": error_details[provider_key],
                            "source_url": PROVIDER_CONFIG[provider_key]["source_url"],
                            "error_message": message,
                        }
                        continue
                    results[provider_key] = {
                        "provider": PROVIDER_CONFIG[provider_key]["provider"],
                        "market": PROVIDER_CONFIG[provider_key]["market"],
                        "status": "error",
                        "entry_count": 0,
                        "request_count": request_count,
                        "retry_count": fetched.retry_count,
                        "successful_windows": [],
                        "recovered_windows": fetched.recovered_windows,
                        "failure_details": error_details[provider_key],
                        "source_url": PROVIDER_CONFIG[provider_key]["source_url"],
                        "error_message": message,
                    }
                    continue
                update = {
                    "entries": fetched.entries,
                    "request_count": request_count,
                    "coverage_start": fetched.coverage_start,
                    "coverage_end": fetched.coverage_end,
                    "partial_success": False,
                    "successful_windows": fetched.successful_windows,
                    "recovered_windows": fetched.recovered_windows,
                    "retry_count": fetched.retry_count,
                    "last_failure_details": [],
                }
            elif isinstance(fetched, dict) and "entries" in fetched:
                request_count = int(fetched.get("request_count") or request_count)
                if fetched.get("errors"):
                    raise RuntimeError("; ".join(str(item) for item in fetched["errors"]))
                update = {
                    "entries": list(fetched.get("entries") or []),
                    "request_count": request_count,
                    "coverage_start": fetched.get("coverage_start"),
                    "coverage_end": fetched.get("coverage_end"),
                }
            else:
                update = {
                    "entries": list(fetched or []),
                    "request_count": request_count,
                    "coverage_start": None,
                    "coverage_end": None,
                }
            updates[provider_key] = update
            results[provider_key] = {
                "provider": PROVIDER_CONFIG[provider_key]["provider"],
                "market": PROVIDER_CONFIG[provider_key]["market"],
                "status": "success",
                "entry_count": len(update["entries"]),
                "request_count": request_count,
                "retry_count": int(update.get("retry_count") or 0),
                "successful_windows": list(update.get("successful_windows") or []),
                "recovered_windows": list(update.get("recovered_windows") or []),
                "failure_details": [],
                "source_url": PROVIDER_CONFIG[provider_key]["source_url"],
                "error_message": None,
            }
        except Exception as exc:
            if checkpoint is not None:
                checkpoint()
            message = str(exc).strip() or type(exc).__name__
            errors[provider_key] = message
            exceptions[provider_key] = exc
            error_details[provider_key] = [_provider_error_detail(provider_key, exc)]
            results[provider_key] = {
                "provider": PROVIDER_CONFIG[provider_key]["provider"],
                "market": PROVIDER_CONFIG[provider_key]["market"],
                "status": "error",
                "entry_count": 0,
                "request_count": request_count,
                "retry_count": 0,
                "successful_windows": [],
                "recovered_windows": [],
                "failure_details": error_details[provider_key],
                "source_url": PROVIDER_CONFIG[provider_key]["source_url"],
                "error_message": message,
            }

    if checkpoint is not None:
        checkpoint()
    _write_refresh(
        updates=updates,
        errors=errors,
        attempted_at=started_at,
        path=cache_path,
        error_details=error_details,
    )

    for provider_key, result in results.items():
        detail = {
            "entry_count": result["entry_count"],
            "request_count": result["request_count"],
            "retry_count": result.get("retry_count", 0),
            "successful_windows": result.get("successful_windows", []),
            "recovered_windows": result.get("recovered_windows", []),
            "failures": result.get("failure_details", []),
        }
        if result["status"] == "success":
            _record_event(
                db,
                provider_key=provider_key,
                status="success",
                message="Refreshed official Taiwan corporate events.",
                detail=detail,
            )
        elif result["status"] == "partial":
            _record_event(
                db,
                provider_key=provider_key,
                status="partial_success",
                message=(
                    "Taiwan corporate-event refresh was partial; successful windows "
                    "were updated and failed windows kept their last successful cache."
                ),
                error=exceptions.get(provider_key),
                detail=detail,
            )
        else:
            _record_event(
                db,
                provider_key=provider_key,
                status="error",
                message="Official Taiwan corporate-event refresh failed; cached data remains active.",
                error=exceptions.get(provider_key),
                detail={**detail, "timeout_seconds": resolved_timeout},
            )

    completed_at = datetime.now(timezone.utc)
    snapshot = list_taiwan_corporate_events(
        date_from=local_started.date(),
        date_to=local_started.date() + timedelta(days=90),
        now=started_at,
        cache_path=cache_path,
    )
    return {
        "kind": "taiwan_corporate_event_refresh",
        "started_at": started_at,
        "completed_at": completed_at,
        "request_limit": 2 + month_count * 4 * mops_max_attempts,
        "request_count": sum(int(item["request_count"]) for item in results.values()),
        "success_count": sum(1 for item in results.values() if item["status"] == "success"),
        "partial_count": sum(1 for item in results.values() if item["status"] == "partial"),
        "error_count": sum(
            1 for item in results.values() if item["status"] in {"partial", "error"}
        ),
        "event_count": snapshot["result_count"],
        "results": results,
    }


def _history_provider_end(provider_key: str, target_end: date, now: datetime) -> date:
    return min(target_end, _local_now(now).date() - timedelta(days=1)) if provider_key == "mops_conference_history" else target_end


def _history_cache_complete(
    cache: Mapping[str, Any],
    *,
    target_start: date,
    target_end: date,
    now: datetime,
    provider_keys=HISTORY_PROVIDER_KEYS,
) -> bool:
    providers = cache.get("providers") or {}
    for provider_key in provider_keys:
        entry = providers.get(provider_key)
        coverage_start = _parse_date(entry.get("coverage_start")) if isinstance(entry, dict) else None
        coverage_end = _parse_date(entry.get("coverage_end")) if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or entry.get("fetched_at") is None:
            return False
        if coverage_start is None or coverage_start > target_start:
            return False
        if provider_key.endswith("ex_dividend_history") and not set(range(target_start.year, target_end.year + 1)) <= {
            int(year) for year in entry.get("coverage_years") or () if str(year).isdigit()
        }:
            return False
        if provider_key == "mops_conference_history" and entry.get("coverage_contract") != HISTORY_COVERAGE_CONTRACT:
            return False
        if coverage_end is None or coverage_end < _history_provider_end(provider_key, target_end, now):
            return False
    return True


def _history_refresh_is_recent(
    cache: Mapping[str, Any],
    *,
    now: datetime,
    target_end: date,
    provider_keys=HISTORY_PROVIDER_KEYS,
) -> bool:
    providers = cache.get("providers") or {}
    refresh_days = max(
        int(getattr(settings, "tw_corporate_event_history_refresh_days", 7)),
        1,
    )
    for provider_key in provider_keys:
        entry = providers.get(provider_key)
        fetched_at = (
            _parse_datetime(entry.get("coverage_fetched_at", entry.get("fetched_at")))
            if isinstance(entry, dict) else None
        )
        coverage_end = _parse_date(entry.get("coverage_end")) if isinstance(entry, dict) else None
        if (
            not isinstance(entry, dict)
            or entry.get("last_error")
            or fetched_at is None
            or coverage_end is None
            or coverage_end < _history_provider_end(provider_key, target_end, now)
            or provider_key == "mops_conference_history" and entry.get("coverage_contract") != HISTORY_COVERAGE_CONTRACT
            or now - fetched_at >= timedelta(days=refresh_days)
        ):
            return False
    return True


def backfill_taiwan_corporate_event_history(
    *,
    years: int | None = None,
    force: bool = True,
    now: datetime | None = None,
    timeout_seconds: int | None = None,
    cache_path: Path | None = None,
    db: Session | None = None,
    fetch_provider: Callable[..., Any] | None = None,
    provider: str | None = None,
    fetch_price_references: Callable[..., Any] | None = None,
    report_window: tuple[int, date] | None = None,
) -> dict[str, Any]:
    if provider is not None and provider not in HISTORY_PROVIDER_KEYS:
        raise ValueError("Unsupported Taiwan corporate history provider.")
    provider_keys = (provider,) if provider else HISTORY_PROVIDER_KEYS
    started_at = now or datetime.now(timezone.utc)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    started_at = started_at.astimezone(timezone.utc)
    local_started = started_at.astimezone(TAIWAN_TZ)
    history_years = max(
        min(
            int(
                years
                if years is not None
                else getattr(settings, "tw_corporate_event_history_years", 5)
            ),
            10,
        ),
        1,
    )
    resolved_timeout = max(
        int(
            timeout_seconds
            or getattr(settings, "tw_corporate_event_http_timeout_seconds", 20)
        ),
        1,
    )
    mops_max_attempts = _resolved_mops_max_attempts()
    as_of = local_started.date()
    history_end = latest_completed_taiwan_session_date(started_at)
    target_start = date(history_end.year - history_years + 1, 1, 1)
    if report_window is not None:
        year, through = report_window
        if provider not in {"twse_ex_dividend_history", "tpex_ex_dividend_history"} or through.year != year or through > history_end:
            raise ValueError("INVALID_ANNUAL_REPAIR_WINDOW")
        # This writer replaces a whole venue/year. An older research basis must
        # not remove subsequent events already published in that annual archive.
        target_start, history_end = date(year, 1, 1), min(history_end, date(year, 12, 31))
    reference_results = []
    if provider is None and (fetch_provider is None or fetch_price_references is not None):
        reference_results = _refresh_price_reference_archives(start=target_start, end=history_end,
            available_at=started_at, timeout_seconds=resolved_timeout, cache_path=cache_path,
            fetch=fetch_price_references or fetch_price_reference_history)
    reference_errors = sum(item["status"] != "success" for item in reference_results)
    cache = read_taiwan_corporate_event_cache(path=cache_path)
    full_backfill = force or not _history_cache_complete(
        cache,
        target_start=target_start,
        target_end=history_end,
        now=started_at,
        provider_keys=provider_keys,
    )
    if report_window is None and not force and not full_backfill and _history_refresh_is_recent(
        cache,
        now=started_at,
        target_end=history_end,
        provider_keys=provider_keys,
    ):
        return {
            "kind": "taiwan_corporate_event_history_backfill",
            "started_at": started_at,
            "completed_at": datetime.now(timezone.utc),
            "price_reference_reports": reference_results,
            "request_limit": len(reference_results),
            "request_count": len(reference_results),
            "success_count": len(reference_results) - reference_errors,
            "error_count": reference_errors,
            "event_count": sum(
                len((cache.get("providers") or {}).get(key, {}).get("entries") or [])
                for key in provider_keys
            ),
            "results": {
                key: {
                    "provider": PROVIDER_CONFIG[key]["provider"],
                    "market": PROVIDER_CONFIG[key]["market"],
                    "status": "skipped",
                    "entry_count": len(
                        (cache.get("providers") or {}).get(key, {}).get("entries") or []
                    ),
                    "request_count": 0,
                    "source_url": PROVIDER_CONFIG[key]["source_url"],
                    "error_message": None,
                }
                for key in provider_keys
            },
        }

    providers = cache.get("providers") or {}
    all_years = list(range(target_start.year, history_end.year + 1))
    refresh_days = max(
        int(getattr(settings, "tw_corporate_event_history_refresh_days", 7)),
        1,
    )
    requested_years_by_provider: dict[str, list[int]] = {}
    for provider_key in provider_keys:
        previous = providers.get(provider_key)
        previous_fetched_at = (
            _parse_datetime(previous.get("coverage_fetched_at", previous.get("fetched_at")))
            if isinstance(previous, dict)
            else None
        )
        previous_coverage_start = (
            _parse_date(previous.get("coverage_start"))
            if isinstance(previous, dict)
            else None
        )
        previous_coverage_end = (
            _parse_date(previous.get("coverage_end"))
            if isinstance(previous, dict)
            else None
        )
        previous_failed_years = {
            int(year)
            for year in (
                previous.get("failed_years") or []
                if isinstance(previous, dict)
                else []
            )
            if str(year).isdigit()
        }
        if isinstance(previous, dict) and previous.get("last_error"):
            previous_failed_years.update(
                int(year)
                for year in re.findall(r"\b(20\d{2})\b", str(previous["last_error"]))
            )
        previous_failed_years.intersection_update(all_years)
        provider_recent = (
            previous_fetched_at is not None
            and started_at - previous_fetched_at < timedelta(days=refresh_days)
        )

        legacy_mops = provider_key == "mops_conference_history" and (
            not isinstance(previous, dict) or previous.get("coverage_contract") != HISTORY_COVERAGE_CONTRACT)
        if force or legacy_mops:
            provider_years = all_years
        elif previous_failed_years:
            provider_years = sorted(previous_failed_years)
        elif previous_coverage_start is None:
            provider_years = all_years
        elif previous_coverage_start > target_start:
            provider_years = list(
                range(target_start.year, previous_coverage_start.year)
            )
        elif (
            full_backfill
            and provider_recent
            and previous_coverage_end is not None
            and previous_coverage_end >= _history_provider_end(provider_key, history_end, started_at)
        ):
            provider_years = []
        else:
            provider_years = [history_end.year]
        if provider_key.endswith("ex_dividend_history"):
            checked = {int(year) for year in (previous or {}).get("coverage_years") or () if str(year).isdigit()}
            provider_years = sorted(set(provider_years) | (set(all_years) - checked))
        if report_window is not None:
            checked = _provider_cache_status(previous or {}, now=started_at, archive=True, require_annual_proof=True,
                requested_markets={PROVIDER_CONFIG[provider_key]["market"]}, date_from=target_start, date_to=history_end)
            covers_window = (checked["coverage_evidence_status"] == "current"
                             and previous_coverage_start is not None and previous_coverage_start <= target_start
                             and previous_coverage_end is not None and previous_coverage_end >= history_end)
            scope_receipts = [raw for raw in (previous or {}).get("raw_receipts", ())
                if raw.get("date_from") == str(target_start) and raw.get("date_to", "") >= str(history_end)]
            qualified_receipts = [raw for raw in scope_receipts
                if (when := _parse_datetime(raw.get("fetched_at"))) and when <= started_at
                and _qualified_ex_dividend_receipt(raw, PROVIDER_CONFIG[provider_key]["market"],
                    first=target_start, last=_parse_date(raw.get("date_to")), fetched_at=when)]
            if scope_receipts and not qualified_receipts:
                covers_window = False
            recent = any((at := _receipt_checked_at(previous, raw)) and timedelta(0) <= started_at - at <
                         timedelta(days=refresh_days) for raw in qualified_receipts)
            current_year = report_window[0] == local_started.year
            provider_years = [] if not force and covers_window and (not current_year or recent) else [report_window[0]]
        requested_years_by_provider[provider_key] = provider_years

    updates: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    error_details: dict[str, list[dict[str, Any]]] = {}
    exceptions: dict[str, BaseException] = {}
    results: dict[str, dict[str, Any]] = {}

    for provider_key in provider_keys:
        requested_years = requested_years_by_provider[provider_key]
        previous = providers.get(provider_key)
        previous_entries = (
            list(previous.get("entries") or []) if isinstance(previous, dict) else []
        )
        if not requested_years:
            results[provider_key] = {
                "provider": PROVIDER_CONFIG[provider_key]["provider"],
                "market": PROVIDER_CONFIG[provider_key]["market"],
                "status": "skipped",
                "entry_count": len(previous_entries),
                "request_count": 0,
                "source_url": PROVIDER_CONFIG[provider_key]["source_url"],
                "error_message": None,
            }
            continue
        preserved_entries = [
            entry
            for entry in previous_entries
            if (_parse_date(entry.get("start_date")) or date.min).year
            not in requested_years
        ]
        fetched_entries: list[dict[str, Any]] = []
        raw_receipts = []
        failed_years: set[int] = set()
        provider_errors: list[str] = []
        provider_failure_details: list[dict[str, Any]] = []
        successful_windows: list[str] = []
        recovered_windows: list[str] = []
        retry_count = 0
        request_count = 0

        checked_ranges: dict[int, tuple[date, date]] = {}
        for year in requested_years:
            year_start = date(year, 1, 1)
            year_end = min(date(year, 12, 31), _history_provider_end(provider_key, history_end, started_at))
            if year_end < year_start:
                continue
            try:
                if fetch_provider is not None:
                    fetched = fetch_provider(
                        provider_key,
                        year=year,
                        date_from=year_start,
                        date_to=year_end,
                        as_of=as_of,
                        timeout_seconds=resolved_timeout,
                        max_attempts=mops_max_attempts,
                    )
                elif provider_key == "twse_ex_dividend_history":
                    request_count += 1
                    fetched = fetch_twse_ex_dividend_history(
                        date_from=year_start,
                        date_to=year_end,
                        timeout_seconds=resolved_timeout,
                    )
                elif provider_key == "tpex_ex_dividend_history":
                    request_count += 1
                    fetched = fetch_tpex_ex_dividend_history(
                        date_from=year_start,
                        date_to=year_end,
                        timeout_seconds=resolved_timeout,
                    )
                else:
                    fetched = fetch_mops_conference_history(
                        year=year,
                        as_of=as_of,
                        timeout_seconds=resolved_timeout,
                        max_attempts=mops_max_attempts,
                    )

                if getattr(fetched, "raw_receipt", None):
                    if not fetched.raw_receipt["complete"]:
                        raise ValueError("EX_DIVIDEND_REPORT_SCOPE_UNCONFIRMED")
                    raw_receipts.append(fetched.raw_receipt)
                if isinstance(fetched, MopsConferenceBatch):
                    request_count += fetched.request_count
                    retry_count += fetched.retry_count
                    successful_windows.extend(fetched.successful_windows)
                    recovered_windows.extend(fetched.recovered_windows)
                    provider_failure_details.extend(
                        failure.to_dict() for failure in fetched.failures
                    )
                    fetched_entries.extend(fetched.entries)
                    if fetched.errors:
                        failed_years.add(year)
                        provider_errors.extend(fetched.errors)
                elif isinstance(fetched, dict) and "entries" in fetched:
                    request_count += int(fetched.get("request_count") or 0)
                    fetched_entries.extend(list(fetched.get("entries") or []))
                    if fetched.get("errors"):
                        failed_years.add(year)
                        provider_errors.extend(
                            str(item) for item in fetched.get("errors") or []
                        )
                else:
                    if fetch_provider is not None:
                        request_count += 4 if provider_key == "mops_conference_history" else 1
                    fetched_entries.extend(list(fetched or []))
                declared_start = fetched.coverage_start if isinstance(fetched, MopsConferenceBatch) else (
                    _parse_date(fetched.get("coverage_start")) if isinstance(fetched, dict) else year_start)
                declared_end = fetched.coverage_end if isinstance(fetched, MopsConferenceBatch) else (
                    _parse_date(fetched.get("coverage_end")) if isinstance(fetched, dict) else year_end)
                start, end = max(declared_start or year_start, year_start), min(declared_end or year_end, year_end)
                if start > end or start > year_start or end < year_end:
                    raise ValueError("Provider checked range does not cover requested history window")
                checked_ranges[year] = (start, end)
                if year not in failed_years and provider_key != "mops_conference_history":
                    successful_windows.append(f"{PROVIDER_CONFIG[provider_key]['market']}:{year}")
            except Exception as exc:
                failed_years.add(year)
                provider_errors.append(f"{year}: {str(exc).strip() or type(exc).__name__}")
                detail = _provider_error_detail(provider_key, exc)
                # This annual request has a known failure boundary even when
                # the transport error did not carry a provider window.
                detail["window"] = str(year)
                provider_failure_details.append(detail)
                exceptions[provider_key] = exc

        preserved_entries.extend(
            entry
            for entry in previous_entries
            if (_parse_date(entry.get("start_date")) or date.min).year in failed_years
        )
        combined = {
            str(entry.get("event_id")): entry
            for entry in [*preserved_entries, *fetched_entries]
            if entry.get("event_id")
        }
        coverage_dates = [
            parsed
            for entry in combined.values()
            if (parsed := _parse_date(entry.get("start_date"))) is not None
        ]
        previous_coverage_start = (
            _parse_date(previous.get("coverage_start"))
            if isinstance(previous, dict)
            else None
        )
        previous_coverage_end = (
            _parse_date(previous.get("coverage_end"))
            if isinstance(previous, dict)
            else None
        )
        previous_coverage_years = {
            int(year)
            for year in (
                previous.get("coverage_years") or []
                if isinstance(previous, dict)
                else []
            )
            if str(year).isdigit()
        }
        if (
            not previous_coverage_years and not provider_key.endswith("ex_dividend_history")
            and previous_coverage_start is not None
            and previous_coverage_end is not None
        ):
            previous_coverage_years.update(
                range(previous_coverage_start.year, previous_coverage_end.year + 1)
            )
        previous_failed_years = {
            int(year)
            for year in (
                previous.get("failed_years") or []
                if isinstance(previous, dict)
                else []
            )
            if str(year).isdigit()
        }
        if isinstance(previous, dict) and previous.get("last_error"):
            previous_failed_years.update(
                int(year)
                for year in re.findall(r"\b(20\d{2})\b", str(previous["last_error"]))
            )
        successful_years = [
            year for year in requested_years if year not in failed_years and year in checked_ranges
        ]
        successful_starts = [checked_ranges[year][0] for year in successful_years]
        successful_ends = [checked_ranges[year][1] for year in successful_years]
        if provider_key == "mops_conference_history" and successful_ends and previous_coverage_end:
            # A new checked range supersedes a legacy union's overclaimed end.
            previous_coverage_end = min(previous_coverage_end, max(successful_ends))
        coverage_start_candidates = [
            item
            for item in [previous_coverage_start, *successful_starts]
            if item is not None
        ]
        coverage_end_candidates = [
            item
            for item in [previous_coverage_end, *successful_ends]
            if item is not None
        ]
        if fetched_entries or successful_years or not provider_errors:
            updates[provider_key] = {
                "entries": list(combined.values()),
                **({"attempted_years": requested_years} if provider_key.endswith("ex_dividend_history") else {}),
                "raw_receipts": raw_receipts,
                "coverage_contract": HISTORY_COVERAGE_CONTRACT,
                "request_count": request_count,
                "coverage_start": (
                    min(coverage_start_candidates)
                    if coverage_start_candidates
                    else (min(coverage_dates) if coverage_dates else target_start)
                ),
                "coverage_end": (
                    max(coverage_end_candidates)
                    if coverage_end_candidates
                    else (max(coverage_dates) if coverage_dates else history_end)
                ),
                "coverage_years": sorted(
                    (previous_coverage_years - set(requested_years))
                    | set(successful_years)
                ),
                "failed_years": sorted(
                    (previous_failed_years - set(successful_years)) | failed_years
                ),
                "partial_success": bool(provider_errors),
                "successful_windows": successful_windows,
                "recovered_windows": recovered_windows,
                "retry_count": retry_count,
                "last_failure_details": provider_failure_details,
            }
        if provider_errors:
            errors[provider_key] = "; ".join(provider_errors)
            error_details[provider_key] = provider_failure_details

        status = "partial" if provider_errors and updates.get(provider_key) else (
            "error" if provider_errors else "success"
        )
        results[provider_key] = {
            "provider": PROVIDER_CONFIG[provider_key]["provider"],
            "market": PROVIDER_CONFIG[provider_key]["market"],
            "status": status,
            "entry_count": len(combined),
            "request_count": request_count,
            "retry_count": retry_count,
            "successful_windows": successful_windows,
            "recovered_windows": recovered_windows,
            "failure_details": provider_failure_details,
            "source_url": PROVIDER_CONFIG[provider_key]["source_url"],
            "error_message": errors.get(provider_key),
        }

    try:
        _write_refresh(updates=updates, errors=errors, attempted_at=started_at,
                       path=cache_path, error_details=error_details)
    except OSError as error:
        if report_window is None or provider is None:
            raise
        # The scoped annual caller needs the real acquisition receipt even if
        # no new cache snapshot could be committed. Do not write a second one
        # just to record the error, or classify it as a provider failure.
        result = results[provider]
        acquisition_status = result["status"]
        failure = {"stage": "cache_persistence", "provider": provider,
                   "window": str(report_window[0]), "acquisition_status": acquisition_status,
                   "exception_type": type(error).__name__, "errno": error.errno,
                   "winerror": getattr(error, "winerror", None)}
        logger.exception("Taiwan annual corporate-event cache persistence failed provider=%s year=%s",
                         provider, report_window[0])
        result.update(status="error", reason="CORPORATE_EVENT_CACHE_PERSISTENCE_FAILED",
                      error_type=type(error).__name__, acquisition_status=acquisition_status,
                      failure_details=[*result.get("failure_details", ()), failure])

    for provider_key, result in results.items():
        error = exceptions.get(provider_key)
        _record_event(
            db,
            provider_key=provider_key,
            status=str(result.get("acquisition_status", result["status"])),
            message=(
                "Taiwan corporate-event history was checked, but the cache write failed."
                if "acquisition_status" in result
                else "Backfilled official Taiwan corporate-event history."
                if result["status"] == "success"
                else "Taiwan corporate-event history backfill was partial or failed; cached history remains active."
            ),
            error=error,
            detail={
                "history_years": history_years,
                "full_backfill": full_backfill,
                "entry_count": result["entry_count"],
                "request_count": result["request_count"],
                "retry_count": result.get("retry_count", 0),
                "successful_windows": result.get("successful_windows", []),
                "recovered_windows": result.get("recovered_windows", []),
                "failures": result.get("failure_details", []),
            },
        )

    return {
        "kind": "taiwan_corporate_event_history_backfill",
        "price_reference_reports": reference_results,
        "started_at": started_at,
        "completed_at": datetime.now(timezone.utc),
        "request_limit": len(reference_results) + sum(
            len(requested_years_by_provider[key])
            * (
                4 * mops_max_attempts
                if key == "mops_conference_history"
                else 1
            )
            for key in provider_keys
        ),
        "request_count": len(reference_results) + sum(int(item["request_count"]) for item in results.values()),
        "success_count": len(reference_results) - reference_errors + sum(
            1 for item in results.values() if item["status"] == "success"
        ),
        "error_count": reference_errors + sum(
            1 for item in results.values() if item["status"] in {"partial", "error"}
        ),
        "event_count": sum(int(item["entry_count"]) for item in results.values()),
        "results": results,
    }


__all__ = [
    "backfill_taiwan_corporate_event_history",
    "get_taiwan_stock_event_history",
    "get_taiwan_stock_event_summary",
    "invalidate_taiwan_corporate_event_cache",
    "list_taiwan_corporate_events",
    "read_taiwan_corporate_event_cache",
    "refresh_taiwan_corporate_events",
]
