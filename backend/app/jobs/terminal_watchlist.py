"""Synchronous, bounded fan-out of completed daily signals for one display.

Only the application owns the watchlist, context and final ordering. Each
worker imports the exporting reader's PostgreSQL snapshot before its first
query. No new job, process pool, data acquisition or cross-request signal cache.
"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import re
from threading import BoundedSemaphore

from sqlalchemy.exc import SQLAlchemyError

from app.jobs.postgres_readers import snapshot_session
from app.jobs.terminal_market_readers import borrow_display_reader, eligible_display_session

_ranking_slot = BoundedSemaphore(1)
_SNAPSHOT_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{8}-[0-9]{1,10}")


class _SnapshotUnavailable(Exception):
    """The optional read-only export is not supported on this connection."""


def _export(db):
    try:
        token = db.connection().exec_driver_sql("SELECT pg_export_snapshot()").scalar_one()
    except SQLAlchemyError as exc:
        raise _SnapshotUnavailable from exc
    if not isinstance(token, str) or not _SNAPSHOT_ID.fullmatch(token):
        raise _SnapshotUnavailable
    return token


def _read_slices(ids, width, read, *, local=None):
    """Borrow at most two idle readers. The exporting Session stays on its thread.

    Each caller claims a bounded slice. A busy/failed worker returns what it
    finished and the owner can identify missing rows by their original keys.
    """
    pending = deque(ids)

    def borrow():
        results = {}
        while True:
            chunk = []
            for _ in range(width):
                try:
                    chunk.append(pending.pop())
                except IndexError:
                    break
            if not chunk:
                return results
            values = read(tuple(reversed(chunk)))
            if not isinstance(values, dict) or set(values) != set(chunk):
                return results
            results.update(values)

    prepared = {}
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="watchlist-read") as callers:
        borrowed = [callers.submit(borrow) for _ in range(2)]
        # Never reserve a whole batch for the potentially busy HTTP process.
        # TW can contribute one signal at a time, US has a single batch fallback.
        while local is not None:
            try:
                item = pending.popleft()
            except IndexError:
                break
            prepared[item] = local(item)
        for task in borrowed:
            prepared.update(task.result())
    return prepared


def _calculate(db, ids, limit, parameters, cutoff):
    from app.market.signal_service import calculate_latest_stock_signals

    return {
        stock_id: calculate_latest_stock_signals(
            db, stock_id, limit=limit, parameters=parameters, requested_at=cutoff,
        )
        for stock_id in ids
    }


def _signal_slice(publication, snapshot_id, ids, limit, parameters, cutoff, external):
    from app.market.price_map_snapshot_repository import read_price_map_external_revision

    if not _SNAPSHOT_ID.fullmatch(snapshot_id) or not 1 <= len(ids) <= 3:
        return None
    with snapshot_session(publication) as db:
        # Only a server-generated, validated snapshot identifier. SET
        # TRANSACTION SNAPSHOT does not accept a bound parameter.
        db.connection().exec_driver_sql(f"SET TRANSACTION SNAPSHOT '{snapshot_id}'")
        if read_price_map_external_revision() != external:
            return None
        return _calculate(db, ids, limit, parameters, cutoff)


def _prepare(db, ids, *, limit, **overrides):
    from app.market.price_map_snapshot_repository import read_price_map_external_revision
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.trading_calendar import TAIWAN_TZ

    if not 6 <= len(ids) <= 120 or not 20 <= limit <= 500:
        return {}
    try:
        parameters = get_technical_analysis_parameters(**overrides)
    except ValueError:
        # The normal owner reports invalid analysis parameters per stock.
        return {}
    snapshot_id = _export(db)
    cutoff = datetime.now(TAIWAN_TZ)
    external = read_price_map_external_revision()

    def borrow(chunk):
        values = borrow_display_reader(_signal_slice, snapshot_id, chunk, limit, parameters, cutoff, external)
        if isinstance(values, dict) and all(
            isinstance(values.get(s), dict) and values[s].get("stock_id") == s for s in chunk
        ):
            return values
        return None

    def local(stock_id):
        try:
            return _calculate(db, (stock_id,), limit, parameters, cutoff)[stock_id]
        except Exception as exc:
            # Preserve the ranking owner's per-row failure semantics. Do not
            # retry a failed calculation or let it erase successful siblings.
            return exc

    prepared = _read_slices(ids, 3, borrow, local=local)
    for stock_id in ids:
        if stock_id not in prepared:
            prepared[stock_id] = local(stock_id)
    return prepared if read_price_map_external_revision() == external else {}


def read_terminal_ranking(db, **options):
    from app.config import settings
    from app.watchlists.ranking_service import get_watchlist_group_latest_ranking

    if (options["use_intraday"] or options["rank_by"].lower() == "watchlist"
            or not eligible_display_session(db) or not _ranking_slot.acquire(blocking=False)):
        return get_watchlist_group_latest_ranking(db, **options, terminal_view=True)
    try:
        with snapshot_session(settings.postgres_publication_id) as view:
            return get_watchlist_group_latest_ranking(
                view, **options, terminal_view=True,
                signal_reader=lambda ids, **params: _prepare(view, ids, **params),
            )
    except _SnapshotUnavailable:
        return get_watchlist_group_latest_ranking(db, **options, terminal_view=True)
    finally:
        _ranking_slot.release()


def _radar_slice(publication, snapshot_id, dates, limit, cutoff, revision):
    from app.market.exchange_calendar_cache import exchange_calendar_semantic_revision
    from app.us_market.watchlist_operations import _read_us_watchlist_resolved_daily_batch

    if not _SNAPSHOT_ID.fullmatch(snapshot_id) or not 1 <= len(dates) <= 10 or not 20 <= limit <= 500:
        return None
    with snapshot_session(publication) as db:
        db.connection().exec_driver_sql(f"SET TRANSACTION SNAPSHOT '{snapshot_id}'")
        if exchange_calendar_semantic_revision("us") != revision:
            return None
        return _read_us_watchlist_resolved_daily_batch(
            db, symbols=list(dates), bars=limit, now=cutoff, radar_volume_dates=dates,
        )


def _radar_history(*, db, symbols, bars, now, radar_volume_dates):
    from app.market.exchange_calendar_cache import exchange_calendar_semantic_revision
    from app.us_market.watchlist_operations import _read_us_watchlist_resolved_daily_batch

    def local(members):
        return _read_us_watchlist_resolved_daily_batch(
            db, symbols=members, bars=bars, now=now,
            radar_volume_dates={s: radar_volume_dates[s] for s in members},
        )

    if not 6 <= len(symbols) <= 500 or not 20 <= bars <= 500:
        return local(symbols)
    token = _export(db)
    revision = exchange_calendar_semantic_revision("us")

    def borrow(chunk):
        dates = {s: radar_volume_dates[s] for s in chunk}
        batch = borrow_display_reader(_radar_slice, token, dates, bars, now, revision)
        if isinstance(batch, dict) and all(
            isinstance(row, dict) and isinstance(row.get("bars"), list) and len(row["bars"]) <= bars
            for row in batch.values()
        ):
            return batch
        return None

    values = _read_slices(symbols, min(10, (len(symbols) + 1) // 2), borrow)
    remaining = [s for s in symbols if s not in values]
    if remaining:
        values.update(local(remaining))
    if exchange_calendar_semantic_revision("us") != revision:
        raise _SnapshotUnavailable
    return {s: values[s] for s in symbols}


def read_terminal_us_radar(db, **options):
    from app.config import settings
    from app.us_market.watchlist_operations import get_us_watchlist_technical_radar

    if options["use_intraday"] or not eligible_display_session(db) or not _ranking_slot.acquire(blocking=False):
        return get_us_watchlist_technical_radar(db, **options)
    try:
        with snapshot_session(settings.postgres_publication_id) as view:
            return get_us_watchlist_technical_radar(
                view, **options, history_reader=_radar_history, evaluated_at=datetime.now(timezone.utc),
            )
    except _SnapshotUnavailable:
        return get_us_watchlist_technical_radar(db, **options)
    finally:
        _ranking_slot.release()
