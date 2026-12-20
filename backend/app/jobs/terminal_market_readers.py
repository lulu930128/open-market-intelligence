"""Borrow idle, release-bound PG readers for foreground display GETs.

No market result cache here. The HTTP caller waits for its own read and the
existing market owners still build the quote, chart or indices. No account,
lease, provider operation, mutable session or query supplied by a client can
be dispatched to a worker.
"""
from threading import BoundedSemaphore

from app.jobs.postgres_readers import admitted_release, research_readers, snapshot_session

_display_slots = BoundedSemaphore(2)


def eligible_display_session(db):
    from app.db.session import engine

    return (admitted_release() is not None and engine.dialect.name == "postgresql"
            and db.get_bind() is engine and not db.in_transaction()
            and not (db.info.get("archive_read") or db.new or db.dirty or db.deleted))


def borrow_display_reader(operation, *args):
    if not _display_slots.acquire(blocking=False):
        return None
    try:
        return research_readers.try_idle_read(operation, *args)
    finally:
        _display_slots.release()


def _display_read(db, operation, *args):
    return borrow_display_reader(operation, *args) if eligible_display_session(db) else None


def _quote_snapshot(publication, symbol):
    from app.market.quote_depth import get_taiwan_stock_quote_depth

    with snapshot_session(publication) as db:
        return get_taiwan_stock_quote_depth(db=db, stock_id=symbol, refresh=False)


def try_terminal_quote(db, stock_id):
    value = _display_read(db, _quote_snapshot, stock_id)
    if isinstance(value, dict) and value.get("stock_id") == stock_id and value.get("read_policy") == "cache_only":
        return value
    return None


def _us_snapshot(publication, symbol, evaluated_at):
    from app.us_market.market_truth import read_us_market_truth_snapshot

    with snapshot_session(publication) as db:
        return read_us_market_truth_snapshot(db, symbol=symbol, evaluated_at=evaluated_at)


def _matches_us_truth(value, symbol, evaluated_at):
    from app.us_market.market_truth_contracts import USMarketTruthSnapshot

    return (isinstance(value, USMarketTruthSnapshot)
            and value.instrument.market == "US" and value.instrument.symbol == symbol
            and value.evaluated_at == evaluated_at)


def try_terminal_us_quote(db, symbol, evaluated_at):
    value = _display_read(db, _us_snapshot, symbol, evaluated_at)
    return value if _matches_us_truth(value, symbol, evaluated_at) else None


def _us_index_components(publication, evaluated_at):
    from app.us_market.market_indices import read_us_index_components

    with snapshot_session(publication) as db:
        return read_us_index_components(db, evaluated_at=evaluated_at)


def try_terminal_us_indices(db, evaluated_at):
    from app.us_market.market_indices import US_MARKET_INDEX_SYMBOLS

    values = _display_read(db, _us_index_components, evaluated_at)
    if (isinstance(values, tuple) and len(values) == len(US_MARKET_INDEX_SYMBOLS)
            and all(_matches_us_truth(value, symbol, evaluated_at)
                    for value, symbol in zip(values, US_MARKET_INDEX_SYMBOLS))):
        return values
    return None


def _tw_indices_snapshot(publication, requested_at):
    from app.market.indices import get_market_index_summary

    with snapshot_session(publication) as db:
        return get_market_index_summary(db, requested_at=requested_at, indices_only=True)


def try_terminal_tw_indices(db, requested_at):
    from app.market.indices import INDEX_CONFIGS

    value = _display_read(db, _tw_indices_snapshot, requested_at)
    if (isinstance(value, dict) and value.get("as_of") == requested_at
            and value.get("acquisition_policy") == "cache_only"
            and isinstance(value.get("indices"), list)
            and len(value["indices"]) == len(INDEX_CONFIGS)
            and all(isinstance(item, dict) and item.get("index_id") == config["index_id"]
                    for item, config in zip(value["indices"], INDEX_CONFIGS))):
        return value
    return None


def _chart_snapshot(publication, symbol, interval, limit, include_partial, parameters):
    from app.market.tw_chart_service import TaiwanChartService

    with snapshot_session(publication) as db:
        return TaiwanChartService(db).read(
            instrument_id=symbol, interval=interval, limit=limit, include_partial=include_partial,
            parameters=parameters, terminal_view=True,
        )


def try_terminal_chart(db, *, instrument_id, interval, limit, include_partial, parameters):
    from app.market.tw_chart_service import TaiwanChartBundleRead

    if interval not in {"1d", "1w", "1mo"} or not 1 <= limit <= 500:
        return None
    value = _display_read(db, _chart_snapshot, instrument_id, interval, limit, include_partial, parameters)
    if (isinstance(value, TaiwanChartBundleRead)
            and value.bars.instrument.symbol == instrument_id
            and value.bars.requested_interval == interval
            and value.series_revision == value.bars.identity.series_revision == value.technical.bar_series_revision
            and value.technical.parameter_contract.get("parameter_revision") == parameters.revision):
        return value
    return None
