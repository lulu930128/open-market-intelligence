"""Project resolved US quote evidence, source status and capability expectations."""
from __future__ import annotations

from datetime import datetime, timezone

from app.market.calendar_status import build_us_calendar_status
from app.market_data.contracts import (
    EvidenceFreshness,
    InstrumentType,
    TradeObservationState,
)
from app.us_market.temporal_expectedness import (
    US_INTRADAY_DELAYED_AFTER_SECONDS,
    US_INTRADAY_STALE_AFTER_SECONDS,
    USCapabilityAvailability,
    USCapabilitySessionScope,
    USTradeRecency,
    build_us_capability_expectation,
    evaluate_us_selected_evidence_temporal,
)


def _parse_us_evidence_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif value:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _build_us_resolved_source_status(
    *,
    provider: str | None,
    source: str | None,
    resolved_status: str | None,
    selected_event_at: object,
    selected_fetched_at: object = None,
    trade_state: str | None = None,
    provider_snapshot_controls_freshness: bool = False,
    fallback_used: bool,
    facts_usable: bool,
    research_usable: bool,
    selection_reason: str | None,
    limitations: object,
    session_scope: str,
    now: datetime,
) -> dict:
    """Normalize one Resolver-selected evidence health for outward consumers."""

    checked_at = now
    if checked_at.tzinfo is None or checked_at.utcoffset() is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    event_at = _parse_us_evidence_time(selected_event_at)
    fetched_at = _parse_us_evidence_time(selected_fetched_at)
    calendar_status = build_us_calendar_status(checked_at)
    market_phase = str(calendar_status.get("phase") or "market_closed")
    requested_scope = _us_requested_session_scope(session_scope)
    temporal = evaluate_us_selected_evidence_temporal(
        now=checked_at,
        market_phase=market_phase,
        session_scope=requested_scope,
        event_at=event_at,
        fetched_at=fetched_at,
        selected_freshness=(
            EvidenceFreshness.STALE
            if resolved_status == "stale"
            else EvidenceFreshness.UNKNOWN
        ),
    )
    lag_seconds = temporal.event_age_seconds
    expected_trade_date = temporal.expected_trade_date
    event_trade_date = temporal.event_trade_date
    current_session_expected = temporal.current_session_expected
    current_session_satisfied = temporal.current_session_satisfied
    is_live_window = temporal.is_live_window
    normalized_limitations = tuple(
        dict.fromkeys(
            str(item)
            for item in (limitations if isinstance(limitations, (list, tuple)) else ())
            if str(item)
        )
    )
    delayed_vendor = "DELAYED_VENDOR_EVIDENCE" in normalized_limitations
    snapshot_lag_seconds = temporal.provider_snapshot_age_seconds
    if fetched_at is None:
        provider_snapshot_freshness = (
            "missing" if provider in {None, "unresolved"} else "unknown"
        )
    else:
        provider_snapshot_freshness = temporal.provider_snapshot_freshness.value
    trade_recency = temporal.trade_recency.value
    valid_empty_snapshot = bool(
        provider_snapshot_controls_freshness
        and trade_state == TradeObservationState.AWAITING_FIRST_TRADE.value
        and fetched_at is not None
    )
    if valid_empty_snapshot and current_session_expected:
        # A freshly observed valid-empty snapshot satisfies the current-session
        # quote requirement without fabricating an event trade date or price.
        current_session_satisfied = True

    if valid_empty_snapshot and provider_snapshot_freshness == "fresh":
        status = "ok"
        freshness_status = "current"
    elif not facts_usable or event_at is None:
        status = "unavailable"
        freshness_status = "missing"
    elif current_session_expected and not current_session_satisfied:
        status = "degraded"
        freshness_status = "stale"
    elif resolved_status == "stale" or (
        is_live_window
        and lag_seconds is not None
        and lag_seconds > US_INTRADAY_STALE_AFTER_SECONDS
    ):
        status = "degraded"
        freshness_status = "stale"
    elif delayed_vendor:
        status = "degraded"
        freshness_status = "delayed"
    elif not is_live_window:
        status = "degraded" if resolved_status == "partial" else "ok"
        freshness_status = "off_session"
    elif lag_seconds is not None and lag_seconds > US_INTRADAY_DELAYED_AFTER_SECONDS:
        status = "degraded"
        freshness_status = "delayed"
    else:
        status = "degraded" if resolved_status == "partial" else "ok"
        freshness_status = "current"

    return {
        "provider": provider or "unresolved",
        "source": source,
        "status": status,
        "resolved_status": resolved_status,
        "freshness_status": freshness_status,
        "market_phase": market_phase,
        "is_live_window": is_live_window,
        "as_of": event_at.isoformat() if event_at is not None else None,
        "lag_seconds": round(lag_seconds, 3) if lag_seconds is not None else None,
        "provider_snapshot_as_of": (
            fetched_at.isoformat() if fetched_at is not None else None
        ),
        "provider_snapshot_lag_seconds": (
            round(snapshot_lag_seconds, 3)
            if snapshot_lag_seconds is not None
            else None
        ),
        "provider_snapshot_freshness": provider_snapshot_freshness,
        "trade_state": trade_state or "unknown",
        "trade_recency": trade_recency,
        "expected_trade_date": (
            expected_trade_date.isoformat() if expected_trade_date else None
        ),
        "event_trade_date": event_trade_date.isoformat() if event_trade_date else None,
        "current_session_expected": current_session_expected,
        "current_session_satisfied": current_session_satisfied,
        "is_fallback": bool(fallback_used),
        "has_usable_data": bool(facts_usable),
        "decision_usable": bool(
            research_usable
            and freshness_status not in {"stale", "missing", "provider_error"}
            and (not current_session_expected or current_session_satisfied)
        ),
        "selection_reason": selection_reason,
        "limitations": list(normalized_limitations),
        "message": selection_reason if status != "ok" else None,
    }


def _us_requested_session_scope(value: str) -> USCapabilitySessionScope:
    try:
        return USCapabilitySessionScope(value)
    except ValueError:
        return USCapabilitySessionScope.ALL


def _us_evidence_freshness(value: object) -> EvidenceFreshness:
    try:
        return EvidenceFreshness(str(value or "").strip().lower())
    except ValueError:
        return EvidenceFreshness.UNKNOWN


def _us_trade_state(value: object) -> TradeObservationState:
    try:
        return TradeObservationState(str(value or "").strip().lower())
    except ValueError:
        return TradeObservationState.UNKNOWN


def _us_trade_recency(value: object) -> USTradeRecency:
    try:
        return USTradeRecency(str(value or "").strip().lower())
    except ValueError:
        return USTradeRecency.UNKNOWN


def _us_bar_evidence_freshness(source_status: dict | None) -> EvidenceFreshness:
    value = str((source_status or {}).get("freshness_status") or "").lower()
    if value == "stale":
        return EvidenceFreshness.STALE
    if value == "missing":
        return EvidenceFreshness.MISSING
    if value in {"current", "delayed"}:
        return EvidenceFreshness.FRESH
    if value == "off_session":
        return EvidenceFreshness.NOT_APPLICABLE
    return EvidenceFreshness.UNKNOWN


def _build_us_capability_expectations(
    *,
    market_phase: str,
    session_scope: str,
    instrument_type: InstrumentType | None,
    quote_snapshot: dict | None,
    quote_source_status: dict | None,
    bar_source_status: dict | None,
    point_count: int,
) -> dict[str, dict]:
    quote_value = (
        quote_snapshot.get("quote")
        if isinstance(quote_snapshot, dict)
        and isinstance(quote_snapshot.get("quote"), dict)
        else None
    )
    quote_trade_state = _us_trade_state(
        quote_value.get("trade_state") if quote_value else None
    )
    if quote_trade_state is TradeObservationState.AWAITING_FIRST_TRADE:
        quote_availability = USCapabilityAvailability.VALID_EMPTY
    elif (
        isinstance(quote_snapshot, dict)
        and quote_snapshot.get("facts_usable") is True
        and quote_value is not None
    ):
        quote_availability = USCapabilityAvailability.AVAILABLE
    else:
        quote_availability = USCapabilityAvailability.MISSING
    bar_availability = (
        USCapabilityAvailability.AVAILABLE
        if point_count > 0
        else USCapabilityAvailability.MISSING
    )
    requested_scope = _us_requested_session_scope(session_scope)
    phase = str(market_phase or "market_closed")
    quote_expectation = build_us_capability_expectation(
        capability_id="quote.snapshot",
        market_phase=phase,
        requested_session_scope=requested_scope,
        instrument_type=instrument_type,
        availability=quote_availability,
        evidence_freshness=_us_evidence_freshness(
            (quote_source_status or {}).get("provider_snapshot_freshness")
        ),
        provider_snapshot_freshness=_us_evidence_freshness(
            (quote_source_status or {}).get("provider_snapshot_freshness")
        ),
        trade_state=quote_trade_state,
        trade_recency=_us_trade_recency(
            (quote_source_status or {}).get("trade_recency")
        ),
    )
    bar_expectation = build_us_capability_expectation(
        capability_id="intraday.bars",
        market_phase=phase,
        requested_session_scope=requested_scope,
        instrument_type=instrument_type,
        availability=bar_availability,
        evidence_freshness=_us_bar_evidence_freshness(
            bar_source_status
        ),
        provider_snapshot_freshness=_us_evidence_freshness(
            (bar_source_status or {}).get("provider_snapshot_freshness")
        ),
        trade_state=(
            TradeObservationState.TRADE_OBSERVED
            if point_count > 0
            else TradeObservationState.UNKNOWN
        ),
        trade_recency=_us_trade_recency(
            (bar_source_status or {}).get("trade_recency")
        ),
    )
    return {
        "quote.snapshot": quote_expectation.model_dump(mode="json"),
        "intraday.bars": bar_expectation.model_dump(mode="json"),
    }


def _project_us_quote_temporal_contract(
    platform_result,
    *,
    now: datetime,
) -> tuple[dict, dict]:
    projection = dict(platform_result.projection)
    quote_value = (
        projection.get("quote")
        if isinstance(projection.get("quote"), dict)
        else None
    )
    source_status = _build_us_resolved_source_status(
        provider=projection.get("selected_provider"),
        source=projection.get("selected_source"),
        resolved_status=projection.get("status"),
        selected_event_at=(
            projection.get("selected_event_at")
            or (quote_value.get("event_at") if quote_value else None)
        ),
        selected_fetched_at=(
            quote_value.get("fetched_at") if quote_value else None
        ),
        trade_state=quote_value.get("trade_state") if quote_value else None,
        provider_snapshot_controls_freshness=True,
        fallback_used=projection.get("fallback_used") is True,
        facts_usable=projection.get("facts_usable") is True,
        research_usable=projection.get("research_usable") is True,
        selection_reason=projection.get("selection_reason"),
        limitations=projection.get("limitations"),
        session_scope="all",
        now=now,
    )
    market_phase = str(source_status.get("market_phase") or "market_closed")
    expectation = _build_us_capability_expectations(
        market_phase=market_phase,
        session_scope="all",
        instrument_type=platform_result.identity.instrument.instrument_type,
        quote_snapshot=projection,
        quote_source_status=source_status,
        bar_source_status=None,
        point_count=0,
    )["quote.snapshot"]
    projection.update(
        {
            "market_phase": market_phase,
            "capability_expectation": expectation,
            "source_status": source_status,
        }
    )
    return projection, source_status
