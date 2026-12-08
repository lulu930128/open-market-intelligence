from __future__ import annotations

from datetime import date, datetime
from math import isfinite
from typing import Any, Mapping

from app.market.trading_calendar import taiwan_market_session_phase
from app.market.twse_mis_observation import resolve_twse_mis_actual_trade


TW_MARKET_BREADTH_STOCK_STATE_VERSION = "tw.market_breadth.stock_state.v2"
TW_MARKET_BREADTH_VERSION = "tw.market.breadth.v2"
ACTUAL_TRADE_SESSIONS = frozenset(
    {"regular", "closing_auction", "close_resolution", "post_close"}
)
AUCTION_SESSIONS = frozenset({"preopen", "closing_auction"})


def actual_quote_ohl(row: Mapping[str, Any]) -> dict[str, float]:
    """Session OH(L) reported alongside the actual price in this component."""
    if (row.get("price_source") != "z" or row.get("has_actual_trade") is not True
            or not row.get("as_of") or row["as_of"] != row.get("price_as_of")):
        return {}
    return {key: value for key in ("open_price", "high_price", "low_price")
            if isinstance(value := row.get(key), (int, float)) and not isinstance(value, bool)
            and isfinite(value) and value > 0}


BREADTH_COVERAGE_REASON_KEYS = (
    "advance",
    "decline",
    "unchanged",
    "valid_no_trade",
    "suspended_or_not_tradable",
    "provider_missing",
    "mapping_error",
    "reference_price_unavailable",
    "actual_trade_unavailable",
    "unknown",
)


def _positive_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) and parsed > 0 else None


def _nonnegative_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _aware_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def taiwan_breadth_market_session(snapshot_as_of: datetime | None) -> str:
    if snapshot_as_of is None:
        return "unknown"
    phase = taiwan_market_session_phase(snapshot_as_of)
    if phase in {"preopen_pending", "preopen"}:
        return "preopen"
    return phase


def resolve_twse_mis_breadth_price_state(
    *,
    trade_date: date | None,
    snapshot_as_of: datetime | None,
    last_trade_price: Any,
    cumulative_volume_lots: Any,
    indicative_price: Any,
    indicative_volume_lots: Any,
    indicative_status: Any,
    cached_state: Mapping[str, Any] | None,
    last_trade_volume_lots: Any = None,
    nested_trade: Any = None,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Resolve formal-trade and auction price semantics without IO or mutation."""

    market_session = taiwan_breadth_market_session(snapshot_as_of)
    parsed_last_trade = _positive_number(last_trade_price)
    parsed_volume = _nonnegative_int(cumulative_volume_lots)
    actual_trade = resolve_twse_mis_actual_trade(
        expected_trade_date=snapshot_as_of.date() if snapshot_as_of else None,
        observation_trade_date=trade_date,
        provider_event_time=snapshot_as_of,
        trial_status=indicative_status,
        last_trade_price=parsed_last_trade,
        last_trade_volume_lots=_nonnegative_int(last_trade_volume_lots),
        cumulative_volume_lots=cumulative_volume_lots,
        nested_trade=nested_trade,
        observed_at=observed_at,
    )
    has_fresh_actual_trade = actual_trade["actual_trade_price_available"]

    cached_price = None
    cached_price_as_of = None
    cache_rejection_reason = None
    if (
        market_session in ACTUAL_TRADE_SESSIONS
        and actual_trade["trade_date_matches"]
        and isinstance(cached_state, Mapping)
        and cached_state.get("trade_date") == trade_date
        and cached_state.get("has_actual_trade") is True
        and _aware_datetime(cached_state.get("price_as_of")) is not None
        and _aware_datetime(cached_state.get("price_as_of")).utcoffset() is not None
        and snapshot_as_of is not None
        and _aware_datetime(cached_state.get("price_as_of")) <= snapshot_as_of
    ):
        confirmed_volume = _nonnegative_int(cached_state.get("cumulative_volume_lots"))
        if parsed_volume is None or confirmed_volume is None:
            cache_rejection_reason = "SESSION_CACHE_VOLUME_UNVERIFIED"
        elif parsed_volume > confirmed_volume:
            cache_rejection_reason = "SESSION_CACHE_VOLUME_INCREASED"
        elif parsed_volume < confirmed_volume:
            cache_rejection_reason = "SESSION_CACHE_VOLUME_DECREASED"
        else:
            cached_price = _positive_number(cached_state.get("price"))
            cached_price_as_of = _aware_datetime(cached_state.get("price_as_of"))

    if has_fresh_actual_trade:
        current_price = actual_trade["actual_trade_price"]
        price_as_of = actual_trade["actual_trade_price_as_of"]
        price_source = "trade.z" if actual_trade["actual_trade_price_source"] == "twse_mis_nested_trade_z" else "z"
        has_actual_trade = True
        cache_update = {
            "trade_date": trade_date,
            "price": current_price,
            "price_as_of": price_as_of,
            "has_actual_trade": True,
            "cumulative_volume_lots": parsed_volume,
            "state_contract_version": TW_MARKET_BREADTH_STOCK_STATE_VERSION,
        }
    elif cached_price is not None and cached_price_as_of is not None:
        current_price = cached_price
        price_as_of = cached_price_as_of
        price_source = "session_cache"
        has_actual_trade = True
        cache_update = None
    else:
        current_price = None
        price_as_of = None
        price_source = None
        has_actual_trade = False
        cache_update = None

    parsed_indicative_status = _nonnegative_int(indicative_status)
    parsed_indicative_price = _positive_number(indicative_price)
    parsed_indicative_volume = _nonnegative_int(indicative_volume_lots)
    indicative_match_available = bool(
        market_session in AUCTION_SESSIONS
        and parsed_indicative_status not in {None, 0}
        and parsed_indicative_price is not None
    )

    return {
        "market_session": market_session,
        "snapshot_as_of": snapshot_as_of,
        "current_price": current_price,
        "price_as_of": price_as_of,
        "price_semantics": "actual_trade" if has_actual_trade else "unavailable",
        "price_source": price_source,
        "has_actual_trade": has_actual_trade,
        "actual_trade_reason_code": actual_trade["reason_code"],
        "cache_rejection_reason": cache_rejection_reason,
        "cumulative_volume_lots": parsed_volume,
        "indicative_match_available": indicative_match_available,
        "indicative_match_price": (
            parsed_indicative_price if indicative_match_available else None
        ),
        "indicative_match_volume_lots": (
            parsed_indicative_volume if indicative_match_available else None
        ),
        "indicative_price_source": "pz" if indicative_match_available else None,
        "state_contract_version": TW_MARKET_BREADTH_STOCK_STATE_VERSION,
        "cache_update": cache_update,
    }


def breadth_classification_reason(row: Mapping[str, Any]) -> tuple[str, str | None]:
    direction = str(row.get("direction") or "").strip().lower()
    if direction in {"advance", "decline", "unchanged"}:
        return direction, None
    volume = _nonnegative_int(row.get("cumulative_volume_lots"))
    previous_close = _positive_number(row.get("previous_close"))
    has_actual_trade = row.get("has_actual_trade") is True
    if (row.get("market_session") in ACTUAL_TRADE_SESSIONS
        and not has_actual_trade and volume == 0 and previous_close is not None
        # The canonical reason proves matching date, non-trial status and
        # a valid event inside the actual-trade window; zero alone cannot.
        and row.get("actual_trade_reason_code") == "ACTUAL_TRADE_EVIDENCE_MISSING"):
        return "valid_no_trade", None
    if previous_close is None:
        return "reference_price_unavailable", "reference_price_missing"
    if not has_actual_trade and (
        (volume or 0) > 0 or (
            row.get("market_session") in ACTUAL_TRADE_SESSIONS
            and row.get("actual_trade_reason_code") == "AUCTION_INDICATIVE_ONLY"
        )
    ):
        return "actual_trade_unavailable", str(row.get("actual_trade_reason_code") or "actual_trade_unavailable")
    return "unknown", None


def classify_twse_mis_breadth_coverage(
    rows: list[Mapping[str, Any]], *, universe_count: int,
) -> dict[str, int]:
    """Mutually exclusive receipt partition; no inferred suspension status."""
    counts = {key: 0 for key in BREADTH_COVERAGE_REASON_KEYS}
    received_codes: set[str] = set()
    for row in rows:
        code = str(row.get("code") or "").strip()
        if not code or code in received_codes:
            continue
        received_codes.add(code)
        reason, _ = breadth_classification_reason(row)
        counts[reason] += 1
    if len(received_codes) > universe_count or universe_count < 0:
        raise ValueError("breadth received symbols exceed universe")
    counts["provider_missing"] = universe_count - len(received_codes)
    return counts


def breadth_classification_diagnostics(rows: list[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    seen: set[str] = set()
    for row in rows:
        code = str(row.get("code") or "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        reason, detail = breadth_classification_reason(row)
        if reason in {"mapping_error", "reference_price_unavailable", "actual_trade_unavailable"} and detail:
            counts[detail] = counts.get(detail, 0) + 1
    return counts
