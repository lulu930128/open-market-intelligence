from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time, timezone
import json
import math
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import (
    StockMaster,
    TaiwanStockQuoteSnapshot,
)
from app.market.calendar_status import build_taiwan_calendar_status
from app.market.live_snapshot import market_status_from_session
from app.market.quote_volume import (
    build_taiwan_quote_volume_contract,
    taiwan_standard_board_lots,
)
from app.market.schemas import TaiwanChangeReferenceRead, TaiwanDecisionPriceRead
from app.market.public_quote_platform import (
    project_taiwan_session_close,
    reconcile_taiwan_session_close,
)
from app.market.taiwan_quote_evidence import (
    TaiwanQuoteEvidenceBundle,
    acquire_taiwan_quote_evidence_bundle,
    read_taiwan_quote_evidence_bundle,
)
from app.market.taiwan_rules import expected_daily_price_date
from app.market.taiwan_realtime_platform import TW_REALTIME_MAX_AGE_SECONDS
from app.market.trading_calendar import (
    TAIWAN_TZ,
    is_taiwan_trading_day,
    previous_taiwan_trading_day,
    taiwan_market_session_phase,
    taiwan_presentation_session,
)
from app.market.twse_mis_observation import (
    resolve_twse_mis_actual_trade,
    resolve_twse_mis_observation,
)
from app.market_data.contracts import (
    EvidenceFreshness,
    MarketSession,
    Quantity,
    QuantityUnit,
    ResolvedEvidenceStatus,
)
from app.market_data.policies import RealtimePolicy


TWSE_MIS_PROVIDER = "twse_mis"
TWSE_MIS_SOURCE = "twse_mis_quote_depth"
KGI_SUPERPY_PROVIDER = "kgi_superpy"
KGI_SUPERPY_SOURCE = "kgi_superpy_quote_all"
TAIWAN_STOCK_QUOTE_DEPTH_LIVE_MAX_AGE_SECONDS = TW_REALTIME_MAX_AGE_SECONDS
TAIWAN_QUOTE_DEPTH_WAIT_START = time(5, 0)
TAIWAN_QUOTE_DEPTH_PREOPEN = time(8, 30)
LIVE_DEPTH_PHASES = {"preopen_auction", "regular_live", "closing_auction"}
POST_CLOSE_PHASES = {"post_close_snapshot", "market_closed"}
PHASE_LABELS = {
    "closed_waiting_preopen": "等待試撮",
    "preopen_auction": "試撮",
    "regular_live": "即時",
    "closing_auction": "收盤撮合",
    "close_resolution": "收盤確認",
    "post_close_snapshot": "收盤快照",
    "market_closed": "休市",
}

def _as_float(value: Any) -> float | None:
    if value is None:
        return None

    text = str(value).replace(",", "").replace("%", "").strip()
    if not text or text in {"-", "--"}:
        return None

    try:
        return float(text)
    except ValueError:
        return None


def _as_int(value: Any) -> int | None:
    parsed = _as_float(value)
    return None if parsed is None else int(parsed)


def _normalize_stock_id(stock_id: str) -> str:
    normalized = str(stock_id or "").strip()
    if not normalized:
        raise ValueError("stock_id is required.")
    return normalized


def _get_stock(db: Session, stock_id: str) -> StockMaster:
    stock = db.query(StockMaster).filter(StockMaster.stock_id == stock_id).first()
    if stock is None:
        raise ValueError(f"Unknown Taiwan stock id: {stock_id}")
    return stock


def _local_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(TAIWAN_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(TAIWAN_TZ)


def _taiwan_exchange_datetime(value: datetime | None) -> datetime | None:
    """Restore exchange-local timestamps after SQLite drops timezone metadata."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=TAIWAN_TZ)
    return value.astimezone(TAIWAN_TZ)


def resolve_taiwan_stock_quote_phase(now: datetime | None = None) -> str:
    local_now = _local_now(now)
    current_date = local_now.date()
    if not is_taiwan_trading_day(current_date):
        return "market_closed"

    current_time = local_now.time()
    if current_time < TAIWAN_QUOTE_DEPTH_WAIT_START:
        return "post_close_snapshot"
    if TAIWAN_QUOTE_DEPTH_WAIT_START <= current_time < TAIWAN_QUOTE_DEPTH_PREOPEN:
        return "closed_waiting_preopen"
    return {
        "preopen_pending": "closed_waiting_preopen",
        "preopen": "preopen_auction",
        "regular": "regular_live",
        "closing_auction": "closing_auction",
        "close_resolution": "close_resolution",
        "post_close": "post_close_snapshot",
        "market_closed": "market_closed",
    }.get(taiwan_market_session_phase(local_now), "market_closed")


def _expected_trade_date_for_phase(phase: str, now: datetime | None = None) -> date | None:
    local_now = _local_now(now)
    current_date = local_now.date()
    if phase == "post_close_snapshot" and local_now.time() < TAIWAN_QUOTE_DEPTH_WAIT_START:
        return previous_taiwan_trading_day(current_date, include_value=False)
    if phase in {
        "preopen_auction",
        "regular_live",
        "closing_auction",
        "close_resolution",
        "post_close_snapshot",
    }:
        if is_taiwan_trading_day(current_date):
            return current_date
    if phase == "closed_waiting_preopen":
        presentation = taiwan_presentation_session(local_now)
        if presentation["state"] == "today_pending":
            return presentation["trade_date"]  # type: ignore[return-value]
    return previous_taiwan_trading_day(current_date, include_value=False)


def _split_field(value: Any) -> list[str]:
    if value is None:
        return []
    return str(value).split("_")


def _parse_depth_levels(price_text: Any, size_text: Any) -> list[dict[str, Any]]:
    prices = _split_field(price_text)
    sizes = _split_field(size_text)
    levels: list[dict[str, Any]] = []

    for index in range(5):
        price = _as_float(prices[index]) if index < len(prices) else None
        size_lots = _as_int(sizes[index]) if index < len(sizes) else None
        if price is None and size_lots is None:
            continue
        levels.append(
            {
                "level": index + 1,
                "price": price,
                "price_status": (
                    "limit_price"
                    if price is not None and price > 0
                    else "non_price_level"
                    if price is not None
                    else "price_missing"
                ),
                "size_lots": size_lots,
                "volume_lots": size_lots,
                "order_count": None,
                "order_count_status": "not_provided",
            }
        )

    return levels


def _first_price_level(levels: list[dict[str, Any]]) -> dict[str, Any] | None:
    for level in levels:
        price = _as_float(level.get("price"))
        if price is not None and price > 0:
            return level
    return None


def _limit_price_levels(
    levels: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    limit_levels: list[dict[str, Any]] = []
    for level in levels:
        price = _as_float(level.get("price"))
        if price is not None and price > 0:
            limit_levels.append(level)
    return limit_levels


def _non_price_levels(
    levels: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    non_price_levels: list[dict[str, Any]] = []
    for level in levels:
        price = _as_float(level.get("price"))
        if price is None or price <= 0:
            non_price_levels.append(level)
    return non_price_levels


def _sum_level_sizes(levels: list[dict[str, Any]]) -> int | None:
    total = sum(
        int(size)
        for size in (level.get("size_lots") for level in levels)
        if isinstance(size, (int, float))
    )
    return total if total > 0 else None


def _depth_contract(
    *,
    bid_levels: list[dict[str, Any]],
    ask_levels: list[dict[str, Any]],
    depth_available: bool,
) -> dict[str, Any]:
    limit_bid_levels = _limit_price_levels(bid_levels)
    limit_ask_levels = _limit_price_levels(ask_levels)
    non_price_bid_levels = _non_price_levels(bid_levels)
    non_price_ask_levels = _non_price_levels(ask_levels)
    bid_total = _sum_level_sizes(limit_bid_levels)
    ask_total = _sum_level_sizes(limit_ask_levels)
    raw_bid_total = _sum_level_sizes(bid_levels)
    raw_ask_total = _sum_level_sizes(ask_levels)
    denominator = (bid_total or 0) + (ask_total or 0)
    imbalance = (
        ((bid_total or 0) - (ask_total or 0)) / denominator
        if depth_available and denominator > 0
        else None
    )
    status = "available" if depth_available else "unavailable"
    return {
        "bid_depth": bid_levels if depth_available else [],
        "ask_depth": ask_levels if depth_available else [],
        "limit_bid_depth": limit_bid_levels if depth_available else [],
        "limit_ask_depth": limit_ask_levels if depth_available else [],
        "non_price_bid_levels": non_price_bid_levels if depth_available else [],
        "non_price_ask_levels": non_price_ask_levels if depth_available else [],
        "bid_depth_status": status,
        "ask_depth_status": status,
        "depth_level_semantics": "provider_levels_with_non_price_levels_explicit",
        "non_price_level_semantics": (
            "provider_non_price_level_unclassified_not_market_order"
        ),
        "depth_volume_unit": "lots",
        "depth_order_count_status": "not_provided",
        "top5_bid_volume_lots": bid_total if depth_available else None,
        "top5_ask_volume_lots": ask_total if depth_available else None,
        "raw_top5_bid_volume_lots": raw_bid_total if depth_available else None,
        "raw_top5_ask_volume_lots": raw_ask_total if depth_available else None,
        "top5_imbalance": imbalance,
        "top5_imbalance_formula": (
            "(bid_volume_lots-ask_volume_lots)/(bid_volume_lots+ask_volume_lots)"
            if imbalance is not None
            else None
        ),
    }


def _percent_change(change: float | None, base: float | None) -> float | None:
    if change is None or base is None or base == 0:
        return None
    return change / base * 100


def _headline_contract(
    *,
    price: Any,
    reference_price: Any,
    event_time: Any,
    trade_date: Any,
    basis: str,
    finalization: str,
    authority: str,
    source: str | None,
    decision_usable: bool,
) -> dict[str, Any]:
    """Build one coherent outward price bundle from one evidence basis."""

    normalized_price = _as_float(price)
    normalized_reference = _as_float(reference_price)
    change = (
        normalized_price - normalized_reference
        if normalized_price is not None and normalized_reference is not None
        else None
    )
    return {
        "headline_price": normalized_price,
        "headline_reference_price": normalized_reference,
        "headline_change": change,
        "headline_change_pct": _percent_change(change, normalized_reference),
        "headline_event_time": event_time,
        "headline_trade_date": trade_date,
        "headline_basis": basis,
        "headline_finalization": finalization,
        "headline_authority": authority,
        "headline_source": source,
        "headline_decision_usable": bool(decision_usable and normalized_price is not None),
    }


def project_taiwan_quote_price_usability(payload: dict[str, Any]) -> bool:
    """Map owner decisions, including the pre-headline completed-close contract.

    An explicit headline denial always wins. The compatibility seam only accepts
    completed-session evidence; price presence or a fresh receipt never grants
    usability to a live/stale last trade. Remove it when pre-headline close
    payloads are retired, retaining the negative acceptance tests.
    """
    if "headline_decision_usable" in payload:
        return payload["headline_decision_usable"] is True
    if payload.get("session_phase") not in POST_CLOSE_PHASES:
        return False
    components = payload.get("data_core_components") or {}
    for capability, availability, price_field in (
        ("quote.official_close", "official_close_available", "official_close_price"),
        ("quote.session_close", "session_close_available", "session_close_price"),
    ):
        component = components.get(capability) or {}
        if payload.get(availability) is not True:
            continue
        price = _as_float(component.get("price", payload.get(price_field, payload.get("last_trade_price"))))
        if price is None or not math.isfinite(price) or price <= 0:
            return False
        if "decision_usable" in component:
            return component["decision_usable"] is True
        # The legacy official-close owner emits confirmed + official_close
        # freshness instead of a component decision. Neither flag alone suffices.
        freshness = payload.get("freshness") or {}
        if capability == "quote.official_close":
            return bool(
                payload.get("official_close_status") in {"confirmed", "confirmed_latest_session"}
                and freshness.get("status") in {"official_close", "latest_completed_session"}
                and freshness.get("is_stale") is False
            )
        return False
    return False


def project_taiwan_selected_price_provider(payload: dict[str, Any]) -> str | None:
    """Keep selected close provenance separate from its sibling snapshot.

    A missing/unavailable close component leaves the snapshot-owned headline
    intact (including MIS close). A selected component with unknown provider
    stays unknown; neither the snapshot nor change reference can supply it.
    """
    basis = payload.get("headline_basis") or payload.get("quote_semantics")
    if basis in {"session_close", "official_close", "latest_completed_session_close"}:
        key = "quote.session_close" if basis == "session_close" else "quote.official_close"
        component = (payload.get("data_core_components") or {}).get(key) or {}
        if component and component.get("available") is not False:
            return component.get("provider") or (component.get("lineage") or {}).get("provider")
    return payload.get("provider")


def project_taiwan_decision_price(
    payload: dict[str, Any], *, checked_at: datetime | None, session_date: Any = None,
) -> TaiwanDecisionPriceRead:
    """Qualify the selected price, never search aliases after an owner denial."""
    freshness = payload.get("freshness") or {}
    basis = payload.get("headline_basis") or payload.get("quote_semantics") or "unavailable"
    close = basis in {"session_close", "official_close", "latest_completed_session_close"}
    component = (payload.get("data_core_components") or {}).get(
        "quote.session_close" if basis == "session_close" else "quote.official_close", {}
    ) if close else {}
    # A qualified close has its own freshness; a stale sibling quote does not
    # invalidate it. Missing close quality still falls back conservatively.
    if isinstance(component.get("freshness"), dict) and component["freshness"]:
        freshness = component["freshness"]
    price = payload.get("headline_price")
    event = payload.get("headline_event_time") or payload.get("last_trade_time") or payload.get("event_time")
    day = payload.get("headline_trade_date") or payload.get("trade_date")
    if price is None and "headline_decision_usable" not in payload:
        if close:
            price = (payload.get("session_close_price") if basis == "session_close" else payload.get("official_close_price")) or payload.get("latest_price")
            event = payload.get("session_close_event_time") or event
        else:
            price = payload.get("last_trade_price")
    try:
        day = date.fromisoformat(str(day)[:10])
        event = datetime.fromisoformat(str(event).replace("Z", "+00:00")) if event else None
        now = datetime.fromisoformat(checked_at.replace("Z", "+00:00")) if isinstance(checked_at, str) else checked_at
        age = (now - event).total_seconds() if now and event and event.tzinfo else None
    except (TypeError, ValueError):
        return TaiwanDecisionPriceRead(reason="PRICE_TIME_INVALID")
    value = _as_float(price)
    owner_usable = payload.get("headline_decision_usable", payload.get("price_decision_usable")) is True
    denied = (payload.get("price_decision_usable") is False or payload.get("is_estimate") is True
              or component.get("decision_usable") is False
              or (component.get("resolved_health") or {}).get("status") == "stale")
    valid = bool(owner_usable and not denied and value is not None and math.isfinite(value) and value > 0)
    if close:
        valid = valid and freshness.get("is_stale") is not True and (age is None or age >= 0)
    else:
        valid = bool(valid and basis in {"actual_trade", "current_session_last_trade", "last_trade"}
                     and day.isoformat() == str(session_date)[:10]
                     and age is not None and 0 <= age <= TW_REALTIME_MAX_AGE_SECONDS
                     and freshness.get("is_stale") is not True
                     and freshness.get("status") not in {"stale", "delayed", "missing", "unknown"})
    return TaiwanDecisionPriceRead(
        value=value if valid else None, decision_usable=valid,
        # Completed close supports valuation, never a current executable quote.
        execution_usable=bool(valid and not close and freshness.get("is_live") is True),
        source_kind=str(basis), source=payload.get("headline_source") or payload.get("source"),
        provider=project_taiwan_selected_price_provider(payload), event_time=event, trade_date=day,
        age_seconds=age, semantics=str(basis), quality=dict(freshness),
        reason="QUALIFIED_PRICE" if valid else "PRICE_NOT_DECISION_GRADE",
    )


def _loads_levels(value: str | None) -> list[dict[str, Any]]:
    if not value:
        return []
    try:
        loaded = json.loads(value)
    except json.JSONDecodeError:
        return []
    if not isinstance(loaded, list):
        return []
    return [
        {
            **level,
            "price_status": level.get("price_status")
            or (
                "limit_price"
                if _as_float(level.get("price")) is not None
                and _as_float(level.get("price")) > 0
                else "non_price_level"
                if _as_float(level.get("price")) is not None
                else "price_missing"
            ),
            "volume_lots": level.get("volume_lots", level.get("size_lots")),
            "order_count": level.get("order_count"),
            "order_count_status": level.get(
                "order_count_status",
                "not_provided",
            ),
        }
        for level in loaded
        if isinstance(level, dict)
    ]


def _official_close_precision_contract(
    row: TaiwanStockQuoteSnapshot | None,
    *,
    official_close_available: bool,
) -> dict[str, Any]:
    if row is None or not official_close_available:
        return {
            "official_close_raw": None,
            "official_close_display": None,
            "official_close_precision": None,
            "official_close_precision_semantics": "unavailable",
        }
    raw_value: Any = None
    try:
        payload = json.loads(row.raw_payload_json or "{}")
        message = (payload.get("msgArray") or [None])[0]
        if isinstance(message, dict):
            raw_value = message.get("z")
    except (TypeError, json.JSONDecodeError):
        raw_value = None
    raw_text = str(raw_value).strip() if raw_value not in (None, "", "-") else None
    if raw_text is None and row.last_price is not None:
        raw_text = format(float(row.last_price), "g")
    precision = (
        len(raw_text.rsplit(".", 1)[1])
        if raw_text is not None and "." in raw_text
        else 0
        if raw_text is not None
        else None
    )
    return {
        "official_close_raw": raw_text,
        "official_close_display": raw_text,
        "official_close_precision": precision,
        "official_close_precision_semantics": "provider_decimal_preserved",
    }


def _last_trade_volume_lots_for_row(
    row: TaiwanStockQuoteSnapshot,
) -> int | None:
    stored_value = getattr(row, "last_trade_volume_lots", None)
    if stored_value is not None:
        return _as_int(stored_value)
    if not row.raw_payload_json:
        return None
    try:
        payload = json.loads(row.raw_payload_json)
    except (TypeError, ValueError):
        return None
    messages = payload.get("msgArray") if isinstance(payload, dict) else None
    message = messages[0] if isinstance(messages, list) and messages else None
    return _as_int(message.get("tv")) if isinstance(message, dict) else None


def _raw_message_for_row(
    row: TaiwanStockQuoteSnapshot | None,
) -> dict[str, Any] | None:
    if row is None or not row.raw_payload_json:
        return None
    try:
        payload = json.loads(row.raw_payload_json)
    except (TypeError, ValueError):
        return None
    normalized_message = (
        payload.get("normalized_message") if isinstance(payload, dict) else None
    )
    if isinstance(normalized_message, dict):
        return normalized_message
    messages = payload.get("msgArray") if isinstance(payload, dict) else None
    message = messages[0] if isinstance(messages, list) and messages else None
    return message if isinstance(message, dict) else None


def _trade_price_provenance(row: TaiwanStockQuoteSnapshot | None) -> dict[str, Any]:
    """Label only verified saved evidence, never infer a raw field from price."""
    if row is None:
        return {}
    field = None
    event_at = _taiwan_exchange_datetime(row.quote_time)
    if row.provider == TWSE_MIS_PROVIDER:
        message = _raw_message_for_row(row)
        if message is not None:
            try:
                snapshot_at = datetime.strptime(
                    f"{message.get('d')} {message.get('t') or message.get('%')}",
                    "%Y%m%d %H:%M:%S",
                ).replace(tzinfo=TAIWAN_TZ)
            except (TypeError, ValueError):
                snapshot_at = None
            trade = resolve_twse_mis_actual_trade(
                expected_trade_date=row.trade_date,
                observation_trade_date=message.get("d"),
                provider_event_time=snapshot_at,
                trial_status=message.get("ts"),
                last_trade_price=message.get("z"),
                last_trade_volume_lots=message.get("tv"),
                cumulative_volume_lots=message.get("v"),
                nested_trade=message.get("trade"),
                observed_at=_local_now(row.fetched_at) if row.fetched_at else None,
            )
            if (trade["actual_trade_price_available"]
                    and str(message.get("c")) == row.stock_id
                    and trade["actual_trade_price"] == row.last_price
                    and trade["actual_trade_price_as_of"] == event_at):
                field = {"twse_mis_snapshot_z": "z",
                         "twse_mis_nested_trade_z": "trade.z"}.get(trade["actual_trade_price_source"])
    elif row.provider == KGI_SUPERPY_PROVIDER:
        try:
            raw = json.loads(row.raw_payload_json or "{}")
        except (TypeError, ValueError):
            raw = None
        if isinstance(raw, dict):
            try:
                raw_event = datetime.strptime(str(raw.get("datetime")), "%Y%m%d%H%M%S").replace(tzinfo=TAIWAN_TZ)
            except ValueError:
                raw_event = None
            trade = resolve_twse_mis_actual_trade(
                expected_trade_date=row.trade_date,
                observation_trade_date=raw_event.date() if raw_event else None,
                provider_event_time=raw_event, trial_status=raw.get("simtrade"),
                last_trade_price=_as_float(raw.get("close")),
                last_trade_volume_lots=raw.get("volume"),
                cumulative_volume_lots=raw.get("total_volume"),
            )
            if (trade["actual_trade_price_available"]
                    and str(raw.get("symbol")) == row.stock_id
                    and all(value is not None and math.isfinite(value) and value > 0
                            for value in (_as_float(raw.get("volume")), _as_float(raw.get("total_volume"))))
                    and trade["actual_trade_price"] == row.last_price and raw_event == event_at):
                field = "close"
    return {
        "provider": row.provider, "source": row.source,
        "observation_id": f"taiwan_stock_quote_snapshot:{row.id}",
        "raw_result_id": row.raw_result_id, "event_at": event_at,
        "price_field": field, "field_verified": field is not None,
    }


def _observation_for_row(
    row: TaiwanStockQuoteSnapshot | None,
    *,
    clock_phase: str,
    now: datetime | None,
    confirmed_trade_row: TaiwanStockQuoteSnapshot | None = None,
) -> dict[str, Any]:
    local_now = _local_now(now)
    message = _raw_message_for_row(row)
    actual_trade = resolve_twse_mis_actual_trade(
        expected_trade_date=_expected_trade_date_for_phase(clock_phase, now=local_now),
        observation_trade_date=row.trade_date if row is not None else None,
        provider_event_time=(
            _taiwan_exchange_datetime(row.quote_time) if row is not None else None
        ),
        trial_status=message.get("ts") if message is not None else None,
        last_trade_price=row.last_price if row is not None else None,
        last_trade_volume_lots=(
            _last_trade_volume_lots_for_row(row) if row is not None else None
        ),
        cumulative_volume_lots=(
            row.total_volume_lots if row is not None else None
        ),
    )
    observation = resolve_twse_mis_observation(
        observation_available=row is not None,
        actual_trade_reason_code=actual_trade["reason_code"],
        confirmed_trade_occurred=bool(actual_trade["actual_trade_occurred"] or confirmed_trade_row is not None),
        confirmed_trade_price_available=bool(actual_trade["actual_trade_price_available"] or confirmed_trade_row is not None),
        request_now=local_now,
        market_calendar_phase=taiwan_market_session_phase(local_now),
        legacy_clock_phase=clock_phase,
        provider_event_time=(
            _taiwan_exchange_datetime(row.quote_time) if row is not None else None
        ),
        trial_status=message.get("ts") if message is not None else None,
        indicative_price=(
            _as_float(message.get("pz")) if message is not None else None
        ),
        indicative_volume_lots=(
            _as_int(message.get("ps")) if message is not None else None
        ),
        last_trade_price=row.last_price if row is not None else None,
        cumulative_volume_lots=(
            row.total_volume_lots if row is not None else None
        ),
    )
    return {
        **observation,
        "actual_trade_occurred": actual_trade["actual_trade_occurred"],
        "actual_trade_price_available": actual_trade[
            "actual_trade_price_available"
        ],
        "actual_trade_reason_code": actual_trade["reason_code"],
    }


def _latest_confirmed_same_session_trade(
    db: Session,
    *,
    stock_id: str,
    trade_date: date | None,
    event_time_upper_bound: datetime | None,
) -> TaiwanStockQuoteSnapshot | None:
    if trade_date is None:
        return None
    query = (
        db.query(TaiwanStockQuoteSnapshot)
        .filter(TaiwanStockQuoteSnapshot.stock_id == stock_id)
        .filter(TaiwanStockQuoteSnapshot.trade_date == trade_date)
        .filter(TaiwanStockQuoteSnapshot.last_price.isnot(None))
    )
    if event_time_upper_bound is not None:
        query = query.filter(
            TaiwanStockQuoteSnapshot.quote_time <= event_time_upper_bound
        )
    candidates = (
        query.order_by(TaiwanStockQuoteSnapshot.quote_time.desc()).limit(100).all()
    )
    for candidate in candidates:
        message = _raw_message_for_row(candidate)
        actual_trade = resolve_twse_mis_actual_trade(
            expected_trade_date=trade_date,
            observation_trade_date=candidate.trade_date,
            provider_event_time=_taiwan_exchange_datetime(candidate.quote_time),
            trial_status=message.get("ts") if message is not None else None,
            last_trade_price=candidate.last_price,
            last_trade_volume_lots=_last_trade_volume_lots_for_row(candidate),
            cumulative_volume_lots=candidate.total_volume_lots,
        )
        if actual_trade["actual_trade_price_available"]:
            return candidate
    return None


def _auction_indicative_contract(
    row: TaiwanStockQuoteSnapshot | None,
    *,
    phase: str,
) -> dict[str, Any]:
    message = _raw_message_for_row(row)
    trial_status = (
        str(message.get("ts") or "").strip()
        if message is not None
        else ""
    )
    is_auction_phase = phase in {"preopen_auction", "closing_auction"}
    is_trial_snapshot = is_auction_phase and trial_status not in {"", "0"}
    price = _as_float(message.get("pz")) if is_trial_snapshot else None
    volume_lots = _as_int(message.get("ps")) if is_trial_snapshot else None
    if price is not None and price <= 0:
        price = None
    if volume_lots is not None and volume_lots < 0:
        volume_lots = None
    available = price is not None and volume_lots is not None
    partial = (price is not None or volume_lots is not None) and not available
    status = "available" if available else "partial" if partial else "not_provided"
    is_kgi = row is not None and row.provider == KGI_SUPERPY_PROVIDER
    return {
        "available": available,
        "price": price,
        "volume_lots": volume_lots,
        "status": status,
        "source": (
            KGI_SUPERPY_SOURCE
            if (available or partial) and is_kgi
            else TWSE_MIS_SOURCE
            if available or partial
            else None
        ),
        "price_source_field": (
            "close" if price is not None and is_kgi else "pz" if price is not None else None
        ),
        "volume_source_field": (
            "volume"
            if volume_lots is not None and is_kgi
            else "ps"
            if volume_lots is not None
            else None
        ),
        "status_source_field": (
            str(message.get("_kgi_indicative_status_source") or "simtrade")
            if is_trial_snapshot and is_kgi
            else "ts"
            if is_trial_snapshot
            else None
        ),
    }


def _freshness_for_row(
    row: TaiwanStockQuoteSnapshot | None,
    *,
    phase: str,
    source_error: str | None = None,
    source_error_detail: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    local_now = _local_now(now)
    expected_trade_date = _expected_trade_date_for_phase(phase, now=local_now)
    quote_at = _taiwan_exchange_datetime(row.quote_time) if row else None
    fetched_at = _local_now(row.fetched_at) if row and row.fetched_at else None
    age_seconds = (
        max(int((local_now - quote_at).total_seconds()), 0)
        if quote_at is not None
        else None
    )
    fetch_age_seconds = (
        max(int((local_now - fetched_at).total_seconds()), 0)
        if fetched_at is not None
        else None
    )
    trade_date_mismatch = bool(
        row is not None
        and expected_trade_date is not None
        and row.trade_date is not None
        and row.trade_date < expected_trade_date
    )
    is_live_phase = phase in LIVE_DEPTH_PHASES
    is_stale = bool(
        row is None
        or trade_date_mismatch
        or (age_seconds is None or age_seconds > TAIWAN_STOCK_QUOTE_DEPTH_LIVE_MAX_AGE_SECONDS)
        or source_error
    )

    if phase == "closed_waiting_preopen":
        presentation = taiwan_presentation_session(local_now)
        today_pending = presentation["state"] == "today_pending"
        return {
            "status": "empty",
            "is_live": False,
            "is_stale": False,
            "age_seconds": None,
            "fetch_age_seconds": None,
            "expected_trade_date": expected_trade_date,
            "message": (
                "今日交易日已建立，08:30 前行情尚未開始。"
                if today_pending
                else "05:00-08:00 顯示最近完成交易日，等待今日工作區切換。"
            ),
            "source_error": source_error,
            "source_error_detail": source_error_detail,
        }

    if row is None:
        return {
            "status": "source_unavailable" if source_error else "no_snapshot",
            "is_live": False,
            "is_stale": True,
            "age_seconds": None,
            "fetch_age_seconds": None,
            "expected_trade_date": expected_trade_date,
            "message": source_error or "尚無五檔快照。",
            "source_error": source_error,
            "source_error_detail": source_error_detail,
        }

    if source_error:
        status = "cached"
        message = "即時五檔來源暫時不可用，顯示最近快照。"
    elif trade_date_mismatch:
        status = "stale"
        message = "五檔快照交易日落後，請等待來源更新。"
    elif is_stale:
        status = "stale"
        message = "五檔快照已超過即時 freshness 門檻。"
    elif is_live_phase:
        status = "live"
        message = "五檔即時更新中。"
    elif phase in POST_CLOSE_PHASES:
        status = "final_snapshot"
        message = "顯示最近收盤快照。"
    else:
        status = "snapshot"
        message = "顯示最近五檔快照。"

    return {
        "status": status,
        "is_live": status == "live",
        "is_stale": is_stale,
        "age_seconds": age_seconds,
        "fetch_age_seconds": fetch_age_seconds,
        "expected_trade_date": expected_trade_date,
        "message": message,
        "source_error": source_error,
        "source_error_detail": source_error_detail,
    }


def _price_semantics_contract(
    *,
    row: TaiwanStockQuoteSnapshot | None,
    phase: str,
    freshness: dict[str, Any],
    depth_available: bool,
    best_bid_price: float | None,
    best_ask_price: float | None,
    refresh_outcome: str,
    observation: dict[str, Any],
    confirmed_trade_row: TaiwanStockQuoteSnapshot | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    local_now = _local_now(now)
    expected_trade_date = _expected_trade_date_for_phase(phase, now=local_now)
    current_row_has_trade = bool(
        row is not None
        and row.last_price is not None
        and observation.get("actual_trade_price_available")
        and expected_trade_date is not None
        and row.trade_date == expected_trade_date
    )
    current_snapshot_last_price = (
        row.last_price if current_row_has_trade and row is not None else None
    )
    selected_trade_row = (
        row if current_row_has_trade else confirmed_trade_row
    )
    last_trade_price = (
        selected_trade_row.last_price if selected_trade_row is not None else None
    )
    last_trade_time = (
        _taiwan_exchange_datetime(selected_trade_row.quote_time)
        if selected_trade_row is not None
        else None
    )
    last_trade_is_current_session = bool(
        selected_trade_row is not None
        and expected_trade_date is not None
        and selected_trade_row.trade_date == expected_trade_date
    )
    actual_trade_price_cached = bool(
        selected_trade_row is not None
        and row is not None
        and selected_trade_row.id != row.id
    )
    trade_provenance = _trade_price_provenance(selected_trade_row)
    provider_trade_field = trade_provenance.get("price_field")
    trade_provenance["selection"] = "same_session_cache" if actual_trade_price_cached else "current_snapshot"
    actual_trade_price_source = (
        f"same_session_snapshot_{provider_trade_field}"
        if actual_trade_price_cached and provider_trade_field
        else "same_session_cache" if actual_trade_price_cached
        else f"current_snapshot_{provider_trade_field}"
        if current_row_has_trade and provider_trade_field
        else None
    )
    actual_trade_occurred = bool(
        observation.get("actual_trade_occurred")
        or selected_trade_row is not None
    )
    fetched_at = (
        _local_now(row.fetched_at)
        if row is not None and row.fetched_at is not None
        else None
    )
    snapshot_time = fetched_at
    # A realtime provider snapshot can expose the final matched trade, but it
    # cannot promote itself to the completed official-close capability.  The
    # canonical daily result is applied later by the market-owned bundle.
    official_close_available = False

    if official_close_available:
        official_close_status = "confirmed"
    elif phase == "closing_auction":
        official_close_status = "closing_auction_pending"
    elif phase == "close_resolution":
        official_close_status = "pending"
    elif phase == "post_close_snapshot":
        official_close_status = "pending"
    elif phase == "market_closed":
        official_close_status = "unverified_latest_session"
    else:
        official_close_status = "not_available_yet"

    auction_phase = bool(observation.get("auction_applicable"))
    indicative = _auction_indicative_contract(row, phase=phase)
    auction_book_available = bool(
        auction_phase
        and depth_available
        and (best_bid_price is not None or best_ask_price is not None)
    )
    auction_indicative_available = bool(indicative["available"])
    auction_book_time = snapshot_time if auction_book_available else None
    last_trade_available = bool(
        last_trade_price is not None
        and last_trade_is_current_session
        and observation.get("instrument_phase")
        not in {"preopen_auction", "opening_auction_delayed"}
    )
    if phase == "preopen_auction":
        quote_semantics = (
            "preopen_indicative_match_and_depth"
            if auction_indicative_available and auction_book_available
            else "preopen_indicative_match"
            if auction_indicative_available
            else
            "preopen_depth_only"
            if auction_book_available
            else "preopen_unavailable"
        )
        price_available = False
    elif phase == "regular_live":
        quote_semantics = (
            "live_trade_and_depth"
            if last_trade_available and depth_available
            else "delayed_current_session_trade"
            if last_trade_available and freshness.get("status") != "live"
            else "live_trade_only"
            if last_trade_available
            else "live_depth_only"
            if depth_available
            else "current_session_unavailable"
        )
        price_available = last_trade_available
    elif phase == "closing_auction":
        quote_semantics = (
            "closing_auction_indicative_match_and_depth"
            if auction_indicative_available and auction_book_available
            else "closing_auction_indicative_match"
            if auction_indicative_available
            else
            "closing_auction_depth_only"
            if auction_book_available
            else "closing_auction_last_trade"
            if last_trade_available
            else "closing_auction_pending"
        )
        price_available = last_trade_available
    elif phase == "close_resolution":
        quote_semantics = (
            "close_resolution_candidate"
            if last_trade_available
            else "close_resolution_pending"
        )
        price_available = last_trade_available
    elif phase in POST_CLOSE_PHASES:
        quote_semantics = (
            "official_close"
            if official_close_available
            else "official_close_pending"
            if phase == "post_close_snapshot"
            else "latest_session_close_unverified"
        )
        price_available = official_close_available
    else:
        quote_semantics = "unavailable"
        price_available = False
    delivery_status = (
        "official_close"
        if official_close_available
        else "official_close_pending"
        if phase == "post_close_snapshot"
        else "closing_auction"
        if phase == "closing_auction"
        else "close_resolution"
        if phase == "close_resolution"
        else "live_depth_only"
        if phase == "preopen_auction" and depth_available
        else str(freshness.get("status") or "unavailable")
    )

    return {
        "market_calendar_phase": observation.get("market_calendar_phase"),
        "instrument_phase": observation.get("instrument_phase"),
        "observation_reason_code": observation.get("reason_code"),
        "actual_trade_reason_code": observation.get("actual_trade_reason_code"),
        "actual_trade_occurred": actual_trade_occurred,
        "actual_trade_price_cached": actual_trade_price_cached,
        "actual_trade_price_source": actual_trade_price_source,
        "actual_trade_price_lineage": trade_provenance,
        "actual_trade_price_as_of": (
            last_trade_time if last_trade_available else None
        ),
        "quote_semantics": quote_semantics,
        "observation_semantics": quote_semantics,
        "delivery_status": delivery_status,
        "fallback_used": False,
        "price_available": price_available,
        "last_trade_available": last_trade_available,
        "last_trade_price": (
            last_trade_price if last_trade_available else None
        ),
        "last_trade_time": (
            last_trade_time if last_trade_available else None
        ),
        "last_trade_is_current_session": last_trade_is_current_session,
        "last_trade_before_auction": bool(
            phase == "closing_auction" and last_trade_available
        ),
        "snapshot_time": snapshot_time,
        "snapshot_time_basis": "provider_response_received_at",
        "provider_event_time": last_trade_time,
        "auction_book_available": auction_book_available,
        "auction_book_status": (
            "depth_and_indicative_match"
            if auction_book_available and auction_indicative_available
            else "depth_only"
            if auction_book_available
            else "unavailable"
        ),
        "auction_book_time": auction_book_time,
        "auction_best_bid": (
            best_bid_price if auction_book_available else None
        ),
        "auction_best_ask": (
            best_ask_price if auction_book_available else None
        ),
        "auction_indicative_available": auction_indicative_available,
        "auction_indicative_status": indicative["status"],
        "auction_indicative_source": indicative["source"],
        "auction_phase": phase if auction_phase else None,
        "auction_event_time": (
            auction_book_time if auction_book_available else None
        ),
        "indicative_match_available": auction_indicative_available,
        "indicative_match_price": indicative["price"],
        "indicative_match_volume_lots": indicative["volume_lots"],
        "indicative_match_price_source_field": indicative["price_source_field"],
        "indicative_match_volume_source_field": indicative["volume_source_field"],
        "indicative_match_status_source_field": indicative["status_source_field"],
        "indicative_unmatched_buy_volume_lots": None,
        "indicative_unmatched_sell_volume_lots": None,
        "indicative_match_status": indicative["status"],
        "indicative_price_available": indicative["price"] is not None,
        "indicative_price": indicative["price"],
        "indicative_bid": None,
        "indicative_ask": None,
        "official_close_available": official_close_available,
        "official_close_status": official_close_status,
        "official_close_price": (
            current_snapshot_last_price if official_close_available else None
        ),
        "official_close_trade_date": (
            row.trade_date if row is not None and official_close_available else None
        ),
        "official_close_source": (
            TWSE_MIS_SOURCE if official_close_available else None
        ),
    }


def _empty_response(
    *,
    stock: StockMaster,
    phase: str,
    source_error: str | None = None,
    source_error_detail: dict[str, Any] | None = None,
    now: datetime | None = None,
    refresh_outcome: str = "not_attempted",
) -> dict[str, Any]:
    calendar_status = build_taiwan_calendar_status(now=now)
    market_status = market_status_from_session(calendar_status)
    session = calendar_status.get("session") if isinstance(calendar_status.get("session"), dict) else {}
    presentation = taiwan_presentation_session(now)
    observation = _observation_for_row(None, clock_phase=phase, now=now)
    effective_phase = str(observation["legacy_session_phase"])
    freshness = _freshness_for_row(
        None,
        phase=effective_phase,
        source_error=source_error,
        source_error_detail=source_error_detail,
        now=now,
    )
    semantics = _price_semantics_contract(
        row=None,
        phase=effective_phase,
        freshness=freshness,
        depth_available=False,
        best_bid_price=None,
        best_ask_price=None,
        refresh_outcome=refresh_outcome,
        observation=observation,
        now=now,
    )
    if effective_phase == "post_close_snapshot" and not source_error:
        freshness["status"] = "official_close_pending"
        # A presentation transition does not supply a new observation.
        freshness["is_stale"] = True
        freshness["message"] = (
            "The closing auction has ended, but an official close snapshot "
            "has not been confirmed yet."
        )
    depth_contract = _depth_contract(
        bid_levels=[],
        ask_levels=[],
        depth_available=False,
    )
    volume_contract = build_taiwan_quote_volume_contract(
        snapshot_trade_date=None,
        cumulative_volume_lots=None,
    )
    return {
        "stock_id": stock.stock_id,
        "stock_name": stock.stock_name,
        "market": stock.market,
        "provider": TWSE_MIS_PROVIDER,
        "source": "unavailable" if source_error else TWSE_MIS_SOURCE,
        "source_url": None,
        "exchange_channel": None,
        "session_phase": effective_phase,
        "presentation_trade_date": presentation["trade_date"],
        "presentation_session_state": presentation["state"],
        "presentation_session_transition_at": presentation["next_transition_at"],
        "market_status": market_status,
        "timezone": calendar_status.get("timezone"),
        "session_start": session.get("open_time"),
        "session_end": session.get("close_time"),
        "holiday_name": calendar_status.get("holiday_name"),
        "phase_label": (
            "今日待開盤"
            if presentation["state"] == "today_pending"
            else PHASE_LABELS.get(effective_phase, effective_phase)
        ),
        "trade_date": None,
        "quote_time": None,
        "snapshot_time": None,
        "provider_event_time": None,
        "fetched_at": None,
        "last_price": None,
        "previous_close": None,
        "open_price": None,
        "high_price": None,
        "low_price": None,
        "change": None,
        "change_pct": None,
        **volume_contract,
        "best_bid_price": None,
        "best_bid_size_lots": None,
        "best_ask_price": None,
        "best_ask_size_lots": None,
        "bid_total_size_lots": None,
        "ask_total_size_lots": None,
        "spread": None,
        "spread_pct": None,
        "bid_levels": [],
        "ask_levels": [],
        "depth_available": False,
        **depth_contract,
        "ohlc_summary": {
            "open": None,
            "high": None,
            "low": None,
            "last": None,
            "previous_close": None,
            "event_time": None,
            "semantics": "unavailable",
        },
        "refresh_outcome": refresh_outcome,
        **semantics,
        **_official_close_precision_contract(
            None,
            official_close_available=False,
        ),
        "freshness": freshness,
    }


def _row_to_response(
    db: Session,
    row: TaiwanStockQuoteSnapshot,
    *,
    official_daily_bar: Any | None = None,
    phase: str,
    source_error: str | None = None,
    source_error_detail: dict[str, Any] | None = None,
    now: datetime | None = None,
    suppress_depth: bool = False,
    refresh_outcome: str = "not_attempted",
) -> dict[str, Any]:
    presentation = taiwan_presentation_session(now)
    observation = _observation_for_row(row, clock_phase=phase, now=now)
    effective_phase = str(observation["legacy_session_phase"])
    bid_levels = [] if suppress_depth else _loads_levels(row.bid_levels_json)
    ask_levels = [] if suppress_depth else _loads_levels(row.ask_levels_json)
    freshness = _freshness_for_row(
        row,
        phase=effective_phase,
        source_error=source_error,
        source_error_detail=source_error_detail,
        now=now,
    )
    depth_available = bool(
        (bid_levels or ask_levels)
        and effective_phase in LIVE_DEPTH_PHASES
        and freshness.get("is_live")
    )
    calendar_status = build_taiwan_calendar_status(now=now)
    market_status = market_status_from_session(calendar_status)
    session = calendar_status.get("session") if isinstance(calendar_status.get("session"), dict) else {}
    confirmed_trade_row = None
    if row.last_price is None:
        confirmed_trade_row = _latest_confirmed_same_session_trade(
            db,
            stock_id=row.stock_id,
            trade_date=_expected_trade_date_for_phase(effective_phase, now=now),
            event_time_upper_bound=row.quote_time,
        )
    if confirmed_trade_row is not None:
        observation = _observation_for_row(
            row, clock_phase=phase, now=now, confirmed_trade_row=confirmed_trade_row,
        )
    semantics = _price_semantics_contract(
        row=row,
        phase=effective_phase,
        freshness=freshness,
        depth_available=depth_available,
        best_bid_price=row.best_bid_price,
        best_ask_price=row.best_ask_price,
        refresh_outcome=refresh_outcome,
        observation=observation,
        confirmed_trade_row=confirmed_trade_row,
        now=now,
    )
    if semantics["official_close_available"]:
        if not freshness.get("is_stale"):
            freshness["status"] = "official_close"
        freshness["is_live"] = False
        freshness["message"] = (
            "The latest completed regular-session close is confirmed."
        )
    elif (
        effective_phase == "post_close_snapshot"
        and not freshness.get("source_error")
        and not freshness.get("is_stale")
    ):
        freshness["status"] = "official_close_pending"
        freshness["is_live"] = False
        freshness["message"] = (
            "The closing auction has ended, but an official close snapshot "
            "has not been confirmed yet."
        )
    depth_contract = _depth_contract(
        bid_levels=bid_levels,
        ask_levels=ask_levels,
        depth_available=depth_available,
    )
    close_precision = _official_close_precision_contract(
        row,
        official_close_available=bool(semantics["official_close_available"]),
    )
    snapshot_time = _local_now(row.fetched_at)
    provider_event_time = _taiwan_exchange_datetime(row.quote_time)
    served_at = _local_now(now)
    event_age_seconds = (
        max(
            0.0,
            (served_at - provider_event_time).total_seconds(),
        )
        if provider_event_time is not None
        else None
    )
    daily_volume = getattr(official_daily_bar, "volume", None)
    daily_volume_shares = (
        int(daily_volume.value)
        if daily_volume is not None
        and daily_volume.unit is QuantityUnit.SHARE
        else None
    )
    daily_volume_trade_date = (
        official_daily_bar.end_at.astimezone(TAIWAN_TZ).date()
        if official_daily_bar is not None
        else None
    )
    daily_volume_source = (
        official_daily_bar.lineage.source
        if official_daily_bar is not None
        else None
    )
    volume_contract = build_taiwan_quote_volume_contract(
        snapshot_trade_date=row.trade_date,
        cumulative_volume_lots=(
            None if effective_phase == "preopen_auction" else row.total_volume_lots
        ),
        last_trade_volume_lots=(
            None
            if effective_phase == "preopen_auction"
            else _last_trade_volume_lots_for_row(row)
        ),
        official_daily_trade_date=(
            daily_volume_trade_date
        ),
        official_daily_volume_shares=daily_volume_shares,
        official_daily_volume_source=daily_volume_source,
        provider=row.provider,
        cumulative_volume_source_field=(
            "total_volume" if row.provider == KGI_SUPERPY_PROVIDER else "v"
        ),
        last_trade_volume_source_field=(
            "volume" if row.provider == KGI_SUPERPY_PROVIDER else "tv"
        ),
    )

    return {
        "stock_id": row.stock_id,
        "stock_name": row.stock_name,
        "market": row.market,
        "provider": row.provider,
        "source": row.source,
        "source_url": row.source_url,
        "exchange_channel": row.exchange_channel,
        "session_phase": effective_phase,
        "presentation_trade_date": presentation["trade_date"],
        "presentation_session_state": presentation["state"],
        "presentation_session_transition_at": presentation["next_transition_at"],
        "market_status": market_status,
        "timezone": calendar_status.get("timezone"),
        "session_start": session.get("open_time"),
        "session_end": session.get("close_time"),
        "holiday_name": calendar_status.get("holiday_name"),
        "phase_label": PHASE_LABELS.get(effective_phase, effective_phase),
        "trade_date": row.trade_date,
        "quote_time": provider_event_time,
        "quote_time_basis": "provider_exchange_event_time",
        "snapshot_time": snapshot_time,
        "snapshot_time_basis": "omi_fetch_completed_at",
        "provider_event_time": provider_event_time,
        "event_time": provider_event_time,
        "fetched_at": snapshot_time,
        "received_at": snapshot_time,
        "served_at": served_at,
        "event_age_seconds": event_age_seconds,
        "provider_delay_ms": None,
        "network_latency_ms": None,
        "last_price": semantics["last_trade_price"],
        "previous_close": row.previous_close,
        "open_price": row.open_price,
        "high_price": row.high_price,
        "low_price": row.low_price,
        "change": (
            semantics["last_trade_price"] - row.previous_close
            if semantics["last_trade_price"] is not None
            and row.previous_close is not None
            else None
        ),
        "change_pct": _percent_change(
            (
                semantics["last_trade_price"] - row.previous_close
                if semantics["last_trade_price"] is not None
                and row.previous_close is not None
                else None
            ),
            row.previous_close,
        ),
        **_headline_contract(
            price=semantics["last_trade_price"],
            reference_price=row.previous_close,
            event_time=provider_event_time,
            trade_date=row.trade_date,
            basis="last_trade",
            finalization="intraday",
            authority=(
                "broker"
                if row.provider == KGI_SUPERPY_PROVIDER
                else "exchange_feed"
            ),
            source=row.source,
            decision_usable=bool(
                semantics["last_trade_available"]
                and not freshness.get("is_stale")
            ),
        ),
        **volume_contract,
        "best_bid_price": row.best_bid_price,
        "best_bid_size_lots": row.best_bid_size_lots,
        "best_ask_price": row.best_ask_price,
        "best_ask_size_lots": row.best_ask_size_lots,
        "bid_total_size_lots": row.bid_total_size_lots,
        "ask_total_size_lots": row.ask_total_size_lots,
        "spread": row.spread,
        "spread_pct": row.spread_pct,
        "bid_levels": bid_levels,
        "ask_levels": ask_levels,
        "depth_available": depth_available,
        **depth_contract,
        "ohlc_summary": {
            "open": row.open_price,
            "high": row.high_price,
            "low": row.low_price,
            "last": (
                semantics["last_trade_price"]
                if semantics["last_trade_available"]
                or semantics["official_close_available"]
                else None
            ),
            "previous_close": row.previous_close,
            "event_time": _taiwan_exchange_datetime(row.quote_time),
            "semantics": (
                "current_session_to_date"
                if effective_phase in LIVE_DEPTH_PHASES
                else "latest_completed_session"
                if semantics["official_close_available"]
                else "provider_snapshot_unconfirmed"
            ),
        },
        "refresh_outcome": refresh_outcome,
        **semantics,
        **close_precision,
        "freshness": freshness,
    }


def _resolved_quote_row(
    db: Session,
    result: Any,
) -> TaiwanStockQuoteSnapshot | None:
    quote = getattr(result.resolved, "quote", None)
    observation_id = quote.lineage.observation_id if quote is not None else None
    prefix = "taiwan_stock_quote_snapshot:"
    if not observation_id or not observation_id.startswith(prefix):
        return None
    try:
        row_id = int(observation_id.removeprefix(prefix))
    except ValueError:
        return None
    return (
        db.query(TaiwanStockQuoteSnapshot)
        .filter(TaiwanStockQuoteSnapshot.id == row_id)
        .first()
    )


def _quantity_lots(quantity: Quantity | None) -> int | None:
    if quantity is None:
        return None
    if (
        quantity.original_unit is QuantityUnit.BOARD_LOT
        and quantity.original_value is not None
    ):
        return int(quantity.original_value)
    if quantity.unit is QuantityUnit.BOARD_LOT:
        return int(quantity.value)
    if quantity.unit is QuantityUnit.SHARE:
        return int(quantity.value / 1000)
    return None


def _depth_level_projection(level: Any) -> dict[str, Any]:
    quantity_lots = _quantity_lots(level.quantity)
    return {
        "level": level.level,
        "price": float(level.price) if level.price is not None else None,
        "price_status": level.price_state.value,
        "size_lots": quantity_lots,
        "volume_lots": quantity_lots,
        "order_count": None,
        "order_count_status": "not_provided",
    }


def project_taiwan_closing_depth_snapshot(
    result: Any,
    *,
    phase: str,
) -> dict[str, Any]:
    """Project a persisted closing-session book as historical, non-tradable evidence."""

    depth = getattr(result.resolved, "depth", None)
    event_time = depth.lineage.event_at if depth is not None else None
    selected_session = getattr(result.resolved.health, "selected_session", None)
    expected_trade_date = _expected_trade_date_for_phase(
        phase,
        now=getattr(result.requirement, "requested_at", None),
    )
    available = bool(
        depth is not None
        and phase in {"close_resolution", "post_close_snapshot"}
        and selected_session
        in {MarketSession.CLOSING_AUCTION, MarketSession.CLOSE_RESOLUTION}
        and event_time is not None
        and event_time.astimezone(TAIWAN_TZ).date() == expected_trade_date
        and (depth.bids or depth.asks)
    )
    return {
        "available": available,
        "status": (
            "available"
            if available
            else "not_applicable"
            if phase not in {"close_resolution", "post_close_snapshot"}
            else "unavailable"
        ),
        "semantics": "closing_session_snapshot" if available else "unavailable",
        "event_time": event_time if available else None,
        "trade_date": (
            event_time.astimezone(TAIWAN_TZ).date()
            if available and event_time is not None
            else None
        ),
        "provider": depth.lineage.provider if available and depth is not None else None,
        "source": depth.lineage.source if available and depth is not None else None,
        "session": (
            selected_session.value
            if available and selected_session is not None
            else None
        ),
        "bid_level_count": len(depth.bids) if available and depth is not None else 0,
        "ask_level_count": len(depth.asks) if available and depth is not None else 0,
        "decision_usable": False,
    }


def _apply_resolved_depth(
    payload: dict[str, Any],
    result: Any,
    *,
    phase: str,
) -> None:
    depth = getattr(result.resolved, "depth", None)
    usable = bool(depth is not None and result.resolved.health.facts_usable)
    live_available = usable and phase in LIVE_DEPTH_PHASES
    selected_freshness = _component_evidence(result, depth)["freshness"]
    depth_event_time = (
        depth.lineage.event_at if depth is not None else None
    )
    snapshot = project_taiwan_closing_depth_snapshot(result, phase=phase)
    snapshot_available = bool(snapshot["available"])
    visible = live_available or snapshot_available
    bid_levels = (
        [_depth_level_projection(level) for level in depth.bids]
        if visible
        else []
    )
    ask_levels = (
        [_depth_level_projection(level) for level in depth.asks]
        if visible
        else []
    )
    depth_contract = _depth_contract(
        bid_levels=bid_levels,
        ask_levels=ask_levels,
        depth_available=visible,
    )
    if snapshot_available:
        depth_contract.update(
            {
                "bid_depth_status": "closing_session_snapshot",
                "ask_depth_status": "closing_session_snapshot",
            }
        )
    best_bid = _first_price_level(bid_levels)
    best_ask = _first_price_level(ask_levels)
    payload.update(
        {
            "bid_levels": bid_levels,
            "ask_levels": ask_levels,
            "depth_available": live_available,
            "depth_live_available": live_available and selected_freshness["is_live"],
            "depth_snapshot_available": snapshot_available,
            "depth_snapshot_status": (
                snapshot["status"]
            ),
            "depth_snapshot_semantics": snapshot["semantics"],
            "depth_snapshot_event_time": snapshot["event_time"],
            "depth_snapshot_trade_date": snapshot["trade_date"],
            "depth_snapshot_provider": snapshot["provider"],
            "depth_snapshot_source": snapshot["source"],
            "depth_snapshot_session": snapshot["session"],
            "depth_snapshot_decision_usable": False,
            "best_bid_price": best_bid.get("price") if best_bid else None,
            "best_bid_size_lots": best_bid.get("size_lots") if best_bid else None,
            "best_ask_price": best_ask.get("price") if best_ask else None,
            "best_ask_size_lots": best_ask.get("size_lots") if best_ask else None,
            "bid_total_size_lots": depth_contract["top5_bid_volume_lots"],
            "ask_total_size_lots": depth_contract["top5_ask_volume_lots"],
            "spread": (
                best_ask["price"] - best_bid["price"]
                if best_bid and best_ask
                else None
            ),
            "depth_event_time": depth_event_time,
            **depth_contract,
        }
    )


def _apply_resolved_auction(payload: dict[str, Any], result: Any) -> None:
    auction = getattr(result.resolved, "auction", None)
    if auction is None or not result.resolved.health.facts_usable:
        return
    indicative_lots = _quantity_lots(auction.indicative_quantity)
    payload.update(
        {
            "auction_indicative_available": auction.indicative_price is not None,
            "auction_indicative_status": auction.state.value,
            "auction_indicative_source": auction.lineage.source,
            "auction_phase": auction.auction_type.value,
            "auction_event_time": auction.lineage.event_at,
            "indicative_match_available": auction.indicative_price is not None,
            "indicative_match_price": (
                float(auction.indicative_price)
                if auction.indicative_price is not None
                else None
            ),
            "indicative_match_volume_lots": indicative_lots,
            "indicative_match_price_source_field": "canonical.indicative_price",
            "indicative_match_volume_source_field": "canonical.indicative_quantity",
            "indicative_match_status_source_field": "canonical.state",
            "indicative_match_status": auction.state.value,
            "indicative_price_available": auction.indicative_price is not None,
            "indicative_price": (
                float(auction.indicative_price)
                if auction.indicative_price is not None
                else None
            ),
            "indicative_bid": (
                float(auction.best_bid.price)
                if auction.best_bid is not None
                and auction.best_bid.price is not None
                else None
            ),
            "indicative_ask": (
                float(auction.best_ask.price)
                if auction.best_ask is not None
                and auction.best_ask.price is not None
                else None
            ),
            "last_trade_before_auction": bool(payload.get("last_trade_available")),
        }
    )


def _finalize_shared_projection_semantics(
    payload: dict[str, Any],
    *,
    phase: str,
    session_close: dict[str, object] | None = None,
    requested_at: datetime | None = None,
) -> None:
    """Recompute compatibility semantics after typed depth/auction projection.

    ``_row_to_response`` intentionally suppresses the legacy JSON depth columns.
    Its first-pass semantics therefore cannot know whether Shared Data Core later
    selected a typed depth candidate.  Keep this finalizer presentation-only and
    derive it exclusively from already-resolved observations.
    """

    depth_available = bool(payload.get("depth_available"))
    last_trade_available = bool(payload.get("last_trade_available"))
    # Presentation phase may advance while the selected observation stays old.
    # Only an event from this auction window can represent its order book.
    def event_datetime(value: Any) -> datetime | None:
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                return None
        return _taiwan_exchange_datetime(value) if isinstance(value, datetime) else None

    depth_at = event_datetime(payload.get("depth_event_time"))
    trade_at = event_datetime(payload.get("last_trade_time"))
    local_now = _local_now(requested_at)
    if (payload.get("instrument_phase") in {"awaiting_first_trade", "unknown"}
        and payload.get("actual_trade_occurred")):
        # Canonical breadth-backed quotes can arrive after the empty legacy
        # projection. Reclassify with the confirmed fact, preserving its clock.
        observation = resolve_twse_mis_observation(
            request_now=local_now,
            market_calendar_phase=taiwan_market_session_phase(local_now),
            legacy_clock_phase=phase,
            provider_event_time=trade_at,
            trial_status=payload.get("trial_status"),
            indicative_price=None,
            indicative_volume_lots=None,
            last_trade_price=None,
            cumulative_volume_lots=None,
            confirmed_trade_occurred=True,
            confirmed_trade_price_available=last_trade_available,
        )
        payload["instrument_phase"] = observation["instrument_phase"]
        payload["observation_reason_code"] = observation["reason_code"]
    event_phase = taiwan_market_session_phase(depth_at) if depth_at else None
    expected_event_phase = "preopen" if phase == "preopen_auction" else phase
    payload["last_trade_before_auction"] = bool(
        phase == "closing_auction" and last_trade_available and trade_at
        and trade_at.date() == local_now.date()
        and taiwan_market_session_phase(trade_at) == "regular"
    )
    indicative_available = bool(
        payload.get("auction_indicative_available")
        or payload.get("indicative_match_available")
    )
    auction_phase = phase in {"preopen_auction", "closing_auction"}
    auction_book_available = bool(
        auction_phase
        and depth_available
        and depth_at is not None
        and depth_at.date() == local_now.date()
        and event_phase == expected_event_phase
        and (
            payload.get("best_bid_price") is not None
            or payload.get("best_ask_price") is not None
        )
    )
    payload.update(
        {
            "auction_book_available": auction_book_available,
            "auction_book_status": (
                "depth_and_indicative_match"
                if auction_book_available and indicative_available
                else "depth_only"
                if auction_book_available
                else "unavailable"
            ),
            "auction_book_time": (
                payload.get("depth_event_time")
                if auction_book_available
                else None
            ),
            "auction_best_bid": (
                payload.get("best_bid_price")
                if auction_book_available
                else None
            ),
            "auction_best_ask": (
                payload.get("best_ask_price")
                if auction_book_available
                else None
            ),
        }
    )
    if auction_book_available and payload.get("auction_event_time") is None:
        payload["auction_event_time"] = payload.get("depth_event_time")

    if phase == "preopen_auction":
        semantics = (
            "preopen_indicative_match_and_depth"
            if indicative_available and auction_book_available
            else "preopen_indicative_match"
            if indicative_available
            else "preopen_depth_only"
            if auction_book_available
            else "preopen_unavailable"
        )
        delivery_status = "live_depth_only" if depth_available else "unavailable"
        payload["price_available"] = False
    elif phase == "regular_live":
        semantics = (
            "live_trade_and_depth"
            if last_trade_available and depth_available
            else "delayed_current_session_trade"
            if last_trade_available
            and payload.get("freshness", {}).get("status") != "live"
            else "live_trade_only"
            if last_trade_available
            else "live_depth_only"
            if depth_available
            else "current_session_unavailable"
        )
        delivery_status = str(
            payload.get("freshness", {}).get("status") or "unavailable"
        )
        payload["price_available"] = last_trade_available
    elif phase == "closing_auction":
        semantics = (
            "closing_auction_indicative_match_and_depth"
            if indicative_available and auction_book_available
            else "closing_auction_indicative_match"
            if indicative_available
            else "closing_auction_depth_only"
            if auction_book_available
            else "closing_auction_last_trade"
            if last_trade_available
            else "closing_auction_pending"
        )
        delivery_status = "closing_auction"
        payload["price_available"] = last_trade_available
    elif phase == "close_resolution":
        semantics = (
            "close_resolution_candidate"
            if last_trade_available
            else "close_resolution_pending"
        )
        delivery_status = "close_resolution"
        payload["price_available"] = last_trade_available
    elif phase in POST_CLOSE_PHASES:
        # The session close is a separate resolved projection. It can own the
        # post-close headline while official daily remains pending.
        session_close_available = bool(
            isinstance(session_close, dict)
            and session_close.get("available") is True
        )
        if session_close_available:
            session_trade_date = session_close.get("trade_date")
            if isinstance(session_trade_date, datetime):
                session_trade_date = session_trade_date.date()
            elif isinstance(session_trade_date, str):
                try:
                    session_trade_date = date.fromisoformat(session_trade_date)
                except ValueError:
                    session_trade_date = None
            official_daily_released = bool(
                isinstance(session_trade_date, date)
                and session_trade_date
                <= expected_daily_price_date(now=_local_now(requested_at))
            )
            official_close_status = (
                "unavailable_after_release"
                if official_daily_released
                else "pending"
                if phase == "post_close_snapshot"
                else "unverified_latest_session"
            )
            semantics = "completed_session_close"
            delivery_status = "session_final"
            session_price = session_close.get("price")
            payload.update(
                {
                    "session_close_available": True,
                    "session_close_status": session_close.get("status"),
                    "session_close_price": session_price,
                    "session_close_trade_date": session_close.get("trade_date"),
                    "session_close_event_time": session_close.get("event_time"),
                    "session_close_confirmed_at": session_close.get("confirmed_at"),
                    "price_available": True,
                    **_headline_contract(
                        price=session_price,
                        reference_price=payload.get("previous_close"),
                        event_time=session_close.get("event_time"),
                        trade_date=session_close.get("trade_date"),
                        basis="session_close",
                        finalization=str(
                            session_close.get("finalization")
                            or session_close.get("status")
                            or "session_final"
                        ),
                        authority=str(
                            session_close.get("authority")
                            or "market_data_provider"
                        ),
                        source=(
                            str(session_close.get("source"))
                            if session_close.get("source") is not None
                            else None
                        ),
                        decision_usable=bool(
                            session_close.get("decision_usable", True)
                        ),
                    ),
                }
            )
            freshness = payload.get("freshness")
            if isinstance(freshness, dict):
                freshness.update(
                    {
                        "status": freshness.get("status") if freshness.get("is_stale") else "session_final",
                        "is_live": False,
                        "expected_trade_date": session_close.get("trade_date"),
                        "message": (
                            "The Taiwan session close is confirmed, but the "
                            "released official daily EOD evidence is unavailable."
                            if official_daily_released
                            else "The current Taiwan session close is confirmed; "
                            "official daily EOD publication remains pending."
                        ),
                    }
                )
        else:
            official_close_status = (
                "pending"
                if phase == "post_close_snapshot"
                else "unverified_latest_session"
            )
            semantics = (
                "session_close_unavailable"
                if phase == "post_close_snapshot"
                else "latest_session_close_unverified"
            )
            delivery_status = semantics
            payload.update(
                {
                    "session_close_available": False,
                    "session_close_status": (
                        session_close.get("status")
                        if isinstance(session_close, dict)
                        else "unavailable"
                    ),
                    "session_close_price": None,
                    "price_available": False,
                }
            )
        payload.update(
            {
                "official_close_available": False,
                "official_close_status": official_close_status,
                "official_close_price": None,
            }
        )
    else:
        semantics = "unavailable"
        delivery_status = "unavailable"
        payload["price_available"] = False

    payload.update(
        {
            "quote_semantics": semantics,
            "observation_semantics": semantics,
            "delivery_status": delivery_status,
        }
    )


def _component_evidence(result: Any, observation: Any) -> dict[str, Any]:
    lineage = getattr(observation, "lineage", None)
    health = result.resolved.health
    selected = next((
        candidate for candidate in getattr(result.resolved, "candidates", ())
        if candidate.provider == health.selected_provider
        and candidate.source == health.selected_source
        and candidate.event_at == health.selected_event_at
    ), None)
    freshness = selected.freshness if selected is not None else EvidenceFreshness.UNKNOWN
    if health.status is ResolvedEvidenceStatus.STALE:
        freshness = EvidenceFreshness.STALE
    current = bool(
        observation is not None
        and health.status in {ResolvedEvidenceStatus.SELECTED, ResolvedEvidenceStatus.FALLBACK, ResolvedEvidenceStatus.PARTIAL}
        and freshness in {EvidenceFreshness.LIVE, EvidenceFreshness.FRESH}
    )
    requested_at = result.requirement.requested_at
    def age(value):
        return max(0, int((requested_at - value).total_seconds())) if value is not None else None
    return {
        "result_kind": result.result_kind,
        "acquisition": result.acquisition.model_dump(mode="json"),
        "latest_observation_lineage": (
            observation.latest_observation_lineage.model_dump(mode="json")
            if getattr(observation, "latest_observation_lineage", None) is not None else None
        ),
        "provider": (
            lineage.provider
            if lineage is not None
            else result.resolved.health.selected_provider
        ),
        "source": (
            lineage.source
            if lineage is not None
            else result.resolved.health.selected_source
        ),
        "event_at": getattr(lineage, "event_at", None),
        "lineage": (
            lineage.model_dump(mode="json") if lineage is not None else None
        ),
        "resolved_health": result.resolved.health.model_dump(mode="json"),
        "provider_health": [item.model_dump(mode="json") for item in result.provider_health],
        "freshness": {
            "status": freshness.value,
            "is_current": current,
            "is_live": current and freshness is EvidenceFreshness.LIVE,
            "basis": result.requirement.freshness.basis.value,
            "age_seconds": age(getattr(lineage, "event_at", None)),
            "receipt_age_seconds": age(getattr(lineage, "received_at", None)),
            "fetch_age_seconds": age(getattr(lineage, "fetched_at", None)),
        },
        "dataset_health": (
            result.dataset_health.model_dump(mode="json")
            if result.dataset_health is not None
            else None
        ),
        "candidate_rejections": [
            item.model_dump(mode="json") for item in result.candidate_rejections
        ],
        "limitations": list(
            dict.fromkeys(
                (*result.limitations, *result.resolved.health.limitations)
            )
        ),
    }


def _official_close_component_evidence(result: Any) -> dict[str, Any]:
    bar = result.resolved.bars[-1] if result.resolved.bars else None
    evidence = _component_evidence(result, bar)
    raw_close = format(bar.close_price, "f") if bar is not None else None
    precision = (
        max(-bar.close_price.as_tuple().exponent, 0)
        if bar is not None
        else None
    )
    return {
        **evidence,
        "available": bool(bar is not None and result.resolved.health.facts_usable),
        "price": bar.close_price if bar is not None else None,
        "trade_date": (
            bar.end_at.astimezone(TAIWAN_TZ).date()
            if bar is not None
            else None
        ),
        "raw": raw_close,
        "display": raw_close,
        "precision": precision,
        "observation_semantics": "latest_completed_official_daily_close",
        "decision_usable": bool(result.resolved.health.research_usable),
    }


def _apply_resolved_official_close(
    response: dict[str, Any],
    result: Any,
    *,
    requested_at: datetime,
) -> None:
    """Promote only the canonical daily owner to current official close."""

    bar = result.resolved.bars[-1] if result.resolved.bars else None
    if bar is None or not result.resolved.health.facts_usable:
        return
    local_now = _local_now(requested_at)
    trade_date = bar.end_at.astimezone(TAIWAN_TZ).date()
    expected_date = expected_daily_price_date(now=local_now)
    phase = str(response.get("session_phase") or "")
    if phase not in POST_CLOSE_PHASES:
        return
    expected_session_date = _expected_trade_date_for_phase(phase, local_now)
    if trade_date != expected_session_date or trade_date > expected_date:
        return
    status = (
        "confirmed"
        if expected_session_date == local_now.date()
        else "confirmed_latest_session"
    )

    raw_close = format(bar.close_price, "f")
    response.update(
        {
            "official_close_available": True,
            "official_close_status": status,
            "official_close_price": bar.close_price,
            "official_close_trade_date": trade_date,
            "official_close_source": bar.lineage.source,
            "official_close_raw": raw_close,
            "official_close_display": raw_close,
            "official_close_precision": max(
                -bar.close_price.as_tuple().exponent,
                0,
            ),
            "official_close_precision_semantics": (
                "canonical_daily_decimal_preserved"
            ),
            "quote_semantics": (
                "official_close"
                if status == "confirmed"
                else "latest_completed_session_close"
            ),
            "observation_semantics": (
                "official_close"
                if status == "confirmed"
                else "latest_completed_session_close"
            ),
            "delivery_status": (
                "official_close"
                if status == "confirmed"
                else "latest_completed_session"
            ),
            "price_available": True,
            **_headline_contract(
                price=bar.close_price,
                reference_price=(
                    bar.close_price - bar.price_change
                    if bar.price_change is not None
                    else response.get("previous_close")
                ),
                event_time=bar.lineage.event_at,
                trade_date=trade_date,
                basis="official_close",
                finalization=bar.finalization.value,
                authority="exchange_official",
                source=bar.lineage.source,
                decision_usable=bool(result.resolved.health.research_usable),
            ),
        }
    )
    freshness = response.get("freshness")
    if isinstance(freshness, dict):
        freshness.update(
            {
                "status": (
                    freshness.get("status")
                    if freshness.get("is_stale")
                    else
                    "official_close"
                    if status == "confirmed"
                    else "latest_completed_session"
                ),
                "is_live": False,
                "message": "Canonical official daily close is available.",
            }
        )
    ohlc_summary = response.get("ohlc_summary")
    if isinstance(ohlc_summary, dict):
        ohlc_summary.update(
            {
                "last": bar.close_price,
                "event_time": bar.lineage.event_at,
                "semantics": "latest_completed_session",
            }
        )


def _apply_headline_compatibility_aliases(response: dict[str, Any]) -> None:
    """Keep legacy price fields aligned with the selected outward headline.

    The actual trade identity remains available exclusively through
    ``last_trade_*``.  These aliases are retained for older REST consumers that
    have not migrated to the explicit ``headline_*`` contract yet.
    """

    if response.get("headline_price") is None:
        return
    response.update(
        {
            "last_price": response.get("headline_price"),
            "change": response.get("headline_change"),
            "change_pct": response.get("headline_change_pct"),
        }
    )


def _project_change_reference(
    response: dict[str, Any], bundle: TaiwanQuoteEvidenceBundle,
) -> dict[str, Any]:
    """Project one session-bound basis from already-resolved canonical evidence.

    A derived reference is not proof of a previous close date. Only an exact
    canonical prior-session bar can establish that relationship. Never borrow
    yesterday's quote reference for today's headline/depth/auction.
    """
    session_date = _expected_trade_date_for_phase(
        str(response.get("session_phase") or ""), _local_now(bundle.requested_at),
    )
    missing = TaiwanChangeReferenceRead(applies_to_trade_date=session_date)
    if session_date is None:
        return missing.model_dump()
    daily = bundle.official_close.resolved
    bars = daily.bars if daily.health.facts_usable else ()
    prior_date = previous_taiwan_trading_day(session_date, include_value=False)
    prior = next(
        (bar for bar in bars if bar.end_at.astimezone(TAIWAN_TZ).date() == prior_date),
        None,
    )
    official = next(
        (bar for bar in bars if bar.end_at.astimezone(TAIWAN_TZ).date() == session_date),
        None,
    )
    value = None
    lineage = None
    source_field = None
    kind = "unavailable"
    research_usable = False
    if response.get("headline_basis") == "official_close" and official is not None:
        if official.price_change is not None:
            value = _as_float(official.close_price - official.price_change)
            lineage = official.lineage
            source_field = "canonical.daily.close_price-price_change"
            kind = "official_change_reference"
            research_usable = daily.health.research_usable
    if value is None:
        # These results have already passed provider selection at the gateway.
        for result in (bundle.session_close, bundle.quote):
            quote = result.resolved.quote
            if (
                quote is not None
                and (
                    result.resolved.health.facts_usable
                    or (
                        quote.state.value in {"indicative", "partial"}
                        and quote.lineage.authority.value == "exchange"
                        and quote.lineage.raw_receipt_id is not None
                        and quote.lineage.event_at is not None
                        and quote.lineage.event_at <= bundle.requested_at
                    )
                )
                and quote.trade_date == session_date and quote.previous_close is not None
            ):
                value = _as_float(quote.previous_close)
                lineage = quote.lineage
                source_field = "canonical.quote.previous_close"
                kind = "provider_reference_price"
                research_usable = result.resolved.health.research_usable
                break
    if value is None or not math.isfinite(value) or value <= 0 or lineage is None:
        if prior is not None:
            missing = missing.model_copy(update={
                "reason_code": "TW_CHANGE_REFERENCE_CORPORATE_ACTION_UNVERIFIED",
                "prior_close_lineage": prior.lineage.model_dump(mode="json"),
            })
        return missing.model_dump()
    reference_date = None
    reason = "TW_CHANGE_REFERENCE_PRIOR_CLOSE_UNVERIFIED"
    if prior is not None and math.isclose(value, float(prior.close_price), abs_tol=1e-8, rel_tol=0):
        kind = "prior_regular_close"
        reference_date = prior_date
        reason = "TW_CHANGE_REFERENCE_PRIOR_CLOSE_CONFIRMED"
    elif prior is not None and kind == "official_change_reference":
        # An official reported change establishes the effective exchange basis,
        # but does not establish a corporate-action cause.
        kind = "exchange_reference_price"
        reference_date = session_date
        reason = "TW_CHANGE_REFERENCE_EXCHANGE_BASIS"
    return TaiwanChangeReferenceRead(
        price=value, applies_to_trade_date=session_date, trade_date=reference_date,
        type=kind, provider=lineage.provider, source=lineage.source,
        authority=lineage.authority.value, source_field=source_field,
        lineage=lineage.model_dump(mode="json"),
        prior_close_lineage=prior.lineage.model_dump(mode="json") if prior is not None else {},
        status="current" if reference_date is not None else "partial",
        reason_code=reason, calculation_eligible=True, display_usable=True,
        research_usable=bool(research_usable and reference_date is not None),
    ).model_dump()


def _apply_change_reference(response: dict[str, Any], bundle: TaiwanQuoteEvidenceBundle) -> None:
    reference = _project_change_reference(response, bundle)
    for key, result, field in (
        ("depth_usable", bundle.depth, "depth"),
        ("auction_usable", bundle.auction, "auction"),
    ):
        observation = getattr(result.resolved, field, None)
        event_at = observation.lineage.event_at if observation is not None else None
        reference[key] = bool(
            reference["display_usable"] and result.resolved.health.facts_usable
            and event_at is not None
            and event_at.astimezone(TAIWAN_TZ).date() == reference["applies_to_trade_date"]
        )
    response["change_reference"] = reference
    auction_price = _as_float(response.get("indicative_match_price"))
    auction_reference = reference["price"] if reference["auction_usable"] and reference["calculation_eligible"] else None
    reference["auction_change"] = (
        auction_price - auction_reference
        if response.get("indicative_match_available") and auction_price is not None and auction_reference is not None
        else None
    )
    reference["auction_change_pct"] = _percent_change(reference["auction_change"], auction_reference)
    headline_date = response.get("headline_trade_date")
    if isinstance(headline_date, str):
        headline_date = date.fromisoformat(headline_date)
    price = reference["price"] if (
        reference["calculation_eligible"]
        and headline_date == reference["applies_to_trade_date"]
    ) else None
    response["headline_reference_price"] = price
    headline_price = _as_float(response.get("headline_price"))
    change = headline_price - price if headline_price is not None and price is not None else None
    response["headline_change"] = change
    response["headline_change_pct"] = _percent_change(change, price)


def project_taiwan_quote_evidence_bundle(
    *,
    db: Session,
    stock_id: str,
    bundle: TaiwanQuoteEvidenceBundle,
) -> dict[str, Any]:
    """Stable outward projection over independently resolved components."""

    normalized_stock_id = _normalize_stock_id(stock_id)
    stock = _get_stock(db, normalized_stock_id)
    requested_at = _local_now(bundle.requested_at)
    phase = resolve_taiwan_stock_quote_phase(now=requested_at)
    quote_result = bundle.quote
    depth_result = bundle.depth
    auction_result = bundle.auction
    session_close_result = bundle.session_close
    official_close_result = bundle.official_close
    session_close = reconcile_taiwan_session_close(
        project_taiwan_session_close(session_close_result),
        official_close_result,
    )
    official_daily_bar = (
        official_close_result.resolved.bars[-1]
        if official_close_result.resolved.bars
        else None
    )
    row = _resolved_quote_row(db, quote_result)
    response = (
        _row_to_response(
            db,
            row,
            official_daily_bar=official_daily_bar,
            phase=phase,
            now=requested_at,
            suppress_depth=True,
            refresh_outcome="not_attempted",
        )
        if row is not None
        else _empty_response(
            stock=stock,
            phase=phase,
            now=requested_at,
            refresh_outcome="not_attempted",
        )
    )
    if row is None and quote_result.resolved.quote is not None:
        # A canonical stock component need not have a legacy quote-table row.
        # Project its actual trade directly, without manufacturing a MIS row.
        from app.market.public_quote_platform import project_taiwan_public_last_trade_quote

        projected_quote = project_taiwan_public_last_trade_quote(quote_result)
        for field in (
            "provider", "source", "trade_date", "quote_time", "provider_event_time",
            "event_time", "received_at", "fetched_at", "last_price", "last_trade_price",
            "last_trade_available", "last_trade_time", "last_trade_is_current_session",
            "actual_trade_occurred", "actual_trade_price_cached", "actual_trade_price_source",
            "actual_trade_price_as_of", "previous_close", "change", "change_pct",
            "open_price", "high_price", "low_price",
        ):
            response[field] = projected_quote[field]
        quote = quote_result.resolved.quote
        response["ohlc_summary"].update(
            open=quote.open_price, high=quote.high_price, low=quote.low_price,
            ohl_event_time=quote.lineage.event_at,
        )
        # Canonical quotes need not have a legacy snapshot row. Keep receipt
        # time separate from the last trade, including when that trade is stale.
        response["snapshot_time"] = quote.lineage.received_at or quote.lineage.fetched_at
        response["snapshot_time_basis"] = (
            "provider_response_received_at" if quote.lineage.received_at is not None
            else "omi_fetch_completed_at" if quote.lineage.fetched_at is not None else None
        )
        response["quote_time_basis"] = "provider_event_time" if quote.lineage.event_at is not None else None
        daily_volume = getattr(official_daily_bar, "volume", None)
        response.update(build_taiwan_quote_volume_contract(
            snapshot_trade_date=quote.trade_date,
            cumulative_volume_lots=(
                taiwan_standard_board_lots(quote.cumulative_quantity)
                if phase != "preopen_auction" else None
            ),
            last_trade_volume_lots=(
                taiwan_standard_board_lots(quote.last_trade_quantity)
                if phase != "preopen_auction" else None
            ),
            official_daily_trade_date=(
                official_daily_bar.end_at.astimezone(TAIWAN_TZ).date()
                if official_daily_bar is not None else None
            ),
            official_daily_volume_shares=(
                int(daily_volume.value)
                if daily_volume is not None and daily_volume.unit is QuantityUnit.SHARE
                else None
            ),
            official_daily_volume_source=(
                official_daily_bar.lineage.source if official_daily_bar is not None else None
            ),
            provider=quote.lineage.provider,
            cumulative_volume_source_field="canonical.cumulative_quantity",
            last_trade_volume_source_field="canonical.last_trade_quantity",
        ))
        if quote.cumulative_quantity is not None and response["cumulative_volume_lots"] is None:
            response["volume_reconciliation"]["reason"] = (
                "preopen_actual_volume_not_applicable" if phase == "preopen_auction"
                else "canonical_standard_board_lot_quantity_unverified"
            )
        response["freshness"] = {**response.get("freshness", {}), **projected_quote["freshness"],
            "message": "Canonical current-session last actual trade; original event time retained."}
        response.update(_headline_contract(
            price=projected_quote["last_trade_price"], reference_price=projected_quote["previous_close"],
            event_time=projected_quote["last_trade_time"], trade_date=projected_quote["trade_date"],
            basis="actual_trade", finalization="provisional", authority="exchange_feed",
            source=projected_quote["source"], decision_usable=quote_result.resolved.health.research_usable,
        ))
    # The parent describes the selected quote, never the age of a sibling book
    # or the latest unselected legacy row. Canonical component health owns it.
    quote_evidence = _component_evidence(quote_result, quote_result.resolved.quote)
    from app.market.quote_volume import project_taiwan_cumulative_totals
    response.update(project_taiwan_cumulative_totals(quote_result.resolved.quote))
    response["freshness"].update({
        **quote_evidence["freshness"],
        "is_stale": quote_evidence["freshness"]["status"] in {"stale", "missing", "unknown"},
    })
    _apply_resolved_depth(response, depth_result, phase=phase)
    _apply_resolved_auction(response, auction_result)
    _finalize_shared_projection_semantics(
        response,
        phase=phase,
        session_close=session_close,
        requested_at=requested_at,
    )
    _apply_resolved_official_close(
        response,
        official_close_result,
        requested_at=requested_at,
    )
    _apply_change_reference(response, bundle)
    quote = quote_result.resolved.quote
    limits = quote.price_limits if quote else None
    if limits is None and quote and quote.trade_date == requested_at.date():
        from app.market.public_quote_platform import read_taiwan_quote_snapshot
        bounds_quote = read_taiwan_quote_snapshot(db, stock_id=normalized_stock_id,
            requested_at=requested_at, require_price_limits=True).resolved.quote
        limits = bounds_quote.price_limits if bounds_quote else None
    if (limits and limits.lineage.raw_receipt_id and limits.lineage.content_hash
            and str(limits.trade_date) == str(response.get("presentation_trade_date"))):
        response["session_price_limits"] = {
            "trade_date": limits.trade_date, "lower": float(limits.lower), "upper": float(limits.upper),
            "source": limits.lineage.source, "raw_receipt_id": limits.lineage.raw_receipt_id,
        }
    if response.get("headline_basis") in {"actual_trade", "last_trade", "current_session_last_trade"}:
        response["headline_decision_usable"] = bool(
            response.get("headline_decision_usable")
            and quote_evidence["freshness"]["is_current"]
            and quote_result.resolved.health.research_usable
        )
    _apply_headline_compatibility_aliases(response)
    selected_sources = [
        observation.lineage.source
        for observation in (
            getattr(quote_result.resolved, "quote", None),
            getattr(session_close_result.resolved, "quote", None),
            getattr(depth_result.resolved, "depth", None),
            getattr(auction_result.resolved, "auction", None),
        )
        if observation is not None
    ]
    acquisition_scope = (
        bundle.acquisition_scope.projection()
        if bundle.acquisition_scope is not None
        else None
    )
    attempted_providers = tuple(
        dict.fromkeys(
            str(provider).strip()
            for provider in quote_result.acquisition.providers_attempted
            if str(provider).strip()
        )
    )
    provider_attempts = [
        {
            "provider": provider,
            "status": (
                "selected" if provider == response.get("provider") else "attempted"
            ),
            "error": None,
        }
        for provider in attempted_providers
    ]
    provider_attempts_by_capability = {
        capability: {
            **result.acquisition.model_dump(mode="json"),
            "requested": bool(bundle.acquisition_scope is not None and (
                capability in bundle.acquisition_scope.requested_capabilities
                or result.acquisition.attempted
            )),
            "resource_attempts": [
                {**attempt.model_dump(mode="json"),
                 "attempted": result.acquisition.attempted,
                 "acquisition_status": result.acquisition.status.value,
                 "resource_health": [health.model_dump(mode="json")
                     for health in result.provider_health
                     if health.provider == attempt.provider
                     and health.resource_id == attempt.resource_id]}
                for attempt in result.acquisition.resource_attempts
            ],
            "persistence": result.persistence.model_dump(mode="json"),
        }
        for capability, result in bundle.component_results.items()
    }
    response.update(
        {
            "source_chain": list(dict.fromkeys(selected_sources)),
            "primary_provider": (
                attempted_providers[0]
                if attempted_providers
                else response.get("provider")
            ),
            "provider_attempts": provider_attempts,
            "provider_attempts_by_capability": provider_attempts_by_capability,
            "primary_source_status": quote_result.resolved.health.status.value,
            "primary_source_error": None,
            "fallback_used": (
                quote_result.resolved.health.status is ResolvedEvidenceStatus.FALLBACK
            ),
            "fallback_reason": (
                quote_result.resolved.health.limitations[0]
                if quote_result.resolved.health.limitations
                and quote_result.resolved.health.status
                is ResolvedEvidenceStatus.FALLBACK
                else None
            ),
            "data_core_result_kinds": [
                "quote",
                "depth",
                "auction",
                "bar_series",
            ],
            "auction_history": bundle.auction_history,
            "data_core_components": {
                "quote.snapshot": _component_evidence(
                    quote_result,
                    getattr(quote_result.resolved, "quote", None),
                ),
                "quote.session_close": session_close,
                "quote.order_book": _component_evidence(
                    depth_result,
                    getattr(depth_result.resolved, "depth", None),
                ),
                "quote.auction": _component_evidence(
                    auction_result,
                    getattr(auction_result.resolved, "auction", None),
                ),
                "quote.official_close": _official_close_component_evidence(
                    official_close_result
                ),
            },
            "acquisition_scope": acquisition_scope,
            "read_policy": "cache_only",
        }
    )
    return response


def read_taiwan_quote_evidence_projection(
    *,
    db: Session,
    stock_id: str,
    requested_at: datetime | None = None,
) -> dict[str, Any]:
    """Cache-only AI/API projection over the canonical quote bundle."""

    bundle = read_taiwan_quote_evidence_bundle(
        db,
        stock_id=stock_id,
        requested_at=_local_now(requested_at),
    )
    return project_taiwan_quote_evidence_bundle(
        db=db,
        stock_id=stock_id,
        bundle=bundle,
    )


def acquire_taiwan_quote_evidence_projection(
    *,
    db: Session,
    stock_id: str,
    policy: RealtimePolicy = RealtimePolicy.PREFER_LIVE,
    requested_at: datetime | None = None,
    requested_capabilities: Iterable[str] | None = None,
    timeout_seconds: int | None = None,
    max_external_calls: int | None = None,
) -> dict[str, Any]:
    """Explicit bounded acquisition followed by the same canonical projection."""

    bundle = acquire_taiwan_quote_evidence_bundle(
        db,
        stock_id=stock_id,
        policy=policy,
        requested_at=_local_now(requested_at),
        requested_capabilities=requested_capabilities,
        timeout_seconds=timeout_seconds,
        max_external_calls=max_external_calls,
    )
    payload = project_taiwan_quote_evidence_bundle(
        db=db,
        stock_id=stock_id,
        bundle=bundle,
    )
    payload["read_policy"] = policy.value
    return payload


def get_taiwan_stock_quote_depth(
    *,
    db: Session,
    stock_id: str,
    refresh: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """GET compatibility projection; ``refresh`` is intentionally inert."""

    from app.market.public_quote_repository import quote_depth_read_scope
    del refresh
    with quote_depth_read_scope():
        return read_taiwan_quote_evidence_projection(db=db, stock_id=stock_id, requested_at=now)
