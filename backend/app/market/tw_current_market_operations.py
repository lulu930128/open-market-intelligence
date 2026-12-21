"""Application-owned refresh operations for Taiwan current-session aggregates."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy.orm import Session

from app.market.public_quote_repository import read_current_stock_price_states as read_breadth_price_states
from app.market.tw_universe import list_taiwan_stock_ids
from app.market.providers.tw_current_market import CurrentBreadthAdapter, CurrentIndexAdapter
from app.market.providers.twse_mis_current_breadth import read_twse_mis_current_breadth
from app.market.providers.twse_mis_current_index import read_twse_mis_current_index
from app.market.providers.yahoo_current_index import read_yahoo_current_index
from app.market.providers.fugle_http import read_fugle_current_index
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_bar_materialization_transaction import (
    TaiwanBarMaterializationTransaction,
)
from app.market.tw_bar_materializer import materialize_index_minute_candidates
from app.market.tw_bar_service import read_taiwan_index_intraday_bars, taiwan_requested_bar_scope
from app.market.tw_bar_contracts import normalize_taiwan_bar_interval, TAIWAN_INTRADAY_INTERVALS
from app.market.tw_current_market_acquisition import (
    TaiwanCurrentBreadthAcquisitionExecutor,
    TaiwanCurrentIndexAcquisitionExecutor,
)
from app.market.tw_current_market_capabilities import (
    TW_CURRENT_BREADTH_CAPABILITY_ID,
    TW_CURRENT_INDEX_CAPABILITY_ID,
    current_source_binding,
)
from app.market.tw_current_market_platform import (
    refresh_taiwan_current_breadth,
    refresh_taiwan_current_index,
)
from app.market_data.policies import RealtimePolicy


class TaiwanRegisteredStockUniverseReader:
    """Read the bounded registered stock universe without provider IO."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def __call__(self, market: str) -> list[str]:
        normalized = str(market or "").strip().upper()
        if normalized not in {"TWSE", "TPEX"}:
            raise ValueError("Taiwan breadth universe requires TWSE or TPEX")
        return list_taiwan_stock_ids(self._db, markets=(normalized,))



def _binding(provider: str, source: str, capability: str):
    binding = current_source_binding(
        provider=provider,
        source=source,
        capability_id=capability,
    )
    if binding is None:
        raise RuntimeError("Taiwan current market source binding is missing")
    return binding


def build_current_market_executors(
    db: Session,
    *,
    clock,
    breadth_interval_seconds: int | None = None,
) -> tuple[
    TaiwanCurrentIndexAcquisitionExecutor,
    TaiwanCurrentBreadthAcquisitionExecutor,
]:
    universe_reader = TaiwanRegisteredStockUniverseReader(db)
    def breadth_reader(venue: str, timeout_seconds: int):
        prior_states = read_breadth_price_states(db, venue=venue, requested_at=clock())
        if breadth_interval_seconds is not None:
            # Reserve time for finalization, canonical reread and derived writes.
            # A scan using the entire interval loses the next max_instances=1 tick.
            timeout_seconds = min(timeout_seconds, max(30, breadth_interval_seconds) - 15)
        return read_twse_mis_current_breadth(
            venue, timeout_seconds, universe_reader=universe_reader, prior_states=prior_states,
        )
    index = TaiwanCurrentIndexAcquisitionExecutor(
        (
            CurrentIndexAdapter(
                _binding("fugle_marketdata", "fugle_http_index_quote", TW_CURRENT_INDEX_CAPABILITY_ID),
                read_fugle_current_index, clock=clock,
            ),
            CurrentIndexAdapter(
                _binding(
                    "twse_mis",
                    "twse_mis_index_snapshot",
                    TW_CURRENT_INDEX_CAPABILITY_ID,
                ),
                read_twse_mis_current_index,
                clock=clock,
            ),
            CurrentIndexAdapter(
                _binding(
                    "yahoo_finance_chart",
                    "yahoo_finance_chart",
                    TW_CURRENT_INDEX_CAPABILITY_ID,
                ),
                read_yahoo_current_index,
                clock=clock,
            ),
        )
    )
    breadth = TaiwanCurrentBreadthAcquisitionExecutor(
        (
            CurrentBreadthAdapter(
                _binding(
                    "twse_mis",
                    "twse_mis_live_breadth",
                    TW_CURRENT_BREADTH_CAPABILITY_ID,
                ),
                breadth_reader,
                clock=clock,
            ),
        )
    )
    return index, breadth


def refresh_taiwan_current_index_operation(
    db: Session,
    *,
    index_id: str,
    requested_at: datetime | None = None,
    policy: RealtimePolicy = RealtimePolicy.PREFER_LIVE,
):
    now = requested_at or datetime.now(TAIWAN_TZ)
    index, _breadth = build_current_market_executors(
        db,
        clock=lambda: datetime.now(TAIWAN_TZ),
    )
    return refresh_taiwan_current_index(
        db,
        index_id=index_id,
        requested_at=now,
        policy=policy,
        acquisition=index,
        require_trade_value=True,
        completion_clock=lambda: datetime.now(TAIWAN_TZ),
    )


def refresh_taiwan_current_breadth_operation(
    db: Session,
    *,
    venue: str,
    requested_at: datetime | None = None,
):
    now = requested_at or datetime.now(TAIWAN_TZ)
    _index, breadth = build_current_market_executors(
        db,
        clock=lambda: datetime.now(TAIWAN_TZ),
    )
    return refresh_taiwan_current_breadth(
        db,
        venue=venue,
        requested_at=now,
        policy=RealtimePolicy.PREFER_LIVE,
        acquisition=breadth,
        completion_clock=lambda: datetime.now(TAIWAN_TZ),
    )


def refresh_taiwan_index_intraday_bars_operation(
    db: Session,
    *,
    index_id: str,
    interval: str = "1m",
    trade_date: date | None = None,
    requested_at: datetime | None = None,
    policy: RealtimePolicy = RealtimePolicy.PREFER_LIVE,
):
    """Acquire current index evidence, materialize Base-1m, then reread it."""

    now = requested_at or datetime.now(TAIWAN_TZ)
    interval = normalize_taiwan_bar_interval(interval)
    if interval not in TAIWAN_INTRADAY_INTERVALS:
        raise ValueError("Taiwan index refresh requires an intraday interval")
    scope, target_date, _ = taiwan_requested_bar_scope(trade_date, requested_at=now)
    if scope.value != "current_session":
        raise ValueError("TW_INDEX_INTRADAY_HISTORY_REFRESH_UNAVAILABLE")
    acquisition = refresh_taiwan_current_index_operation(
        db,
        index_id=index_id,
        requested_at=now,
        policy=policy,
    )
    batch = materialize_index_minute_candidates(
        db,
        index_id=index_id,
        trade_date=target_date,
        as_of=now,
    )
    if batch.candidates:
        TaiwanBarMaterializationTransaction(db).persist_materialized_bars(
            batch.candidates
        )
    series = read_taiwan_index_intraday_bars(
        db,
        index_id=index_id,
        interval=interval,
        trade_date=target_date,
        requested_at=now,
    )
    limitations = [*series.limitations, *batch.limitations]
    if acquisition.acquisition.status.value not in {"completed", "not_attempted"}:
        limitations.append("TW_INDEX_INTRADAY_ACQUISITION_INCOMPLETE")
    if acquisition.persistence.attempted and not acquisition.persistence.committed:
        limitations.append("TW_INDEX_INTRADAY_PERSISTENCE_INCOMPLETE")
    return series.model_copy(update={"limitations": tuple(dict.fromkeys(limitations))})


__all__ = [
    "TaiwanRegisteredStockUniverseReader",
    "build_current_market_executors",
    "refresh_taiwan_current_breadth_operation",
    "refresh_taiwan_current_index_operation",
    "refresh_taiwan_index_intraday_bars_operation",
]
