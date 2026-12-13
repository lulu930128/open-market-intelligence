from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
from time import monotonic
from statistics import median
from math import isfinite
from typing import Any

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db.postgres_coordination import reserve_market_writes
from app.db.models import TaiwanMarketMinuteState, utc_now
from app.market.trading_calendar import (
    TAIWAN_TZ,
    previous_taiwan_trading_day,
    taiwan_market_session_phase,
)


SUPPORTED_MARKETS = {"TWSE", "TPEX"}
INDEX_ID_BY_MARKET = {"TWSE": "TAIEX", "TPEX": "TPEX"}
TAIWAN_SESSION_CLOSE = time(13, 30)
MARKET_MINUTE_CALCULATION_VERSION = "tw.market.minute_state.derived.v5"
VOLUME_COMPARISON_VERSION = "tw.market.volume_comparison.v1"


def _vendor_reported_trade_value(component: dict[str, Any]) -> bool:
    from app.market.tw_current_market_capabilities import current_source_binding, TW_CURRENT_INDEX_CAPABILITY_ID
    lineage = component.get("lineage") or {}
    binding = current_source_binding(provider=component.get("provider") or lineage.get("provider"),
        source=component.get("source") or lineage.get("source"), capability_id=TW_CURRENT_INDEX_CAPABILITY_ID)
    return bool(binding and binding.descriptor.authority.value == "vendor"
        and binding.trade_value_scope is not None
        and component.get("scope") == binding.trade_value_scope
        and component.get("trade_value_semantics") == binding.trade_value_semantics
        and component.get("trade_value_is_estimate") is False
        and component.get("official_flag") is False
        and component.get("currency") == component.get("trade_value_unit") == "TWD")


def _component_trade_value_authority(component: dict[str, Any]) -> str:
    if component.get("trade_value_is_estimate") is True:
        return "estimated"
    if component.get("trade_value_is_estimate") is False and component.get("official_flag") is True:
        return "official"
    return "vendor_reported" if _vendor_reported_trade_value(component) else "unavailable"


def _volume_comparison_identity(component: dict[str, Any]) -> dict[str, Any]:
    """Project comparison semantics, preserving the original scope and lineage.

    The MIS v2 registered universe and canonical breadth v1 describe the same
    active StockMaster ordinary-stock population (indices._market_breadth_universe_definition
    and providers.twse_mis_current_breadth._universe_definition). Exchange-wide
    full_market and official daily active-stock turnover are separate contracts.
    A label alone never establishes the MIS equivalence.
    """
    scope = component.get("scope")
    universe = f"raw:{scope}" if scope else None
    venue = component.get("market")
    source = component.get("source")
    mis_sources = {"twse_mis_live_breadth", "twse_mis_live_breadth_partial"}
    if venue == "TPEX":
        mis_sources |= {"twse_mis_tpex_live_breadth", "twse_mis_tpex_live_breadth_partial"}
    version = component.get("breadth_contract_version") or component.get("version")
    if (
        scope in {"registered_universe", "full_market_registered_stock_universe"}
        and source in mis_sources
        and version in {"tw.market.breadth.v2", "omi.market.breadth.v1"}
    ):
        universe = "mis_active_registered_ordinary_stocks"
    estimate = component.get("trade_value_is_estimate")
    return {
        "contract": VOLUME_COMPARISON_VERSION,
        "venue": venue,
        "universe_class": universe,
        "trade_value_semantic_class": component.get("trade_value_semantics"),
        "authority_class": _component_trade_value_authority(component),
        **({"provider": component.get("provider"), "source": source}
           if _vendor_reported_trade_value(component) else {}),
    }


def _row_comparison_identity(row: TaiwanMarketMinuteState) -> dict[str, Any]:
    evidence = _row_trade_value_evidence(row)
    return _volume_comparison_identity({**evidence,
        "market": row.market, "scope": evidence["scope"],
        "source": evidence["source"], "breadth_contract_version": evidence["breadth_contract_version"],
        "trade_value_semantics": row.trade_value_semantics,
        "trade_value_is_estimate": row.trade_value_is_estimate,
    })


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
        return parsed if isfinite(parsed) and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    parsed = _as_float(value)
    return int(parsed) if parsed is not None else None


def _trade_value_qualification(component: dict[str, Any]) -> dict[str, Any]:
    """Representativeness of a value, independent of numeric/lineage completeness.

    MIS's canonical reason partition counts actual-price directions separately
    from verified no-trade. Require the whole declared universe; a directional
    coverage ratio or a successful transport alone is not valuation evidence.
    """
    reasons: list[str] = []
    acquisition_complete = None
    price_coverage_ratio = None
    estimate = component.get("trade_value_is_estimate")
    if estimate is False:
        if component.get("official_flag") is not True and not _vendor_reported_trade_value(component):
            reasons.append("OFFICIAL_AUTHORITY_UNVERIFIED")
    elif estimate is True:
        if component.get("trade_value_semantics") != "estimated_latest_price_x_cumulative_volume_lots":
            reasons.append("ESTIMATE_SEMANTICS_UNVERIFIED")
        acquisition = component.get("acquisition_diagnostics")
        if not isinstance(acquisition, dict):
            reasons.append("ACQUISITION_EVIDENCE_MISSING")
        else:
            acquisition_complete = (
                acquisition.get("acquisition_complete") is True
                and type(acquisition.get("failed_batch_count")) is int
                and acquisition["failed_batch_count"] == 0
                and type(acquisition.get("skipped_batch_count")) is int
                and acquisition["skipped_batch_count"] == 0
                and acquisition.get("fallback_used") is False
                and not acquisition.get("batch_failures")
                and acquisition.get("latest_attempt_status") in (None, "complete")
            )
            if not acquisition_complete:
                reasons.append("ACQUISITION_INCOMPLETE")
        total = component.get("total_count")
        partition = component.get("coverage_reason_counts")
        required = ("advance", "decline", "unchanged", "valid_no_trade")
        if (
            type(total) is not int or total <= 0 or not isinstance(partition, dict)
            or not all(key in partition for key in required)
            or any(type(value) is not int or value < 0 for value in partition.values())
            or sum(partition.values()) != total
        ):
            reasons.append("PRICE_COVERAGE_EVIDENCE_MISSING")
        else:
            price_coverage_ratio = sum(partition[key] for key in required) / total
            if price_coverage_ratio != 1:
                reasons.append("PRICE_COVERAGE_INCOMPLETE")
            if isinstance(acquisition, dict) and (
                type(acquisition.get("received_count")) is not int
                or acquisition["received_count"] != total
            ):
                acquisition_complete = False
                reasons.append("ACQUISITION_COVERAGE_INCOMPLETE")
    else:
        reasons.append("TRADE_VALUE_AUTHORITY_UNVERIFIED")
    return {
        "status": "qualified" if not reasons else "best_effort",
        "decision_usable": not reasons,
        "acquisition_complete": acquisition_complete,
        "price_coverage_ratio": price_coverage_ratio,
        "reason_codes": reasons,
    }


def _combined_trade_value_qualification(components: list[dict[str, Any]]) -> dict[str, Any]:
    by_market = {item.get("market"): _trade_value_qualification(item) for item in components}
    reasons = [f"{market}:{reason}" for market, quality in by_market.items()
               for reason in quality["reason_codes"]]
    if set(by_market) != SUPPORTED_MARKETS or len(components) != len(SUPPORTED_MARKETS):
        reasons.append("MARKET_QUALIFICATION_EVIDENCE_MISSING")
    return {"status": "qualified" if not reasons else "best_effort",
            "decision_usable": not reasons, "reason_codes": reasons}


def _row_trade_value_evidence(row: TaiwanMarketMinuteState) -> dict[str, Any]:
    try:
        components = json.loads(row.component_sources_json or "[]")
        owner = next((item for item in components if item.get("owns_trade_value") is True), {})
        evidence = owner.get("trade_value_evidence")
    except (ValueError, TypeError, AttributeError):
        evidence = None
    # Legacy estimates have no proof of acquisition/price coverage. Do not
    # recover it from today's breadth or rewrite the historical minute.
    return {
        "scope": row.breadth_scope,
        "source": row.source,
        "breadth_contract_version": row.breadth_contract_version,
        **(evidence if isinstance(evidence, dict) else {}),
        "market": row.market,
        "trade_value_is_estimate": row.trade_value_is_estimate,
        "trade_value_semantics": row.trade_value_semantics,
        "official_flag": evidence.get("official_flag") if isinstance(evidence, dict) else row.official_flag,
    }


def _as_taiwan_datetime(value: Any, *, naive_is_local: bool = False) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=TAIWAN_TZ if naive_is_local else timezone.utc)
    return value.astimezone(TAIWAN_TZ)


def _as_trade_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _market_minute_component_lineage(
    *,
    item: dict[str, Any],
    breadth: dict[str, Any],
) -> list[dict[str, Any]]:
    current_core = (
        item.get("current_data_core")
        if isinstance(item.get("current_data_core"), dict)
        else {}
    )
    index_component = (
        current_core.get("index")
        if isinstance(current_core.get("index"), dict)
        else item.get("current_observation")
        if isinstance(item.get("current_observation"), dict)
        else item
    )
    breadth_component = (
        breadth if breadth.get("raw_result_id") or breadth.get("lineage") else current_core.get("breadth")
        if isinstance(current_core.get("breadth"), dict)
        else breadth
    )
    components = []
    for domain, component in (("index_snapshot", index_component),
                              ("market_trade_value", item.get("trade_value_observation")),
                              ("market_breadth", breadth_component)):
        if not isinstance(component, dict):
            continue
        lineage = component.get("lineage")
        lineage = lineage if isinstance(lineage, dict) else {}
        raw_result_id = lineage.get("raw_receipt_id") or component.get("raw_result_id")
        event_value = lineage.get("event_at") or component.get("as_of") or component.get("snapshot_as_of")
        event_at = _as_taiwan_datetime(event_value, naive_is_local=True)
        fetched_at = _as_taiwan_datetime(lineage.get("fetched_at"))
        components.append(
            {
                "domain": domain,
                "provider": lineage.get("provider") or component.get("provider"),
                "source": lineage.get("source") or component.get("source"),
                "raw_result_id": raw_result_id,
                "official": component.get("official") is True or component.get("official_flag") is True,
                "official_final": component.get("finalization") == "official_final",
                "facts_usable": (component.get("resolved_health") or {}).get("facts_usable"),
                "scope": component.get("scope") or (breadth.get("scope") if domain == "market_breadth" else None),
                "fetched_at": fetched_at.isoformat() if fetched_at else None,
                "event_at": event_at.isoformat() if event_at is not None else None,
            }
        )
    return components


def _validated_quality_status(
    *,
    raw_status: str,
    breadth: dict[str, Any],
) -> str:
    if raw_status != "ready":
        return raw_status
    numeric_counts = [
        _as_int(breadth.get(key))
        for key in (
            "advance_count",
            "decline_count",
            "unchanged_count",
            "total_count",
            "limit_up_count",
            "limit_down_count",
            "unknown_count",
            "missing_count",
        )
    ]
    if any(value is not None and value < 0 for value in numeric_counts):
        return "invalid_value"
    total_count = _as_int(breadth.get("total_count"))
    categorized_count = sum(
        _as_int(breadth.get(key)) or 0
        for key in ("advance_count", "decline_count", "unchanged_count", "unknown_count")
    )
    if total_count is not None and categorized_count > total_count:
        return "invalid_value"
    return "ready"


def _trade_value_quality_status(
    *,
    cumulative_trade_value: int | None,
    previous_trade_value: int | None,
    finalized: bool,
    is_estimate: bool,
) -> str:
    if cumulative_trade_value is None:
        return "missing"
    if cumulative_trade_value < 0:
        return "invalid_value"
    if (
        not finalized
        and previous_trade_value is not None
        and cumulative_trade_value < previous_trade_value
    ):
        return "invalid_value"
    return "estimated" if is_estimate else "ready"


def _eligible_session_trade_value(
    *,
    item: dict[str, Any],
    breadth: dict[str, Any],
    trade_date: date,
    finalized: bool,
    minute_at: datetime,
) -> dict[str, Any]:
    # Stale/preopen breadth must not veto an independently eligible index value.
    session_phase = taiwan_market_session_phase(minute_at)
    if session_phase in {"preopen", "preopen_pending"}:
        return {
            "value": None,
            "is_estimate": False,
            "semantics": None,
            "confidence": None,
            "source": None,
            "reason": "preopen_has_no_actual_session_trade_value",
        }

    # Select authority before considering sample estimates. Every candidate
    # must identify the same venue/date/minute through its own receipt lineage;
    # a newer breadth receipt cannot lend its clock to an older official value.
    components = {
        component["domain"]: component
        for component in _market_minute_component_lineage(item=item, breadth=breadth)
    }
    candidates = ((item.get("trade_value_observation") or {}, "market_trade_value", "market_trade_value"),
                  (item, "index_snapshot", "market_index_summary"),
                  (breadth, "market_breadth", "breadth"))
    # Compare only candidates that subsequently pass the identity/time checks.
    candidates = sorted(candidates, key=lambda candidate: (
        candidate[0].get("trade_value_is_estimate") is True,
        not (candidate[0].get("official_flag") is True or candidate[0].get("official") is True),
    ))
    for candidate, domain, source in candidates:
        value = _as_int(candidate.get("trade_value"))
        estimate = candidate.get("trade_value_is_estimate")
        official = candidate.get("official_flag") is True or candidate.get("official") is True
        component = components.get(domain, {})
        event_at = _as_taiwan_datetime(component.get("event_at"))
        candidate_date = _as_trade_date(candidate.get("trade_date") or candidate.get("time"))
        candidate_event = candidate.get("as_of") or candidate.get("snapshot_as_of")
        candidate_at = _as_taiwan_datetime(candidate_event, naive_is_local=True)
        if (
            value is None
            or component.get("facts_usable") is False
            or not (estimate is True or official and (estimate is None or estimate is False)
                    or _vendor_reported_trade_value(candidate))
            or candidate.get("market") != item.get("market")
            or candidate_date != trade_date
            or event_at is None or event_at.date() != trade_date
            or (domain != "market_trade_value" and event_at.replace(second=0, microsecond=0) != minute_at.replace(second=0, microsecond=0))
            or candidate_event is not None and (
                candidate_at is None
                or candidate_at.replace(second=0, microsecond=0) != event_at.replace(second=0, microsecond=0)
            )
            or not all(component.get(key) for key in ("provider", "source", "raw_result_id"))
        ):
            continue
        is_estimate = estimate is True
        return {
            "value": value,
            "is_estimate": is_estimate,
            "semantics": candidate.get("trade_value_semantics")
            or (
                "estimated_cumulative_trade_value"
                if is_estimate
                else "official_cumulative_trade_value"
            ),
            "confidence": candidate.get("trade_value_confidence")
            or ("medium" if is_estimate else "high"),
            "source": source,
            "reason": None,
        }

    return {
        "value": None,
        "is_estimate": False,
        "semantics": None,
        "confidence": None,
        "source": None,
        "reason": "current_session_trade_value_unavailable",
    }


def _minute_items(payload, now, skipped):
    """Keep each selected observation on its exchange clock, including late receipts."""
    for item in payload.get("indices") or ():
        if not isinstance(item, dict):
            skipped.append("invalid_index_item")
            continue
        item = dict(item)
        for key in ("breadth", "trade_value_observation", "current_data_core"):
            if not isinstance(item.get(key), dict):
                if item.get(key) is not None:
                    skipped.append(f"{item.get('index_id')}:{key}:malformed")
                item[key] = {}
        breadth, amount, core = (item[k] for k in ("breadth", "trade_value_observation", "current_data_core"))
        quote = core.get("index")
        if isinstance(quote, dict) and "close" in quote:
            # The headline Resolver may select a daily close or an intraday bar.
            # Only the Canonical index projection owns this receipt.
            change = _as_float(quote.get("change"))
            previous = _as_float(quote.get("previous_close"))
            item.update(close=quote["close"], change=change,
                        change_pct=100 * change / previous if previous and change is not None else None,
                        as_of=quote.get("as_of"), time=quote.get("trade_date"),
                        source=quote.get("source"), trade_value=None)

        selected = {c["domain"]: c for c in _market_minute_component_lineage(
            item=item, breadth=breadth)}
        fallback = _as_taiwan_datetime(payload.get("as_of"), naive_is_local=True) or _as_taiwan_datetime(now)
        groups = defaultdict(set)
        for domain, fields, available in (
            ("index_snapshot", item, item.get("close") is not None or item.get("trade_value") is not None and not amount),
            ("market_breadth", breadth, bool(breadth)),
            ("market_trade_value", amount, amount.get("trade_value") is not None),
        ):
            if not available:
                continue
            component = selected.get(domain, {})
            event = _as_taiwan_datetime(component.get("event_at"))
            declared = _as_taiwan_datetime(fields.get("as_of") or fields.get("snapshot_as_of"), naive_is_local=True)
            venue = fields.get("market")
            declared_date = _as_trade_date(fields.get("trade_date") or fields.get("time"))
            if (venue and venue != item.get("market") or declared_date and event and declared_date != event.date()
                    or event and declared and declared != event):
                skipped.append(f"{item.get('index_id')}:{domain}:component_identity_mismatch")
                continue
            clock = event or declared or fallback
            if clock and (declared_date is None or clock.date() == declared_date):
                groups[clock.replace(second=0, microsecond=0)].add(domain)
            else:
                skipped.append(f"{item.get('index_id')}:{domain}:missing_or_invalid_clock")
        for minute, domains in sorted(groups.items()):
            local = dict(item)
            local_core = dict(core)
            if "index_snapshot" not in domains:
                local.update(close=None, change=None, change_pct=None, trade_value=None, estimated_trade_value=None)
                local_core["index"] = {}
            if "market_breadth" not in domains:
                local.update(breadth={}, breadth_status={"status": "missing"})
                local_core["breadth"] = {}
            if "market_trade_value" not in domains:
                local.pop("trade_value_observation", None)
                if amount:
                    local["trade_value"] = None
            local["current_data_core"] = local_core
            yield minute, local


_QUOTE_FIELDS = ("index_value", "index_change", "index_change_pct", "quote_quality_status")
_BREADTH_FIELDS = (
    "breadth_status", "breadth_scope", "breadth_session_phase", "breadth_contract_version",
    "breadth_decision_usable", "breadth_is_provisional", "breadth_snapshot_as_of",
    "breadth_oldest_price_as_of", "breadth_newest_price_as_of", "advance_count",
    "decline_count", "unchanged_count", "total_count", "limit_up_count", "limit_down_count",
    "unknown_count", "missing_count", "source", "source_url", "source_category", "official_flag",
)
_AMOUNT_FIELDS = (
    "trade_value_quality_status", "cumulative_trade_value", "estimated_full_day_trade_value",
    "trade_value_semantics", "trade_value_confidence", "trade_value_is_estimate",
)


def _role_rank(role, row, component, minute):
    event = _as_taiwan_datetime(component.get("event_at"))
    aligned = event is not None and event.replace(second=0, microsecond=0) == minute
    traced = aligned and all(component.get(k) for k in ("provider", "source", "raw_result_id"))
    if role == "index_snapshot":
        available = row.index_value is not None
        qualified = row.quote_quality_status == "ready"
        authority = (int(component.get("official") is True),
                     sum(value is not None for value in (row.index_change, row.index_change_pct)))
    elif role == "market_breadth":
        available = row.total_count is not None or row.advance_count is not None
        qualified = row.breadth_status == "ready" and bool(row.breadth_scope)
        authority = (int(component.get("official_final") is True), int(bool(row.breadth_decision_usable)),
                     sum(getattr(row, k) is not None for k in ("advance_count", "decline_count", "unchanged_count", "total_count")))
    else:
        available = row.cumulative_trade_value is not None
        evidence = _row_trade_value_evidence(row)
        qualified = row.trade_value_quality_status in {"ready", "estimated"}
        authority = (_trade_value_qualification(evidence)["decision_usable"],
                     {"official": 3, "vendor_reported": 2, "estimated": 1}.get(_component_trade_value_authority(evidence), 0))
    return (available, bool(traced), qualified and component.get("facts_usable") is not False, authority)


def _component_for_role(parts, role):
    if role == "amount":
        return next((part for part in parts if part.get("owns_trade_value")), {})
    return next((part for part in parts if part.get("domain") == role and not part.get("amount_only")), {})


def _receipt_revision(component):
    tail = str(component.get("raw_result_id") or "").removeprefix("raw_fetch_result:")
    return int(tail) if tail.isdecimal() else -1


def _retention_reason(role, existing, old, incoming, new, minute):
    old_event = _as_taiwan_datetime(old.get("event_at"))
    if old_event and old_event.replace(second=0, microsecond=0) != minute:
        return None
    # v4 could attach the headline value to a different observation's receipt.
    # Rehydrate a matching receipt before comparing legacy completeness.
    legacy = existing.calculation_version != MARKET_MINUTE_CALCULATION_VERSION or old.get("legacy_unverified")
    if legacy and new.get("raw_result_id") and all(
        new.get(k) == old.get(k) for k in ("provider", "source", "event_at", "raw_result_id")
    ):
        return None
    if legacy and role != "amount":
        old = {**old, "facts_usable": False}
    previous = _role_rank(role, existing, old, minute)
    current = _role_rank(role, incoming, new, minute)
    old_scope = existing.breadth_scope if role == "market_breadth" else old.get("scope")
    new_scope = incoming.breadth_scope if role == "market_breadth" else new.get("scope")
    official_upgrade = new.get("official_final") is True and not old.get("official_final")
    if role == "amount":
        official_upgrade = (_component_trade_value_authority(_row_trade_value_evidence(incoming)) == "official"
                            and _component_trade_value_authority(_row_trade_value_evidence(existing)) != "official")
    if previous[0] and previous[1] and current[0] and old_scope and new_scope != old_scope and not official_upgrade:
        return "incomparable_scope"
    if current != previous:
        return "lower_quality" if current < previous else None
    if role == "amount" and current[0] and _row_comparison_identity(existing) != _row_comparison_identity(incoming):
        return "incomparable_scope"
    new_event, old_event = new.get("event_at") or "", old.get("event_at") or ""
    if new_event != old_event:
        return "older_event" if new_event < old_event else None
    if (new.get("provider"), new.get("source")) != (old.get("provider"), old.get("source")):
        return "different_source_at_same_event"
    if old.get("fetched_at") and new.get("fetched_at") and old["fetched_at"] != new["fetched_at"]:
        return "older_receipt" if new["fetched_at"] < old["fetched_at"] else None
    return "retained_revision" if _receipt_revision(new) <= _receipt_revision(old) else None


def _minute_quality(quote, breadth, amount, complete):
    statuses = {quote, breadth, amount}
    if statuses == {"ready"} and complete:
        return "ready"
    if amount in {"invalid_value", "out_of_order"}:
        return amount
    return "partial" if statuses & {"ready", "estimated", "partial"} else "missing"


def _merge_minute(existing, values, components, minute, finalized):
    incoming = TaiwanMarketMinuteState(**values)
    old_components = json.loads(existing.component_sources_json or "[]") if existing else []
    chosen = []
    reasons = []
    complete = True
    for role, fields in (("index_snapshot", _QUOTE_FIELDS), ("market_breadth", _BREADTH_FIELDS),
                         ("amount", _AMOUNT_FIELDS)):
        selected = _component_for_role(components, role)
        if existing:
            old = _component_for_role(old_components, role)
            reason = _retention_reason(role, existing, old, incoming, selected, minute)
            if reason:
                selected = old
                if existing.calculation_version != MARKET_MINUTE_CALCULATION_VERSION and role != "amount":
                    selected = {**old, "legacy_unverified": True, "facts_usable": False}
                values.update({key: getattr(existing, key) for key in fields})
                if selected.get("legacy_unverified"):
                    if role == "index_snapshot" and values["index_value"] is not None:
                        values["quote_quality_status"] = "partial"
                    if role == "market_breadth":
                        if values["breadth_status"] == "ready":
                            values["breadth_status"] = "partial"
                        values["breadth_decision_usable"] = False
                        values["official_flag"] = False
                reasons.append(f"{role}:{reason}")
        present = values[{"index_snapshot": "index_value", "market_breadth": "total_count",
                          "amount": "cumulative_trade_value"}[role]] is not None
        if role == "market_breadth":
            present = present or values["advance_count"] is not None
        if present:
            event = _as_taiwan_datetime(selected.get("event_at"))
            complete = complete and bool(event and event.replace(second=0, microsecond=0) == minute
                and all(selected.get(k) for k in ("provider", "source", "raw_result_id")))
            if selected:
                part = dict(selected)
                part.pop("amount_only", None)
                part.pop("trade_value_evidence", None)
                part["owns_trade_value"] = False
                if role == "amount":
                    match = next((p for p in chosen if p == part), None)
                    if match is None:
                        part["amount_only"] = True
                        chosen.append(part)
                    else:
                        part = match
                    part.update(owns_trade_value=True, trade_value_evidence=selected.get("trade_value_evidence", {}))
                else:
                    chosen.append(part)
    complete = bool(chosen) and complete
    usable = all(part.get("facts_usable") is not False for part in chosen)
    status = _minute_quality(values["quote_quality_status"], values["breadth_status"],
                             values["trade_value_quality_status"], complete and usable)
    events = [p["event_at"] for p in chosen if p.get("event_at")]
    clocks = [_as_taiwan_datetime(e) for e in events]
    ids = list(dict.fromkeys(str(p["raw_result_id"]) for p in chosen if p.get("raw_result_id")))
    def encode(items):
        return json.dumps(items, ensure_ascii=False, separators=(",", ":"), default=str)
    is_final = finalized or existing is not None and existing.session_status in {"final", "final_partial"}
    values.update(component_sources_json=encode(chosen), component_raw_result_ids_json=encode(ids),
                  component_event_times_json=encode(events), lineage_complete=complete, quality_status=status,
                  component_time_skew_seconds=int((max(clocks)-min(clocks)).total_seconds()) if clocks else None,
                  session_status=("final" if values["official_flag"] else "final_partial") if is_final else "provisional")
    return reasons


def _comparable_amount(row, prior):
    return (prior is not None and prior.cumulative_trade_value is not None
            and (origin := _row_trade_value_source_identity(row)) is not None
            and origin == _row_trade_value_source_identity(prior)
            and _row_comparison_identity(row) == _row_comparison_identity(prior))


def _amount_status_with_prior(row, prior, finalized):
    return _trade_value_quality_status(
        cumulative_trade_value=row.cumulative_trade_value,
        previous_trade_value=prior.cumulative_trade_value if _comparable_amount(row, prior) else None,
        finalized=finalized, is_estimate=row.trade_value_is_estimate,
    )


def _recheck_following_minute(db, series, row):
    # The immediate successor is the only row whose predecessor changed.
    following = series.filter(TaiwanMarketMinuteState.minute_at > row.minute_at).order_by(
        TaiwanMarketMinuteState.minute_at.asc()).first()
    if (following is None or following.calculation_version != MARKET_MINUTE_CALCULATION_VERSION
            or following.trade_value_quality_status not in {"estimated", "ready", "invalid_value"}):
        return
    status = _amount_status_with_prior(following, row, following.session_status != "provisional")
    if status != following.trade_value_quality_status:
        following.trade_value_quality_status = status
        following.quality_status = _minute_quality(
            following.quote_quality_status, following.breadth_status, status, following.lineage_complete)
        following.updated_at = utc_now()
        db.flush([following])


def replay_busy_minute_transaction(db, publish):
    """Retry the detached acquisition once after SQLite's normal busy wait."""
    try:
        return publish()
    except OperationalError as error:
        if (getattr(error.orig, "sqlite_errorcode", 0) or 0) & 255 not in {5, 6}:
            raise
        logging.getLogger(__name__).warning("Replaying minute transaction after SQLite writer contention: %s", error.orig)
        db.rollback()
        return publish()


def persist_taiwan_market_minute_state(db: Session, *, payload, finalized=False, now=None):
    """Publish a standalone acquisition after its canonical transaction."""
    def publish():
        result = stage_taiwan_market_minute_state(db, payload=payload, finalized=finalized, now=now)
        started = monotonic()
        db.commit()
        result["commit_ms"] = round((monotonic() - started) * 1000, 3)
        return result

    try:
        return replay_busy_minute_transaction(db, publish)
    except Exception:
        try:
            db.rollback()
        except Exception:
            logging.getLogger(__name__).exception("Could not roll back minute publication")
            db.close()
        raise


def stage_taiwan_market_minute_state(
    db: Session,
    *,
    payload: dict[str, Any],
    finalized: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    inserted_count = 0
    updated_count = 0
    skipped: list[str] = []
    persisted: list[dict[str, Any]] = []

    unchanged_count = 0
    projected = list(_minute_items(payload, now, skipped))
    started = monotonic()
    connection = db.connection()
    if connection.dialect.name == "sqlite":
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            # Upgrade a borrowed deferred transaction before reading precedence.
            connection.exec_driver_sql("UPDATE taiwan_market_minute_state SET id=id WHERE 0")
    elif connection.dialect.name == "postgresql":
        reserve_market_writes(db, ("tw-minute:" + str(item.get("market") or "").upper() for _, item in projected))
    admitted = monotonic()
    for minute_at, item in projected:
        market = str(item.get("market") or "").upper()
        index_id = str(item.get("index_id") or INDEX_ID_BY_MARKET.get(market) or "").upper()
        if INDEX_ID_BY_MARKET.get(market) != index_id:
            skipped.append(f"{market}:{index_id}:unsupported_identity")
            continue
        breadth = (
            item.get("breadth")
            if isinstance(item.get("breadth"), dict)
            else {}
        )
        trade_date = minute_at.date()
        breadth_status = (
            item.get("breadth_status")
            if isinstance(item.get("breadth_status"), dict)
            else {}
        )
        raw_quality_status = (
            str(breadth_status.get("status") or "unknown")
        )
        breadth_scope = str(breadth.get("scope") or "") or None
        breadth_session_phase = str(
            breadth.get("market_session") or "unknown"
        )
        breadth_contract_version = str(
            breadth.get("version") or "legacy_unverified"
        )
        breadth_decision_usable = bool(breadth.get("decision_usable"))
        breadth_is_provisional = bool(
            breadth.get("is_provisional")
            if breadth.get("is_provisional") is not None
            else not finalized
        )
        trade_value_contract = _eligible_session_trade_value(
            item=item,
            breadth=breadth,
            trade_date=trade_date,
            finalized=finalized,
            minute_at=minute_at,
        )
        cumulative_trade_value = trade_value_contract["value"]
        component_lineage = _market_minute_component_lineage(
            item=item,
            breadth=breadth,
        )
        value_domain = (
            "market_breadth" if trade_value_contract["source"] == "breadth"
            else "market_trade_value" if trade_value_contract["source"] == "market_trade_value"
            else "index_snapshot"
        )
        value_component = next(
            (component for component in component_lineage
             if component["domain"] == value_domain), {}
        )
        value_event_at = _as_taiwan_datetime(value_component.get("event_at"))
        if value_event_at is not None and cumulative_trade_value is not None:
            minute_at = value_event_at.replace(second=0, microsecond=0)
        series = db.query(TaiwanMarketMinuteState).filter_by(market=market, index_id=index_id, trade_date=trade_date)
        existing = db.query(TaiwanMarketMinuteState).filter_by(
            market=market, index_id=index_id, minute_at=minute_at).populate_existing().first()
        breadth_quality_status = _validated_quality_status(
            raw_status=raw_quality_status,
            breadth=breadth,
        )
        quote_component = next((c for c in component_lineage if c["domain"] == "index_snapshot"), {})
        quote_quality_status = ("missing" if _as_float(item.get("close")) is None else
                                "partial" if quote_component.get("facts_usable") is False else "ready")
        breadth_component = next((c for c in component_lineage if c["domain"] == "market_breadth"), {})
        if breadth_quality_status == "ready" and (
            breadth_component.get("facts_usable") is False or not breadth_scope or
            any(_as_int(breadth.get(k)) is None for k in ("advance_count", "decline_count", "unchanged_count", "total_count"))
        ):
            breadth_quality_status = "partial"
        trade_value_is_estimate = bool(trade_value_contract["is_estimate"])
        trade_value_quality_status = _trade_value_quality_status(
            cumulative_trade_value=cumulative_trade_value, previous_trade_value=None,
            finalized=finalized, is_estimate=trade_value_is_estimate,
        )
        for component in component_lineage:
            component["owns_trade_value"] = component["domain"] == value_domain and cumulative_trade_value is not None
            if component["owns_trade_value"]:
                value_evidence = (breadth if value_domain == "market_breadth" else
                    item.get("trade_value_observation") if value_domain == "market_trade_value" else item)
                component["trade_value_evidence"] = {
                    key: deepcopy(value_evidence.get(key))
                    for key in ("official_flag", "total_count", "acquisition_diagnostics", "coverage_reason_counts",
                                "provider", "source", "scope", "currency", "trade_value_unit", "lineage", "is_session_close")
                }
                component["trade_value_evidence"]["official_flag"] = (
                    value_evidence.get("official_flag") is True
                    or value_domain == "index_snapshot" and value_evidence.get("official") is True
                )
                if value_domain in {"index_snapshot", "market_trade_value"}:
                    component["trade_value_evidence"].update(
                        scope=value_evidence.get("scope") or "full_market",
                        source=component.get("source"),
                        breadth_contract_version=None,
                    )
        if cumulative_trade_value is not None and (
            value_event_at is None
            or value_event_at.date() != trade_date
            or taiwan_market_session_phase(value_event_at) not in {
                "regular", "closing_auction", "close_resolution", "post_close",
            }
            or value_event_at.replace(second=0, microsecond=0) != minute_at
        ):
            trade_value_quality_status = "component_time_mismatch"
        official_flag = (
            breadth_quality_status == "ready"
            and (breadth.get("official_flag") is True or breadth.get("finalization") == "official_final")
        )
        values = {
            "market": market,
            "index_id": index_id,
            "trade_date": trade_date,
            "minute_at": minute_at,
            "breadth_session_phase": breadth_session_phase,
            "breadth_contract_version": breadth_contract_version,
            "breadth_decision_usable": bool(
                breadth_decision_usable and breadth_quality_status == "ready" and breadth_component.get("raw_result_id")
            ),
            "breadth_is_provisional": breadth_is_provisional,
            "breadth_snapshot_as_of": _as_taiwan_datetime(
                breadth.get("snapshot_as_of") or breadth.get("as_of"),
                naive_is_local=True,
            ),
            "breadth_oldest_price_as_of": _as_taiwan_datetime(
                breadth.get("oldest_price_as_of"),
                naive_is_local=True,
            ),
            "breadth_newest_price_as_of": _as_taiwan_datetime(
                breadth.get("newest_price_as_of"),
                naive_is_local=True,
            ),
            "quote_quality_status": quote_quality_status,
            "breadth_status": breadth_quality_status,
            "breadth_scope": breadth_scope,
            "trade_value_quality_status": trade_value_quality_status,
            "index_value": _as_float(item.get("close")),
            "index_change": _as_float(item.get("change")),
            "index_change_pct": _as_float(item.get("change_pct")),
            "advance_count": _as_int(breadth.get("advance_count")),
            "decline_count": _as_int(breadth.get("decline_count")),
            "unchanged_count": _as_int(breadth.get("unchanged_count")),
            "total_count": _as_int(breadth.get("total_count")),
            "limit_up_count": _as_int(breadth.get("limit_up_count")),
            "limit_down_count": _as_int(breadth.get("limit_down_count")),
            "unknown_count": _as_int(breadth.get("unknown_count")),
            "missing_count": _as_int(breadth.get("missing_count")),
            "cumulative_trade_value": cumulative_trade_value,
            "estimated_full_day_trade_value": _as_int(item.get("estimated_trade_value")),
            "trade_value_semantics": trade_value_contract["semantics"],
            "trade_value_confidence": trade_value_contract["confidence"],
            "trade_value_is_estimate": trade_value_is_estimate,
            "source": str(breadth.get("source") or item.get("source") or "unknown"),
            "source_category": "official_public" if official_flag else "normalized_cache",
            "source_url": breadth.get("source_url") or item.get("source_url"),
            "official_flag": official_flag,
            "derived_flag": True,
            "component_sources_json": json.dumps(
                component_lineage,
                ensure_ascii=False,
                separators=(",", ":"), default=str,
            ),
            "calculation_version": MARKET_MINUTE_CALCULATION_VERSION,
            "updated_at": utc_now(),
        }
        if trade_value_quality_status in {"ready", "estimated"}:
            prior = series.filter(TaiwanMarketMinuteState.minute_at < minute_at).order_by(
                TaiwanMarketMinuteState.minute_at.desc()).first()
            values["trade_value_quality_status"] = _amount_status_with_prior(
                TaiwanMarketMinuteState(**values), prior, finalized)
        old_amount = None if existing is None else (
            existing.cumulative_trade_value, _row_comparison_identity(existing), _row_trade_value_source_identity(existing))
        compatible = existing if existing is not None and existing.trade_date == trade_date else None
        reasons = _merge_minute(compatible, values, component_lineage, minute_at, finalized)
        row = existing
        if row is None:
            row = TaiwanMarketMinuteState(**values)
            db.add(row)
            db.flush([row])
            inserted_count += 1
        else:
            changes = {}
            for key, value in values.items():
                if key == "updated_at":
                    continue
                saved = getattr(row, key)
                if isinstance(saved, datetime) and saved.tzinfo is None and isinstance(value, datetime):
                    value = value.replace(tzinfo=None)
                if value != saved:
                    changes[key] = value
            if changes:
                for key, value in changes.items():
                    setattr(row, key, value)
                row.updated_at = utc_now()
                db.flush([row])
                updated_count += 1
            else:
                unchanged_count += 1
        if existing is None or old_amount != (
            row.cumulative_trade_value, _row_comparison_identity(row), _row_trade_value_source_identity(row)
        ):
            _recheck_following_minute(db, series, row)
        persisted.append({
            **{key: getattr(row, key) for key in (
                "market", "index_id", "session_status", "breadth_session_phase", "breadth_contract_version",
                "breadth_decision_usable", "quote_quality_status", "breadth_status", "trade_value_quality_status",
                "quality_status", "component_time_skew_seconds", "calculation_version", "lineage_complete")},
            "trade_date": trade_date.isoformat(), "minute_at": minute_at.isoformat(),
            "component_raw_result_ids": json.loads(row.component_raw_result_ids_json),
            "retained": reasons,
        })

    return {
        "kind": "taiwan_market_minute_state_persist",
        "outcome": "no_eligible_evidence" if not persisted else "partial" if skipped else "published",
        "write_admission_ms": round((admitted - started) * 1000, 3),
        "stage_ms": round((monotonic() - admitted) * 1000, 3),
        "inserted_count": inserted_count,
        "updated_count": updated_count,
        "unchanged_count": unchanged_count,
        "skipped": skipped,
        "rows": persisted,
    }


def reconcile_taiwan_market_minutes(db: Session, *, trade_date: date, as_of: datetime) -> dict:
    """Rebuild one session from visible Canonical receipts; commit bounded batches."""
    from app.market.tw_current_market_platform import build_taiwan_market_minute_replay

    if trade_date > as_of.astimezone(TAIWAN_TZ).date():
        raise ValueError("Cannot replay a future Taiwan session")
    replay = build_taiwan_market_minute_replay(db, trade_date=trade_date, as_of=as_of)
    payload = replay.pop("payload")
    indices = payload["indices"]
    counts = dict(inserted_count=0, updated_count=0, unchanged_count=0)
    keys = set()
    skipped = []
    # Limit SQLite write-lock duration only. Every item is visited in this run.
    for start in range(0, len(indices), 32):
        result = persist_taiwan_market_minute_state(db, payload={**payload, "indices": indices[start:start+32]}, now=as_of)
        for name in counts:
            counts[name] += result[name]
        skipped.extend(result["skipped"])
        keys.update((row["market"], row["index_id"], _as_taiwan_datetime(row["minute_at"], naive_is_local=True))
                    for row in result["rows"])
    stored = {
        (row.market, row.index_id, _row_minute_at(row))
        for row in db.query(TaiwanMarketMinuteState).filter_by(
            trade_date=trade_date, calculation_version=MARKET_MINUTE_CALCULATION_VERSION).populate_existing()
        if minute_has_aligned_evidence(row)
    }
    if len(keys) != replay["minute_keys"]:
        raise RuntimeError(f"Expected {replay['minute_keys']} market minute keys, published {len(keys)}; {skipped[:5]}")
    if keys - stored:
        raise RuntimeError(f"Market minute replay readback missing {len(keys - stored)} keys")
    status = "partial" if skipped or replay["rejections"] or not keys else "success"
    verified_by_market = {market: sum(key[0] == market for key in keys) for market in sorted(SUPPORTED_MARKETS)}
    regular_keys = {market: sum(key[0] == market and time(9) <= key[2].time() <= TAIWAN_SESSION_CLOSE
                                for key in keys) for market in sorted(SUPPORTED_MARKETS)}
    return {**replay, **counts, "verified_keys": len(keys), "verified_by_market": verified_by_market,
            "verified_0900_to_1330": regular_keys, "skipped": skipped, "status": status,
            "trade_date": trade_date.isoformat()}


def _row_minute_at(row: TaiwanMarketMinuteState) -> datetime:
    return _as_taiwan_datetime(row.minute_at, naive_is_local=True) or datetime.combine(
        row.trade_date,
        time.min,
        tzinfo=TAIWAN_TZ,
    )


def minute_has_aligned_evidence(row: TaiwanMarketMinuteState) -> bool:
    try:
        parts = json.loads(row.component_sources_json or "[]")
    except (TypeError, ValueError):
        return False
    minute = _row_minute_at(row)
    return isinstance(parts, list) and any(
        isinstance(part, dict) and all(part.get(k) for k in ("source", "provider", "raw_result_id"))
        and (event := _as_taiwan_datetime(part.get("event_at"))) is not None
        and event.replace(second=0, microsecond=0) == minute
        for part in parts
    )


def _complete_minute_groups(
    rows: list[TaiwanMarketMinuteState],
) -> dict[datetime, dict[str, TaiwanMarketMinuteState]]:
    groups: dict[datetime, dict[str, TaiwanMarketMinuteState]] = defaultdict(dict)
    for row in rows:
        groups[_row_minute_at(row)][row.market] = row
    return groups


def _has_usable_trade_value(row: TaiwanMarketMinuteState) -> bool:
    status = str(row.trade_value_quality_status or "unknown").strip().lower()
    value = _as_int(row.cumulative_trade_value)
    if value is None or value < 0 or status not in {"ready", "estimated"}:
        return False
    # Historical v2 rows may already contain a stale component marked ready.
    # Validate persisted lineage on reads without rewriting historical data.
    try:
        components = json.loads(row.component_sources_json or "[]")
        domain = "market_breadth" if row.breadth_snapshot_as_of is not None else "index_snapshot"
        component = next((item for item in components if item.get("owns_trade_value") is True), None)
        if component is None:
            component = next((item for item in components if item.get("domain") == domain), {})
        if component.get("facts_usable") is False:
            return False
        # For a shared breadth + amount receipt, stored scope must agree.
        if component.get("domain") == "market_breadth" and not component.get("amount_only"):
            evidence_scope = (component.get("trade_value_evidence") or {}).get("scope")
            if evidence_scope and evidence_scope != row.breadth_scope:
                return False
        if not row.lineage_complete and not (
            component.get("owns_trade_value") is True and component.get("domain") in {"index_snapshot", "market_trade_value"}
        ):
            return False
        event_at = _as_taiwan_datetime(component.get("event_at"))
    except (ValueError, TypeError, AttributeError):
        return False
    return bool(
        event_at is not None
        and all(component.get(key) for key in ("provider", "source", "raw_result_id"))
        and row.trade_date == _row_minute_at(row).date()
        and event_at.replace(second=0, microsecond=0) == _row_minute_at(row)
        and taiwan_market_session_phase(event_at) in {
            "regular", "closing_auction", "close_resolution", "post_close",
        }
    )


def _row_trade_value_source_identity(row: TaiwanMarketMinuteState) -> tuple[str | None, ...] | None:
    """Compare origins across minutes; each endpoint keeps its own receipt ID."""
    try:
        components = json.loads(row.component_sources_json or "[]")
        domain = "market_breadth" if row.breadth_snapshot_as_of is not None else "index_snapshot"
        owner = next((item for item in components if item.get("owns_trade_value") is True), None)
        if owner is None:
            owner = next((item for item in components if item.get("domain") == domain), {})
        provider, source = owner.get("provider"), owner.get("source")
        if not provider or not source:
            return None
        if owner.get("domain") == "market_trade_value" and owner.get("owns_trade_value") is True:
            # A minute row also carries index/breadth. Their selected origins
            # can rotate without changing either adjacent cumulative endpoint.
            evidence = owner.get("trade_value_evidence") or {}
            if (not owner.get("scope") or evidence.get("scope") != owner["scope"]
                    or evidence.get("provider") != provider or evidence.get("source") != source):
                return None
            return (provider, source, owner["scope"])
        return (provider, source, row.source, row.breadth_scope)
    except (ValueError, TypeError, AttributeError):
        return None


def _combined_trade_value(rows_by_market: dict[str, TaiwanMarketMinuteState]) -> int | None:
    identities = [_row_comparison_identity(row) for row in rows_by_market.values()]
    if any(
        len({identity[axis] for identity in identities}) != 1
        or any(not identity[axis] for identity in identities)
        for axis in ("universe_class", "trade_value_semantic_class", "authority_class")
    ):
        return None
    if any(
        not _has_usable_trade_value(row)
        for market, row in rows_by_market.items()
        if market in SUPPORTED_MARKETS
    ):
        return None
    values = [
        row.cumulative_trade_value
        for market, row in rows_by_market.items()
        if market in SUPPORTED_MARKETS
    ]
    if len(values) < len(SUPPORTED_MARKETS) or any(value is None for value in values):
        return None
    return sum(int(value) for value in values if value is not None)


def _trade_value_authority_status(
    rows_by_market: dict[str, TaiwanMarketMinuteState],
) -> str:
    usable_rows = [
        row
        for market, row in rows_by_market.items()
        if market in SUPPORTED_MARKETS and _has_usable_trade_value(row)
    ]
    if not usable_rows:
        return "unavailable"
    authorities = {_component_trade_value_authority(_row_trade_value_evidence(row)) for row in usable_rows}
    return next(iter(authorities)) if len(authorities) == 1 else "mixed"


def _baseline_payload(
    current_value: int | None,
    values: list[int],
    days: int,
    *,
    dates: list[str] | None = None,
    authorities: list[str] | None = None,
    comparison_minute: str | None = None,
    comparison_trade_date: str | None = None,
    component_scope: dict[str, list[Any]] | None = None,
    comparison_identity: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    selected = values[-days:]
    selected_dates = (dates or [])[-len(selected) :] if selected else []
    selected_authorities = (
        (authorities or [])[-len(selected) :] if selected else []
    )
    sample_complete = len(selected) >= days
    baseline = int(median(selected)) if selected else None
    ratio = (
        current_value / baseline
        if sample_complete
        and current_value is not None
        and baseline not in {None, 0}
        and comparison_minute is not None and comparison_trade_date is not None
        and component_scope is not None and set(component_scope) == SUPPORTED_MARKETS
        and all(scope[0] and scope[1] and isinstance(scope[2], bool) for scope in component_scope.values())
        and comparison_identity is not None and set(comparison_identity) == SUPPORTED_MARKETS
        and all(all(identity.values()) for identity in comparison_identity.values())
        else None
    )
    authority_set = {value for value in selected_authorities if value}
    authority_status = (
        next(iter(authority_set))
        if len(authority_set) == 1
        else "mixed"
        if authority_set
        else "unavailable"
    )
    remaining_sessions = max(days - len(selected), 0)
    return {
        "status": "ready" if sample_complete else "warming_up",
        "readiness_status": "ready" if sample_complete else "warming_up",
        "requested_days": days,
        "required_sample_days": days,
        "sample_days": len(selected),
        # values are admitted only after per-session qualification in the reader.
        "qualified_sample_days": len(selected),
        "available_sample_days": len(selected),
        "remaining_sample_days": remaining_sessions,
        "expected_ready_after_sessions": remaining_sessions,
        "next_fill": None if sample_complete else "scheduler_accumulation",
        "backfill_status": (
            "not_required"
            if sample_complete
            else "replay_evidence_unverified"
        ),
        "sample_status": (
            "complete"
            if sample_complete
            else "provisional"
            if selected
            else "empty"
        ),
        "authority_status": authority_status,
        "samples": [
            {
                "trade_date": selected_dates[index]
                if index < len(selected_dates)
                else None,
                "cumulative_trade_value": value,
                "authority_status": (
                    selected_authorities[index]
                    if index < len(selected_authorities)
                    else "unavailable"
                ),
            }
            for index, value in enumerate(selected)
        ],
        "median_cumulative_trade_value": baseline,
        "comparison_minute": comparison_minute,
        "comparison_trade_date": comparison_trade_date,
        "component_scope": component_scope or {},
        "comparison_identity": comparison_identity or {},
        "pace_ratio": ratio,
        "decision_usable": ratio is not None,
        "pace_ratio_status": (
            "calculated"
            if ratio is not None
            else "insufficient_history"
            if not sample_complete
            else "current_or_baseline_unavailable"
        ),
    }


def _current_trade_value_lineage_usable(component: dict[str, Any]) -> bool:
    """Current projections must carry the selected canonical receipt and event."""
    lineage = component.get("lineage")
    if not isinstance(lineage, dict):
        return False
    if not all(lineage.get(key) for key in ("provider", "source", "raw_receipt_id", "content_hash")):
        return False
    event = _as_taiwan_datetime(lineage.get("event_at"))
    selected = _as_taiwan_datetime(component.get("as_of"))
    return bool(event and selected and event.replace(second=0, microsecond=0)
                == selected.replace(second=0, microsecond=0))


def _same_minute_replay_receipts(db: Session, minute: datetime, identities: dict, *, as_of: datetime) -> dict[str, int]:
    """Identify matching historical amount endpoints visible at the requested as-of."""
    from app.market.tw_current_market_platform import read_taiwan_market_minute_replay_amount

    receipts = {}
    for venue, index_id in INDEX_ID_BY_MARKET.items():
        item = read_taiwan_market_minute_replay_amount(db, index_id=index_id, minute=minute, as_of=as_of)
        event = _as_taiwan_datetime(item.get("as_of"))
        lineage = item.get("lineage") or {}
        ref = str(lineage.get("raw_receipt_id") or "")
        if (item.get("market") != venue or _as_trade_date(item.get("trade_date")) != minute.date()
                or event is None or event.replace(second=0, microsecond=0) != minute
                or not _current_trade_value_lineage_usable(item) or not ref.startswith("raw_fetch_result:")
                or not ref.removeprefix("raw_fetch_result:").isdigit()
                or _volume_comparison_identity(item) != identities.get(venue)
                or not _trade_value_qualification(item)["decision_usable"]):
            return {}
        receipts[venue] = int(ref.removeprefix("raw_fetch_result:"))
    return receipts


def _same_minute_delta_endpoint(selected: list[dict], stored: list[dict]) -> bool:
    """A minute row has a bucket clock; match its amount owner's actual observation."""
    by_venue = {item["market"]: item for item in stored}
    if set(by_venue) != SUPPORTED_MARKETS or {item["market"] for item in selected} != SUPPORTED_MARKETS:
        return False
    for item in selected:
        row = by_venue[item["market"]]
        lineage = item.get("lineage") or {}
        owner = row.get("lineage") or {}
        event = _as_taiwan_datetime(lineage.get("event_at"))
        bucket = _as_taiwan_datetime(row.get("as_of"))
        if (
            event is None or bucket is None or event.replace(second=0, microsecond=0) != bucket
            or event != _as_taiwan_datetime(owner.get("event_at"))
            or lineage.get("raw_receipt_id") not in (row.get("component_raw_result_ids") or [])
            or any(not owner.get(key) or lineage.get(key) != owner[key]
                   for key in ("raw_receipt_id", "content_hash", "provider", "source"))
            or item.get("cumulative_trade_value") != row.get("cumulative_trade_value")
            or _volume_comparison_identity(item) != _volume_comparison_identity(row)
        ):
            return False
    return True


def _can_retain_current_volume_state(state: dict[str, Any], *, requested_at: datetime) -> bool:
    """Retention is only for the current Taiwan trading date after open."""
    local_now = requested_at.astimezone(TAIWAN_TZ)
    return (_as_trade_date(state.get("trade_date")) == local_now.date()
            and taiwan_market_session_phase(local_now) in {
                "regular", "closing_auction", "close_resolution", "post_close",
            })


def _stale_qualified_volume_state(state: dict[str, Any], *, latest: dict[str, Any]) -> dict[str, Any]:
    """Retain one intact endpoint; never add a newer component to an old total."""
    retained = deepcopy(state)
    retained.update(
        trade_value_freshness="stale",
        latest_trade_value_attempt={key: deepcopy(latest.get(key)) for key in (
            "as_of", "trade_date", "current_cumulative_trade_value",
            "available_cumulative_trade_value", "included_markets", "missing_markets",
            "trade_value_complete", "trade_value_components", "markets",
        )},
        previous_minute_cumulative_trade_value=None, one_minute_trade_value_change=None,
    )
    reason = "Latest TWSE+TPEX minute is incomplete; retaining the original qualified snapshot as stale evidence."
    retained["warnings"] = list(dict.fromkeys([*retained.get("warnings", []), reason]))
    for key in ("previous_minute_cumulative_trade_value", "one_minute_trade_value_change"):
        retained.setdefault("field_status", {})[key] = {"status": "missing", "reason": reason}
    retained.setdefault("field_status", {})["current_cumulative_trade_value"] = {
        "status": "stale", "source": state.get("current_value_source") or "taiwan_market_minute_state",
        "reason": reason,
    }
    return retained


def compose_taiwan_market_volume_state(
    volume_state: dict[str, Any], *, breadth: dict[str, Any] | None,
    current_components: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """Read-only composition of canonical values and comparable baselines."""
    output = deepcopy(volume_state)
    has_current_selection = current_components is not None
    if has_current_selection:
        output["current_cumulative_trade_value"] = None
        output.pop("trade_value_freshness", None)
        output.pop("latest_trade_value_attempt", None)
        output["warnings"] = [warning for warning in output.get("warnings") or []
            if not warning.startswith("Latest TWSE+TPEX minute is incomplete;")]
    current = _as_int(output.get("current_cumulative_trade_value"))
    if current is not None and current < 0:
        current = None
    if current is None:
        markets = current_components if has_current_selection else (breadth or {}).get("markets") or {}
        components = []
        for market in ("TWSE", "TPEX"):
            item = markets.get(market) if isinstance(markets, dict) else None
            if not isinstance(item, dict):
                continue
            value = _as_int(item.get("trade_value"))
            if value is None or value < 0:
                continue
            event = _as_taiwan_datetime(item.get("as_of") or item.get("snapshot_as_of"))
            components.append({
                **item, "market": market, "cumulative_trade_value": value,
                "as_of": event.isoformat() if event else None,
                "comparison_minute": event.strftime("%H:%M") if event else None,
                "currency": item.get("currency", "TWD"), "trade_value_unit": item.get("trade_value_unit", "TWD"),
                # Missing authority is unknown, never implicitly official.
                "official_flag": item.get("official_flag") is True,
            })
        dates = {_as_trade_date(item.get("trade_date")) for item in components}
        minutes = {item["comparison_minute"] for item in components}
        scopes = {item.get("scope") for item in components}
        semantics = {item.get("trade_value_semantics") for item in components}
        estimates = {item.get("trade_value_is_estimate") for item in components
                     if isinstance(item.get("trade_value_is_estimate"), bool)}
        target_date = _as_trade_date(output.get("trade_date"))
        qualified = (
            len(components) == 2 and len(dates) == 1 and None not in dates
            and (target_date is None or next(iter(dates)) >= target_date)
            and len(minutes) == 1 and None not in minutes
            and len(semantics) == 1 and not semantics.intersection({None, "", "unavailable"})
            and len(estimates) == 1
            and len(scopes) == 1 and scopes <= {
                "full_market", "full_market_registered_stock_universe", "registered_universe",
                "active_ordinary_stock_universe",
                "venue_regular_market",
            }
            and all(
                _as_taiwan_datetime(item["as_of"]).date() in dates
                and taiwan_market_session_phase(_as_taiwan_datetime(item["as_of"])) in {"regular", "closing_auction", "close_resolution", "post_close"}
                and item.get("trade_value_semantics") not in {None, "", "unavailable"}
                and isinstance(item.get("trade_value_is_estimate"), bool)
                and item.get("currency") == "TWD" and item.get("trade_value_unit") == "TWD"
                and (item.get("trade_value_is_estimate") is True or item["official_flag"] or _vendor_reported_trade_value(item))
                and _current_trade_value_lineage_usable(item)
                for item in components
            )
        )
        available = sum(item["cumulative_trade_value"] for item in components) if components else None
        current = available if qualified else None
        output.update(
            current_cumulative_trade_value=current,
            available_cumulative_trade_value=available,
            trade_value_available=available is not None,
            trade_value_complete=qualified,
            trade_value_coverage_status="complete" if qualified else "partial" if components else "missing",
            included_markets=[item["market"] for item in components],
            missing_markets=[market for market in ("TWSE", "TPEX") if market not in {item["market"] for item in components}],
            trade_value_components=components,
        )
        authorities = {_component_trade_value_authority(item) for item in components}
        authority = next(iter(authorities)) if len(authorities) == 1 else "mixed" if authorities else "unavailable"
        selection_source = "canonical_market_trade_value" if has_current_selection else "canonical_market_breadth"
        if has_current_selection:
            selected_at = max((item["as_of"] for item in components if item["as_of"]), default=None)
            same_selection = qualified and _same_minute_delta_endpoint(components, output.get("markets") or [])
            output.update(markets=components, as_of=selected_at,
                trade_date=next(iter(dates)).isoformat() if len(dates) == 1 and None not in dates else None,
                comparison_minute=next(iter(minutes)) if len(minutes) == 1 else None,
                current_value_source=selection_source,
                official_cumulative_trade_value=None, estimated_cumulative_trade_value=None,
                vendor_reported_cumulative_trade_value=None, trade_value_estimate=None,
                trade_value_estimate_method="not_estimated",
                current_trade_value_semantics=next(iter(semantics)) if len(semantics) == 1 else "mixed",
                status="ready" if qualified else "partial")
            if not same_selection or not qualified:
                output["previous_minute_cumulative_trade_value"] = None
                output["one_minute_trade_value_change"] = None
                for key in ("previous_minute_cumulative_trade_value", "one_minute_trade_value_change"):
                    output.setdefault("field_status", {})[key] = {"status": "missing",
                        "reason": "Current component identity differs from the minute-state delta endpoint."}
        output["trade_value_authority_status"] = authority
        output["trade_value_status"] = f"{authority}_complete" if qualified else output["trade_value_coverage_status"]
        if qualified:
            prior_minute = output.get("as_of")
            output.update(
                current_value_source=selection_source,
                trade_date=next(iter(dates)).isoformat(),
                as_of=max(item["as_of"] for item in components),
                comparison_minute=next(iter(minutes)), markets=components,
                official_cumulative_trade_value=current if authority == "official" else None,
                vendor_reported_cumulative_trade_value=current if authority == "vendor_reported" else None,
                estimated_cumulative_trade_value=current if authority in {"estimated", "mixed"} else None,
                trade_value_estimate=current if authority in {"estimated", "mixed"} else None,
                trade_value_estimate_method="sum_market_estimates" if authority in {"estimated", "mixed"} else "not_estimated",
            )
            # An independently selected current value cannot reuse a delta's old endpoint.
            if prior_minute != output["as_of"]:
                for key in ("previous_minute_cumulative_trade_value", "one_minute_trade_value_change"):
                    output[key] = None
                    output.setdefault("field_status", {})[key] = {"status": "missing", "reason": "Current component selection differs from the minute-state delta endpoint."}
            output["warnings"] = [warning for warning in output.get("warnings") or [] if warning != "TWSE and TPEX cumulative trade value are not both available at the selected minute."]
        output.setdefault("field_status", {})["current_cumulative_trade_value"] = {
            "status": "available" if qualified else "missing",
            "source": selection_source if components else None,
            "reason": None if qualified else "TWSE and TPEX values require matching date, minute, scope, semantics, explicit authority and canonical lineage.",
        }
        if has_current_selection and not qualified:
            # Only retain an already-qualified same-day endpoint with the same
            # comparison identity. Older official/estimated history is not a
            # fallback for a newly selected vendor amount role.
            prior_value = _as_int(volume_state.get("current_cumulative_trade_value"))
            prior_date = _as_trade_date(volume_state.get("trade_date"))
            generated = _as_taiwan_datetime(volume_state.get("generated_at"))
            prior_components = volume_state.get("markets") or []
            prior_identity = {item["market"]: _volume_comparison_identity(item) for item in prior_components}
            prior_qualified = _combined_trade_value_qualification(prior_components)["decision_usable"]
            if (prior_value is not None and prior_value >= 0
                and volume_state.get("trade_value_complete") is True and prior_qualified
                and generated and _can_retain_current_volume_state(volume_state, requested_at=generated)
                and dates == {prior_date}
                and set(prior_identity) == SUPPORTED_MARKETS
                and all(_volume_comparison_identity(item) == prior_identity.get(item["market"])
                        for item in components)):
                return _qualify_volume_comparisons(_stale_qualified_volume_state(volume_state, latest=output))
    return _qualify_volume_comparisons(output)


def _qualify_volume_comparisons(output: dict[str, Any]) -> dict[str, Any]:
    """Gate current/history decisions without changing the selected numeric facts."""
    current = _as_int(output.get("current_cumulative_trade_value"))
    component_scope = {
        item["market"]: [item.get("scope"), item.get("trade_value_semantics"), item.get("trade_value_is_estimate")]
        for item in output.get("markets") or [] if isinstance(item, dict) and item.get("market")
    }
    comparison_identity = {
        item["market"]: _volume_comparison_identity(item)
        for item in output.get("markets") or [] if isinstance(item, dict) and item.get("market")
    }
    output["comparison_identity"] = comparison_identity
    qualification = _combined_trade_value_qualification(output.get("markets") or [])
    if output.get("trade_value_freshness") == "stale":
        qualification["decision_usable"] = False
        qualification["reason_codes"].append("CURRENT_VALUE_STALE")
    if current is None:
        qualification.update(status="best_effort", decision_usable=False)
        qualification["reason_codes"].append("CURRENT_VALUE_UNAVAILABLE")
    output["trade_value_qualification"] = qualification
    for item in output.get("markets") or []:
        item["trade_value_qualification"] = _trade_value_qualification(item)
    if current is not None and not qualification["decision_usable"]:
        output["trade_value_status"] = "stale" if output.get("trade_value_freshness") == "stale" else "best_effort"
    for days in (5, 20):
        key = f"same_time_baseline_{days}d"
        baseline = output.setdefault(key, {})
        if (
            output.get("current_value_source") in {"canonical_market_breadth", "canonical_market_trade_value"}
            and (
                baseline.get("comparison_minute") != output.get("comparison_minute")
                or baseline.get("comparison_trade_date") != output.get("trade_date")
            )
        ):
            # The newly selected current clock cannot inherit samples from the
            # old minute-state endpoint. Preserve the rejected context as
            # diagnostics; do not relabel those samples or read/write history.
            output.setdefault("baseline_diagnostics", {}).setdefault(
                "rejected_comparison_context", {}
            )[key] = {
                "comparison_minute": baseline.get("comparison_minute"),
                "comparison_trade_date": baseline.get("comparison_trade_date"),
                "sample_days": baseline.get("sample_days"),
                "reason": "current_comparison_context_changed",
            }
            baseline = _baseline_payload(
                current, [], days,
                comparison_minute=output.get("comparison_minute"),
                comparison_trade_date=output.get("trade_date"),
                component_scope=component_scope,
                comparison_identity=comparison_identity,
            )
            output[key] = baseline
            output["baseline_diagnostics"].pop("replay_checked_at", None)
            output["baseline_diagnostics"].pop("historical_acquisition", None)
            output["baseline_diagnostics"]["replay_candidates"] = []
            output["history_trade_dates"] = []
            output["baseline_readiness_status"] = "warming_up"
        median_value = _as_float(baseline.get("median_cumulative_trade_value"))
        sample_days = _as_int(baseline.get("sample_days")) or 0
        comparable = bool(
            current is not None and median_value is not None and median_value > 0
            and qualification["decision_usable"]
            and baseline.get("current_endpoint_status") != "incomplete_amount_bucket"
            and type(baseline.get("qualified_sample_days")) is int
            and baseline["qualified_sample_days"] == sample_days
            and sample_days >= days and baseline.get("sample_status") == "complete"
            and output.get("comparison_minute") is not None
            and baseline.get("comparison_minute") == output["comparison_minute"]
            and baseline.get("comparison_trade_date") == output.get("trade_date")
            and set(component_scope) == SUPPORTED_MARKETS
            and all(scope[0] and scope[1] and isinstance(scope[2], bool) for scope in component_scope.values())
            and baseline.get("comparison_identity") == comparison_identity
            and all(all(identity.values()) for identity in comparison_identity.values())
        )
        readiness = ("current_unqualified" if not qualification["decision_usable"] else
                     "ready" if comparable else "warming_up" if sample_days < days else "incomparable")
        remaining = max(days - sample_days, 0)
        baseline.update(status=readiness, readiness_status=readiness,
                        remaining_sample_days=remaining,
                        expected_ready_after_sessions=(remaining if readiness in {"ready", "warming_up"} else None),
                        next_fill=({"replay_available": "replay_cached_market_minute_state",
                                    "historical_acquisition_available": "fetch_historical_index_minute_turnover"
                                    }.get(baseline.get("backfill_status"), "scheduler_accumulation")
                                   if readiness == "warming_up" else None))
        baseline.update(
            pace_ratio=current / median_value if comparable else None,
            decision_usable=comparable,
            pace_ratio_status="calculated" if comparable else "insufficient_history" if sample_days < days else "incomparable_current_or_baseline",
            qualification_reason_codes=(
                qualification["reason_codes"]
                + (["CURRENT_MINUTE_ENDPOINT_UNVERIFIED"]
                   if baseline.get("current_endpoint_status") == "incomplete_amount_bucket" else [])
                + (["HISTORICAL_QUALIFICATION_EVIDENCE_MISSING"]
                   if baseline.get("qualified_sample_days") != sample_days
                   or type(baseline.get("qualified_sample_days")) is not int else [])
            ),
        )
    readiness_states = {output[f"same_time_baseline_{days}d"]["readiness_status"] for days in (5, 20)}
    output["baseline_readiness_status"] = next(
        (state for state in ("current_unqualified", "incomparable", "warming_up") if state in readiness_states), "ready")
    for days in (5, 20):
        output[f"expected_{days}d_ready_after_sessions"] = output[f"same_time_baseline_{days}d"]["expected_ready_after_sessions"]
    output["missing"] = []
    if not qualification["decision_usable"]:
        output["missing"].append("market_volume.qualified_current_trade_value")
    for days in (5, 20):
        baseline = output[f"same_time_baseline_{days}d"]
        if baseline["remaining_sample_days"]:
            output["missing"].append(f"market_volume.same_time_baseline_{days}d")
        elif baseline["readiness_status"] == "incomparable":
            output["missing"].append(f"market_volume.comparable_same_time_baseline_{days}d")
    suggestions = [output[f"same_time_baseline_{days}d"]["next_fill"] for days in (5, 20)]
    endpoint_missing = any(output[f"same_time_baseline_{days}d"].get("current_endpoint_status")
                           == "incomplete_amount_bucket" for days in (5, 20))
    output["next_fill"] = ("refresh_current_market_trade_value" if not qualification["decision_usable"] or endpoint_missing
                           else "replay_cached_market_minute_state" if "replay_cached_market_minute_state" in suggestions
                           else "fetch_historical_index_minute_turnover" if "fetch_historical_index_minute_turnover" in suggestions
                           else "scheduler_accumulation" if "scheduler_accumulation" in suggestions else None)
    has_current_evidence = current is not None or _as_int(output.get("available_cumulative_trade_value")) is not None
    if output.get("status") not in {"empty", "missing"} or has_current_evidence:
        output["status"] = "ready" if output["same_time_baseline_5d"]["decision_usable"] else "partial"
    return output


def _read_volume_baselines(db: Session, *, selected_minute: datetime, generated_at: datetime,
                           current_value: int | None, component_scope: dict, comparison_identity: dict,
                           raw_scopes: dict, lookback_days: int, check_receipts: bool,
                           replay_visible_at: datetime | None = None, completed_bucket: bool = False,
                           historical_visible_at: datetime | None = None, closed_prefix_only: bool = False) -> dict:
    latest_trade_date = selected_minute.date()
    # Compare the requested trading sessions, including dates without any rows.
    # Each comparison requires one bucket, never a full-day history scan.
    expected_days = []
    prior = latest_trade_date
    for _ in range(max(lookback_days, 20)):
        prior = previous_taiwan_trading_day(prior, include_value=False)
        expected_days.append(prior)
    expected_days.reverse()
    comparison_time = selected_minute.time()
    buckets = [datetime.combine(day, comparison_time) for day in expected_days]
    history_rows = () if closed_prefix_only else (
        db.query(TaiwanMarketMinuteState)
        .filter(TaiwanMarketMinuteState.trade_date.in_(expected_days))
        .filter(TaiwanMarketMinuteState.minute_at.in_(buckets))
        .filter(TaiwanMarketMinuteState.updated_at <= (replay_visible_at or generated_at).astimezone(timezone.utc))
        .order_by(
            TaiwanMarketMinuteState.trade_date.asc(),
            TaiwanMarketMinuteState.minute_at.asc(),
        )
        .all()
    )
    rows_by_date: dict[date, list[TaiwanMarketMinuteState]] = defaultdict(list)
    original_pairs: dict[date, dict[str, int]] = {}
    for row in history_rows:
        if replay_visible_at is not None and _as_taiwan_datetime(row.updated_at) > generated_at:
            # Rebuilt rows may become visible after the request only if the
            # amount owner is the canonical receipt that was visible at t0.
            if row.trade_date not in original_pairs:
                original_pairs[row.trade_date] = _same_minute_replay_receipts(
                    db, _row_minute_at(row), comparison_identity, as_of=generated_at)
            rid = original_pairs[row.trade_date].get(row.market)
            lineage = _row_trade_value_evidence(row).get("lineage") or {}
            if rid is None or lineage.get("raw_receipt_id") != f"raw_fetch_result:{rid}":
                continue
        rows_by_date[row.trade_date].append(row)
    historical_values: list[int] = []
    historical_dates: list[str] = []
    historical_authorities: list[str] = []
    baseline_diagnostics = {
        "prior_session_count": len(expected_days), "usable_sample_count": 0,
        "replay_candidates": [], "replay_checked_at": generated_at.isoformat(),
        "completed_amount_bucket": completed_bucket,
        "missing_comparison_minute": 0, "missing_market_component": 0,
        "scope_mismatch": 0, "unusable_value_or_lineage": 0,
        "unqualified_trade_value": 0,
        "trade_date_mismatch": 0,
        "raw_scope_mismatch": 0, "canonical_scope_mismatch": 0,
        "trade_value_semantic_mismatch": 0, "authority_mismatch": 0,
        "equivalent_scope_sample_count": 0, "sessions": [],
    }
    for trade_date_value in expected_days:
        session_rows = rows_by_date[trade_date_value]
        diagnostic = {"trade_date": trade_date_value.isoformat(), "usable": False, "exclusion_reasons": []}
        baseline_diagnostics["sessions"].append(diagnostic)
        if closed_prefix_only:
            diagnostic["exclusion_reasons"].append("completed_index_minute_prefix_required")
            continue
        if any(_row_minute_at(row).time() == comparison_time
               and row.trade_date != _row_minute_at(row).date() for row in session_rows):
            baseline_diagnostics["trade_date_mismatch"] += 1
            diagnostic["exclusion_reasons"].append("trade_date_mismatch")
            continue
        groups = _complete_minute_groups(session_rows)
        candidates = [minute_at for minute_at in groups if minute_at.time() == comparison_time]
        if not candidates:
            baseline_diagnostics["missing_comparison_minute"] += 1
            diagnostic["exclusion_reasons"].append("missing_comparison_minute")
            continue
        selected_history_rows = groups[max(candidates)]
        if any(row.trade_date != _row_minute_at(row).date() for row in selected_history_rows.values()):
            baseline_diagnostics["trade_date_mismatch"] += 1
            diagnostic["exclusion_reasons"].append("trade_date_mismatch")
            continue
        if not SUPPORTED_MARKETS.issubset(selected_history_rows):
            baseline_diagnostics["missing_market_component"] += 1
            diagnostic["exclusion_reasons"].append("missing_market_component")
            continue
        history_identity = {market: _row_comparison_identity(row) for market, row in selected_history_rows.items()}
        diagnostic["raw_component_scope"] = {
            market: [row.breadth_scope, row.trade_value_semantics, row.trade_value_is_estimate]
            for market, row in selected_history_rows.items()
        }
        diagnostic["comparison_identity"] = history_identity
        raw_mismatch = any(row.breadth_scope != raw_scopes[market]
                           for market, row in selected_history_rows.items() if market in raw_scopes)
        if raw_mismatch:
            baseline_diagnostics["raw_scope_mismatch"] += 1
        for reason, axis in (("canonical_scope_mismatch", "universe_class"),
                             ("trade_value_semantic_mismatch", "trade_value_semantic_class"),
                             ("authority_mismatch", "authority_class")):
            if any(not identity.get(axis) or identity.get(axis) != comparison_identity.get(market, {}).get(axis)
                   for market, identity in history_identity.items()):
                baseline_diagnostics[reason] += 1
                diagnostic["exclusion_reasons"].append(reason)
        if diagnostic["exclusion_reasons"]:
            # Compatibility aggregate: one session with any canonical scope,
            # semantic or authority mismatch. Axis counters may overlap.
            baseline_diagnostics["scope_mismatch"] += 1
        value = _combined_trade_value(selected_history_rows)
        if value is None:
            baseline_diagnostics["unusable_value_or_lineage"] += 1
            diagnostic["exclusion_reasons"].append("unusable_value_or_lineage")
        history_qualification = _combined_trade_value_qualification([
            _row_trade_value_evidence(row) for row in selected_history_rows.values()
        ])
        if not history_qualification["decision_usable"]:
            baseline_diagnostics["unqualified_trade_value"] += 1
            diagnostic["exclusion_reasons"].append("unqualified_trade_value")
            diagnostic["qualification_reason_codes"] = history_qualification["reason_codes"]
        if diagnostic["exclusion_reasons"]:
            continue
        diagnostic["usable"] = True
        if raw_mismatch:
            baseline_diagnostics["equivalent_scope_sample_count"] += 1
        historical_values.append(value)
        historical_dates.append(trade_date_value.isoformat())
        historical_authorities.append(_trade_value_authority_status(selected_history_rows))
    baseline_diagnostics["usable_sample_count"] = len(historical_values)
    same_role = (set(comparison_identity) == SUPPORTED_MARKETS and all(
        identity.get("authority_class") == "vendor_reported" for identity in comparison_identity.values()))
    missing_sessions = {date.fromisoformat(item["trade_date"]) for item in baseline_diagnostics["sessions"][-20:]
                        if not item["usable"]}
    history = {}
    needs_historical = []
    if same_role and missing_sessions:
        from app.market.tw_index_volume_history import history_acquisition_due, read_index_volume_history

        history = read_index_volume_history(db, days=missing_sessions, minute=comparison_time, visible_at=historical_visible_at or generated_at)
    for diagnostic in baseline_diagnostics["sessions"][-20:]:
        if diagnostic["usable"]:
            continue
        day = date.fromisoformat(diagnostic["trade_date"])
        if history:
            pair = {venue: observed.get(day, {}) for venue, observed in history.items()}
            if all(item.get("amount") is not None for item in pair.values()):
                historical_values.append(sum(item["amount"] for item in pair.values()))
                historical_dates.append(day.isoformat())
                historical_authorities.append("vendor_reported")
                diagnostic.update(usable=True, minute_state_exclusions=diagnostic["exclusion_reasons"],
                    exclusion_reasons=[], source="fugle_historical_index_minute_turnover",
                    amount_basis="sum_regular_market_minute_turnover_twd_through_completed_bucket",
                    historical_components=pair)
                continue
            diagnostic["historical_components"] = pair
        if not same_role or not check_receipts:
            diagnostic["replay_status"] = "replay_evidence_unverified"
            continue
        receipts = original_pairs.get(day)
        if closed_prefix_only:
            receipts = {}
        elif receipts is None:
            receipts = _same_minute_replay_receipts(db, datetime.combine(day, comparison_time, tzinfo=TAIWAN_TZ),
                                                   comparison_identity, as_of=generated_at)
        diagnostic["replay_status"] = "replay_available" if receipts else "no_matching_cached_receipt_pair"
        if receipts:
            baseline_diagnostics["replay_candidates"].append({
                "trade_date": day.isoformat(), "comparison_minute": selected_minute.strftime("%H:%M"),
                "component_raw_result_ids": receipts})
        elif history and day >= date(2023, 5, 23):
            missing_venues = [observed.get(day, {}) for observed in history.values()
                              if observed.get(day, {}).get("amount") is None]
            if any(history_acquisition_due(info, historical_visible_at or generated_at) for info in missing_venues):
                needs_historical.append(day.isoformat())
    if needs_historical:
        baseline_diagnostics["historical_acquisition"] = {"trade_dates": needs_historical,
            "comparison_minute": selected_minute.strftime("%H:%M"), "comparison_trade_date": latest_trade_date.isoformat(),
            "checked_at": generated_at.isoformat(), "required_external_calls": sum(
                any(history_acquisition_due(observed.get(date.fromisoformat(day), {}), historical_visible_at or generated_at)
                    for day in needs_historical)
                for observed in history.values())}
    baseline_diagnostics["usable_sample_count"] = len(historical_values)
    evidence_by_date = {item["trade_date"]: item for item in baseline_diagnostics["sessions"] if item["usable"]}
    baseline_diagnostics["reason"] = (
        "NO_PRIOR_SESSIONS" if not history_rows else
        "NO_COMPARABLE_SAMPLES" if not historical_values else
        "WARMING_UP" if len(historical_values) < 5 else "AVAILABLE"
    )
    def history_for_window(days: int) -> dict[str, Any]:
        window_start = expected_days[-days].isoformat()
        selected = sorted((day, value, authority) for day, value, authority in
                    zip(historical_dates, historical_values, historical_authorities) if day >= window_start)
        baseline = _baseline_payload(current_value, [value for _, value, _ in selected], days,
            dates=[day for day, _, _ in selected], authorities=[authority for _, _, authority in selected],
            comparison_minute=selected_minute.strftime("%H:%M"), comparison_trade_date=latest_trade_date.isoformat(),
            component_scope=component_scope, comparison_identity=comparison_identity)
        if len(selected) < days and same_role and check_receipts:
            baseline["backfill_status"] = ("replay_available" if any(
                item["trade_date"] >= window_start for item in baseline_diagnostics["replay_candidates"])
                else "historical_acquisition_available" if any(day >= window_start for day in needs_historical)
                else "no_matching_cached_receipt_pair")
        # Candle prefixes cover a full minute. A still-forming quote can
        # drive acquisition of past sessions without becoming comparable.
        needs_closed_endpoint = any(
            evidence_by_date[day].get("source") == "fugle_historical_index_minute_turnover"
            for day, _, _ in selected
        )
        if not completed_bucket and (needs_closed_endpoint or (same_role and comparison_time < TAIWAN_SESSION_CLOSE)):
            baseline.update(current_endpoint_status="incomplete_amount_bucket",
                            pace_ratio=None, decision_usable=False,
                            pace_ratio_status="current_minute_endpoint_unverified")
        for sample in baseline["samples"]:
            evidence = evidence_by_date[sample["trade_date"]]
            if evidence.get("historical_components"):
                sample.update(source=evidence["source"], amount_basis=evidence["amount_basis"],
                    component_raw_result_ids={v: item["raw_result_id"] for v,item in evidence["historical_components"].items()})
        return baseline

    return {
        "history_trade_dates": sorted(historical_dates), "available_sample_days": len(historical_dates),
        "same_time_baseline_5d": history_for_window(5), "same_time_baseline_20d": history_for_window(20),
        "baseline_diagnostics": baseline_diagnostics,
    }


def _index_amount_bucket_complete(db: Session, components: dict, *, visible_at: datetime) -> bool:
    """A confirmed close or independently matching end-of-minute amount for both venues."""
    from app.market.tw_index_volume_history import read_index_volume_history

    if set(components) != SUPPORTED_MARKETS:
        return False
    minutes = set()
    for component in components.values():
        event = _as_taiwan_datetime((component.get("lineage") or {}).get("event_at"))
        if event is None or not _vendor_reported_trade_value(component):
            return False
        minutes.add(event.replace(second=0, microsecond=0))
    if len(minutes) != 1:
        return False
    minute = minutes.pop()
    if minute.time() == TAIWAN_SESSION_CLOSE and all(item.get("is_session_close") is True for item in components.values()):
        return True
    history = read_index_volume_history(db, days={minute.date()}, minute=minute.time(), visible_at=visible_at)
    for venue,item in components.items():
        total = item.get("trade_value", item.get("cumulative_trade_value"))
        known = history[venue].get(minute.date(), {}).get("amount")
        if known is None or known != total:
            return False
    return True


def _empty_volume_state(generated_at: datetime) -> dict:
    return _qualify_volume_comparisons({
        "kind": "taiwan_market_volume_state",
        "generated_at": generated_at.isoformat(),
        "as_of": None,
        "trade_date": None,
        "status": "empty",
        "session_status": "unavailable",
        "currency": "TWD",
        "trade_value_unit": "TWD",
        "current_cumulative_trade_value": None,
        "available_cumulative_trade_value": None,
        "trade_value_available": False,
        "trade_value_complete": False,
        "trade_value_coverage_status": "missing",
        "trade_value_authority_status": "unavailable",
        "trade_value_status": "missing",
        "included_markets": [],
        "missing_markets": ["TWSE", "TPEX"],
        "trade_value_estimate": None,
        "trade_value_estimate_method": "not_estimated",
        "same_time_baseline_5d": _baseline_payload(None, [], 5),
        "same_time_baseline_20d": _baseline_payload(None, [], 20),
        "baseline_readiness_status": "warming_up",
        "available_sample_days": 0,
        "comparison_identity": {},
        "baseline_diagnostics": {
            "prior_session_count": 0, "usable_sample_count": 0, "reason": "NO_CURRENT_SESSION",
            "missing_comparison_minute": 0, "missing_market_component": 0,
            "scope_mismatch": 0, "raw_scope_mismatch": 0, "canonical_scope_mismatch": 0,
            "trade_value_semantic_mismatch": 0, "authority_mismatch": 0,
            "unusable_value_or_lineage": 0, "trade_date_mismatch": 0,
            "equivalent_scope_sample_count": 0, "sessions": [],
        },
        "expected_5d_ready_after_sessions": 5,
        "expected_20d_ready_after_sessions": 20,
        "next_fill": "scheduler_accumulation",
        "field_status": {
            "current_cumulative_trade_value": {
                "status": "missing",
                "reason": "No Taiwan market minute-state row is available.",
            },
            "previous_minute_cumulative_trade_value": {
                "status": "missing",
                "reason": "No prior complete minute is available.",
            },
            "one_minute_trade_value_change": {
                "status": "missing",
                "reason": "Current and previous complete minutes are required.",
            },
        },
        "markets": [],
        "warnings": [
            "No qualified current market value is available; a same-time readiness estimate cannot be established."
        ],
        "source_refs": [{"type": "table", "name": "taiwan_market_minute_state"}],
    })


def read_taiwan_market_volume_state(
    db: Session, *, lookback_days: int = 20, requested_at: datetime | None = None,
    replay_visible_at: datetime | None = None, requested_comparison_minute: str | None = None,
    historical_visible_at: datetime | None = None,
    current_components: dict[str, dict] | None = None, components_checked_at: datetime | None = None,
) -> dict[str, Any]:
    now = requested_at or datetime.now(timezone.utc)
    if historical_visible_at is not None and (requested_comparison_minute is None
            or historical_visible_at.utcoffset() is None or now.utcoffset() is None or historical_visible_at < now):
        raise ValueError("historical volume readback requires an original comparison minute and an aware read cutoff")
    state = _read_selected_volume_state(db, lookback_days=lookback_days, requested_at=now,
        replay_visible_at=replay_visible_at, historical_visible_at=historical_visible_at,
        shared_components=(current_components if components_checked_at == now else None))
    from app.market.tw_index_volume_history import read_intraday_index_amounts
    from app.market.tw_current_market_platform import project_taiwan_index_turnover

    rejected = {}
    amounts = read_intraday_index_amounts(db, now, rejected=rejected)
    if rejected:
        state["baseline_diagnostics"]["rejected_intraday_index_receipts"] = rejected
    if set(amounts) == SUPPORTED_MARKETS:
        minute = _as_taiwan_datetime(amounts["TWSE"].lineage.event_at)
        if requested_comparison_minute in (None, minute.strftime("%H:%M")):
            latest = {key: state.get(key) for key in (
                "as_of", "current_cumulative_trade_value", "trade_value_qualification",
                "trade_value_freshness", "trade_value_components", "latest_trade_value_attempt")}
            parts = {venue: project_taiwan_index_turnover(amount) for venue, amount in amounts.items()}
            composed = compose_taiwan_market_volume_state(state, breadth=None, current_components=parts)
            if (composed.get("trade_value_complete") and composed.get("trade_value_freshness") != "stale"
                    and composed.get("trade_date") == minute.date().isoformat()
                    and composed.get("comparison_minute") == minute.strftime("%H:%M")
                    and composed.get("current_cumulative_trade_value") == sum(v.value for v in amounts.values())):
                state = composed
                scopes = {v: [item["scope"], item["trade_value_semantics"], item["trade_value_is_estimate"]]
                          for v, item in parts.items()}
                state.update(_read_volume_baselines(db, selected_minute=minute, generated_at=now,
                    current_value=state["current_cumulative_trade_value"], component_scope=scopes,
                    comparison_identity=state["comparison_identity"], raw_scopes={v: s[0] for v,s in scopes.items()},
                    lookback_days=lookback_days, check_receipts=True, completed_bucket=True,
                    historical_visible_at=historical_visible_at, closed_prefix_only=True))
                state["latest_trade_value_attempt"] = latest
                state["as_of"] = (minute + timedelta(minutes=1)).isoformat()
                state["trade_value_freshness"] = "current"
                for days in (5, 20):
                    state[f"same_time_baseline_{days}d"]["comparison_endpoint"] = {
                        "basis": "sum_completed_index_candle_turnover_twd", "bucket_start": minute.isoformat(),
                        "bucket_end_exclusive": state["as_of"], "value": state["current_cumulative_trade_value"],
                        "components": parts, "latest_rejected_receipts": rejected,
                    }
                state = _qualify_volume_comparisons(state)
    if requested_comparison_minute is not None and (state.get("comparison_minute") != requested_comparison_minute
            or state.get("trade_date") != now.astimezone(TAIWAN_TZ).date().isoformat()):
        empty = _empty_volume_state(now)
        empty["baseline_diagnostics"].update(reason="REQUESTED_COMPARISON_MINUTE_UNAVAILABLE",
            requested_comparison_minute=requested_comparison_minute, observed_comparison_minute=state.get("comparison_minute"))
        return empty
    return state


def _read_selected_volume_state(
    db: Session, *, lookback_days: int = 20, requested_at: datetime | None = None,
    replay_visible_at: datetime | None = None, historical_visible_at: datetime | None = None,
    shared_components: dict[str, dict] | None = None,
) -> dict[str, Any]:
    from app.market.tw_current_market_platform import read_taiwan_current_index, project_taiwan_current_trade_value
    now = requested_at or datetime.now(timezone.utc)
    if replay_visible_at is not None and (replay_visible_at.utcoffset() is None or now.utcoffset() is None
                                         or replay_visible_at < now):
        raise ValueError("volume replay visibility must be an aware cutoff at or after the original request")
    components = {}
    for venue, index_id in INDEX_ID_BY_MARKET.items():
        item = (project_taiwan_current_trade_value(read_taiwan_current_index(
            db, index_id=index_id, requested_at=now, require_trade_value=True))
            if shared_components is None else shared_components.get(venue) or {})
        if item.get("trade_value") is not None:
            components[venue] = item
    component_minutes = {event.replace(second=0, microsecond=0) for item in components.values()
                         if (event := _as_taiwan_datetime(item.get("as_of")))}
    comparison_minute = (next(iter(component_minutes))
                         if len(component_minutes) == 1 and set(components) == SUPPORTED_MARKETS else None)
    persisted = _read_taiwan_market_minute_volume_state(db, lookback_days=lookback_days, requested_at=now,
                                                       comparison_minute=comparison_minute, replay_visible_at=replay_visible_at,
                                                       historical_visible_at=historical_visible_at)
    if not components:
        if (persisted.get("current_cumulative_trade_value") is not None
            and persisted.get("trade_value_authority_status") == "vendor_reported"):
            if not _can_retain_current_volume_state(persisted, requested_at=now):
                # An empty explicit selection means no current amount evidence.
                # Do not return yesterday's cumulative value under current keys.
                return compose_taiwan_market_volume_state(persisted, breadth=None, current_components={})
            return _qualify_volume_comparisons(_stale_qualified_volume_state(persisted, latest={
                "trade_date": now.astimezone(TAIWAN_TZ).date().isoformat(),
                "trade_value_complete": False, "included_markets": [],
                "missing_markets": sorted(SUPPORTED_MARKETS),
            }))
        return persisted
    output = compose_taiwan_market_volume_state(persisted, breadth=None, current_components=components)
    event = _as_taiwan_datetime(output.get("as_of"))
    diag = output.get("baseline_diagnostics") or {}
    bucket_complete = _index_amount_bucket_complete(db, components, visible_at=historical_visible_at or now)
    if (event and output.get("trade_value_complete") and (diag.get("rejected_comparison_context")
            or bucket_complete != bool(diag.get("completed_amount_bucket")))):
        scope = {market: [item.get("scope"), item.get("trade_value_semantics"), item.get("trade_value_is_estimate")]
                 for market, item in components.items()}
        output.update(_read_volume_baselines(db, selected_minute=event.replace(second=0, microsecond=0),
            generated_at=now, current_value=output["current_cumulative_trade_value"],
            component_scope=scope, comparison_identity=output["comparison_identity"],
            raw_scopes={market: item["scope"] for market, item in components.items()},
            lookback_days=lookback_days, check_receipts=True, replay_visible_at=replay_visible_at,
            completed_bucket=bucket_complete, historical_visible_at=historical_visible_at))
        return _qualify_volume_comparisons(output)
    return output


def _read_taiwan_market_minute_volume_state(
    db: Session,
    *,
    lookback_days: int = 20,
    requested_at: datetime | None = None,
    comparison_minute: datetime | None = None,
    replay_visible_at: datetime | None = None, historical_visible_at: datetime | None = None,
) -> dict[str, Any]:
    generated_at = requested_at or datetime.now(timezone.utc)
    cutoff = generated_at.astimezone(TAIWAN_TZ)
    latest_trade_date = db.query(TaiwanMarketMinuteState.trade_date).filter(
        TaiwanMarketMinuteState.trade_date <= cutoff.date(),
        TaiwanMarketMinuteState.minute_at <= cutoff,
        TaiwanMarketMinuteState.updated_at <= generated_at.astimezone(timezone.utc)).order_by(
        TaiwanMarketMinuteState.trade_date.desc()
    ).limit(1).scalar()
    if latest_trade_date is None:
        return _empty_volume_state(generated_at)

    current_rows = (
        db.query(TaiwanMarketMinuteState)
        .filter(TaiwanMarketMinuteState.trade_date == latest_trade_date)
        .filter(TaiwanMarketMinuteState.minute_at <= cutoff)
        .filter(TaiwanMarketMinuteState.updated_at <= generated_at.astimezone(timezone.utc))
        .order_by(TaiwanMarketMinuteState.minute_at.asc())
        .all()
    )
    current_groups = _complete_minute_groups(current_rows)
    complete_current = [
        minute_at
        for minute_at, rows_by_market in current_groups.items()
        if (_combined_trade_value(rows_by_market) is not None
            and _trade_value_authority_status(rows_by_market) == "vendor_reported"
            and _combined_trade_value_qualification([
                _row_trade_value_evidence(row) for row in rows_by_market.values()
            ])["decision_usable"])
    ]
    latest_minute = max(current_groups)
    selected_minute = latest_minute
    if _combined_trade_value(current_groups[latest_minute]) is None and complete_current:
        selected_minute = max(complete_current)
    selected_rows = current_groups[selected_minute]
    current_value = _combined_trade_value(selected_rows)
    available_markets = [
        market
        for market in ("TWSE", "TPEX")
        if market in selected_rows
        and _has_usable_trade_value(selected_rows[market])
    ]
    missing_markets = [
        market for market in ("TWSE", "TPEX") if market not in available_markets
    ]
    available_current_value = (
        sum(
            int(selected_rows[market].cumulative_trade_value or 0)
            for market in available_markets
        )
        if available_markets
        else None
    )
    trade_value_uses_estimate = any(
        bool(selected_rows[market].trade_value_is_estimate)
        for market in available_markets
    )
    official_current_value = (
        current_value
        if current_value is not None and _trade_value_authority_status(selected_rows) == "official"
        else None
    )
    estimated_current_value = (
        current_value
        if current_value is not None and trade_value_uses_estimate
        else None
    )

    previous_minute = selected_minute - timedelta(minutes=1)
    previous_rows = current_groups.get(previous_minute, {})
    comparable = SUPPORTED_MARKETS.issubset(selected_rows) and SUPPORTED_MARKETS.issubset(previous_rows)
    if comparable:
        comparable = all(
            _comparable_amount(selected_rows[market], previous_rows[market])
            and selected_rows[market].cumulative_trade_value is not None
            and previous_rows[market].cumulative_trade_value is not None
            and selected_rows[market].cumulative_trade_value >= previous_rows[market].cumulative_trade_value
            for market in SUPPORTED_MARKETS
        )
    previous_value = (
        _combined_trade_value(previous_rows)
        if comparable
        else None
    )
    # Numeric completeness does not establish representativeness. Qualify
    # each endpoint from its own persisted evidence, never today's coverage.
    current_qualification = _combined_trade_value_qualification([
        _row_trade_value_evidence(row) for row in selected_rows.values()
    ])
    previous_qualification = _combined_trade_value_qualification([
        _row_trade_value_evidence(row) for row in previous_rows.values()
    ])
    delta_qualified = (
        current_qualification["decision_usable"]
        and previous_qualification["decision_usable"]
    )
    one_minute_change = (
        current_value - previous_value
        if current_value is not None and previous_value is not None
        and delta_qualified
        else None
    )

    component_scope = {
        market: [row.breadth_scope, row.trade_value_semantics, row.trade_value_is_estimate]
        for market, row in selected_rows.items()
    }
    comparison_identity = {market: _row_comparison_identity(row) for market, row in selected_rows.items()}
    baselines = _read_volume_baselines(db, selected_minute=selected_minute, generated_at=generated_at,
        current_value=current_value, component_scope=component_scope, comparison_identity=comparison_identity,
        raw_scopes={m: r.breadth_scope for m, r in selected_rows.items()}, lookback_days=lookback_days,
        check_receipts=comparison_minute is None or comparison_minute == selected_minute,
        replay_visible_at=replay_visible_at, completed_bucket=_index_amount_bucket_complete(db, {
            m: {**_row_trade_value_evidence(row), "cumulative_trade_value": row.cumulative_trade_value}
            for m, row in selected_rows.items()}, visible_at=historical_visible_at or generated_at),
        historical_visible_at=historical_visible_at)
    sample_days = baselines["available_sample_days"]

    market_payloads = []
    for market in ("TWSE", "TPEX"):
        row = selected_rows.get(market)
        if row is None:
            continue
        value_evidence = _row_trade_value_evidence(row)
        market_payloads.append(
            {
                **value_evidence,
                "market": market,
                "index_id": row.index_id,
                "scope": value_evidence["scope"],
                "breadth_contract_version": value_evidence["breadth_contract_version"],
                "comparison_identity": comparison_identity[market],
                "trade_date": row.trade_date.isoformat(),
                "as_of": _row_minute_at(row).isoformat(),
                "currency": "TWD",
                "trade_value_unit": "TWD",
                "cumulative_trade_value": row.cumulative_trade_value,
                "estimated_full_day_trade_value": row.estimated_full_day_trade_value,
                "advance_count": row.advance_count,
                "decline_count": row.decline_count,
                "unchanged_count": row.unchanged_count,
                "total_count": row.total_count,
                "session_status": row.session_status,
                "quote_quality_status": row.quote_quality_status,
                "breadth_quality_status": row.breadth_status,
                "trade_value_quality_status": row.trade_value_quality_status,
                "quality_status": row.quality_status,
                "trade_value_semantics": row.trade_value_semantics,
                "trade_value_confidence": row.trade_value_confidence,
                "trade_value_is_estimate": row.trade_value_is_estimate,
                "source": value_evidence["source"],
                "source_category": row.source_category,
                "official_flag": value_evidence["official_flag"],
                "derived_flag": row.derived_flag,
                "component_raw_result_ids": (
                    json.loads(row.component_raw_result_ids_json)
                    if row.component_raw_result_ids_json
                    else []
                ),
                "component_time_skew_seconds": row.component_time_skew_seconds,
                "calculation_version": row.calculation_version,
                "lineage_complete": bool(row.lineage_complete),
            }
        )
    warnings: list[str] = []
    if current_value is None:
        warnings.append("TWSE and TPEX cumulative trade value are not both available at the selected minute.")
        if any(
            not bool(row.lineage_complete) for row in selected_rows.values()
        ):
            warnings.append(
                "One or more derived minute-state components lack canonical raw lineage."
            )
    elif trade_value_uses_estimate:
        warnings.append(
            "Combined cumulative trade value includes provider-derived estimates; "
            "inspect market-level semantics before using it as an official value."
        )
    session_statuses = {row.session_status for row in selected_rows.values()}
    session_status = "final" if session_statuses == {"final"} else "provisional"
    trade_value_coverage_status = (
        "complete"
        if current_value is not None
        else "partial"
        if available_current_value is not None
        else "missing"
    )
    trade_value_authority_status = _trade_value_authority_status(selected_rows)
    trade_value_status = (
        f"{trade_value_authority_status}_complete"
        if trade_value_coverage_status == "complete"
        else trade_value_coverage_status
    )
    baseline_readiness_status = (
        "ready" if sample_days >= 20 else "warming_up"
    )
    field_status = {
        "current_cumulative_trade_value": {
            "status": "available" if current_value is not None else "missing",
            "source": "taiwan_market_minute_state" if current_value is not None else None,
            "reason": (
                None
                if current_value is not None
                else "TWSE and TPEX same-minute trade values are not both usable."
            ),
        },
        "previous_minute_cumulative_trade_value": {
            "status": "available" if previous_value is not None else "missing",
            "source": "taiwan_market_minute_state" if previous_value is not None else None,
            "reason": (
                None
                if previous_value is not None
                else "The adjacent previous TWSE+TPEX minute is missing, invalid, or not comparable."
            ),
        },
        "one_minute_trade_value_change": {
            "status": "available" if one_minute_change is not None else "missing",
            "source": "derived_from_complete_minutes"
            if one_minute_change is not None
            else None,
            "reason": (
                None
                if one_minute_change is not None
                else "Current and previous adjacent, comparable TWSE+TPEX minutes must both be qualified. "
                + "; ".join(
                    f"{endpoint}:{reason}"
                    for endpoint, quality in (("current", current_qualification), ("previous", previous_qualification))
                    for reason in quality["reason_codes"]
                )
            ),
        },
    }
    output = {
        "kind": "taiwan_market_volume_state",
        "generated_at": generated_at.isoformat(),
        "as_of": selected_minute.isoformat(),
        "trade_date": latest_trade_date.isoformat(),
        "status": "ready" if sample_days >= 5 and current_value is not None else "partial",
        "session_status": session_status,
        "currency": "TWD",
        "trade_value_unit": "TWD",
        "comparison_minute": selected_minute.strftime("%H:%M"),
        "calculation_basis": "TWSE+TPEX cumulative trade value compared with prior sessions at the same minute and component scope",
        "current_cumulative_trade_value": current_value,
        "current_value_source": "taiwan_market_minute_state",
        "official_cumulative_trade_value": official_current_value,
        "vendor_reported_cumulative_trade_value": (
            current_value if trade_value_authority_status == "vendor_reported" else None
        ),
        "estimated_cumulative_trade_value": estimated_current_value,
        "current_trade_value_semantics": (
            "best_available_combined_includes_estimate"
            if trade_value_uses_estimate
            else "official_combined_cumulative_trade_value"
            if official_current_value is not None
            else "vendor_reported_combined_cumulative_trade_value"
            if current_value is not None and _trade_value_authority_status(selected_rows) == "vendor_reported"
            else "unavailable"
        ),
        "available_cumulative_trade_value": available_current_value,
        "trade_value_available": available_current_value is not None,
        "trade_value_complete": current_value is not None,
        "trade_value_coverage_status": trade_value_coverage_status,
        "trade_value_authority_status": trade_value_authority_status,
        "trade_value_status": trade_value_status,
        "included_markets": available_markets,
        "missing_markets": missing_markets,
        "trade_value_estimate": estimated_current_value,
        "trade_value_estimate_method": (
            "sum_market_estimates"
            if estimated_current_value is not None
            else "not_estimated"
        ),
        "trade_value_estimate_confidence": (
            "medium" if estimated_current_value is not None else None
        ),
        "previous_minute_cumulative_trade_value": previous_value,
        "one_minute_trade_value_change": one_minute_change,
        "field_status": field_status,
        **baselines,
        "baseline_readiness_status": baseline_readiness_status,
        "comparison_identity": comparison_identity,
        "expected_5d_ready_after_sessions": max(5 - sample_days, 0),
        "expected_20d_ready_after_sessions": max(20 - sample_days, 0),
        "next_fill": (
            None if baseline_readiness_status == "ready" else "scheduler_accumulation"
        ),
        "markets": market_payloads,
        "warnings": warnings,
        "source_refs": [{"type": "table", "name": "taiwan_market_minute_state"}],
        "limitations": [
            "Up/down-side trade-value split requires full-market per-stock realtime state and is not inferred here."
        ],
    }
    if selected_minute != latest_minute:
        latest_rows = current_groups[latest_minute]
        output = _stale_qualified_volume_state(output, latest={
            "as_of": latest_minute.isoformat(), "trade_date": latest_trade_date.isoformat(),
            "current_cumulative_trade_value": None, "trade_value_complete": False,
            "included_markets": [market for market, row in latest_rows.items() if _has_usable_trade_value(row)],
            "missing_markets": [market for market in ("TWSE", "TPEX")
                                if market not in latest_rows or not _has_usable_trade_value(latest_rows[market])],
            "markets": [{**_row_trade_value_evidence(row), "market": market,
                         "as_of": _row_minute_at(row).isoformat(),
                         "cumulative_trade_value": row.cumulative_trade_value,
                         "component_raw_result_ids": json.loads(row.component_raw_result_ids_json or "[]")}
                        for market, row in latest_rows.items()],
        })
    return _qualify_volume_comparisons(output)


__all__ = [
    "MARKET_MINUTE_CALCULATION_VERSION",
    "persist_taiwan_market_minute_state",
    "read_taiwan_market_volume_state",
]
