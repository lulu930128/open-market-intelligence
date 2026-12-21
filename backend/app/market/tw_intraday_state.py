from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from math import isclose, isfinite
from statistics import median, pstdev
from typing import Any, Iterable
from types import SimpleNamespace

from sqlalchemy.orm import Session

from app.db.models import (
    RawFetchResult,
    SourceRegistry,
    StockMaster,
    TaiwanIntradayStockState,
    WatchlistGroup,
    WatchlistItem,
    utc_now,
)
from app.market.trading_calendar import (
    TAIWAN_PREOPEN_TIME,
    TAIWAN_SESSION_OPEN_TIME,
    TAIWAN_TZ,
    latest_completed_taiwan_session_date,
    taiwan_market_session_phase,
    taiwan_presentation_session,
)
from app.market.taiwan_industries import canonical_tw_sector_identity
from app.market.tw_universe import list_taiwan_stock_universe
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.tw_market_breadth_contract import breadth_classification_reason
from app.market.public_quote_platform import (
    project_taiwan_session_close,
    read_taiwan_session_closes,
)
from app.market_data.contracts import InstrumentKey, InstrumentType, Market, SourceLineage


INTRADAY_STATE_VERSION = "tw.intraday_stock_state.v3"
INTRADAY_STATE_CALCULATION_VERSION = "tw.stock.intraday.state.derived.v4"
INTRADAY_SCREENING_VERSION = "tw.screening.intraday.v2"
HOT_GROUPS_VERSION = "tw.market.hot_groups.v1"
GROUP_SNAPSHOT_VERSION = "tw.market.group_snapshot.v2"
SECTOR_SNAPSHOT_VERSION = "tw.market.sectors.v2"
SUPPORTED_MARKETS = ("TWSE", "TPEX")
SUPPORTED_INTRADAY_METRICS = (
    "change_pct",
    "estimated_trade_value",
    "cumulative_volume_lots",
    "distance_from_high_pct",
    "rebound_from_low_pct",
    "five_minute_return",
    "fifteen_minute_return",
    "intraday_range_pct",
    "vwap_deviation_pct",
)
UNSUPPORTED_INTRADAY_METRICS = {
    "order_book_imbalance": "FULL_MARKET_DEPTH_PRODUCER_UNSUPPORTED",
}
# The reference must be at/before the target and within the current-trade
# tolerance. A much older observation is not a five/fifteen-minute return.
ROLLING_REFERENCE_MAX_GAP_SECONDS = 90
INTRADAY_DECISION_MAX_AGE_SECONDS_BY_SESSION = {
    # Trial prices have the same bounded observation clock as regular quotes.
    # Their lane still forbids decision/execution use even when ranking is fresh.
    "preopen": 90,
    "preopen_pending": 90,
    "opening_auction": 90,
    "regular": 90,
    "closing_auction": 90,
    "post_close": 600,
}
GROUP_RANKING_MIN_MEMBER_COUNT = 3
GROUP_RANKING_MIN_OBSERVED_COUNT = 3
GROUP_RANKING_MIN_COVERAGE_RATIO = 0.5


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _int(value: Any) -> int | None:
    parsed = _number(value)
    return int(parsed) if parsed is not None else None


def _aware_taipei(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=TAIWAN_TZ)
    return value.astimezone(TAIWAN_TZ)


def _percent_change(value: float | None, base: float | None) -> float | None:
    if value is None or base in {None, 0}:
        return None
    return ((value - float(base)) / float(base)) * 100


def _state_received_at(state: TaiwanIntradayStockState) -> datetime | None:
    """Receipt clock is separate from the unchanged provider snapshot/event clocks."""
    try:
        components = json.loads(state.component_sources_json or "[]")
    except (TypeError, ValueError):
        components = []
    if not isinstance(components, list):
        components = []
    receipts = [parsed for component in components if isinstance(component, dict)
                and (parsed := _aware_taipei(component.get("received_at"))) is not None]
    # Legacy states lack receipt metadata; natural refresh replaces them without
    # rewriting provider event time or claiming a new receipt on a cache-only read.
    return max(receipts) if receipts else _aware_taipei(state.snapshot_as_of) or _aware_taipei(state.event_time)


def _distance_below_high_pct(
    current_price: float | None,
    high_price: float | None,
) -> float | None:
    if current_price is None or high_price in {None, 0}:
        return None
    return ((float(high_price) - current_price) / float(high_price)) * 100


def _load_samples(
    value: str | None,
    *,
    trade_date: date,
) -> list[dict[str, Any]]:
    if not value:
        return []
    try:
        loaded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(loaded, list):
        return []
    samples = [
        sample
        for sample in loaded
        if isinstance(sample, dict)
        and str(sample.get("time") or "")[:10] == trade_date.isoformat()
        and _number(sample.get("price")) is not None
    ]
    return samples[-32:]


def _rolling_reference(
    samples: list[dict[str, Any]],
    *,
    current_time: datetime,
    minutes: int,
) -> tuple[datetime, float] | None:
    target = current_time - timedelta(minutes=minutes)
    candidates: list[tuple[datetime, float]] = []
    for sample in samples:
        sample_time = _aware_taipei(sample.get("price_as_of") or sample.get("time"))
        sample_price = _number(sample.get("price"))
        if (
            sample_time is not None
            and sample_price is not None
            and sample_price > 0
            and sample_time <= target
            and sample_time.date() == current_time.date()
            and (target - sample_time).total_seconds() <= ROLLING_REFERENCE_MAX_GAP_SECONDS
        ):
            candidates.append((sample_time, sample_price))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])


def _rolling_return(
    samples: list[dict[str, Any]],
    *,
    current_time: datetime,
    current_price: float | None,
    minutes: int,
) -> float | None:
    if current_price is None:
        return None
    reference = _rolling_reference(
        samples,
        current_time=current_time,
        minutes=minutes,
    )
    if reference is None:
        return None
    _, base = reference
    return _percent_change(current_price, base)


def _intraday_metric_projection(state: TaiwanIntradayStockState, *, current_usable: bool = True) -> dict[str, Any]:
    """Project current formulas on read, including rows persisted by old code."""
    trade_time = _aware_taipei(state.price_as_of)
    samples = _load_samples(state.samples_json, trade_date=state.trade_date)
    result: dict[str, Any] = {}
    for label, minutes in (("one", 1), ("three", 3), ("five", 5), ("fifteen", 15)):
        reference = (
            _rolling_reference(samples, current_time=trade_time, minutes=minutes)
            if trade_time is not None else None
        )
        value = _percent_change(_number(state.current_price), reference[1]) if reference and current_usable else None
        result.update({
            f"{label}_minute_return": value,
            f"{label}_minute_return_status": "stale" if not current_usable else "calculated" if value is not None else "insufficient_data",
            f"{label}_minute_reference_time": reference[0].isoformat() if reference else None,
            f"{label}_minute_reference_price": reference[1] if reference else None,
        })
    result.update({
        "rolling_reference_max_gap_seconds": ROLLING_REFERENCE_MAX_GAP_SECONDS,
        # This producer has no canonical volume-weighted bar input. The sole
        # session VWAP calculation remains TaiwanTechnicalService.session_average.
        "vwap_deviation_pct": None,
        "vwap_deviation_pct_status": "unavailable",
        "vwap_deviation_pct_reason_code": "CANONICAL_SESSION_VWAP_UNAVAILABLE",
        "order_book_imbalance": None,
        "order_book_imbalance_status": "unsupported",
        "order_book_imbalance_reason_code": UNSUPPORTED_INTRADAY_METRICS["order_book_imbalance"],
    })
    return result


def _freshness_status(
    event_time: datetime,
    *,
    now: datetime,
) -> str:
    age_seconds = max(int((now - event_time).total_seconds()), 0)
    if age_seconds <= 90:
        return "current"
    if age_seconds <= 600:
        return "delayed"
    return "stale"


def _observation_age_seconds(
    event_time: datetime,
    *,
    now: datetime,
) -> int:
    return max(int((now - event_time).total_seconds()), 0)


def _allowed_decision_age_seconds(session_phase: str) -> int:
    return INTRADAY_DECISION_MAX_AGE_SECONDS_BY_SESSION.get(
        session_phase,
        0,
    )


def _completed_ranking_states(
    db: Session, *, stocks: Iterable[StockMaster], states: dict[str, Any], generated: datetime,
) -> dict[str, Any]:
    """Overlay detached ranking inputs; never mutate the scheduler's rolling rows."""
    if taiwan_market_session_phase(generated) in {"preopen", "preopen_pending", "regular", "closing_auction", "close_resolution"}:
        return states
    instruments = tuple(InstrumentKey(market=Market.TW, symbol=stock.stock_id,
        instrument_type=InstrumentType.STOCK, venue=stock.market) for stock in stocks)
    results = read_taiwan_session_closes(db, instruments=instruments, requested_at=generated)
    projected_states = dict(states)
    for symbol, result in results.items():
        close = project_taiwan_session_close(result)
        quote = result.resolved.quote
        if close.get("available") is not True or quote is None:
            continue
        prior = states.get(symbol)
        values = {column.name: getattr(prior, column.name, None) for column in TaiwanIntradayStockState.__table__.columns}
        price = float(quote.last_trade_price)
        previous = _number(quote.previous_close)
        high, low = _number(quote.high_price), _number(quote.low_price)
        lots = _number(close.get("session_cumulative_volume_lots"))
        values.update(
            id=getattr(prior, "id", None) or f"close:{symbol}", stock_id=symbol, market=quote.instrument.venue,
            trade_date=quote.trade_date, current_price=price, previous_close=previous,
            open_price=_number(quote.open_price), high_price=high, low_price=low,
            change_pct=_percent_change(price, previous), cumulative_volume_lots=lots,
            estimated_trade_value=price * lots * 1000 if lots is not None else None,
            trade_value_semantics="last_price_times_cumulative_volume_shares",
            distance_from_high_pct=_distance_below_high_pct(price, high),
            rebound_from_low_pct=_percent_change(price, low),
            intraday_range_pct=((high-low)/previous*100 if high is not None and low is not None and previous else None),
            event_time=quote.lineage.event_at, price_as_of=quote.lineage.event_at,
            snapshot_as_of=quote.lineage.received_at or quote.lineage.fetched_at,
            price_semantics="session_close", price_source=quote.lineage.source, source=quote.lineage.source,
            has_actual_trade=True, lineage_complete=True, decision_usable=False,
            session_phase=taiwan_market_session_phase(quote.lineage.event_at),
            state_contract_version=INTRADAY_STATE_VERSION,
            quality_status="session_final", samples_json="[]", provider=quote.lineage.provider,
            freshness_status="latest_completed_session", sample_count=0,
            five_minute_return=None, fifteen_minute_return=None, vwap_estimate=None,
            vwap_deviation_pct=None, order_book_imbalance=None, source_url=None,
            indicative_match_available=False, indicative_match_price=None, indicative_match_volume_lots=None,
            component_sources_json=json.dumps([quote.lineage.model_dump(mode="json")]),
            component_event_times_json=json.dumps([quote.lineage.event_at.isoformat()]),
            component_time_skew_seconds=0,
            completed_session_final=True,
            component_raw_result_ids_json=json.dumps([quote.lineage.raw_receipt_id]),
        )
        projected_states[symbol] = SimpleNamespace(**values)
    return projected_states


def _ranking_state_for_lane(
    state: TaiwanIntradayStockState, *, lane: str,
) -> TaiwanIntradayStockState | SimpleNamespace:
    """Project one canonical state into a ranking view; never mutate the ORM row."""
    if lane == "actual":
        return state
    values = {column.key: getattr(state, column.key) for column in TaiwanIntradayStockState.__table__.columns}
    price = _number(state.indicative_match_price) if state.indicative_match_available else None
    reference = _number(state.previous_close)
    try:
        components = json.loads(state.component_sources_json or "[]")
    except (ValueError, TypeError):
        components = []
    received = _state_received_at(state)
    batch_event = next((_aware_taipei(c["indicative_batch_event"]) for c in components
                        if isinstance(c, dict) and c.get("indicative_batch_event")
                        and c.get("provider") == "twse_mis" and c.get("raw_result_id")
                        and _aware_taipei(c.get("received_at")) == received
                        and _aware_taipei(c.get("event_at")) == _aware_taipei(state.event_time)), None
                       ) if isinstance(components, list) else None
    values.update(
        current_price=price, change_pct=_percent_change(price, reference),
        indicative_batch_event=batch_event,
        price_as_of=state.event_time, price_semantics="indicative_match",
        price_source=state.source, has_actual_trade=False, decision_usable=False,
        samples_json="[]", trade_value_semantics=None,
    )
    for field in (*SUPPORTED_INTRADAY_METRICS, "open_price", "high_price", "low_price"):
        if field != "change_pct":
            values[field] = None
    return SimpleNamespace(**values)


def _ranking_eligibility(
    db: Session, state: TaiwanIntradayStockState, *, generated: datetime, lane: str = "actual",
) -> dict[str, Any]:
    """One market-owned eligibility policy for screener and group projections."""
    phase = taiwan_market_session_phase(generated)
    live_session = phase in {"preopen", "preopen_pending", "regular", "closing_auction", "close_resolution"}
    expected = generated.date() if live_session else latest_completed_taiwan_session_date(generated)
    price_at = _aware_taipei(state.price_as_of)
    received_at = _state_received_at(state)
    age = _observation_age_seconds(price_at, now=generated) if price_at else None
    recency = _freshness_status(price_at, now=generated) if price_at else "missing"
    received_freshness = _freshness_status(received_at, now=generated) if received_at else "missing"
    if state.trade_date != expected:
        received_freshness = "stale"
    price, reference = _number(state.current_price), _number(state.previous_close)
    change = _number(state.change_pct)
    valid_change = bool(
        price is not None and price > 0 and reference is not None and reference > 0
        and change is not None
        and isclose(change, (price / reference - 1) * 100, rel_tol=1e-6, abs_tol=1e-6)
    )
    facts = bool(state.has_actual_trade and valid_change and state.lineage_complete)
    if lane == "indicative":
        facts = bool(state.indicative_match_available and (_number(state.current_price) or 0) > 0
                     and (_number(state.previous_close) or 0) > 0 and state.lineage_complete)
    completed = bool(lane == "actual" and not live_session and facts and state.trade_date == expected
                     and getattr(state, "completed_session_final", False))
    allowed_age = _allowed_decision_age_seconds(str(state.session_phase or ""))
    current_session_facts = bool(
        phase in {"regular", "closing_auction", "close_resolution"}
        and state.trade_date == expected and facts
        and state.price_semantics == "actual_trade"
        and price_at is not None and price_at.date() == expected
        and received_at is not None and price_at <= received_at <= generated
    )
    current = bool(
        current_session_facts and state.decision_usable
        and recency == "current" and received_freshness == "current"
        and age is not None and age <= allowed_age
    )
    coverage_reason, _ = breadth_classification_reason({
        "direction": (
            ("advance" if change > 0 else "decline" if change < 0 else "unchanged")
            if facts and change is not None else None
        ),
        "market_session": state.session_phase,
        "has_actual_trade": state.has_actual_trade,
        "cumulative_volume_lots": state.cumulative_volume_lots,
        "previous_close": reference,
        # Only the new producer classification carries the no-trade proof.
        # Legacy zero-volume rows must await a new canonical observation.
        "actual_trade_reason_code": (
            "ACTUAL_TRADE_EVIDENCE_MISSING"
            if state.quality_status == "valid_no_trade"
            and state.calculation_version == INTRADAY_STATE_CALCULATION_VERSION
            else "AUCTION_INDICATIVE_ONLY" if state.quality_status == "auction_indicative"
            else None
        ),
    })
    no_trade = lane == "actual" and coverage_reason == "valid_no_trade"
    breadth_usable = bool(
        lane == "actual" and received_freshness == "current"
        and state.trade_date == expected and state.lineage_complete
        and (current_session_facts or no_trade)
        and received_at is not None and received_at <= generated
    )
    event = _aware_taipei(state.event_time)
    # The delivered observation and the producer clock must both advance.
    # A recent HTTP receipt alone does not revalidate a stale upstream feed.
    directional = bool(breadth_usable and current_session_facts and event
        and price_at <= event <= received_at and _freshness_status(event, now=generated) == "current")
    if lane == "indicative":
        # A pz returned again by a live batch is the latest reported trial
        # price. Its original event clock can precede much newer trial updates
        # in that same HTTP response. Never carry it across scans or sessions.
        batch_event = getattr(state, "indicative_batch_event", None)
        confirmed_in_batch = bool(
            batch_event and price_at and received_at
            and price_at <= batch_event <= received_at
            and _freshness_status(batch_event, now=received_at) == "current"
        )
        current = bool(
            phase in {"preopen", "preopen_pending"} and state.session_phase in {"preopen", "preopen_pending", "opening_auction"}
            and facts and state.trade_date == expected
            and price_at is not None and price_at.date() == expected
            and received_at is not None and price_at <= received_at <= generated
            and TAIWAN_PREOPEN_TIME <= price_at.time() < TAIWAN_SESSION_OPEN_TIME
            and received_freshness == "current" and (recency == "current" or confirmed_in_batch)
        )
    return {
        "facts_usable": facts,
        "facts_usable_for_ranking": completed or (current if lane == "indicative" else current_session_facts),
        "decision_usable": (completed or current) and lane == "actual",
        "intraday_research_usable": directional,
        "short_horizon_usable": current and lane == "actual",
        "completed_session_final": completed,
        "request_session_phase": phase,
        # Screening's existing field describes the ranked price. Receipt freshness
        # is separate; a new receipt cannot relabel an old trade as current.
        "freshness_status": "latest_completed_session" if completed else recency,
        "last_trade_recency": "not_applicable" if lane == "indicative" or no_trade else recency,
        "observation_received_freshness": received_freshness,
        "observation_received_at": received_at,
        "coverage_reason": coverage_reason,
        "trade_state": "trade_observed" if state.has_actual_trade else "awaiting_first_trade" if no_trade else "unknown",
        "breadth_usable": breadth_usable,
        "observation_age_seconds": age,
        "allowed_age_seconds": allowed_age,
    }


def _component_lineage(raw: dict[str, Any], *, event_time: datetime) -> dict[str, Any]:
    raw_ids_value = raw.get("component_raw_result_ids")
    raw_ids = (
        list(raw_ids_value)
        if isinstance(raw_ids_value, (list, tuple))
        else [raw.get("raw_result_id")]
        if raw.get("raw_result_id")
        else []
    )
    raw_ids = list(dict.fromkeys(str(value) for value in raw_ids if value))
    sources_value = raw.get("component_sources")
    components = (
        [dict(value) for value in sources_value if isinstance(value, dict)]
        if isinstance(sources_value, (list, tuple))
        else []
    )
    if not components:
        components = [
            {
                "domain": "stock_quote_snapshot",
                "provider": raw.get("provider"),
                "source": raw.get("source"),
                "raw_result_id": raw_ids[0] if raw_ids else None,
                "event_at": event_time.isoformat(),
            }
        ]
    for component in components:
        component_time = _aware_taipei(component.get("event_at"))
        if component_time is not None:
            component["event_at"] = component_time.isoformat()
        received_time = _aware_taipei(component.get("received_at"))
        if received_time is not None:
            component["received_at"] = received_time.isoformat()
    event_times: list[datetime] = []
    for component in components:
        component_time = _aware_taipei(component.get("event_at"))
        if component_time is not None:
            event_times.append(component_time)
    explicit_times = raw.get("component_event_times")
    if isinstance(explicit_times, (list, tuple)):
        for value in explicit_times:
            parsed = _aware_taipei(value)
            if parsed is not None and parsed not in event_times:
                event_times.append(parsed)
    lineage_complete = bool(components and raw_ids) and all(
        component.get("provider")
        and component.get("source")
        and component.get("raw_result_id")
        and component.get("event_at")
        for component in components
    )
    return {
        "components": components,
        "raw_result_ids": raw_ids,
        "event_times": [value.isoformat() for value in event_times],
        "time_skew_seconds": (
            int((max(event_times) - min(event_times)).total_seconds())
            if event_times
            else None
        ),
        "lineage_complete": lineage_complete,
    }


def attach_current_market_lineage_to_stock_rows(
    rows: Iterable[dict[str, Any]] | None = None,
    *,
    summary: dict[str, Any],
    db: Session | None = None,
) -> list[dict[str, Any]]:
    """Use the selected canonical receipt's companions, never a mutable cache.

    Explicit rows must be exact members of that receipt. The scheduler omits
    rows and reads those original companions directly; a cache replacement or
    empty cache cannot relabel another acquisition. No fetch or persistence.
    """

    if db is None:
        raise ValueError("TW_BREADTH_COMPANION_CANONICAL_RECEIPT_REQUIRED")
    from app.market.tw_current_market_capabilities import current_source_binding, TW_CURRENT_BREADTH_CAPABILITY_ID

    lineage_by_market: dict[str, dict[str, Any]] = {}
    trial_batch_events = {}
    for item in summary.get("indices") or []:
        if not isinstance(item, dict):
            continue
        market = str(item.get("market") or "").strip().upper()
        current_core = (
            item.get("current_data_core")
            if isinstance(item.get("current_data_core"), dict)
            else {}
        )
        breadth = (
            current_core.get("breadth")
            if isinstance(current_core.get("breadth"), dict)
            else item.get("breadth")
            if isinstance(item.get("breadth"), dict)
            else {}
        )
        if market in SUPPORTED_MARKETS and breadth.get("raw_result_id") and current_source_binding(
            provider=breadth.get("provider"), source=breadth.get("source"),
            capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID,
        ) is not None:
            lineage_by_market[market] = breadth

    canonical_rows: dict[str, list[dict[str, Any]]] = {}
    for market, breadth in lineage_by_market.items():
        identity = str(breadth["raw_result_id"])
        lineage = breadth.get("lineage") or {}
        if not identity.startswith("raw_fetch_result:") or not identity.split(":", 1)[1].isdigit():
            raise ValueError("TW_BREADTH_COMPANION_RECEIPT_ID_INVALID")
        with db.no_autoflush:
            raw = (db.query(RawFetchResult.raw_text, RawFetchResult.content_hash, RawFetchResult.parser_version,
                            SourceRegistry.source_name)
                   .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
                   .filter(RawFetchResult.id == int(identity.split(":", 1)[1])).first())
        if (raw is None or raw.source_name != breadth.get("source")
                or raw.parser_version != lineage.get("raw_contract_version")
                or raw.content_hash != lineage.get("content_hash")
                or sha256((raw.raw_text or "").encode("utf-8")).hexdigest() != raw.content_hash):
            raise ValueError("TW_BREADTH_COMPANION_RECEIPT_MISMATCH")
        payload = json.loads(raw.raw_text)
        if not isinstance(payload, dict):
            raise ValueError("TW_BREADTH_COMPANION_ROWS_INVALID")
        companions = payload.get("component_stock_rows", [])
        if (not isinstance(companions, list)
                or any(not isinstance(row, dict) or row.get("market") != market for row in companions)):
            raise ValueError("TW_BREADTH_COMPANION_ROWS_INVALID")
        canonical_rows[market] = companions
        for batch in (payload.get("acquisition_diagnostics") or {}).get("batches", ()):
            if batch.get("attempted") and not batch.get("error") and batch.get("event_max"):
                trial_batch_events[market, batch.get("receipt_at")] = batch["event_max"]

    def wire_row(row):
        return json.dumps(row, ensure_ascii=False, sort_keys=True, default=lambda value:
                          value.isoformat() if isinstance(value, (date, datetime)) else str(value))

    if rows is None:
        rows = [row for companions in canonical_rows.values() for row in companions]
    else:
        rows = list(rows)
        membership = {market: {wire_row(row) for row in companions}
                      for market, companions in canonical_rows.items()}
        if any(wire_row(row) not in membership.get(str(row.get("market") or "").upper(), set()) for row in rows):
            raise ValueError("TW_BREADTH_COMPANION_MEMBERSHIP_MISMATCH")

    # Match carried prices to their original canonical receipts, using the same
    # receipt/hash/source/time evidence as read_breadth_price_states. Batch only
    # metadata (not payloads), so one full-market companion adds no per-stock IO.
    carried = {}
    for row in rows:
        if row.get("has_actual_trade") and row.get("price_source") == "session_cache" and not row.get("price_lineage"):
            carried[id(row)] = None
        if row.get("has_actual_trade") and row.get("price_lineage"):
            try:
                price = SourceLineage.model_validate(row["price_lineage"])
            except ValueError:
                carried[id(row)] = None
                continue
            breadth_hash = (lineage_by_market[str(row["market"]).upper()].get("lineage") or {}).get("content_hash")
            if price.content_hash != breadth_hash:
                carried[id(row)] = price
    receipt_ids = sorted({int(price.raw_receipt_id.split(":", 1)[1]) for price in carried.values()
                          if price is not None and price.raw_receipt_id
                          and price.raw_receipt_id.startswith("raw_fetch_result:")
                          and price.raw_receipt_id.split(":", 1)[1].isdigit()})
    receipts = {}
    with db.no_autoflush:
        for offset in range(0, len(receipt_ids), 400):
            for raw_id, content_hash, source, fetched in (
                db.query(RawFetchResult.id, RawFetchResult.content_hash, SourceRegistry.source_name, RawFetchResult.fetched_at)
                .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
                .filter(RawFetchResult.id.in_(receipt_ids[offset:offset + 400])).all()
            ):
                receipts[f"raw_fetch_result:{raw_id}"] = (
                    content_hash, source, fetched.replace(tzinfo=timezone.utc) if fetched.tzinfo is None else fetched,
                )
    verified = {key for key, price in carried.items()
                if price is not None and price.provider == "twse_mis"
                and price.source in {"twse_mis_live_breadth", "twse_mis_quote_depth"}
                and price.content_hash is not None and price.received_at is not None
                and receipts.get(price.raw_receipt_id) == (price.content_hash, price.source, price.fetched_at)}

    enriched: list[dict[str, Any]] = []
    for row in rows:
        next_row = dict(row)
        market = str(next_row.get("market") or "").strip().upper()
        breadth = lineage_by_market.get(market)
        if breadth is not None:
            event_at = next_row.get("as_of") or breadth.get("as_of") or breadth.get("snapshot_as_of")
            raw_result_id = breadth.get("raw_result_id")
            next_row["raw_result_id"] = raw_result_id
            next_row["observation_received_at"] = next_row.get("observation_received_at") or breadth.get("observation_received_at") or (breadth.get("lineage") or {}).get("received_at")
            components = [dict(value) for value in next_row.get("component_sources") or []]
            components.append(
                {
                    "domain": "stock_quote_snapshot",
                    "provider": breadth.get("provider"),
                    "source": breadth.get("source"),
                    "raw_result_id": raw_result_id,
                    "event_at": event_at,
                    "received_at": next_row["observation_received_at"],
                    **({"indicative_batch_event": trial_batch_events[market, row["observation_received_at"]]}
                       if row.get("indicative_price_source") == "pz" and
                       (market, row.get("observation_received_at")) in trial_batch_events else {}),
                }
            )
            # The receipt proves this snapshot, not a carried trade's origin.
            # Use the same typed lineage preserved by the breadth adapter and
            # canonical price-state owner; never relabel an older trade as new.
            if id(row) in carried:
                price_lineage = carried[id(row)]
                component = {
                    **(price_lineage.model_dump(mode="json") if price_lineage is not None else {}),
                    "domain": "stock_quote_snapshot",
                    "raw_result_id": price_lineage.raw_receipt_id if id(row) in verified else None,
                }
                if id(row) not in verified:
                    # An unavailable trade receipt is a per-stock quality gap.
                    # A null component keeps existing lineage_complete=False;
                    # it must not abort the valid aggregate or other stocks.
                    component["reason"] = "TW_BREADTH_COMPANION_TRADE_RECEIPT_UNVERIFIED"
                    component.pop("raw_receipt_id", None)
                components.append(component)
            next_row["component_sources"] = components
            next_row["component_raw_result_ids"] = list(dict.fromkeys(
                [*(next_row.get("component_raw_result_ids") or []), raw_result_id]
                + [component["raw_result_id"] for component in components if component.get("raw_result_id")]
            ))
            next_row["component_event_times"] = [
                component["event_at"] for component in components if component.get("event_at")
            ]
        enriched.append(next_row)
    return enriched


def persist_taiwan_intraday_stock_states(
    db: Session,
    *,
    rows: Iterable[dict[str, Any]],
    now: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    checked_at = _aware_taipei(now) or datetime.now(TAIWAN_TZ)
    inserted_count = 0
    updated_count = 0
    unchanged_count = 0
    skipped: list[str] = []
    rows = tuple(rows)
    symbols = sorted({str(row.get("code") or row.get("stock_id") or "").strip() for row in rows} - {""})
    # Session extrema may span providers. Only incoming instruments can be
    # updated; avoid hydrating unrelated stocks and their sample histories.
    existing_rows = [item for start in range(0, len(symbols), 500)
                     for item in db.query(TaiwanIntradayStockState).filter(
                         TaiwanIntradayStockState.stock_id.in_(symbols[start:start + 500]))]
    existing_by_identity = {
        (row.provider, row.market, row.stock_id): row for row in existing_rows
    }
    session_highs: dict[tuple[str, str, date], float] = {}
    session_lows: dict[tuple[str, str, date], float] = {}
    for row in existing_rows:
        session_key = (row.market, row.stock_id, row.trade_date)
        if row.high_price is not None:
            session_highs[session_key] = max(
                session_highs.get(session_key, row.high_price),
                row.high_price,
            )
        if row.low_price is not None:
            session_lows[session_key] = min(
                session_lows.get(session_key, row.low_price),
                row.low_price,
            )

    for raw in rows:
        market = str(raw.get("market") or "").strip().upper()
        stock_id = str(raw.get("code") or raw.get("stock_id") or "").strip()
        event_time = _aware_taipei(raw.get("as_of") or raw.get("event_time"))
        trade_date = raw.get("trade_date")
        if isinstance(trade_date, datetime):
            trade_date = trade_date.date()
        elif isinstance(trade_date, str):
            try:
                trade_date = date.fromisoformat(trade_date[:10])
            except ValueError:
                trade_date = None
        if (
            market not in SUPPORTED_MARKETS
            or not stock_id
            or event_time is None
            or not isinstance(trade_date, date)
        ):
            skipped.append(f"{market or 'unknown'}:{stock_id or 'unknown'}")
            continue

        provider = str(raw.get("provider") or "twse_mis")
        component_lineage = _component_lineage(raw, event_time=event_time)
        identity_key = (provider, market, stock_id)
        existing = existing_by_identity.get(identity_key)
        if existing is not None and (
            existing_at := _aware_taipei(existing.event_time)
        ) is not None and event_time < existing_at:
            skipped.append(f"{market}:{stock_id}:out_of_order_observation")
            continue
        samples = _load_samples(
            existing.samples_json if existing is not None else None,
            trade_date=trade_date,
        )
        current_price = _number(raw.get("current_price"))
        has_actual_trade = bool(
            raw.get("has_actual_trade")
            if raw.get("has_actual_trade") is not None
            else current_price is not None
        )
        price_as_of = _aware_taipei(raw.get("price_as_of"))
        if has_actual_trade and price_as_of is None:
            price_as_of = event_time
        price_semantics = str(
            raw.get("price_semantics")
            or ("actual_trade" if has_actual_trade else "unavailable")
        )
        price_source = str(raw.get("price_source") or "") or None
        session_phase = str(
            raw.get("market_session")
            or raw.get("session_phase")
            or taiwan_market_session_phase(event_time)
        )
        receipt_times = [parsed for value in (
            raw.get("observation_received_at"),
            *(component.get("received_at") for component in component_lineage["components"]),
        ) if (parsed := _aware_taipei(value)) is not None]
        received_at = max(receipt_times) if receipt_times else event_time
        observation_time = price_as_of or event_time
        observation_age_seconds = _observation_age_seconds(
            observation_time,
            now=checked_at,
        )
        allowed_age_seconds = _allowed_decision_age_seconds(session_phase)
        freshness_status = _freshness_status(
            received_at,
            now=checked_at,
        )
        decision_usable = bool(
            has_actual_trade
            and current_price is not None
            and price_as_of is not None
            and session_phase in {"regular", "closing_auction", "post_close"}
            and observation_time <= received_at <= checked_at
            and component_lineage["lineage_complete"]
            and freshness_status == "current"
            and _freshness_status(observation_time, now=checked_at) == "current"
            and observation_age_seconds <= allowed_age_seconds
        )
        minute_time = event_time.replace(second=0, microsecond=0)
        if decision_usable:
            current_sample = {
                "time": minute_time.isoformat(),
                "price": current_price,
                "sample_contract_version": "tw.trade_sample.v2" if receipt_times and _aware_taipei(raw.get("price_as_of")) else "legacy_receipt_sample",
                "price_as_of": price_as_of.isoformat(),
                "received_at": received_at.isoformat(),
                "lineage_complete": True,
                "raw_result_ids": component_lineage["raw_result_ids"],
            }
            samples_by_time = {
                str(sample.get("time")): sample for sample in samples
            }
            samples_by_time[current_sample["time"]] = current_sample
            samples = sorted(
                samples_by_time.values(),
                key=lambda sample: str(sample.get("time") or ""),
            )[-32:]

        previous_close = _number(raw.get("previous_close"))
        open_price = _number(raw.get("open_price")) if has_actual_trade else None
        high_price = _number(raw.get("high_price")) if has_actual_trade else None
        low_price = _number(raw.get("low_price")) if has_actual_trade else None
        session_key = (market, stock_id, trade_date)
        session_high_candidates = [
            value
            for value in (
                session_highs.get(session_key),
                high_price,
                open_price,
                current_price,
            )
            if value is not None
        ]
        session_low_candidates = [
            value
            for value in (
                session_lows.get(session_key),
                low_price,
                open_price,
                current_price,
            )
            if value is not None
        ]
        high_price = max(session_high_candidates) if session_high_candidates else None
        low_price = min(session_low_candidates) if session_low_candidates else None
        if high_price is not None:
            session_highs[session_key] = high_price
        if low_price is not None:
            session_lows[session_key] = low_price
        cumulative_volume_lots = _int(raw.get("cumulative_volume_lots"))
        estimated_trade_value = _int(raw.get("estimated_trade_value"))
        classification, detail = breadth_classification_reason({
            **raw, "market_session": session_phase, "has_actual_trade": has_actual_trade,
            "cumulative_volume_lots": cumulative_volume_lots, "previous_close": previous_close,
        })
        quality_status = (
            "ready"
            if decision_usable and previous_close is not None
            else "partial"
            if has_actual_trade
            else "pending"
            if session_phase == "preopen"
            else "valid_no_trade" if classification == "valid_no_trade"
            else "auction_indicative" if detail == "AUCTION_INDICATIVE_ONLY"
            else "missing"
        )
        if (
            existing is not None
            and _aware_taipei(existing.event_time) == event_time
            and _aware_taipei(existing.price_as_of) == price_as_of
            and existing.current_price == current_price
            and existing.price_semantics == price_semantics
            and existing.has_actual_trade == has_actual_trade
            and existing.session_phase == session_phase
            and existing.state_contract_version == INTRADAY_STATE_VERSION
            and existing.calculation_version == INTRADAY_STATE_CALCULATION_VERSION
            and existing.decision_usable == decision_usable
            and existing.freshness_status == freshness_status
            and existing.quality_status == quality_status
            and existing.cumulative_volume_lots == cumulative_volume_lots
            and _state_received_at(existing) == received_at
            and existing.high_price == high_price
            and existing.low_price == low_price
            and existing.component_raw_result_ids_json
            == json.dumps(
                component_lineage["raw_result_ids"],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        ):
            unchanged_count += 1
            continue
        values = {
            "provider": provider,
            "market": market,
            "stock_id": stock_id,
            "trade_date": trade_date,
            "event_time": event_time,
            "snapshot_as_of": event_time,
            "price_as_of": price_as_of,
            "price_semantics": price_semantics,
            "price_source": price_source,
            "has_actual_trade": has_actual_trade,
            "indicative_match_available": bool(
                raw.get("indicative_match_available")
            ),
            "indicative_match_price": _number(
                raw.get("indicative_match_price")
            ),
            "indicative_match_volume_lots": _int(
                raw.get("indicative_match_volume_lots")
            ),
            "session_phase": session_phase,
            "state_contract_version": INTRADAY_STATE_VERSION,
            "decision_usable": decision_usable,
            "current_price": current_price,
            "previous_close": previous_close,
            "open_price": open_price,
            "high_price": high_price,
            "low_price": low_price,
            "cumulative_volume_lots": cumulative_volume_lots,
            "estimated_trade_value": estimated_trade_value,
            "change_pct": _percent_change(current_price, previous_close),
            "distance_from_high_pct": _distance_below_high_pct(
                current_price,
                high_price,
            ),
            "rebound_from_low_pct": _percent_change(
                current_price,
                low_price,
            ),
            "five_minute_return": _rolling_return(
                samples,
                current_time=price_as_of or event_time,
                current_price=current_price,
                minutes=5,
            ),
            "fifteen_minute_return": _rolling_return(
                samples,
                current_time=price_as_of or event_time,
                current_price=current_price,
                minutes=15,
            ),
            "intraday_range_pct": (
                ((high_price - low_price) / previous_close) * 100
                if high_price is not None
                and low_price is not None
                and previous_close not in {None, 0}
                else None
            ),
            "vwap_estimate": None,
            "vwap_deviation_pct": None,
            "order_book_imbalance": None,
            "sample_count": len(samples),
            "samples_json": json.dumps(
                samples,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "freshness_status": freshness_status,
            "quality_status": quality_status,
            "trade_value_semantics": (
                "estimated_actual_trade_price_x_cumulative_volume_lots"
                if decision_usable and estimated_trade_value is not None
                else "unavailable"
            ),
            "source": str(
                raw.get("source")
                or f"twse_mis_{market.lower()}_registered_universe"
            ),
            "source_url": raw.get("source_url"),
            "component_raw_result_ids_json": json.dumps(
                component_lineage["raw_result_ids"],
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "component_sources_json": json.dumps(
                component_lineage["components"],
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "component_event_times_json": json.dumps(
                component_lineage["event_times"],
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "component_time_skew_seconds": component_lineage["time_skew_seconds"],
            "calculation_version": INTRADAY_STATE_CALCULATION_VERSION,
            "lineage_complete": component_lineage["lineage_complete"],
            "updated_at": utc_now(),
        }
        if existing is None:
            existing = TaiwanIntradayStockState(**values)
            db.add(existing)
            existing_by_identity[identity_key] = existing
            inserted_count += 1
        else:
            for key, value in values.items():
                setattr(existing, key, value)
            updated_count += 1

    if commit and (inserted_count or updated_count):
        db.commit()
    return {
        "kind": "taiwan_intraday_stock_state_persist",
        "version": INTRADAY_STATE_VERSION,
        "inserted_count": inserted_count,
        "updated_count": updated_count,
        "unchanged_count": unchanged_count,
        "skipped_count": len(skipped),
        "skipped": skipped[:20],
    }


def _price_map_trade_samples(value: str | None, *, trade_date: date) -> list[dict[str, Any]]:
    """Reaction clocks require actual trade time, never the polling minute."""
    output: list[dict[str, Any]] = []
    for sample in _load_samples(value, trade_date=trade_date):
        if sample.get("sample_contract_version") not in {"tw.trade_sample.v1", "tw.trade_sample.v2"} or sample.get("lineage_complete") is not True:
            continue
        stamp = _aware_taipei(sample.get("price_as_of"))
        received = _aware_taipei(sample.get("received_at"))
        if stamp is None or received is None or stamp > received or stamp.date() != trade_date:
            continue
        item = {"time": stamp.isoformat(), "price": sample["price"]}
        if output and item == output[-1]:
            continue  # Repeated receipt of the same trade is not a new event.
        output.append(item)
    return output


def read_tw_price_map_observations(
    db: Session, *, stock_ids: list[str], now: datetime, lane: str = "actual"
) -> dict[str, dict[str, Any]]:
    """Resolve bounded state for research consumers before their ranking/pagination."""
    if len(stock_ids) > 5000 or lane not in {"actual", "indicative"}:
        raise ValueError("Invalid bounded Taiwan observation request")
    generated = _aware_taipei(now)
    phase = taiwan_market_session_phase(generated)
    is_live = phase in {"preopen", "preopen_pending", "regular", "closing_auction", "close_resolution"}
    expected = generated.date() if is_live else latest_completed_taiwan_session_date(generated)
    rows = db.query(TaiwanIntradayStockState).filter(
        TaiwanIntradayStockState.stock_id.in_(stock_ids),
        TaiwanIntradayStockState.trade_date == expected,
        TaiwanIntradayStockState.state_contract_version == INTRADAY_STATE_VERSION,
    ).order_by(TaiwanIntradayStockState.event_time.desc(), TaiwanIntradayStockState.id.desc()).all()
    result: dict[str, dict[str, Any]] = {}
    for state in rows:
        if state.stock_id in result:
            continue
        actual_time = _aware_taipei(state.price_as_of)
        received = _state_received_at(state)
        event_time = _aware_taipei(state.event_time)
        indicative = lane == "indicative"
        observed = event_time if indicative else actual_time
        price = _number(state.indicative_match_price if indicative else state.current_price)
        trade_samples = [] if indicative else _price_map_trade_samples(state.samples_json, trade_date=expected)
        reasons = []
        applicable = (phase in {"preopen", "preopen_pending"}) if indicative else (phase in {"regular", "closing_auction", "close_resolution"})
        if not applicable:
            reasons.append("OBSERVATION_LANE_NOT_APPLICABLE")
        if not state.lineage_complete:
            reasons.append("OBSERVATION_LINEAGE_INCOMPLETE")
        if price is None or price <= 0 or (indicative and not state.indicative_match_available) or (not indicative and not state.has_actual_trade):
            reasons.append("OBSERVATION_MISSING")
        if observed is None or observed > generated or (generated - observed).total_seconds() > _allowed_decision_age_seconds("regular"):
            reasons.append("OBSERVATION_NOT_CURRENT")
        if received is None or received > generated or _freshness_status(received, now=generated) != "current":
            reasons.append("OBSERVATION_RECEIPT_NOT_CURRENT")
        if observed is not None and received is not None and observed > received:
            reasons.append("OBSERVATION_EVENT_AFTER_RECEIPT")
        if not indicative and not state.decision_usable:
            reasons.append("OBSERVATION_NOT_DECISION_USABLE")
        if not indicative and not any(_aware_taipei(sample["time"]) == actual_time and sample["price"] == price for sample in trade_samples):
            reasons.append("ACTUAL_TRADE_TIMESTAMP_UNVERIFIED")
        result[state.stock_id] = {
            "market": state.market, "trade_date": expected, "price": price,
            "event_time": observed, "received_at": received, "session_phase": phase,
            "price_semantics": "indicative_match" if indicative else state.price_semantics,
            "has_actual_trade": False if indicative else bool(state.has_actual_trade),
            "research_usable": not reasons, "decision_usable": not reasons and not indicative,
            "reason_codes": reasons, "samples": trade_samples,
            "source_refs": [{"type": "resolved_market_data", "name": "taiwan_intraday_stock_state", "provider": state.provider, "source": state.source}],
        }
    return result


def _normalized_markets(value: Any) -> tuple[str, ...]:
    if value is None:
        return SUPPORTED_MARKETS
    values = value if isinstance(value, list) else [value]
    markets = tuple(
        dict.fromkeys(
            str(item or "").strip().upper()
            for item in values
            if str(item or "").strip().upper() in SUPPORTED_MARKETS
        )
    )
    return markets or SUPPORTED_MARKETS


def read_taiwan_intraday_stock_states(
    db: Session, *, stocks: Iterable[StockMaster], trade_date: date,
) -> list[tuple[TaiwanIntradayStockState, StockMaster]]:
    """Shared lightweight state selection for screening and discovery.

    This does not consult Tier-A, leases, holdings, watchlists or minute bars.
    A latest-state store cannot reconstruct an overwritten historical snapshot.
    """
    masters = {stock.stock_id: stock for stock in stocks}
    if not masters:
        return []
    with db.no_autoflush:
        states = (db.query(TaiwanIntradayStockState)
                  .filter(TaiwanIntradayStockState.stock_id.in_(masters))
                  .filter(TaiwanIntradayStockState.trade_date == trade_date)
                  .filter(TaiwanIntradayStockState.state_contract_version == INTRADAY_STATE_VERSION)
                  .order_by(TaiwanIntradayStockState.event_time.desc(), TaiwanIntradayStockState.id.desc())
                  .all())
    latest = {}
    for state in states:
        stock = masters[state.stock_id]
        if state.market == str(stock.market or "").upper():
            latest.setdefault(state.stock_id, (state, stock))
    return [latest[symbol] for symbol in sorted(latest)]


@exchange_calendar_read_scope()
def build_tw_intraday_screening_snapshot(
    db: Session,
    *,
    parameters: dict[str, Any] | None = None,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    generated = _aware_taipei(generated_at) or datetime.now(TAIWAN_TZ)
    request_phase = taiwan_market_session_phase(generated)
    lane = str((parameters or {}).get("lane") or "actual")
    if lane not in {"actual", "indicative"}:
        raise ValueError("intraday screening lane must be actual or indicative")
    actual_lane_not_applicable = lane == "actual" and request_phase in {"preopen", "preopen_pending"}
    live_session = request_phase in {"preopen", "preopen_pending", "regular", "closing_auction", "close_resolution"}
    expected_trade_date = generated.date() if live_session else latest_completed_taiwan_session_date(generated)
    raw = dict(parameters or {})
    metric = str(raw.get("metric") or "change_pct").strip()
    if metric not in (*SUPPORTED_INTRADAY_METRICS, *UNSUPPORTED_INTRADAY_METRICS):
        raise ValueError(
            "intraday screening metric must be one of: "
            + ", ".join(SUPPORTED_INTRADAY_METRICS)
        )
    sort_order = str(raw.get("sort_order") or "desc").strip().lower()
    if sort_order not in {"asc", "desc"}:
        raise ValueError("intraday screening sort_order must be asc or desc.")
    limit = int(raw.get("limit", 20))
    offset = int(raw.get("offset", 0))
    if not 1 <= limit <= 200 or not 0 <= offset <= 5000:
        raise ValueError("intraday screening limit/offset is out of range.")
    universe = raw.get("universe") if isinstance(raw.get("universe"), dict) else {}
    markets = _normalized_markets(universe.get("markets"))
    requested_stock_ids = {
        str(item).strip()
        for item in universe.get("stock_ids") or []
        if str(item).strip()
    }

    universe_stocks = list_taiwan_stock_universe(
        db, markets=markets, stock_ids=requested_stock_ids, trade_date=expected_trade_date,
    )
    pairs = read_taiwan_intraday_stock_states(
        db, stocks=universe_stocks, trade_date=expected_trade_date,
    )
    resolved_states = {state.stock_id: state for state, _ in pairs}
    if lane == "actual":
        resolved_states = _completed_ranking_states(db, stocks=universe_stocks,
            states=resolved_states, generated=generated)
    resolved_states = {key: _ranking_state_for_lane(state, lane=lane) for key, state in resolved_states.items()}
    pairs = [(resolved_states[stock.stock_id], stock) for stock in universe_stocks if stock.stock_id in resolved_states]
    ranked: list[tuple[float, TaiwanIntradayStockState, StockMaster]] = []
    eligibility_by_id = {}
    metrics_by_id = {}
    for state, stock in pairs:
        eligibility = _ranking_eligibility(db, state, generated=generated, lane=lane)
        eligibility_by_id[state.id] = eligibility
        if not eligibility["facts_usable_for_ranking"]:
            continue
        metrics = _intraday_metric_projection(state, current_usable=eligibility["short_horizon_usable"])
        metrics_by_id[state.id] = metrics
        # Only day change is an as-of factual ranking. Rolling/volume/range
        # metrics retain their existing freshness gate and support requirements.
        if metric != "change_pct" and not eligibility["decision_usable"]:
            continue
        value = _number(metrics[metric] if metric in metrics else getattr(state, metric, None))
        if value is not None:
            ranked.append((value, state, stock))
    ranked.sort(
        key=lambda item: (
            -item[0] if sort_order == "desc" else item[0],
            item[1].stock_id,
        )
    )
    selected = ranked[offset : offset + limit]
    rows = []
    for index, (value, state, stock) in enumerate(selected, start=1):
        event_time = _aware_taipei(state.event_time)
        price_invariant_status = (
            "balanced"
            if state.current_price is not None
            and state.high_price is not None
            and state.low_price is not None
            and state.low_price <= state.current_price <= state.high_price
            and state.low_price <= state.high_price
            else "partial"
        )
        eligibility = eligibility_by_id[state.id]
        completed_session_final = eligibility["completed_session_final"]
        rows.append({
            "rank": offset + index,
            "stock_id": state.stock_id,
            "stock_name": stock.stock_name,
            "market": state.market,
            "industry": stock.industry or stock.category,
            "metric": metric,
            "value": value,
            "current_price": state.current_price,
            "previous_close": state.previous_close,
            "change_reference": {"price": state.previous_close, "type": "provider_reference_price",
                                 "applies_to_trade_date": state.trade_date, "source": state.source},
            "open_price": state.open_price,
            "high_price": state.high_price,
            "low_price": state.low_price,
            "change_pct": state.change_pct,
            "estimated_trade_value": state.estimated_trade_value,
            "estimated_trade_value_unit": "TWD",
            "estimated_trade_value_method": state.trade_value_semantics,
            "estimated_trade_value_is_estimate": True,
            "cumulative_volume_lots": state.cumulative_volume_lots,
            "cumulative_volume_unit": "lots",
            "distance_from_high_pct": state.distance_from_high_pct,
            "rebound_from_low_pct": state.rebound_from_low_pct,
            **metrics_by_id[state.id],
            "intraday_range_pct": state.intraday_range_pct,
            "intraday_range_basis": "previous_close",
            "event_time": _aware_taipei(state.event_time),
            "snapshot_as_of": _aware_taipei(state.snapshot_as_of),
            "price_as_of": _aware_taipei(state.price_as_of),
            "price_semantics": state.price_semantics,
            "price_source": state.price_source,
            "has_actual_trade": state.has_actual_trade,
            "lane": lane,
            "provisional": lane == "indicative",
            "trade_date": state.trade_date,
            "lineage": {"provider": state.provider, "source": state.source,
                        "raw_result_ids": json.loads(state.component_raw_result_ids_json or "[]"),
                        "lineage_complete": state.lineage_complete},
            "session_phase": state.session_phase,
            "session_semantics": (
                "auction_indicative" if lane == "indicative" else "latest_completed_session" if completed_session_final else "intraday_observation"
            ),
            "finalization": "session_final" if completed_session_final else "provisional",
            "state_contract_version": state.state_contract_version,
            **{key: value for key, value in eligibility.items() if key != "completed_session_final"},
            "execution_grade_usable": False,
            "price_snapshot_id": (
                f"{state.market}:{state.stock_id}:{event_time.isoformat()}"
                if event_time is not None
                else None
            ),
            "price_snapshot_source": state.source,
            "price_invariant_status": price_invariant_status,
            "quality_status": state.quality_status,
        })
    latest_event = max(
        (_aware_taipei(state.event_time) for _, state, _ in ranked),
        default=None,
    )
    universe_count = len(universe_stocks)
    ranking_eligible_count = sum(item["facts_usable_for_ranking"] and (metric == "change_pct" or item["decision_usable"])
                                 for item in eligibility_by_id.values())
    coverage_count = len(pairs)
    coverage_ratio = (
        coverage_count / universe_count if universe_count else 0.0
    )
    metric_reason = UNSUPPORTED_INTRADAY_METRICS.get(metric)
    if lane == "indicative" and metric != "change_pct":
        metric_reason = "INDICATIVE_ACTUAL_TRADE_METRIC_UNAVAILABLE"
    if metric == "vwap_deviation_pct":
        metric_reason = "CANONICAL_SESSION_VWAP_UNAVAILABLE"
    status = (
        "unsupported" if metric in UNSUPPORTED_INTRADAY_METRICS
        else "not_applicable" if actual_lane_not_applicable
        else "unavailable" if metric_reason
        else "ready"
        if universe_count and ranking_eligible_count / universe_count >= 0.95 and rows
        else "partial"
        if rows
        else "missing"
    )
    selected_session_final = bool(rows) and all(
        row["finalization"] == "session_final" for row in rows
    )
    quality_rows = rows or list(eligibility_by_id.values())
    selected_freshness = {"latest_completed_session" if row.get("completed_session_final") or row.get("finalization") == "session_final" else row["last_trade_recency"] for row in quality_rows}
    received_statuses = {row["observation_received_freshness"] for row in quality_rows}
    received_freshness_status = (
        "not_applicable" if actual_lane_not_applicable
        else "missing" if not received_statuses
        else "stale" if "stale" in received_statuses
        else "delayed" if "delayed" in received_statuses
        else "current" if received_statuses == {"current"} else "partial"
    )
    freshness_status = (
        "not_applicable" if actual_lane_not_applicable
        else "latest_completed_session" if selected_session_final
        else "current" if selected_freshness == {"current"}
        else "stale" if "stale" in selected_freshness
        else "delayed" if "delayed" in selected_freshness
        else "missing"
    )
    return {
        "kind": "tw_intraday_screening",
        "price_semantics": "indicative_match" if lane == "indicative" else "actual_trade_only",
        "lane": lane,
        "provisional": lane == "indicative",
        "applicability_status": "not_applicable" if actual_lane_not_applicable else "applicable",
        "observation_received_freshness": received_freshness_status,
        "last_trade_recency": "not_applicable" if lane == "indicative" else freshness_status,
        "expected_trade_date": expected_trade_date.isoformat(),
        "reason_code": metric_reason or (
            "PREOPEN_ACTUAL_TRADE_SCREENING_NOT_APPLICABLE" if actual_lane_not_applicable
            else "NO_CURRENT_RANKING_ELIGIBLE_STATES" if pairs and not ranking_eligible_count
            else "INTRADAY_METRIC_INSUFFICIENT_DATA" if ranking_eligible_count and not ranked
            else None
        ),
        "facts_usable_for_ranking": any(row["facts_usable_for_ranking"] for row in rows),
        "intraday_research_usable": bool(rows) and all(row["intraday_research_usable"] for row in rows),
        "execution_grade_usable": False,
        "session_semantics": "auction_indicative" if lane == "indicative" else "latest_completed_session" if selected_session_final else "intraday_observation",
        "freshness_status": freshness_status,
        "facts_usable": not metric_reason and any(row["facts_usable"] for row in quality_rows),
        "decision_usable": lane == "actual" and status == "ready" and all(row["decision_usable"] for row in rows),
        "version": INTRADAY_SCREENING_VERSION,
        "status": status,
        "metric": metric,
        "unit": (
            "TWD"
            if metric == "estimated_trade_value"
            else "lots"
            if metric == "cumulative_volume_lots"
            else "ratio"
            if metric == "order_book_imbalance"
            else "percent"
        ),
        "frequency": "rolling_minute_state",
        "sort_order": sort_order,
        "rows": rows,
        "pagination": {
            "offset": offset,
            "limit": limit,
            "returned_count": len(rows),
            "total_eligible_count": len(ranked),
        },
        "coverage": {
            "markets": list(markets),
            "universe_count": universe_count,
            "coverage_count": coverage_count,
            "requested_stock_count": len(requested_stock_ids) if requested_stock_ids else universe_count,
            "ranking_eligible_count": ranking_eligible_count,
            "ranking_excluded_count": coverage_count - ranking_eligible_count,
            "ranking_coverage_ratio": ranking_eligible_count / universe_count if universe_count else 0.0,
            "coverage_ratio": coverage_ratio,
            "status": status,
        },
        "observed_trade_date": (
            latest_event.date().isoformat() if latest_event else None
        ),
        "event_time": latest_event,
        "computed_at": generated,
        "data_mode": "intraday_rolling_state",
        "is_intraday": True,
        "cache_policy": "scheduler_owned_read_only",
        "warnings": (
            [metric_reason] if metric_reason else
            ["Actual-trade screening is not applicable before the open; auction breadth is separate indicative evidence."]
            if actual_lane_not_applicable else []
            if status == "ready"
            else [
                "Intraday screening coverage is incomplete; results rank "
                "only the scheduler-owned cached universe."
            ]
        ) + (
            ["Day-change ranking includes delayed/stale current-session actual trades; factual rankability does not imply decision or execution usability."]
            if lane == "actual" and metric == "change_pct" and selected_freshness & {"delayed", "stale"} else []
        ),
        "missing": [] if rows or actual_lane_not_applicable or metric in UNSUPPORTED_INTRADAY_METRICS else ["canonical_session_vwap" if metric_reason else "taiwan_intraday_stock_state"],
        "source_refs": [
            {"type": "table", "name": "taiwan_intraday_stock_state"}
        ],
    }


def _group_metrics(
    *,
    group_id: str,
    group_name: str,
    group_type: str,
    membership_source: str,
    member_ids: set[str],
    received_states: list[TaiwanIntradayStockState],
    classified_states: list[TaiwanIntradayStockState],
    eligibility_by_id: dict[int, dict[str, Any]],
    generated_at: datetime,
    markets: set[str] | None = None,
) -> dict[str, Any]:
    factual_count = len(classified_states)
    classified_states = [
        state for state in classified_states
        if eligibility_by_id[state.id]["facts_usable_for_ranking"]
    ]
    metrics = [_intraday_metric_projection(state) for state in classified_states
               if eligibility_by_id[state.id]["short_horizon_usable"]]
    returns = [
        float(state.change_pct)
        for state in classified_states
        if state.change_pct is not None
    ]
    # A persisted number alone does not establish an eligible estimate. In
    # particular, older rows can retain a value with unavailable semantics.
    estimated_members = [
        state for state in classified_states
        if state.trade_value_semantics in {
            "estimated_actual_trade_price_x_cumulative_volume_lots",
            "last_price_times_cumulative_volume_shares",
        }
        and (value := _int(state.estimated_trade_value)) is not None and value >= 0
    ]
    trade_values = [_int(state.estimated_trade_value) for state in estimated_members]
    trade_value_methods = {str(state.trade_value_semantics) for state in estimated_members}
    total_trade_value = sum(trade_values) if trade_values else None
    leader_trade_value = max(trade_values, default=0)
    five_minute = [
        item["five_minute_return"] for item in metrics
        if item["five_minute_return"] is not None
    ]
    fifteen_minute = [
        item["fifteen_minute_return"] for item in metrics
        if item["fifteen_minute_return"] is not None
    ]
    member_count = len(member_ids)
    received_count = len(received_states)
    classified_count = len(returns)
    coverage_ratio = classified_count / member_count if member_count else 0.0
    fresh_snapshot_count = sum(
        (received_at := _state_received_at(state)) is not None
        and received_at <= generated_at
        and _freshness_status(received_at, now=generated_at) == "current"
        for state in received_states
    )
    recent_trade_count = sum(
        state.has_actual_trade
        and (price_at := _aware_taipei(state.price_as_of)) is not None
        and price_at <= generated_at
        and _freshness_status(price_at, now=generated_at) == "current"
        for state in classified_states
    )
    freshness_counts = {
        status: sum(eligibility_by_id[state.id]["freshness_status"] == status for state in classified_states)
        for status in ("current", "delayed", "stale", "latest_completed_session")
    }
    group_freshness = next((status for status in ("stale", "delayed", "current", "latest_completed_session")
                            if freshness_counts[status]), "missing")
    reason_counts: dict[str, int] = {"provider_missing": member_count - received_count}
    for state in received_states:
        reason = eligibility_by_id[state.id]["coverage_reason"]
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
    no_trade_count = reason_counts.get("valid_no_trade", 0)
    indicative = any(state.price_semantics == "indicative_match" for state in received_states)
    ranked_receipts = [eligibility_by_id[state.id]["observation_received_at"] for state in classified_states
                       if eligibility_by_id[state.id]["observation_received_at"] is not None]
    received_statuses = {eligibility_by_id[state.id]["observation_received_freshness"] for state in received_states}
    received_freshness = next((status for status in ("stale", "delayed", "missing", "current") if status in received_statuses), "missing")
    ranking_ineligibility_reasons = []
    if member_count < GROUP_RANKING_MIN_MEMBER_COUNT:
        ranking_ineligibility_reasons.append("MEMBERSHIP_BELOW_MINIMUM")
    if classified_count < GROUP_RANKING_MIN_OBSERVED_COUNT:
        ranking_ineligibility_reasons.append("OBSERVED_COUNT_BELOW_MINIMUM")
    if coverage_ratio < GROUP_RANKING_MIN_COVERAGE_RATIO:
        ranking_ineligibility_reasons.append("COVERAGE_BELOW_MINIMUM")
    ranking_eligible = not ranking_ineligibility_reasons
    return {
        "group_id": group_id,
        "group_name": group_name,
        "group_type": group_type,
        "membership_source": membership_source,
        "market": (
            next(iter(markets))
            if markets and len(markets) == 1
            else "TW"
        ),
        "markets": sorted(markets or []),
        "member_count": member_count,
        "received_count": received_count,
        "classified_count": classified_count,
        "factual_count": factual_count,
        "ranking_excluded_count": factual_count - len(classified_states),
        "fresh_snapshot_count": fresh_snapshot_count,
        "lineage_complete_count": sum(bool(state.lineage_complete) for state in classified_states),
        "recent_trade_count": recent_trade_count,
        "freshness_member_counts": freshness_counts,
        "delayed_member_count": freshness_counts["delayed"],
        "stale_member_count": freshness_counts["stale"],
        "observation_freshness": received_freshness,
        "observation_received_freshness": received_freshness,
        "last_trade_recency": ("not_applicable" if indicative
                               else group_freshness if classified_states else "not_applicable" if no_trade_count == member_count else "missing"),
        **({"indicative_event_freshness": group_freshness,
            "reconfirmed_indicative_count": freshness_counts["delayed"] + freshness_counts["stale"],
            "oldest_ranked_receipt_at": min(ranked_receipts, default=None),
            "latest_ranked_receipt_at": max(ranked_receipts, default=None)} if indicative else {}),
        "coverage_reason_counts": reason_counts,
        "valid_no_trade_count": no_trade_count,
        "observation_coverage_count": received_count,
        "observation_coverage_ratio": received_count / member_count if member_count else 0.0,
        "directional_coverage_count": classified_count,
        "directional_coverage_ratio": coverage_ratio,
        "directional_unavailable_count": member_count - classified_count - no_trade_count,
        "breadth_usable": bool(received_count == member_count and member_count and all(
            eligibility_by_id[state.id]["breadth_usable"] for state in received_states
        )),
        "short_horizon_usable": bool(classified_states) and all(
            eligibility_by_id[state.id]["short_horizon_usable"] for state in classified_states
        ),
        "directional_research_count": sum(eligibility_by_id[state.id]["intraday_research_usable"]
                                          for state in classified_states),
        "intraday_research_usable": bool(classified_states) and all(
            eligibility_by_id[state.id]["intraday_research_usable"] for state in classified_states
        ),
        "observed_count": classified_count,
        "unknown_count": max(member_count - classified_count, 0),
        "coverage_ratio": coverage_ratio,
        "ranking_eligible": ranking_eligible,
        "ranking_ineligibility_reasons": ranking_ineligibility_reasons,
        "ranking_policy": {
            "minimum_member_count": GROUP_RANKING_MIN_MEMBER_COUNT,
            "minimum_observed_count": GROUP_RANKING_MIN_OBSERVED_COUNT,
            "minimum_coverage_ratio": GROUP_RANKING_MIN_COVERAGE_RATIO,
        },
        "advance_count": sum(value > 0 for value in returns),
        "decline_count": sum(value < 0 for value in returns),
        "unchanged_count": sum(value == 0 for value in returns),
        "advance_ratio": (
            sum(value > 0 for value in returns) / len(returns)
            if returns
            else None
        ),
        "mean_return_pct": sum(returns) / len(returns) if returns else None,
        "median_return_pct": median(returns) if returns else None,
        "return_dispersion_pct": (
            pstdev(returns) if len(returns) > 1 else 0.0 if returns else None
        ),
        "estimated_trade_value": total_trade_value,
        "trade_value_method": (
            next(iter(trade_value_methods))
            if len(trade_value_methods) == 1
            else "mixed_member_estimates"
            if trade_value_methods
            else "unavailable"
        ),
        "trade_value_coverage": {
            "status": "unavailable" if not trade_values else
                      "ready" if len(trade_values) == member_count else "partial",
            "estimated_member_count": len(trade_values),
            "unavailable_member_count": member_count - len(trade_values),
            "member_count": member_count,
            "scope": "eligible_member_estimates",
            "official_total": False,
        },
        "trade_value_unit": "TWD",
        "trade_value_is_estimate": True,
        "member_price_semantics_summary": {
            "current_price": "indicative_match" if any(state.price_semantics == "indicative_match" for state in classified_states) else "provider_current_price",
            "previous_close": "provider_previous_close",
            "trade_value_methods": sorted(trade_value_methods),
        },
        "lineage": {
            "providers": sorted({state.provider for state in classified_states}),
            "sources": sorted({state.source for state in classified_states}),
            "raw_result_ids": sorted({str(value) for state in classified_states
                                      for value in json.loads(state.component_raw_result_ids_json or "[]")}),
            "oldest_event_time": min((_aware_taipei(state.price_as_of) for state in classified_states), default=None),
            "latest_event_time": max((_aware_taipei(state.price_as_of) for state in classified_states), default=None),
        },
        "leader_concentration": (
            leader_trade_value / total_trade_value
            if total_trade_value is not None and total_trade_value > 0
            else None
        ),
        "median_five_minute_return": (
            median(five_minute) if five_minute else None
        ),
        "median_fifteen_minute_return": (
            median(fifteen_minute) if fifteen_minute else None
        ),
    }


def build_tw_hot_groups_snapshot(
    db: Session,
    *,
    limit: int = 20,
    generated_at: datetime | None = None,
    include_watchlist_groups: bool = True,
    lane: str | None = None,
) -> dict[str, Any]:
    return build_tw_intraday_group_snapshots(
        db,
        hot_group_limit=limit,
        generated_at=generated_at,
        include_watchlist_groups=include_watchlist_groups,
        lane=lane,
    )["hot_groups"]


@exchange_calendar_read_scope()
def build_tw_intraday_group_snapshots(
    db: Session,
    *,
    hot_group_limit: int = 20,
    sector_limit: int = 100,
    requested_trade_date: date | None = None,
    generated_at: datetime | None = None,
    include_watchlist_groups: bool = True,
    lane: str | None = None,
) -> dict[str, dict[str, Any]]:
    hot_group_limit = max(1, min(int(hot_group_limit), 100))
    sector_limit = max(1, min(int(sector_limit), 100))
    generated = _aware_taipei(generated_at) or datetime.now(TAIWAN_TZ)
    lane = lane or ("indicative" if taiwan_market_session_phase(generated) in {"preopen", "preopen_pending"} else "actual")
    if lane not in {"actual", "indicative"}:
        raise ValueError("intraday group lane must be actual or indicative")
    presentation_date = taiwan_presentation_session(generated)["trade_date"]
    expected_observation_date = requested_trade_date or presentation_date
    universe_stocks = list_taiwan_stock_universe(db, trade_date=expected_observation_date, available_at=generated)
    stocks_by_id = {stock.stock_id: stock for stock in universe_stocks}
    received_by_stock = {
        state.stock_id: state for state, _ in read_taiwan_intraday_stock_states(
            db, stocks=universe_stocks, trade_date=expected_observation_date,
        )
    }
    if lane == "actual" and expected_observation_date == presentation_date:
        received_by_stock = _completed_ranking_states(
            db, stocks=universe_stocks, states=received_by_stock, generated=generated,
        )
    received_by_stock = {
        symbol: _ranking_state_for_lane(state, lane=lane)
        for symbol, state in received_by_stock.items()
        if state.trade_date == expected_observation_date and state.trade_date <= generated.date()
    }
    latest_trade_date = expected_observation_date if received_by_stock else None
    states_by_stock = {
        stock_id: state
        for stock_id, state in received_by_stock.items()
        if (state.has_actual_trade if lane == "actual" else state.indicative_match_available)
        and state.change_pct is not None
    }
    eligibility_by_id = {
        state.id: _ranking_eligibility(db, state, generated=generated, lane=lane)
        for state in received_by_stock.values()
    }
    industry_members: dict[str, set[str]] = defaultdict(set)
    industry_markets: dict[str, set[str]] = defaultdict(set)
    for stock_id, stock in stocks_by_id.items():
        identity = canonical_tw_sector_identity(
            stock.industry or stock.category
        )
        sector_id = str(identity["sector_id"])
        if identity["name"] != "未分類":
            industry_members[sector_id].add(stock_id)
            industry_markets[sector_id].add(str(stock.market or "TW"))

    exchange_groups: list[dict[str, Any]] = []
    for sector_id, member_ids in industry_members.items():
        representative = next(
            stocks_by_id[stock_id]
            for stock_id in member_ids
            if stock_id in stocks_by_id
        )
        identity = canonical_tw_sector_identity(
            representative.industry or representative.category
        )
        metrics = _group_metrics(
            group_id=sector_id,
            group_name=str(identity["name"]),
            group_type="exchange_industry",
            membership_source="stock_master.industry",
            member_ids=member_ids,
            received_states=[
                received_by_stock[stock_id]
                for stock_id in member_ids
                if stock_id in received_by_stock
            ],
            classified_states=[
                states_by_stock[stock_id]
                for stock_id in member_ids
                if stock_id in states_by_stock
            ],
            generated_at=generated,
            eligibility_by_id=eligibility_by_id,
            markets=industry_markets[sector_id],
        )
        # Keep raw-code coverage without ranking an unidentified industry.
        if identity["identity_status"] == "unmapped_raw_industry":
            metrics["ranking_eligible"] = False
            metrics["ranking_ineligibility_reasons"].append("UNMAPPED_INDUSTRY_CODE")
        metrics["sector_identity"] = identity
        exchange_groups.append(metrics)

    watchlist_rows = []
    if include_watchlist_groups:
        watchlist_rows = (
            db.query(
                WatchlistGroup.id,
                WatchlistGroup.group_name,
                WatchlistItem.stock_id,
            )
            .join(
                WatchlistItem,
                WatchlistItem.group_id == WatchlistGroup.id,
            )
            .filter(WatchlistGroup.is_active.is_(True))
            .filter(WatchlistItem.enabled.is_(True))
            .all()
        )
    watchlist_members: dict[tuple[int, str], set[str]] = defaultdict(set)
    watchlist_markets: dict[tuple[int, str], set[str]] = defaultdict(set)
    for group_id, group_name, stock_id in watchlist_rows:
        key = (int(group_id), str(group_name))
        normalized_stock_id = str(stock_id)
        if normalized_stock_id not in stocks_by_id:
            continue
        watchlist_members[key].add(normalized_stock_id)
        stock = stocks_by_id.get(normalized_stock_id)
        if stock is not None:
            watchlist_markets[key].add(str(stock.market or "TW"))
    watchlist_groups: list[dict[str, Any]] = []
    for (group_id, group_name), member_ids in watchlist_members.items():
        metrics = _group_metrics(
            group_id=f"watchlist:{group_id}",
            group_name=group_name,
            group_type="user_curated_watchlist",
            membership_source="watchlist_group+watchlist_item",
            member_ids=member_ids,
            received_states=[
                received_by_stock[stock_id]
                for stock_id in member_ids
                if stock_id in received_by_stock
            ],
            classified_states=[
                states_by_stock[stock_id]
                for stock_id in member_ids
                if stock_id in states_by_stock
            ],
            generated_at=generated,
            eligibility_by_id=eligibility_by_id,
            markets=watchlist_markets[(group_id, group_name)],
        )
        watchlist_groups.append(metrics)

    groups = [*exchange_groups, *watchlist_groups]
    groups.sort(
        key=lambda item: (
            not bool(item.get("ranking_eligible")),
            -float(item.get("median_return_pct") or 0),
            -float(item.get("advance_ratio") or 0),
            -int(item.get("estimated_trade_value") or 0),
            str(item.get("group_name") or ""),
        )
    )
    exchange_groups.sort(
        key=lambda item: (
            not bool(item.get("ranking_eligible")),
            -float(item.get("median_return_pct") or 0),
            -float(item.get("advance_ratio") or 0),
            -int(item.get("estimated_trade_value") or 0),
            str(item.get("group_name") or ""),
        )
    )
    latest_event = max(
        (_aware_taipei(state.event_time) for state in states_by_stock.values()),
        default=None,
    )
    universe_count = len(stocks_by_id)
    coverage_count = len(states_by_stock)
    ranking_eligible_count = sum(item["facts_usable_for_ranking"] for item in eligibility_by_id.values())
    coverage_ratio = (
        coverage_count / universe_count if universe_count else 0.0
    )
    session_phase = taiwan_market_session_phase(generated)
    live_session_expected = session_phase in {
        "regular",
        "closing_auction",
        "close_resolution",
    }
    current_session_observation_allowed = session_phase in {
        "preopen_pending",
        "preopen",
        *(
            "regular",
            "closing_auction",
            "close_resolution",
        ),
    }
    latest_completed_date = latest_completed_taiwan_session_date(generated)
    observed_matches_expected_session = bool(
        latest_trade_date is not None
        and latest_trade_date == expected_observation_date
    )
    session_semantics = (
        "missing"
        if latest_trade_date is None
        else "current_session"
        if current_session_observation_allowed
        and latest_trade_date == generated.date()
        else "latest_completed_session"
        if not live_session_expected
        and latest_trade_date == latest_completed_date
        else "stale_for_expected_session"
    )
    current_count = (
        len(received_by_stock)
        if session_semantics == "latest_completed_session"
        else sum(
            (received_at := _state_received_at(state)) is not None
            and received_at <= generated
            and _freshness_status(received_at, now=generated) == "current"
            for state in received_by_stock.values()
        )
        if session_semantics == "current_session"
        else 0
    )
    current_ratio = (
        current_count / len(received_by_stock) if received_by_stock else 0.0
    )
    coverage_reasons: dict[str, int] = {"provider_missing": universe_count - len(received_by_stock)}
    for quality in eligibility_by_id.values():
        reason = quality["coverage_reason"]
        coverage_reasons[reason] = coverage_reasons.get(reason, 0) + 1
    valid_no_trade_count = coverage_reasons.get("valid_no_trade", 0)
    snapshot_status = (
        "ready"
        if exchange_groups
        and coverage_count + valid_no_trade_count > 0
        and (coverage_count + valid_no_trade_count) / universe_count >= 0.95
        and (ranking_eligible_count + valid_no_trade_count) / universe_count >= 0.95
        and current_ratio >= 0.95
        else "partial"
        if exchange_groups and coverage_count > 0
        else "missing"
    )
    snapshot_facts_usable = any(group.get("ranking_eligible") or group["breadth_usable"] for group in groups)
    trade_freshness_values = {
        _freshness_status(_aware_taipei(state.price_as_of), now=generated)
        if _aware_taipei(state.price_as_of) is not None else "missing"
        for state in states_by_stock.values()
    }
    last_trade_recency = (
        "not_applicable" if valid_no_trade_count == universe_count and universe_count
        else "missing" if not trade_freshness_values or "missing" in trade_freshness_values
        else "stale" if "stale" in trade_freshness_values or not observed_matches_expected_session
        else "delayed" if "delayed" in trade_freshness_values else "current"
    )
    observation_received_freshness = (
        "missing" if not received_by_stock
        else "stale" if not observed_matches_expected_session
        else "latest_completed_session" if session_semantics == "latest_completed_session"
        else "current" if current_count == len(received_by_stock)
        else "partial" if current_count else "stale"
    )
    snapshot_breadth_usable = bool(
        lane == "actual" and snapshot_status == "ready" and session_semantics == "current_session"
        and len(received_by_stock) == universe_count
        and all(item["breadth_usable"] for item in eligibility_by_id.values())
    )
    full_directional_research = bool(snapshot_breadth_usable and states_by_stock and all(
        eligibility_by_id[state.id]["intraday_research_usable"] for state in states_by_stock.values()
    ))
    snapshot_decision_usable = bool(full_directional_research and all(
        eligibility_by_id[state.id]["short_horizon_usable"] for state in states_by_stock.values()
    ))
    directional_count = sum(item["intraday_research_usable"] for item in eligibility_by_id.values())
    for group in groups:
        member_count = int(group.get("member_count") or 0)
        observed_count = int(group.get("observed_count") or 0)
        group_coverage_ratio = observed_count / member_count if member_count else 0.0
        group.update(
            {
                "lane": lane,
                "price_semantics": "indicative_match" if lane == "indicative" else "actual_trade_only",
                "provisional": lane == "indicative",
                "status": (
                    "ready"
                    if (observed_count + group["valid_no_trade_count"]) / member_count >= 0.95
                    else "partial"
                    if observed_count
                    else "missing"
                ),
                "coverage_ratio": group_coverage_ratio,
                "facts_usable_for_ranking": bool(
                    observed_matches_expected_session and group.get("ranking_eligible")
                ),
                "last_trade_recency": "not_applicable" if lane == "indicative" else group["last_trade_recency"],
                "execution_grade_usable": False,
                "decision_usable": bool(
                    lane == "actual" and group["breadth_usable"]
                    and group["short_horizon_usable"]
                    and group.get("ranking_eligible") is True
                ),
            }
        )
    observed_trade_date = (
        latest_trade_date.isoformat() if latest_trade_date else None
    )
    snapshot_id = (
        "tw_intraday_groups:"
        f"{observed_trade_date or 'unknown'}:"
        f"{latest_event.isoformat() if latest_event else 'missing'}:"
        f"{coverage_count}"
    )
    coverage = {
        "scope": "active_ordinary_stock_universe",
        "markets": list(SUPPORTED_MARKETS),
        "universe_count": universe_count,
        "received_count": len(received_by_stock),
        "observation_coverage_count": len(received_by_stock),
        "observation_coverage_ratio": len(received_by_stock) / universe_count if universe_count else 0.0,
        "directional_coverage_count": coverage_count,
        "directional_coverage_ratio": coverage_ratio,
        "valid_no_trade_count": valid_no_trade_count,
        "directional_unavailable_count": universe_count - coverage_count - valid_no_trade_count,
        "coverage_reason_counts": coverage_reasons,
        "classified_count": coverage_count,
        "coverage_count": coverage_count,
        "ranking_eligible_count": ranking_eligible_count,
        "ranking_excluded_count": coverage_count - ranking_eligible_count,
        "ranking_coverage_ratio": ranking_eligible_count / universe_count if universe_count else 0.0,
        "unknown_count": max(universe_count - coverage_count, 0),
        "coverage_ratio": coverage_ratio,
        "current_count": current_count,
        "current_ratio": current_ratio,
        "expected_observation_date": expected_observation_date.isoformat(),
        "latest_completed_trade_date": latest_completed_date.isoformat(),
        "session_phase": session_phase,
        "session_semantics": session_semantics,
        "session_satisfied": observed_matches_expected_session,
        "coverage_status": (
            "complete_registered_universe"
            if coverage_ratio >= 0.95
            else "partial_registered_universe"
        ),
        "is_official_full_market": False,
    }
    shared_warnings = (
        [
            "Hot Groups uses the latest completed Taiwan session while the "
            "market is not expecting current-session observations."
        ]
        if snapshot_facts_usable
        and session_semantics == "latest_completed_session"
        else []
        if snapshot_breadth_usable
        else [
            "Hot Groups observations are stale for the expected Taiwan "
            "session; completed-session evidence is not promoted to live."
        ]
        if session_semantics == "stale_for_expected_session"
        else [
            "Intraday group observations were received but none are eligible "
            "for ranking under the canonical lineage and freshness policy."
        ]
        if coverage_count > 0 and not ranking_eligible_count
        else [
            "Intraday group coverage or freshness is incomplete; metrics use "
            "only the scheduler-owned current-trade-date state."
        ]
        if coverage_count > 0
        else [
            "Intraday group observations were received but none are "
            "classifiable for ranking."
        ]
        if received_by_stock
        else ["No scheduler-owned intraday group state is available yet."]
    )
    source_refs = [
        {"type": "table", "name": "taiwan_intraday_stock_state"},
        {"type": "table", "name": "stock_master"},
    ]
    coverage["unmapped_industry_member_count"] = sum(g["member_count"] for g in exchange_groups
        if "UNMAPPED_INDUSTRY_CODE" in g["ranking_ineligibility_reasons"])
    hot_groups = {
        "kind": "tw_hot_groups",
        "lane": lane,
        "price_semantics": "indicative_match" if lane == "indicative" else "actual_trade_only",
        "provisional": lane == "indicative",
        "version": HOT_GROUPS_VERSION,
        "snapshot_version": GROUP_SNAPSHOT_VERSION,
        "snapshot_id": snapshot_id,
        "status": snapshot_status,
        "freshness_status": last_trade_recency if lane == "indicative" else session_semantics,
        "facts_usable": snapshot_facts_usable,
        "facts_usable_for_ranking": any(group.get("facts_usable_for_ranking") for group in groups),
        "observation_received_freshness": observation_received_freshness,
        "last_trade_recency": "not_applicable" if lane == "indicative" else last_trade_recency,
        "intraday_research_usable": full_directional_research,
        "directional_research_count": directional_count,
        "sample_research_usable": any(g["intraday_research_usable"] and g["ranking_eligible"] for g in groups),
        "breadth_usable": snapshot_breadth_usable,
        "execution_grade_usable": False,
        "decision_usable": snapshot_decision_usable,
        "current_for_requested_session": observed_matches_expected_session,
        "is_complete": snapshot_status == "ready",
        "ranking_scope": "full_universe" if snapshot_status == "ready" else "qualified_sample_only",
        "groups": groups[:hot_group_limit],
        "group_count": len(groups),
        "exchange_industry_group_count": len(exchange_groups),
        "watchlist_group_count": len(watchlist_groups),
        "coverage": coverage,
        "currency": "TWD",
        "trade_value_unit": "TWD",
        "trade_value_is_estimate": True,
        "membership_provenance": {
            "allowed_sources": [
                "stock_master.industry",
                "watchlist_group+watchlist_item",
            ],
            "inferred_by_llm": False,
        },
        "observed_trade_date": observed_trade_date,
        "expected_observation_date": expected_observation_date.isoformat(),
        "latest_completed_trade_date": latest_completed_date.isoformat(),
        "session_phase": session_phase,
        "session_semantics": session_semantics,
        "event_time": latest_event,
        "computed_at": generated,
        "data_mode": "intraday_rolling_state",
        "is_intraday": True,
        "warnings": shared_warnings,
        "missing": (
            [] if coverage_count > 0 else ["taiwan_intraday_stock_state"]
        ),
        "source_refs": [
            *source_refs,
            *(
                [
                    {"type": "table", "name": "watchlist_group"},
                    {"type": "table", "name": "watchlist_item"},
                ]
                if include_watchlist_groups
                else []
            ),
        ],
    }
    sector_items = [
        {
            "sector_id": group["group_id"],
            "name": group["group_name"],
            "identity_status": (
                (group.get("sector_identity") or {}).get("identity_status")
            ),
            "canonical_code": (
                (group.get("sector_identity") or {}).get("canonical_code")
            ),
            "raw_industry": (
                (group.get("sector_identity") or {}).get("raw_industry")
            ),
            "trade_date": observed_trade_date,
            "change_pct": group["mean_return_pct"],
            **{key: group[key] for key in ("indicative_event_freshness", "reconfirmed_indicative_count",
                                           "oldest_ranked_receipt_at", "latest_ranked_receipt_at") if key in group},
            **{
                key: group.get(key)
            for key in (
                "lane", "price_semantics", "provisional", "decision_usable", "lineage",
                "member_count",
                "received_count",
                "observation_coverage_count", "observation_coverage_ratio",
                "directional_coverage_count", "directional_coverage_ratio",
                "directional_unavailable_count", "valid_no_trade_count", "coverage_reason_counts", "breadth_usable",
                "classified_count",
                "factual_count",
                "ranking_excluded_count",
                "fresh_snapshot_count",
                "facts_usable_for_ranking",
                "intraday_research_usable", "observation_freshness", "freshness_member_counts",
                "delayed_member_count", "stale_member_count",
                "observation_received_freshness",
                "last_trade_recency",
                "execution_grade_usable",
                "recent_trade_count",
                "observed_count",
                "unknown_count",
                "ranking_eligible",
                "ranking_ineligibility_reasons",
                "ranking_policy",
                    "advance_count",
                    "decline_count",
                    "unchanged_count",
                    "advance_ratio",
                    "mean_return_pct",
                    "median_return_pct",
                    "return_dispersion_pct",
                    "estimated_trade_value",
                    "trade_value_method",
                    "trade_value_coverage",
                    "trade_value_unit",
                    "trade_value_is_estimate",
                    "member_price_semantics_summary",
                    "leader_concentration",
                    "median_five_minute_return",
                    "median_fifteen_minute_return",
                )
            },
            "universe_count": group["member_count"],
            "coverage_count": group["observed_count"],
            "coverage_ratio": (
                group["observed_count"] / group["member_count"]
                if group["member_count"]
                else None
            ),
            "ranking_basis": (
                "taiwan_intraday_stock_state_by_exchange_industry"
            ),
        }
        for group in exchange_groups[:sector_limit]
    ]
    sectors = {
        "kind": "tw_market_sectors",
        "lane": lane,
        "price_semantics": "indicative_match" if lane == "indicative" else "actual_trade_only",
        "provisional": lane == "indicative",
        "version": SECTOR_SNAPSHOT_VERSION,
        "snapshot_version": GROUP_SNAPSHOT_VERSION,
        "snapshot_id": snapshot_id,
        "status": snapshot_status,
        "freshness_status": last_trade_recency if lane == "indicative" else session_semantics,
        "facts_usable": snapshot_facts_usable,
        "facts_usable_for_ranking": any(group.get("facts_usable_for_ranking") for group in groups),
        "observation_received_freshness": observation_received_freshness,
        "last_trade_recency": "not_applicable" if lane == "indicative" else last_trade_recency,
        "intraday_research_usable": full_directional_research,
        "directional_research_count": directional_count,
        "sample_research_usable": any(g["intraday_research_usable"] and g["ranking_eligible"] for g in groups),
        "breadth_usable": snapshot_breadth_usable,
        "execution_grade_usable": False,
        "decision_usable": snapshot_decision_usable,
        "as_of": latest_event,
        "observed_trade_date": observed_trade_date,
        "expected_observation_date": expected_observation_date.isoformat(),
        "latest_completed_trade_date": latest_completed_date.isoformat(),
        "session_phase": session_phase,
        "session_semantics": session_semantics,
        "computed_at": generated,
        "data_mode": "intraday_rolling_state",
        "is_intraday": True,
        "ranking_basis": (
            "taiwan_intraday_stock_state_by_exchange_industry"
        ),
        "aggregation_method": "equal_weighted_stock_return_with_median",
        "currency": "TWD",
        "trade_value_unit": "TWD",
        "trade_value_is_estimate": True,
        "is_full_market": False,
        "coverage": coverage,
        "count": len(sector_items),
        "items": sector_items,
        "missing": (
            [] if sector_items else ["taiwan_intraday_stock_state"]
        ),
        "coverage_gaps": (
            ["taiwan_intraday_stock_state.incomplete_registered_universe"]
            if coverage_ratio < 0.95
            else []
        ),
        "warnings": shared_warnings,
        "source_refs": source_refs,
    }
    return {"hot_groups": hot_groups, "sectors": sectors}


__all__ = [
    "HOT_GROUPS_VERSION",
    "GROUP_SNAPSHOT_VERSION",
    "INTRADAY_SCREENING_VERSION",
    "INTRADAY_STATE_VERSION",
    "INTRADAY_STATE_CALCULATION_VERSION",
    "SUPPORTED_INTRADAY_METRICS",
    "SECTOR_SNAPSHOT_VERSION",
    "build_tw_hot_groups_snapshot",
    "build_tw_intraday_group_snapshots",
    "build_tw_intraday_screening_snapshot",
    "attach_current_market_lineage_to_stock_rows",
    "persist_taiwan_intraday_stock_states",
    "read_taiwan_intraday_stock_states",
]
