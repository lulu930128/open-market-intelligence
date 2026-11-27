from __future__ import annotations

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
from time import monotonic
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
    TWSE_DELISTING_URL,
    TPEX_DELISTING_URL,
    PRICE_REFERENCE_REPORTS,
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
ANALYSIS_PRICE_ALGORITHM = "tw.analysis.reference_ratio.v2"


def _covering_ex_dividend_report(instrument, start, end, available_at, cache_path):
    from app.market.providers.tw_corporate_events import (
        ex_dividend_report_complete, parse_tpex_ex_dividend_history, parse_twse_ex_dividend_history)
    from app.market_data.contracts import SourceLineage

    key = instrument.venue.lower() + "_ex_dividend_history"
    provider = read_taiwan_corporate_event_cache(path=cache_path).get("providers", {}).get(key, {})
    reports = [raw for raw in provider.get("raw_receipts", ()) if isinstance(raw, dict) and raw.get("market") == instrument.venue
               and raw.get("complete") and raw.get("date_from", "") <= start.isoformat()
               and raw.get("date_to", "") >= end.isoformat()
               and (when := _parse_datetime(raw.get("fetched_at"))) and when <= available_at]
    if not reports:
        return None
    raw = max(reports, key=lambda r: r["fetched_at"])
    if (not isinstance(raw.get("raw_text"), str) or not isinstance(raw.get("url"), str)
            or raw["url"].partition("?")[0] != PROVIDER_CONFIG[key]["source_url"]
            or sha256(raw["raw_text"].encode()).hexdigest() != raw.get("content_hash")):
        return None
    try:
        payload = json.loads(raw["raw_text"])
        parse = parse_twse_ex_dividend_history if instrument.venue == "TWSE" else parse_tpex_ex_dividend_history
        rows = parse(payload)
        if not ex_dividend_report_complete(payload, instrument.venue, date.fromisoformat(raw["date_from"]),
                                           date.fromisoformat(raw["date_to"]), len(rows)):
            return None
        lineage = SourceLineage(provider=PROVIDER_CONFIG[key]["provider"], source=key, authority="exchange",
                                raw_receipt_id=raw["receipt_id"], content_hash=raw["content_hash"],
                                fetched_at=raw["fetched_at"]).model_dump(mode="json")
    except (ValueError, KeyError, TypeError):
        return None
    return [dict(row, lineage=lineage) for row in rows
            if row["stock_id"] == instrument.symbol and start < row["start_date"] <= end], lineage


def taiwan_analysis_event_history(*, instrument, start: date, anchor: date, available_at: datetime, cache_path=None):
    """Existing cache/receipt owners only; no fetch, write or historical-PIT claim."""
    history = get_taiwan_stock_event_history(instrument.symbol, market=instrument.venue,
        years=10, max_results=200, event_types={"ex_dividend"}, date_from=start,
        date_to=anchor, now=available_at, cache_path=cache_path)
    evidence = read_taiwan_instrument_event_evidence(instrument=instrument, available_at=available_at, path=cache_path)
    def semantics(item):
        return json.dumps({key: item.get(key) for key in (
            "event_id", "event_type", "provider", "market", "stock_id", "start_date", "end_date",
            "title", "cash_dividend", "stock_dividend_ratio", "adjustment_inputs", "source_url", "timing_status")},
            sort_keys=True, default=str)
    visible = {semantics(item): item for item in evidence["events"]}
    # Coverage receipts must themselves be visible, including an EMPTY archive.
    # The public listing's freshness classification is not a receipt-cutoff check.
    for source in (history.get("sources") or {}).values():
        fetched = _parse_datetime(source.get("fetched_at"))
        coverage_at = _parse_datetime(source.get("coverage_fetched_at")) or fetched
        if fetched is None or coverage_at is None or max(fetched, coverage_at) > available_at:
            history = {**history, "result_complete": False, "coverage_evidence_status": "missing"}
    results = []
    for item in history["results"]:
        qualified = visible.get(semantics(item))
        if qualified is not None:
            results.append({**qualified, "lineage": qualified["lineage"].model_dump(mode="json")})
        else:
            history = {**history, "result_complete": False}
    dated_report = _covering_ex_dividend_report(instrument, start, anchor, available_at, cache_path)
    if dated_report is not None:
        results, lineage = dated_report
        history = {**history, "coverage_start": start, "coverage_end": anchor, "result_complete": True,
                   "coverage_evidence_status": "current", "ex_dividend_report_lineage": lineage}
    results.extend({**item, "lineage": item["lineage"].model_dump(mode="json")} for item in evidence["events"]
                   if item.get("event_type") in {"capital_reduction", "price_basis_change"}
                   and start < item["start_date"] <= anchor)
    covered, _ = _price_basis_window_coverage(evidence, start, anchor)
    other_families = {"capital_reduction", "price_basis_change"}
    if instrument.instrument_type == "etf":
        from app.market.providers.tw_corporate_events import PRICE_REFERENCE_REPORTS
        other_families = {family for venue, family in PRICE_REFERENCE_REPORTS
                          if venue == instrument.venue and family.startswith("etf_")}
        # A split report cannot rule out a fund merger or a unit conversion.
        other_families.add("etf_merger_or_conversion")
    if evidence.get("limitations"):
        covered = set()
    return {**history, "results": results, "instrument_evidence_invalid": bool(evidence.get("limitations")),
            "trading_status_events": [
            item for item in evidence["events"] if item.get("event_type") in {"suspension", "resume"}],
            "checked_reference_report_types": sorted(covered),
            "missing_price_basis_event_types": sorted(other_families - covered) if start < anchor else []}


def adjust_taiwan_daily_analysis_prices(bars, *, history, anchor: date):
    """Backward reference-ratio view of daily prices, BEFORE period aggregation.

    Raw observations are immutable. Volume/turnover remain their original units.
    Pure cash is proved by the official '除息' label, not by a missing ratio.
    Composite events need explicit inputs or an official reference/preclose pair.
    Any unresolved required event leaves this view unadjusted and unusable.
    """
    from app.market.trading_calendar import previous_taiwan_trading_day
    from app.market_data.contracts import AuthorityClass

    def number(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = Decimal(str(value))
            return parsed if parsed.is_finite() else None
        except (InvalidOperation, ValueError):
            return None

    ordered = tuple(bars)
    first = ordered[0].start_at.astimezone(TAIWAN_TZ).date() if ordered else anchor
    coverage = ("complete" if history.get("coverage_evidence_status", history.get("cache_status")) == "current"
        and _parse_date(history.get("coverage_start")) is not None
        and _parse_date(history.get("coverage_end")) is not None
        and _parse_date(history["coverage_start"]) <= first
        and _parse_date(history["coverage_end"]) >= anchor
        and history.get("result_complete") is not False else "partial")
    unresolved, factors = [], {}
    verified_resume_transitions = []
    if any(bar.interval != "1d" or bar.price_basis != "raw" or bar.derivation_kind == ANALYSIS_PRICE_ALGORITHM for bar in ordered):
        unresolved.append({"reason": "ANALYSIS_REQUIRES_RAW_DAILY_INPUT"})
    by_date = {bar.start_at.astimezone(TAIWAN_TZ).date(): bar for bar in ordered}
    for event in history.get("results") or ():
        day = _parse_date(event.get("start_date"))
        if day is None or not first < day <= anchor:
            continue
        reason = None
        inputs = event.get("adjustment_inputs") or {}
        previous_day = previous_taiwan_trading_day(day, include_value=False)
        previous = by_date.get(previous_day)
        suspension_proof = []
        if previous is None and inputs.get("preclose") is not None:
            notices = history.get("trading_status_events", ())
            instrument = ordered[0].instrument
            notices = [x for x in notices if x.get("stock_id") == instrument.symbol and x.get("market") == instrument.venue]
            resume_ids = {x.get("announcement_number") for x in notices if x.get("status") == "tradable"
                          and x.get("start_date") == day and x.get("announcement_number")}
            suspended = [x for x in notices if x.get("status") == "suspended" and x.get("announcement_number") in resume_ids
                         and x["start_date"] <= previous_day <= x["end_date"]]
            spans = {(x["start_date"], x["end_date"]) for x in suspended}
            if len(spans) == 1:
                first_halt, _ = spans.pop()
                last_trade = previous_taiwan_trading_day(first_halt, include_value=False)
                # A real traded bucket inside an official halt contradicts the reference chain.
                if not any(last_trade < d < day for d in by_date):
                    previous_day = last_trade
                    candidate = by_date.get(last_trade)
                    if (candidate and candidate.instrument == instrument and candidate.lineage.authority is AuthorityClass.EXCHANGE
                            and candidate.lineage.raw_receipt_id and candidate.volume and candidate.volume.value > 0):
                        previous = candidate
                        suspension_proof = [x["lineage"].raw_receipt_id for x in suspended]
        preclose = number(previous.close_price) if previous else None
        official_preclose = number(inputs.get("preclose"))
        reference = number(inputs.get("reference_price"))
        cash = number(event.get("cash_dividend"))
        bonus = number(inputs.get("bonus_ratio", event.get("stock_dividend_ratio")))
        rights = number(inputs.get("rights_ratio"))
        subscription = number(inputs.get("subscription_price"))
        if event.get("event_type") not in {"ex_dividend", "capital_reduction", "price_basis_change"}:
            reason = "UNSUPPORTED_PRICE_BASIS_EVENT"
        elif preclose is None or preclose <= 0:
            reason = "EVENT_PREVIOUS_CANONICAL_CLOSE_MISSING"
        elif official_preclose is not None and official_preclose != preclose:
            reason = "OFFICIAL_PRECLOSE_CONFLICT"
        elif reference is not None and official_preclose is not None:
            pass  # Qualified official pair already includes the event's terms.
        elif event.get("event_type") != "ex_dividend":
            reason = "EVENT_ADJUSTMENT_INPUTS_MISSING"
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
            unresolved.append({"event_id": event.get("event_id"), "effective_date": str(day), "reason": reason,
                **({"previous_trade_date": str(previous_day)} if reason == "EVENT_PREVIOUS_CANONICAL_CLOSE_MISSING" and previous_day else {})})
            continue
        factor = reference / preclose
        if (suspension_proof and (event.get("lineage") or {}).get("raw_receipt_id")
                and (event.get("lineage") or {}).get("content_hash")
                and event.get("stock_id") == previous.instrument.symbol and event.get("market") == previous.instrument.venue
                and event.get("subtype") in {"par_change", "etf_split_or_reverse", "etf_split", "etf_reverse_split"}):
            verified_resume_transitions.append(day)
        receipt = {"event_id": event.get("event_id"), "effective_date": str(day),
            **({"previous_canonical_trade_date": previous.start_at.astimezone(TAIWAN_TZ).date().isoformat(),
                "suspension_receipts": suspension_proof} if suspension_proof else {}),
            "preclose": str(preclose), "reference_price": str(reference), "factor": str(factor),
            "cash_dividend": str(cash) if cash is not None else None,
            "stock_dividend_ratio": str(bonus) if bonus is not None else None,
            "source": event.get("source_name") or event.get("source"), "lineage": event.get("lineage")}
        if day in factors and factors[day][0] != factor:
            unresolved.append({"effective_date": str(day), "reason": "CONFLICTING_EVENT_FACTORS"})
        else:
            factors[day] = (factor, receipt)
    if coverage != "complete":
        unresolved.append({"reason": "CORPORATE_ACTION_COVERAGE_INCOMPLETE"})
    # The official resumption reference bridges exactly two traded daily bars.
    # It cannot establish intervening ownership entitlements or a longer price history.
    exact_transition = (coverage == "complete" and history.get("ex_dividend_report_lineage") is not None
                        and not history.get("instrument_evidence_invalid")
                        and len(ordered) == 2 and len(by_date) == 2
                        and set(by_date) == {first, anchor} and verified_resume_transitions == [anchor]
                        and len([e for e in history.get("results", ())
                                 if first < (_parse_date(e.get("start_date")) or date.min) <= anchor]) == 1
                        and all(bar.instrument == ordered[0].instrument and bar.volume and bar.volume.value > 0
                                and bar.finalization.value in {"final", "corrected"} and bar.lineage.raw_receipt_id
                                and bar.lineage.content_hash and bar.lineage.authority is AuthorityClass.EXCHANGE
                                for bar in ordered))
    if (missing_types := history.get("missing_price_basis_event_types")) and not exact_transition:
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
    receipts = [factors[day][1] for day in sorted(factors)]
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
    if exact_transition:
        basis["coverage_scope"] = "official_reference_across_single_verified_suspension"
        basis["ex_dividend_report_lineage"] = history["ex_dividend_report_lineage"]
        basis["unverified_event_families_outside_reference_bridge"] = history.get("missing_price_basis_event_types", [])
    basis.update(adjustment_needed=bool(factors) or bool(unresolved),
                 adjustment_status="unresolved" if unresolved else "not_required")
    # Semantic terms/qualification, never generated_at or transport attempt time.
    semantic = {**basis, "event_factors": [{key: value for key, value in receipt.items()
                if key != "lineage"} for receipt in receipts]}
    basis["revision"] = sha256(json.dumps(semantic, sort_keys=True, default=str).encode()).hexdigest()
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
    global _CACHE_STATE, _CACHE_PATH, _CACHE_MTIME_NS
    with _CACHE_LOCK:
        _CACHE_STATE = None
        _CACHE_PATH = None
        _CACHE_MTIME_NS = None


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


def _instrument_receipts(provider, items=None):
    if items is None:
        items = [*provider.get("entries", []), *provider.get("evidence_windows", [])]
    referenced = {item.get("lineage", {}).get("raw_receipt_id")
                  for item in items
                  if isinstance(item, dict) and isinstance(item.get("lineage"), dict)}
    return {raw.get("receipt_id"): raw for raw in provider.get("raw_receipts", [])
            if isinstance(raw, dict) and raw.get("receipt_id") in referenced and isinstance(raw.get("raw_text"), str)
            and sha256(raw["raw_text"].encode("utf-8")).hexdigest() == raw.get("content_hash")}


def _qualified_instrument_item(item, receipts, *, venue, cutoff):
    """The same receipt/PIT qualification for readers and derived revisions."""
    from urllib.parse import urlparse
    from app.market_data.contracts import AuthorityClass, SourceLineage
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
    if first is None or last is None or not 0 <= (last - first).days <= 366:
        raise ValueError("invalid event interval")
    return {**item, "start_date": first, "end_date": last, "lineage": lineage}


def _semantic_rows(rows):
    # Receipt-derived IDs, duplicate observations and ordering are not new facts.
    return sorted({json.dumps(row, sort_keys=True, separators=(",", ":"), default=str) for row in rows})


def taiwan_corporate_event_semantic_revision(*, cache_path: Path | None = None,
                                          available_at: datetime | None = None,
                                          event_types: set[str] | None = None) -> str:
    """Current derived-structure dependency, not a replacement for receipt/PIT truth.

    Validate referenced raw evidence before omitting receipt IDs/hashes/times.
    Their corruption, authority loss or cutoff visibility still changes the
    projection. Empty unreferenced receipts and refresh diagnostics cannot do so.
    Full cache revision and all reader receipt/cutoff behavior remain available.
    """
    cutoff = (available_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = read_taiwan_corporate_event_cache(path=cache_path)
    providers = {}
    for key, provider in (payload.get("providers") or {}).items():
        if (event_types and not key.endswith("_instrument_history")
                and not event_types.intersection(PROVIDER_CONFIG.get(key, {}).get("event_types", []))):
            continue
        if not isinstance(provider, dict):
            providers[key] = {"invalid_provider": provider}
            continue
        entries = provider.get("entries") or []
        windows = provider.get("evidence_windows") or []
        coverage = {name: provider[name] for name in (
            "coverage_start", "coverage_end", "coverage_years", "failed_years") if provider.get(name)}
        instrument = key.endswith(("_instrument_history", "_suspensions"))
        if not entries and not windows and not coverage and (instrument or not provider.get("fetched_at")):
            continue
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
                                 if name not in {"lineage", "event_id", "window_id"}}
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
                projected["history_coverage_status"] = _provider_cache_status(
                    provider, now=cutoff, archive=True)["coverage_evidence_status"]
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
    cache_path: Path | None = None,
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
            start_date=start_date, end_date=end_date, timeout_seconds=remaining, cache_path=cache_path)
    finally:
        _INSTRUMENT_REFRESH_LOCK.release()


def _refresh_taiwan_instrument_event_history(
    *, instrument, start_date: date, end_date: date, timeout_seconds: int,
    cache_path: Path | None,
) -> dict[str, Any]:
    """Explicit bounded acquisition -> normalized events -> existing atomic cache.

    No manual status/price-basis import surface. Failed acquisition preserves the
    previous official evidence and never asserts negative event coverage.
    """
    from app.market.providers.tw_trading_status import (
        fetch_taiwan_instrument_events, fetch_twse_dated_suspensions, parse_taiwan_instrument_event_receipt,
        TWSE_ANNOUNCEMENTS_URL, TWSE_ANNOUNCEMENTS_REPORT)
    if not 0 <= (end_date - start_date).days <= 366:
        raise ValueError("instrument event history exceeds bounded 366-day window")
    key = {"TWSE": "twse_instrument_history", "TPEX": "tpex_instrument_history"}.get(instrument.venue)
    if key is None:
        return {"status": "unresolved", "reason": "UNSUPPORTED_INSTRUMENT_EVENT_MARKET"}
    attempted = datetime.now(timezone.utc)
    previous = (read_taiwan_corporate_event_cache(path=cache_path).get("providers") or {}).get(key) or {}
    batch = None
    # A dated price-reference report supplies the effective date but not the
    # intervening trading status. Search the original annual archive for its notice.
    known = read_taiwan_instrument_event_evidence(instrument=instrument, available_at=attempted, path=cache_path)
    basis_days = {e["start_date"] for e in known["events"] if e.get("event_type") in
                  {"capital_reduction", "price_basis_change"} and e.get("adjustment_inputs")
                  and start_date <= e["start_date"] <= end_date}
    resume_days = {e["start_date"] for e in known["events"] if e.get("event_type") == "resume" and e.get("announcement_number")}
    departures = {e["start_date"] for e in known["events"] if e.get("event_type") == "delisting"
                  and start_date <= e["start_date"] <= end_date}
    departure_notices = {e["start_date"] for e in known["events"]
                         if e.get("event_type") == "delisting" and e.get("announcement_number")}
    for event in known["events"]:
        if (event.get("event_type") == "delisting" and event.get("announcement_number")
                and event["start_date"] == end_date and any(
                    halt.get("event_type") == "suspension" and halt.get("announcement_number") == event["announcement_number"]
                    and halt["start_date"] <= start_date and halt["end_date"] == end_date - timedelta(days=1)
                    for halt in known["events"])):
            return {"status": "success", "request_count": 0, "reason": "OFFICIAL_TERMINAL_INTERVAL_OBSERVED",
                    "event_count": 2}
    dated_notices = instrument.venue == "TWSE" and bool((basis_days - resume_days) or (departures - departure_notices))
    if dated_notices:
        from urllib.parse import urlencode
        from app.market.providers.tw_trading_status import TWSE_DATED_ANNOUNCEMENTS
        url = TWSE_DATED_ANNOUNCEMENTS + "?" + urlencode({"startDate": f"{start_date.year}0101",
            "endDate": end_date.strftime("%Y%m%d"), "keyword": instrument.symbol, "response": "json"})
        for raw in previous.get("raw_receipts", ()):
            fetched = _parse_datetime(raw.get("fetched_at"))
            if (raw.get("url") == url and fetched and timedelta(0) <= attempted - fetched < INSTRUMENT_LIST_REUSE_AGE
                    and isinstance(raw.get("raw_text"), str)
                    and sha256(raw["raw_text"].encode()).hexdigest() == raw.get("content_hash")):
                reason = ("OFFICIAL_DELISTING_NOTICE_NOT_RESOLVED" if departures - departure_notices
                          else "OFFICIAL_RESUMPTION_NOTICE_NOT_RESOLVED")
                return {"status": "unresolved", "reason": reason,
                        "request_count": 0, "list_receipt": raw["receipt_id"]}
    if instrument.venue == "TWSE" and start_date == end_date and basis_days and not dated_notices:
        return {"status": "success", "request_count": 0, "reason": "OFFICIAL_RESUMPTION_NOTICE_OBSERVED",
                "event_count": len(basis_days)}
    if instrument.venue == "TWSE" and not dated_notices:
        for raw in sorted((r for r in previous.get("raw_receipts") or [] if isinstance(r, dict)),
                          key=lambda r: str(r.get("fetched_at", "")), reverse=True):
            fetched = _parse_datetime(raw.get("fetched_at"))
            if (fetched is None or not timedelta(0) <= attempted - fetched < INSTRUMENT_LIST_REUSE_AGE
                    or raw.get("url") not in {TWSE_ANNOUNCEMENTS_URL, TWSE_ANNOUNCEMENTS_REPORT}):
                continue
            try:
                batch = parse_taiwan_instrument_event_receipt(instrument=instrument,
                    start_date=start_date, end_date=end_date, receipt=raw)
            except (ValueError, TypeError, KeyError):
                continue  # Invalid receipt cannot suppress a real acquisition.
            batch["acquisition_reused"] = True
            break
    try:
        if dated_notices:
            batch = fetch_twse_dated_suspensions(instrument=instrument,
                start_date=date(start_date.year, 1, 1), end_date=end_date, timeout_seconds=timeout_seconds)
        elif batch is None:
            batch = fetch_taiwan_instrument_events(instrument=instrument,
                start_date=start_date, end_date=end_date, timeout_seconds=timeout_seconds)
    except Exception as error:
        logger.exception("Instrument event acquisition failed market=%s symbol=%s", instrument.venue, instrument.symbol)
        detail = {"provider": key, "market": instrument.venue, "stock_id": instrument.symbol,
                  "date_from": start_date.isoformat(), "date_to": end_date.isoformat(),
                  "window": f"{start_date.isoformat()}/{end_date.isoformat()}",
                  "stage": "instrument_event_fetch", "exception_type": type(error).__name__,
                  "message": str(error) if isinstance(error, ValueError) else type(error).__name__}
        _write_refresh(updates={}, errors={key: type(error).__name__}, error_details={key: [detail]},
                       attempted_at=attempted, path=cache_path)
        failure = provider_http_failure(error)
        return {"status": "unresolved", "reason": "OFFICIAL_INSTRUMENT_HISTORY_ACQUISITION_FAILED",
                "error_type": type(error).__name__,
                "provider_failure": failure.diagnostic_fields() if failure else None}
    known = {item["event_id"]: item for item in previous.get("entries") or []}
    changed = any(known.get(item["event_id"]) != _json_entry(item) for item in batch.get("entries") or [])
    if batch.get("raw_receipts") and (not batch.get("acquisition_reused") or changed):
        _write_refresh(updates={key: {**batch, "merge_instrument_evidence": True}},
            errors={}, attempted_at=attempted, path=cache_path)
    return {name: value for name, value in batch.items() if name not in {"entries", "raw_receipts", "evidence_windows"}} | {
        "event_count": len(batch.get("entries", []))}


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
        fetched = _parse_datetime(raw.get("fetched_at"))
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


def taiwan_delisting_dates(*, trade_date: date, available_at: datetime, cache_path=None):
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
            if event["start_date"] <= trade_date:
                result[key] = max(result.get(key, date.min), event["start_date"])
    return result


def read_taiwan_instrument_event_evidence(*, instrument, available_at: datetime, path: Path | None = None):
    """Read validated official events/windows from the sole corporate-event cache.

    Existing ex-dividend entries contribute positive basis-change evidence. Only
    receipt-backed exhaustive coverage of every price-changing event family can
    establish unchanged. An empty event list alone never establishes safety.
    """
    from app.market_data.contracts import AuthorityClass, SourceLineage
    cache = read_taiwan_corporate_event_cache(path=path)
    events, windows, limitations = [], [], []
    cutoff = available_at.astimezone(timezone.utc)
    for key, provider in (cache.get("providers") or {}).items():
        if instrument.venue not in str(provider.get("market", "")).split(","):
            continue
        if key.endswith(("_instrument_history", "_suspensions", "_delisting")):
            selected = []
            for item in [*provider.get("entries", []), *provider.get("evidence_windows", [])]:
                venue_window = ("window_id" in item and item.get("market") == instrument.venue
                                and (item.get("scope"), instrument.instrument_type) in
                                {("venue_ordinary_stocks", "stock"), ("venue_etfs", "etf")})
                if item.get("stock_id") != instrument.symbol and not venue_window:
                    continue
                selected.append(item)
            receipts = _instrument_receipts(provider, selected)
            for item in selected:
                try:
                    normalized = _qualified_instrument_item(item, receipts, venue=instrument.venue, cutoff=cutoff)
                    (windows if "window_id" in item else events).append(normalized)
                except (TypeError, ValueError):
                    limitations.append("INSTRUMENT_EVENT_EVIDENCE_INVALID")
        elif "ex_dividend" in key:
            fetched = _parse_datetime(provider.get("fetched_at"))
            if fetched is None or fetched > cutoff:
                continue
            selected = [
                item for item in provider.get("entries", [])
                if item.get("stock_id") == instrument.symbol and (
                    item.get("market") == instrument.venue or (
                        not item.get("market") and provider.get("market") == instrument.venue
                        and not item.get("lineage") and not item.get("adjustment_inputs")
                    )
                )
            ]
            receipts = _instrument_receipts(provider, selected)
            for item in selected:
                event_day = _parse_date(item.get("start_date"))
                if item.get("lineage") or item.get("adjustment_inputs"):
                    try:
                        events.append(_qualified_instrument_item(item, receipts, venue=instrument.venue, cutoff=cutoff))
                    except (ValueError, TypeError):
                        limitations.append("INSTRUMENT_EVENT_EVIDENCE_INVALID")
                elif event_day:
                    events.append({**item, "start_date": event_day, "end_date": event_day,
                        "event_type": "ex_dividend", "lineage": SourceLineage(
                            provider=provider.get("provider", "official"), source=key,
                            authority=AuthorityClass.EXCHANGE, fetched_at=fetched,
                            content_hash=sha256(json.dumps(item, sort_keys=True).encode()).hexdigest(),
                            raw_receipt_id=f"tw_corporate_events:{key}:{item.get('event_id')}")})
    return {"events": tuple(events), "windows": tuple(windows), "limitations": tuple(dict.fromkeys(limitations))}


def resolve_taiwan_historical_status(evidence, *, instrument, trade_date: date):
    from app.market_data.contracts import TradingStatusObservation
    return tuple(TradingStatusObservation(instrument=instrument, lineage=item["lineage"],
        official=True, status="delisted" if item.get("event_type") == "delisting" else item["status"],
        effective_at=datetime.combine(item["start_date"], datetime.min.time(), tzinfo=TAIWAN_TZ),
        reason=f"Official instrument event: {item['event_type']}")
        for item in evidence["events"] if (item.get("event_type") == "delisting" or
            (item.get("event_type") in {"suspension", "resume"}
             and item.get("status") in {"suspended", "halted", "tradable", "unknown"}))
        and item["start_date"] <= trade_date <= item["end_date"])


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


def _refresh_price_reference_archives(*, start, end, available_at, timeout_seconds, cache_path, fetch, venue_family=None):
    """Use the existing annual history scope and share each dated venue report across instruments."""
    results = []
    providers = read_taiwan_corporate_event_cache(path=cache_path).get("providers", {})
    for venue in ("TWSE", "TPEX"):
        key = venue.lower() + "_instrument_history"
        provider = providers.get(key, {})
        receipts = _instrument_receipts(provider)
        pending = {"entries": [], "raw_receipts": [], "evidence_windows": []}
        acquisitions = 0
        checked = []
        for item in provider.get("evidence_windows", ()):
            if item.get("scope") not in {"venue_ordinary_stocks", "venue_etfs"} or not item.get("complete"):
                continue
            try:
                checked.append(_qualified_instrument_item(item, receipts, venue=venue, cutoff=available_at))
            except (ValueError, TypeError):
                continue
        checked.sort(key=lambda w: w["start_date"])
        for (market, family), (_, earliest) in PRICE_REFERENCE_REPORTS.items():
            if venue != market or venue_family is not None and venue_family != (venue, family):
                continue
            for year in range(max(earliest, start).year, end.year + 1):
                first = max(date(year, 1, 1), earliest, start)
                last = min(date(year, 12, 31), end)
                gaps = []
                for w in checked:
                    if family not in w["event_types"] or w["end_date"] < first or w["start_date"] > last:
                        continue
                    if first < w["start_date"]:
                        gaps.append((first, w["start_date"] - timedelta(days=1)))
                    first = max(first, w["end_date"] + timedelta(days=1))
                if first <= last:
                    gaps.append((first, last))
                for lower, upper in gaps:
                    outcome = dict(venue=venue, family=family, date_from=str(lower), date_to=str(upper))
                    try:
                        batch = fetch(venue=venue, family=family, date_from=lower, date_to=upper,
                                      timeout_seconds=timeout_seconds)
                        for field, rows in pending.items():
                            rows.extend(batch[field])
                        acquisitions += batch["request_count"]
                        outcome.update(status="success", events=len(batch["entries"]),
                                       receipt_ids=[raw["receipt_id"] for raw in batch["raw_receipts"]])
                    except Exception as error:
                        logger.warning("Price reference archive %s %s %s..%s: %s",
                                       venue, family, lower, upper, type(error).__name__)
                        outcome.update(status="unresolved", error_type=type(error).__name__,
                                       reason=str(error) if isinstance(error, ValueError) else type(error).__name__)
                    results.append(outcome)
        if acquisitions:
            _write_refresh(updates={key: {**pending, "request_count": acquisitions, "merge_instrument_evidence": True}},
                           errors={}, attempted_at=datetime.now(timezone.utc), path=cache_path)
    return results


def refresh_taiwan_annual_basis_report(*, venue, family, end, timeout_seconds, cache_path=None):
    """Use the same verified venue/year archives for all fixed ordinary shares."""
    with _INSTRUMENT_REFRESH_LOCK:
        if family == "ex_dividend":
            key = venue.lower() + "_ex_dividend_history"
            outcome = backfill_taiwan_corporate_event_history(provider=key, report_window=(end.year, end),
                force=False, timeout_seconds=timeout_seconds, cache_path=cache_path)
            item = outcome["results"][key]
            return {**item, "family": family, "acquisition_reused": item["request_count"] == 0}
        if (venue, family) not in PRICE_REFERENCE_REPORTS or family.startswith("etf_"):
            raise ValueError("Unsupported annual ordinary-share reference report")
        reports = _refresh_price_reference_archives(start=date(end.year, 1, 1), end=end,
            available_at=datetime.now(timezone.utc), timeout_seconds=timeout_seconds, cache_path=cache_path,
            fetch=fetch_price_reference_history, venue_family=(venue, family))
        errors = [r for r in reports if r["status"] != "success"]
        return {"status": "error" if errors else "success", "request_count": len(reports),
            "acquisition_reused": not reports, "family": family, "reports": reports,
            "error_type": errors[0].get("error_type") if errors else None}


def resolve_taiwan_price_basis(evidence, *, prior_date: date, trade_date: date):
    from app.market.tw_daily_day_state import TaiwanPriceBasis
    kinds = {"ex_dividend", "capital_reduction", "price_basis_change"}
    changed = [item for item in evidence["events"] if item.get("event_type") in kinds
               and prior_date < item["start_date"] <= trade_date]
    covered, windows = _price_basis_window_coverage(evidence, prior_date, trade_date)
    complete = kinds <= covered and not evidence["limitations"]
    return TaiwanPriceBasis(status="changed" if changed else "unchanged" if complete else "unknown",
        coverage="complete" if complete else "partial" if windows else "missing",
        lineage=tuple(item["lineage"] for item in [*changed, *windows]),
        limitations=() if complete else ("PRICE_BASIS_EVENT_COVERAGE_MISSING",))


def refresh_taiwan_price_basis_events(*, instrument, start_date, end_date, timeout_seconds=20, cache_path=None):
    """Bounded existing official corporate-event refresh, no per-day truth import."""
    if not 0 <= (end_date - start_date).days <= 366:
        raise ValueError("price-basis event refresh exceeds bounded window")
    if not 0 < timeout_seconds <= 20:
        raise ValueError("price-basis event refresh timeout must be within 20 seconds")
    key, fetch = {
        "TWSE": ("twse_ex_dividend_history", fetch_twse_ex_dividend_history),
        "TPEX": ("tpex_ex_dividend_history", fetch_tpex_ex_dividend_history),
    }[instrument.venue]
    attempted = datetime.now(timezone.utc)
    try:
        providers = read_taiwan_corporate_event_cache(path=cache_path).get("providers") or {}
        previous = providers.get(key) or {}
        # The annual owner's checked date range is already available. Spend
        # this acquisition on the next missing official event family instead.
        status = _provider_cache_status(previous, now=attempted, archive=True, require_annual_proof=True,
            requested_markets={instrument.venue}, date_from=start_date, date_to=end_date)
        if (status["coverage_evidence_status"] == "current" and
                (_parse_date(previous.get("coverage_start")) or date.max) <= start_date and
                (_parse_date(previous.get("coverage_end")) or date.min) >= end_date):
            # Older annual rows lost the official reference for composite events.
            old_days = {day for entry in previous.get("entries", ())
                        if entry.get("stock_id") == instrument.symbol and entry.get("market") == instrument.venue
                        and entry.get("title") in {"除權", "除權息"} and not entry.get("lineage")
                        and (day := _parse_date(entry.get("start_date"))) and start_date <= day <= end_date}
            if old_days:
                day = min(old_days)
                entries = fetch(date_from=day, date_to=day, timeout_seconds=timeout_seconds)
                raw = getattr(entries, "raw_receipt", None)
                if raw:
                    _write_refresh(updates={key: {"merge_entries": True,
                        **({"replace_ex_day": day.isoformat()} if raw.get("complete") else {}),
                        "entries": entries, "raw_receipts": [raw], "request_count": 1,
                        "coverage_start": day, "coverage_end": day}}, errors={}, attempted_at=attempted, path=cache_path)
                return {"status": "partial", "request_count": 1, "event_count": len(entries),
                        "reason": "OFFICIAL_EX_RIGHTS_REPORT_RECHECKED"}
            archive_key = instrument.venue.lower() + "_instrument_history"
            evidence = read_taiwan_instrument_event_evidence(instrument=instrument, available_at=attempted,
                                                             path=cache_path)
            covered, _ = _price_basis_window_coverage(evidence, start_date, end_date)
            missing_families = []
            for (venue, family), (_, earliest) in PRICE_REFERENCE_REPORTS.items():
                if venue != instrument.venue or family.startswith("etf_") != (instrument.instrument_type == "etf"):
                    continue
                first = max(earliest, start_date)
                if first <= end_date and family not in _price_basis_window_coverage(evidence, first, end_date)[0]:
                    missing_families.append((family, first))
            if end_date <= latest_completed_taiwan_session_date(attempted) and missing_families:
                family, first = missing_families[0]
                key = archive_key
                batch = fetch_price_reference_history(venue=instrument.venue, family=family, date_from=first,
                    date_to=end_date, timeout_seconds=timeout_seconds)
                _write_refresh(updates={key: {**batch, "merge_instrument_evidence": True}},
                               errors={}, attempted_at=attempted, path=cache_path)
                return {"status": "partial", "request_count": 1, "family": family,
                        "remaining_report_families": [name for name, _ in missing_families[1:]],
                        "event_count": len(batch["entries"]), "reason": "PRICE_BASIS_OTHER_EVENT_FAMILIES_NOT_COVERED"}
            if instrument.venue == "TWSE":
                basis_days = {e["start_date"] for e in evidence["events"] if e.get("adjustment_inputs")
                              and e.get("event_type") in {"capital_reduction", "price_basis_change"}
                              and start_date <= e["start_date"] <= end_date}
                resumed = {e["start_date"] for e in evidence["events"] if e.get("event_type") == "resume"
                           and e.get("announcement_number")}
                if basis_days - resumed:
                    return refresh_taiwan_instrument_event_history(instrument=instrument, start_date=start_date,
                        end_date=end_date, timeout_seconds=timeout_seconds, cache_path=cache_path)
                if end_date in basis_days & resumed and start_date < end_date:
                    from app.market.trading_calendar import previous_taiwan_trading_day
                    resumes = {e["announcement_number"] for e in evidence["events"] if e.get("event_type") == "resume"
                               and e["start_date"] == end_date and e.get("announcement_number")}
                    bridged = any(e.get("announcement_number") in resumes and e.get("status") == "suspended"
                                  and previous_taiwan_trading_day(e["start_date"], include_value=False) == start_date
                                  for e in evidence["events"])
                    if bridged and _covering_ex_dividend_report(instrument, start_date, end_date, attempted, cache_path) is None:
                        entries = fetch(date_from=start_date, date_to=end_date, timeout_seconds=timeout_seconds)
                        if getattr(entries, "raw_receipt", None):
                            _write_refresh(updates={key: {"merge_entries": True, "entries": entries,
                                "raw_receipts": [entries.raw_receipt], "request_count": 1,
                                "coverage_start": start_date, "coverage_end": end_date}}, errors={},
                                attempted_at=attempted, path=cache_path)
                        return {"status": "partial", "request_count": 1, "event_count": len(entries),
                                "reason": "EX_DIVIDEND_REFERENCE_WINDOW_RECHECKED"}
            return {"status": "partial", "request_count": 0, "checked_families": sorted(covered),
                    "reason": "PRICE_BASIS_OTHER_EVENT_FAMILIES_NOT_COVERED"}
        entries = fetch(date_from=start_date, date_to=end_date, timeout_seconds=timeout_seconds)
        _write_refresh(updates={key: {"merge_entries": True, "entries": entries,
            "raw_receipts": [entries.raw_receipt] if getattr(entries, "raw_receipt", None) else [],
            "request_count": 1, "coverage_start": start_date, "coverage_end": end_date}},
            errors={}, attempted_at=attempted, path=cache_path)
        return {"status": "partial", "event_count": len(entries),
            "reason": "PRICE_BASIS_OTHER_EVENT_FAMILIES_NOT_COVERED"}
    except Exception as error:
        logger.exception("Price-basis corporate-event acquisition failed symbol=%s", instrument.symbol)
        detail = {"provider": key, "market": instrument.venue, "stock_id": instrument.symbol,
                  "date_from": start_date.isoformat(), "date_to": end_date.isoformat(),
                  "window": f"{start_date.isoformat()}/{end_date.isoformat()}",
                  "stage": "price_basis_event_fetch", "exception_type": type(error).__name__,
                  "message": str(error) if isinstance(error, ValueError) else type(error).__name__}
        _write_refresh(updates={}, errors={key: type(error).__name__}, error_details={key: [detail]},
                       attempted_at=attempted, path=cache_path)
        return {"status": "unresolved", "reason": "CORPORATE_EVENT_ACQUISITION_FAILED", "error_type": type(error).__name__}


def read_taiwan_corporate_event_cache(
    *, path: Path | None = None
) -> dict[str, Any]:
    global _CACHE_STATE, _CACHE_PATH, _CACHE_MTIME_NS
    cache_path = _resolved_path(path)
    try:
        mtime_ns = cache_path.stat().st_mtime_ns
    except FileNotFoundError:
        mtime_ns = None
    except OSError:
        logger.warning("Could not stat Taiwan corporate-event cache path=%s.", cache_path)
        mtime_ns = None

    with _CACHE_LOCK:
        if (
            _CACHE_STATE is not None
            and _CACHE_PATH == cache_path
            and _CACHE_MTIME_NS == mtime_ns
        ):
            return _CACHE_STATE
        if mtime_ns is None:
            payload = _empty_cache()
        else:
            try:
                payload = _validated_cache(
                    json.loads(cache_path.read_text(encoding="utf-8"))
                )
            except (OSError, UnicodeError, json.JSONDecodeError):
                logger.warning(
                    "Could not read Taiwan corporate-event cache path=%s.",
                    cache_path,
                    exc_info=True,
                )
                payload = _empty_cache()
        _CACHE_STATE = payload
        _CACHE_PATH = cache_path
        _CACHE_MTIME_NS = mtime_ns
        return payload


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
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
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


def _write_refresh(
    *,
    updates: Mapping[str, dict[str, Any]],
    errors: Mapping[str, str],
    attempted_at: datetime,
    path: Path | None = None,
    error_details: Mapping[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    cache_path = _resolved_path(path)
    process_lock = ProcessFileLock(
        cache_path.with_suffix(f"{cache_path.suffix}.lock")
    )
    if not process_lock.acquire(timeout_seconds=5):
        raise TimeoutError(
            f"Timed out waiting for Taiwan corporate-event cache lock: {cache_path}"
        )
    try:
        with _CACHE_LOCK:
            invalidate_taiwan_corporate_event_cache()
            payload = read_taiwan_corporate_event_cache(path=cache_path)
            providers = dict(payload.get("providers") or {})
            attempted_text = attempted_at.astimezone(timezone.utc).isoformat()

            for provider_key, update in updates.items():
                config = PROVIDER_CONFIG[provider_key]
                if "replace_status_report" in update:
                    old = providers.get(provider_key) or {}
                    daily = update["replace_status_report"] == "daily"
                    report_day = update["report_day"]
                    if daily and any(r.get("report_day") == report_day and r["fetched_at"] > update["raw_receipts"][0]["fetched_at"]
                                     for r in old.get("raw_receipts", ())):
                        continue
                    if not daily and (old.get("report_day", "") > report_day or
                            (old.get("report_day") == report_day and (_parse_datetime(old.get("fetched_at")) or attempted_at) > attempted_at)):
                        continue
                    retained = [item for item in old.get("entries", []) if daily and item.get("report_day") != report_day]
                    ids = {item["lineage"]["raw_receipt_id"] for item in retained}
                    update = {**update, "report_day": max(report_day, old.get("report_day") or report_day),
                        "entries": [*retained, *update["entries"]], "raw_receipts": [
                        *(r for r in old.get("raw_receipts", []) if r["receipt_id"] in ids or
                          (daily and r.get("report_day") and r["report_day"] != report_day)), *update["raw_receipts"]]}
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
                    update = _merge_annual_event_results(providers.get(provider_key) or {}, update, attempted_text)
                if update.get("merge_instrument_evidence") or update.get("merge_entries"):
                    previous = providers.get(provider_key) or {}
                    update = dict(update)
                    if update.get("merge_entries"):
                        update = _merge_entry_coverage(previous, update, attempted_at=attempted_text)
                        if day := update.get("replace_ex_day"):
                            if (previous.get("annual_attempt_at", {}).get(day[:4], "") > attempted_text or
                                    any(r.get("complete") and r.get("date_from", "") <= day <= r.get("date_to", "")
                                        and r.get("fetched_at", "") > update["raw_receipts"][0]["fetched_at"]
                                        for r in previous.get("raw_receipts", ()))):
                                continue
                            previous = {**previous, "entries": [r for r in previous.get("entries", ())
                                        if r.get("start_date") != day]}
                    for field, identity in (("entries", "event_id"), ("raw_receipts", "receipt_id"),
                                            ("evidence_windows", "window_id")):
                        merged = {item[identity]: item for item in previous.get(field, [])}
                        merged.update({item[identity]: item for item in update.get(field, [])})
                        update[field] = list(merged.values())
                if provider_key.endswith("_ex_dividend_history"):
                    refs = {entry.get("lineage", {}).get("raw_receipt_id") for entry in update["entries"]}
                    reports = {r["receipt_id"]: r for r in [
                        *providers.get(provider_key, {}).get("raw_receipts", ()), *update.get("raw_receipts", ())]}
                    latest = {}
                    for report in reports.values():
                        scope = (report.get("date_from"), report.get("date_to"))
                        if report.get("fetched_at", "") >= latest.get(scope, {}).get("fetched_at", ""):
                            latest[scope] = report
                    refs.update(r["receipt_id"] for r in latest.values())
                    update["raw_receipts"] = [r for ref, r in reports.items() if ref in refs]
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
            _atomic_write(cache_path, written)
            invalidate_taiwan_corporate_event_cache()
            return read_taiwan_corporate_event_cache(path=cache_path)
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
) -> dict[str, Any]:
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
    if not force and not full_backfill and _history_refresh_is_recent(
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
            provider_years = [] if covers_window else [report_window[0]]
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

    _write_refresh(
        updates=updates,
        errors=errors,
        attempted_at=started_at,
        path=cache_path,
        error_details=error_details,
    )

    for provider_key, result in results.items():
        error = exceptions.get(provider_key)
        _record_event(
            db,
            provider_key=provider_key,
            status=str(result["status"]),
            message=(
                "Backfilled official Taiwan corporate-event history."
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
