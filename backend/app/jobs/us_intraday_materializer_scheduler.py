"""Scheduler registration for feature-off US Quote／Intraday materialization."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as wall_time, timedelta, timezone
from itertools import groupby
import logging
import math
import re
import time
from threading import Lock, Thread, current_thread
from typing import Any, Callable

from app.config import settings
from app.db.session import SessionLocal
from app.db.models import PortfolioHolding, USWatchlistItem
from app.us_market.intraday_maintenance import prune_expired_us_quote_snapshots
from app.us_market.source_health import snapshot_us_source_health
from app.us_market.intraday_materializer import (
    US_RECURRING_MATERIALIZER_PROFILE,
    materialize_us_intraday_capability,
    reconcile_us_intraday_session,
    resolve_us_eod_universe,
    read_us_eod_job_snapshot,
)
from app.us_market.active_equity_targets import active_us_equity_viewer_symbols
from app.us_market.trading_calendar import US_MARKET_TIMEZONE
from app.us_market.historical_intraday import completed_intraday_window
from app.us_market.symbols import US_INDEX_SYMBOLS, normalize_us_symbol
from app.us_market.session_policy import us_session_for_timestamp
from app.us_market.trading_calendar import is_us_trading_day
from app.market_data.contracts import MarketSession


logger = logging.getLogger(__name__)
_SCHEDULED_US_ACTIVE_LANE_LOCK = Lock()
_SCHEDULED_US_CANARY_LANE_LOCK = Lock()
_SCHEDULED_US_INDEX_LANE_LOCK = Lock()
_INDEX_BATCH_STATE_LOCK = Lock()
_INDEX_BATCH_OFFSETS = {"quote.snapshot": 0, "intraday.bars": 0}
_READ_MODEL_PUBLISH_LOCK = Lock()
_READ_MODEL_PUBLISH_MAX_IN_FLIGHT = 4
_READ_MODEL_PUBLISH_CLOSED = False
_READ_MODEL_PUBLISH_PAUSE = None
_READ_MODEL_PUBLISH_COMPLETED = 0
_READ_MODEL_PUBLISH_FAILURES = 0
_READ_MODEL_PUBLISH_SKIPPED = 0
_READ_MODEL_PUBLISH_LAST_EXIT_AT: float | None = None


@dataclass
class _ReadModelPublishTask:
    thread: Thread | None = None
    session: Any = None
    session_closed: bool = False
    finished: bool = False
    failed: bool = False
    ownership_failed: bool = False
    skipped: bool = False


_READ_MODEL_PUBLISH_TASKS: dict[str, _ReadModelPublishTask] = {}


@dataclass(frozen=True)
class PublisherDrainResult:
    state: str
    admission_closed: bool
    retained_symbols: tuple[str, ...]
    unclosed_sessions: tuple[str, ...]
    unknown_symbols: tuple[str, ...]
    completed: int
    failures: int  # Outcome telemetry; closed/finished failures do not block quiescence.
    skipped: int
    ownership_failures: int = 0
    last_exit_observed_at: float | None = None

    @property
    def drained(self) -> bool:
        return (self.state == "drained" and self.admission_closed
                and not self.retained_symbols and not self.ownership_failures
                and not self.unclosed_sessions and not self.unknown_symbols)


def require_intraday_publisher_admission() -> None:
    with _READ_MODEL_PUBLISH_LOCK:
        if _READ_MODEL_PUBLISH_CLOSED:
            raise RuntimeError("Publisher drain is terminal; new process lifecycle required")


def begin_intraday_publisher_drain() -> None:
    global _READ_MODEL_PUBLISH_CLOSED
    with _READ_MODEL_PUBLISH_LOCK:
        _READ_MODEL_PUBLISH_CLOSED = True


def pause_publishers_if_idle():
    global _READ_MODEL_PUBLISH_PAUSE
    with _READ_MODEL_PUBLISH_LOCK:
        if _READ_MODEL_PUBLISH_CLOSED or _READ_MODEL_PUBLISH_PAUSE is not None:
            raise RuntimeError("Publisher quiescence unavailable")
        _reap_intraday_publishers_locked()
        if _READ_MODEL_PUBLISH_TASKS:
            return None
        _READ_MODEL_PUBLISH_PAUSE = object()
        return _READ_MODEL_PUBLISH_PAUSE


def resume_publishers(lease):
    global _READ_MODEL_PUBLISH_PAUSE
    with _READ_MODEL_PUBLISH_LOCK:
        if lease is not _READ_MODEL_PUBLISH_PAUSE or _READ_MODEL_PUBLISH_CLOSED:
            raise RuntimeError("Invalid publisher quiescence lease")
        _READ_MODEL_PUBLISH_PAUSE = None


def _reap_intraday_publishers_locked() -> None:
    global _READ_MODEL_PUBLISH_COMPLETED, _READ_MODEL_PUBLISH_FAILURES, _READ_MODEL_PUBLISH_SKIPPED
    global _READ_MODEL_PUBLISH_LAST_EXIT_AT
    for symbol, task in tuple(_READ_MODEL_PUBLISH_TASKS.items()):
        # A worker's finally is not thread exit. Never drop a live/unknown owner
        # or a Session whose close failed, even if its thread has exited.
        if (task.thread is None or task.thread.ident is None or task.thread.is_alive()
                or not task.finished or (task.session is not None and not task.session_closed)):
            continue
        task.thread.join(timeout=0)
        _READ_MODEL_PUBLISH_LAST_EXIT_AT = time.monotonic()
        _READ_MODEL_PUBLISH_COMPLETED += 1
        _READ_MODEL_PUBLISH_FAILURES += int(task.failed)
        _READ_MODEL_PUBLISH_SKIPPED += int(task.skipped)
        del _READ_MODEL_PUBLISH_TASKS[symbol]


def intraday_publisher_drain_status() -> PublisherDrainResult:
    with _READ_MODEL_PUBLISH_LOCK:
        _reap_intraday_publishers_locked()
        retained = tuple(sorted(_READ_MODEL_PUBLISH_TASKS))
        unclosed = tuple(sorted(symbol for symbol, task in _READ_MODEL_PUBLISH_TASKS.items()
                                if task.session is not None and not task.session_closed))
        unknown = tuple(sorted(symbol for symbol, task in _READ_MODEL_PUBLISH_TASKS.items()
                               if not task.finished and (task.thread is None or not task.thread.is_alive())
                               and not task.failed))
        failures = _READ_MODEL_PUBLISH_FAILURES + sum(task.failed for task in _READ_MODEL_PUBLISH_TASKS.values())
        ownership_failures = sum(task.ownership_failed for task in _READ_MODEL_PUBLISH_TASKS.values())
        state = ("error" if ownership_failures else "unknown" if unknown else "waiting" if retained
                 else "drained" if _READ_MODEL_PUBLISH_CLOSED else "open")
        return PublisherDrainResult(state, _READ_MODEL_PUBLISH_CLOSED, retained, unclosed, unknown,
                                    _READ_MODEL_PUBLISH_COMPLETED, failures, _READ_MODEL_PUBLISH_SKIPPED,
                                    ownership_failures, _READ_MODEL_PUBLISH_LAST_EXIT_AT)


async def drain_intraday_publishers(*, deadline: float) -> PublisherDrainResult:
    if not math.isfinite(deadline):
        raise ValueError("Publisher drain deadline must be finite")
    begin_intraday_publisher_drain()
    while True:
        result = intraday_publisher_drain_status()
        if not result.retained_symbols:
            if result.last_exit_observed_at is not None and result.last_exit_observed_at > deadline:
                return replace(result, state="timeout")
            return result
        with _READ_MODEL_PUBLISH_LOCK:
            all_exited = all(task.thread is None or not task.thread.is_alive()
                             for task in _READ_MODEL_PUBLISH_TASKS.values())
        if all_exited:
            # A thread may exit between the first status and this observation.
            # Reap that proven completion before classifying an orphan.
            result = intraday_publisher_drain_status()
            if result.retained_symbols:
                return result  # Waiting cannot repair failed/unknown ownership.
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return replace(result, state="timeout" if result.state == "waiting" else result.state)
        # Poll actual Thread completion, with a nonblocking join above; no
        # executor/helper thread or cancellable wrapper stands in for its exit.
        await asyncio.sleep(min(0.01, remaining))

# One opt-in equity budget, including canary, across both recurring capabilities.
# This is scheduler state, not another producer, queue, or durable repair ledger.
_EQUITY_SELECTION_LOCK = Lock()
_EQUITY_WINDOW_SECONDS = 60
_BACKGROUND_TURNS = ("portfolio", "portfolio", "watchlist", "canary")


@dataclass
class _EquityRotation:
    cursors: dict[str, int] = field(default_factory=dict)
    background_turn: int = 0
    single_slot_turn: int = 0
    symbols: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    canary_symbols: tuple[str, ...] = ()
    capacity: int = 0
    consumed: set[str] = field(default_factory=set)
    reservations: int = 0
    # Restart cannot immediately refill quota from a previous process.
    not_before: float = field(
        default_factory=lambda: time.monotonic() + _EQUITY_WINDOW_SECONDS
    )
    counts: dict[str, int] = field(default_factory=dict)
    service_bounds: dict[str, int] = field(default_factory=dict)
    unique_eligible_count: int = 0
    seconds_per_symbol: dict[str, float] = field(default_factory=dict)


_EQUITY_ROTATION = _EquityRotation()


@dataclass
class _ReleasedMinuteWindows:
    day: date | None = None
    tail: datetime | None = None
    history_end: datetime | None = None
    symbols: set[str] = field(default_factory=set)
    committed: dict[str, int] | None = None
    market_end: datetime | None = None
    market_cursor: int = 0
    market_window: tuple[datetime, datetime] | None = None
    market_history_end: datetime | None = None
    market_history_due: bool = False
    market_members: tuple[str, ...] = ()
    market_directory_ids: tuple[int, ...] = ()
    market_listing_status: str | None = None
    market_activity: dict[MarketSession, tuple[int, int]] = field(default_factory=dict)


_RELEASED_MINUTES = _ReleasedMinuteWindows()
_RELEASED_WINDOW_LOCK = Lock()
_RELEASED_WINDOW_SUMMARY: dict[str, Any] = {}


def released_minute_runtime_summary() -> dict[str, Any]:
    with _RELEASED_WINDOW_LOCK:
        return deepcopy(_RELEASED_WINDOW_SUMMARY)


def _collect_released_equity_minutes(now, symbols, state, *, market_deadline=None, trade_day=None):
    from app.us_market.intraday_platform import USIntradayMarketPlatform
    from app.us_market.history_platform import committed_minute_windows
    from app.us_market.providers.alpaca import ALPACA_BAR_PAGE_SIZE
    from app.us_market.trading_calendar import us_post_market_close_time

    day = trade_day or now.astimezone(US_MARKET_TIMEZONE).date()
    opening = datetime.combine(day, wall_time(4), US_MARKET_TIMEZONE)
    closing = datetime.combine(day, us_post_market_close_time(day), US_MARKET_TIMEZONE)
    released = min(closing, (now - timedelta(minutes=15)).replace(second=0, microsecond=0))
    if not symbols or released <= opening:
        return []
    if state.day != day:
        state.day, state.tail, state.history_end = day, None, None
        state.symbols.clear()
        state.committed = None
        state.market_end = state.market_window = state.market_history_end = None
        state.market_cursor = 0
        state.market_history_due = False
        state.market_members = state.market_directory_ids = ()
        state.market_listing_status = None
        state.market_activity.clear()
    results = []
    with SessionLocal() as db:
        platform = USIntradayMarketPlatform(db)
        if state.committed is None:
            state.committed = committed_minute_windows(db, opening=opening, cutoff=now)
            with _RELEASED_WINDOW_LOCK:
                _RELEASED_WINDOW_SUMMARY.clear()
                _RELEASED_WINDOW_SUMMARY.update(trade_date=day.isoformat(),
                    restored_symbol_minutes=sum(mask.bit_count() for mask in state.committed.values()))

        def commit_window(kind, members, start, stop):
            window = platform.refresh_released_minutes(symbols=members, start=start, stop=stop, now=now)
            results.append(window)
            if kind == "market_window" and "bars" in window:
                phase = us_session_for_timestamp(start)
                observations, slots = state.market_activity.get(phase, (0, 0))
                state.market_activity[phase] = (
                    observations + window["bars"],
                    slots + window["eligible"] * ((stop - start) // timedelta(minutes=1)),
                )
            raw_ids = window["raw_result_ids"]
            with _RELEASED_WINDOW_LOCK:
                if _RELEASED_WINDOW_SUMMARY.get("trade_date") != day.isoformat():
                    _RELEASED_WINDOW_SUMMARY.clear()
                _RELEASED_WINDOW_SUMMARY.update(trade_date=day.isoformat(), observed_at=now.isoformat())
                _RELEASED_WINDOW_SUMMARY[kind] = {
                    **{key: value for key, value in window.items() if key not in {"raw_result_ids", "excluded"}},
                    "excluded_count": len(window["excluded"]), "receipt_count": len(raw_ids),
                    "first_raw_result_id": raw_ids[0] if raw_ids else None,
                    "last_raw_result_id": raw_ids[-1] if raw_ids else None,
                }
            return set(members).difference(window["excluded"])

        def collect(kind, members, start, stop):
            one_minute = timedelta(minutes=1)
            slots = range((start - opening) // one_minute, (stop - opening) // one_minute)
            wanted = frozenset(members)
            for missing, group in groupby(slots, lambda slot: frozenset(
                    s for s in wanted if not state.committed.get(s, 0) & (1 << slot))):
                minutes = list(group)
                if missing:
                    admitted = commit_window(kind, sorted(missing), opening + minutes[0] * one_minute,
                                             opening + (minutes[-1] + 1) * one_minute)
                    mask = ((1 << len(minutes)) - 1) << minutes[0]
                    for symbol in admitted:
                        state.committed[symbol] = state.committed.get(symbol, 0) | mask

        tail = state.tail or max(opening, released - timedelta(minutes=1))
        if tail < released:
            collect("latest_released_window", symbols, tail, released)
            if state.history_end is None:
                state.history_end = tail
            state.tail = released
        added = set(symbols) - state.symbols
        if state.symbols and added and tail > opening:
            collect("added_symbols_window", sorted(added), opening, tail)
        state.symbols = set(symbols)
        # Backfill the current session concurrently with demand over successive
        # visits. One provider page of dense symbols leaves the next live tail due.
        while state.history_end is not None and state.history_end > opening:
            span = timedelta(minutes=max(1, ALPACA_BAR_PAGE_SIZE // len(symbols)))
            start = max(opening, state.history_end - span)
            completed = len(results)
            collect("history_window", symbols, start, state.history_end)
            state.history_end = start
            if len(results) > completed:
                break
        while market_deadline is not None and time.monotonic() < market_deadline:
            if not _collect_market_windows(db, day, opening, released, state, collect, market_deadline):
                break
    return results


def _collect_market_windows(db, day, opening, released, state, collect, deadline):
    from app.us_market.catalog_store import directory_receipts, eod_listing_universe
    from app.us_market.history_acquisition import daily_symbol_batches
    from app.us_market.providers.alpaca import ALPACA_BAR_PAGE_SIZE
    from app.us_market.market_data.descriptors import ALPACA_BATCH_MINUTE_DESCRIPTOR
    from app.us_market.trading_calendar import us_post_market_close_time, us_session_close_time

    directory_ids = tuple(row.id for row in directory_receipts(db, day))
    if not state.market_members or state.market_directory_ids != directory_ids:
        rows, listing = eod_listing_universe(db, day)
        state.market_members = tuple(row.symbol for row in rows)
        state.market_directory_ids = directory_ids
        state.market_listing_status = listing.get("status")
        state.market_cursor = 0
    if not state.market_members:
        return
    minute = timedelta(minutes=1)
    regular_open = datetime.combine(day, wall_time(9, 30), US_MARKET_TIMEZONE)
    regular_close = datetime.combine(day, us_session_close_time(day), US_MARKET_TIMEZONE)
    extended_close = datetime.combine(day, us_post_market_close_time(day), US_MARKET_TIMEZONE)
    groups = list(daily_symbol_batches(state.market_members, day=day,
        max_symbols=ALPACA_BATCH_MINUTE_DESCRIPTOR.max_symbols_per_call,
        minute_window=(opening, released - timedelta(microseconds=1))))
    if state.market_window is None:
        if state.market_end is None:
            state.market_end = state.market_history_end = released - minute
        backward = state.market_history_end > opening and (state.market_history_due or state.market_end >= released)
        if not backward and state.market_end >= released:
            return
        reference = state.market_history_end - minute if backward else state.market_end
        phase = us_session_for_timestamp(reference)
        observed, slots = state.market_activity.get(phase, (1, 1))
        page_minutes = max(1, ALPACA_BAR_PAGE_SIZE * max(slots, 1) // (max(observed, 1) * max(map(len, groups))))
        span = min(page_minutes, (released - opening) // minute) * minute
        boundaries = sorted({opening, released, regular_open, regular_close})
        if backward:
            phase_start = max(t for t in boundaries if t <= reference)
            state.market_window = max(phase_start, state.market_history_end - span), state.market_history_end
        else:
            phase_stop = min(t for t in boundaries if t > reference)
            state.market_window = state.market_end, min(phase_stop, state.market_end + span)
    start, stop = state.market_window
    while state.market_cursor < len(groups) and time.monotonic() < deadline:
        collect("market_window", groups[state.market_cursor], start, stop)
        state.market_cursor += 1
    complete = state.market_cursor == len(groups)
    sessions = {}
    for name, first, last in (("pre_market", opening, regular_open), ("regular", regular_open, regular_close),
                              ("after_hours", regular_close, extended_close)):
        elapsed = max(0, (min(released, last) - first) // minute)
        mask = ((1 << elapsed) - 1) << ((first - opening) // minute)
        counts = [(state.committed.get(s, 0) & mask).bit_count() for s in state.market_members]
        queried = sum(counts)
        sessions[name] = {"released_minutes": elapsed, "unreleased_minutes": (last - first) // minute - elapsed,
                          "queried_symbol_minutes": queried,
                          "unqueried_released_symbol_minutes": elapsed * len(counts) - queried,
                          "symbols_with_all_released_minutes_queried": counts.count(elapsed) if elapsed else 0}
    full_day = (state.market_listing_status == "source_dated" and released >= extended_close
                and all(s["unqueried_released_symbol_minutes"] == 0 for s in sessions.values()))
    with _RELEASED_WINDOW_LOCK:
        _RELEASED_WINDOW_SUMMARY["ordinary_stock_universe"] = {
            "eligible_symbols": len(state.market_members), "directory_raw_ids": list(directory_ids),
            "start": start.isoformat(), "end_exclusive": stop.isoformat(), "processed_groups": state.market_cursor,
            "total_groups": len(groups), "window_processed": complete,
            "listing_status": state.market_listing_status, "released_through_exclusive": released.isoformat(),
            "coverage_basis": "complete_sip_response_pages", "sessions": sessions,
            "claimed_full_session_coverage": full_day,
        }
    if complete:
        if start == state.market_end:
            state.market_end = stop
            state.market_history_due = True
        else:
            state.market_history_end = start
            state.market_history_due = False
        state.market_window, state.market_cursor = None, 0
    return complete


def _equity_source_symbols(*, now: datetime) -> dict[str, tuple[str, ...]]:
    """Read eligible account intent; never persist or acquire market data."""
    raw = {"active_viewer": sorted(active_us_equity_viewer_symbols(now=now))}
    explicit = settings.scheduler_us_active_equity_materializer_symbols
    if explicit.strip():
        raw["explicit"] = explicit.split(",")
    raw.update({"portfolio": [], "watchlist": [], "canary": []})
    db = SessionLocal()
    try:
        raw["portfolio"] = [
            row.symbol for row in db.query(PortfolioHolding).filter(
                PortfolioHolding.market == "US",
                PortfolioHolding.is_active.is_(True),
                PortfolioHolding.quantity != 0,
            ).order_by(PortfolioHolding.id.asc()).all()
            if row.quantity is not None and math.isfinite(row.quantity)
        ]
        raw["watchlist"] = [
            row.symbol for row in db.query(USWatchlistItem).filter(
                USWatchlistItem.enabled.is_(True),
            ).order_by(USWatchlistItem.priority.asc(), USWatchlistItem.id.asc()).all()
        ]
    finally:
        db.close()
    raw["canary"] = settings.scheduler_us_intraday_materializer_symbols.split(",")
    seen: set[str] = set()
    sources: dict[str, tuple[str, ...]] = {}
    for source, values in raw.items():
        accepted = []
        for value in values:
            token = str(value or "").strip().upper()
            # Reject malformed tokens before the permissive legacy normalizer
            # can turn e.g. 'AAPL garbage' into a different acquisition intent.
            if re.fullmatch(r"[A-Z0-9][A-Z0-9.$-]{0,31}", token) is None:
                continue
            symbol = normalize_us_symbol(token)
            if symbol in US_INDEX_SYMBOLS or symbol in accepted:
                continue
            if source != "canary" and symbol in seen:
                continue
            seen.add(symbol)
            accepted.append(symbol)
        sources[source] = tuple(accepted)
    return sources


def _select_equity_batch(
    state: _EquityRotation, sources: dict[str, tuple[str, ...]], capacity: int,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Viewer first, bounded background progress, round robin inside each tier."""
    if capacity <= 0:
        return (), ()
    # An explicit target must not wait for an entire watchlist traversal.
    # Keep the legacy sequence unchanged when the explicit tier is empty.
    background_turns = (("explicit",) + _BACKGROUND_TURNS
                        if sources.get("explicit") else _BACKGROUND_TURNS)
    selected: list[str] = []
    owners: list[str] = []

    def take(source: str) -> bool:
        values = sources[source]
        if not values:
            return False
        start = state.cursors.get(source, 0) % len(values)
        for offset in range(len(values)):
            symbol = values[(start + offset) % len(values)]
            if symbol not in selected:
                selected.append(symbol)
                owners.append(next(
                    owner for owner, candidates in sources.items() if symbol in candidates
                ))
                state.cursors[source] = (start + offset + 1) % len(values)
                return True
        return False

    has_background = any(sources[source] for source in set(background_turns))
    viewer_turn = capacity > 1 or not has_background or state.single_slot_turn % 2 == 0
    if viewer_turn:
        take("active_viewer")
    if capacity > 1 and not sources["active_viewer"]:
        # Keep configured probes independent of watchlist cardinality, even
        # with no open detail panel. The other slot still advances background.
        take("canary")
    if capacity == 1:
        state.single_slot_turn = (state.single_slot_turn + 1) % 2
    while len(selected) < capacity:
        added = False
        for _ in background_turns:
            source = background_turns[state.background_turn % len(background_turns)]
            state.background_turn = (state.background_turn + 1) % len(background_turns)
            if take(source):
                added = True
                break
        if not added and not take("active_viewer"):
            break
    return tuple(selected), tuple(owners)


def _rotation_call_budget(capability, count):
    prefix = "scheduler_us_active_equity_materializer" if capability == "quote.snapshot" else "scheduler_us_intraday_materializer"
    attempts = getattr(settings, prefix + "_max_provider_calls")
    budget = count * attempts
    if prefix + "_max_external_calls" in settings.model_fields_set:
        budget = min(budget, getattr(settings, prefix + "_max_external_calls"))
    return attempts, budget


def _collect_rotating_equities(capability: str, *, now: datetime | None) -> dict[str, Any]:
    """All opt-in equity job triggers share one reservation and producer owner."""
    requested_at = now or datetime.now(timezone.utc)
    if requested_at.tzinfo is None or requested_at.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    def skipped(reason: str) -> dict[str, Any]:
        return {"status": "skipped", "reason": reason, "results": [],
                "requested_count": 0, "refreshed_count": 0, "failed_count": 0,
                "external_call_count": 0, "reserved_external_call_count": 0,
                "duration_ms": 0, "lane_id": "equity_active"}

    if not is_us_trading_day(requested_at.astimezone(US_MARKET_TIMEZONE).date()) or us_session_for_timestamp(requested_at) not in {
        MarketSession.PRE_OPEN, MarketSession.CONTINUOUS,
        MarketSession.CLOSING_AUCTION, MarketSession.POST_CLOSE,
    }:
        return skipped("outside_us_intraday_acquisition_window")
    if not _EQUITY_SELECTION_LOCK.acquire(blocking=False):
        return skipped("materializer_run_in_flight")
    try:
        state = _EQUITY_ROTATION
        tick = time.monotonic()
        if _SCHEDULED_US_ACTIVE_LANE_LOCK.locked():
            return skipped("materializer_run_in_flight")
        if tick >= state.not_before and (not state.symbols or capability in state.consumed):
            sources = _equity_source_symbols(now=requested_at)
            demand = len({s for values in sources.values() for s in values})
            measured = sum(state.seconds_per_symbol.values())
            capacity = max(1, int(_EQUITY_WINDOW_SECONDS / measured)) if measured else max(
                1, len(set(sources.get("explicit", ())) | set(sources["portfolio"]) | set(sources["canary"])
                       | set(sources["active_viewer"])),
                *(getattr(settings, key) for key in settings.model_fields_set if key in {
                    "scheduler_us_active_equity_materializer_max_symbols", "scheduler_us_intraday_materializer_max_symbols"}))
            capacity = min(capacity, demand)
            for setting in ("scheduler_us_active_equity_materializer_max_symbols", "scheduler_us_intraday_materializer_max_symbols",
                            "scheduler_us_active_equity_materializer_max_external_calls", "scheduler_us_intraday_materializer_max_external_calls"):
                if setting in settings.model_fields_set:
                    capacity = min(capacity, getattr(settings, setting))
            state.symbols, state.sources = _select_equity_batch(state, sources, capacity)
            state.canary_symbols = tuple(
                symbol for symbol in state.symbols if symbol in sources["canary"]
            )
            state.capacity = capacity
            state.counts = {source: len(values) for source, values in sources.items()}
            state.unique_eligible_count = len({symbol for values in sources.values() for symbol in values})
            background_cycle = len(_BACKGROUND_TURNS) + bool(sources.get("explicit"))
            # Conservative admission bounds in successful selection windows,
            # not a wall-clock freshness promise or provider success SLA.
            factor = 2 if capacity == 1 and sources["active_viewer"] else 1
            state.service_bounds = {
                source: count * (
                    factor if source == "active_viewer"
                    or source == "canary" and capacity > 1 and not sources["active_viewer"]
                    else background_cycle * factor
                )
                for source, count in state.counts.items() if count and capacity > 0
            }
            state.consumed.clear()
            # Reserve both capabilities together at the fixed window boundary.
            # The second capability consumes its reservation, never extends it.
            state.reservations = sum(_rotation_call_budget(name, len(state.symbols))[1]
                                     for name in ("quote.snapshot", "intraday.bars"))
            state.not_before = tick + _EQUITY_WINDOW_SECONDS
        if not state.symbols:
            return skipped("equity_rotation_cooldown_or_empty")
        if capability in state.consumed:
            return skipped("equity_capability_already_reserved")
        provider_calls, reservation = _rotation_call_budget(capability, len(state.symbols))
        # Reserve before IO. Unknown errors/cache noops never refund quota.
        state.consumed.add(capability)
        selected_counts = {source: state.sources.count(source) for source in state.counts}
        selected_counts["canary"] = len(state.canary_symbols)
        selection = {
            "symbols": list(state.symbols), "sources": list(state.sources),
            "canary_probe_symbols": list(state.canary_symbols),
            "canary_role_may_overlap_primary_source": True,
            "eligible_counts": dict(state.counts),
            "count_semantics": "exclusive_priority_owner_except_overlapping_canary_role",
            "deferred_counts": {
                source: count - selected_counts[source]
                for source, count in state.counts.items()
            },
            "deferred_reason": "bounded_priority_round_robin_capacity",
            "window_seconds": _EQUITY_WINDOW_SECONDS,
            "capacity": state.capacity, "selected_count": len(state.symbols),
            "max_symbols": state.capacity,
            "max_external_call_reservations": state.reservations,
            "window_reserved_external_calls": state.reservations,
            "reserved_external_call_count": reservation,
            "budget_scope": "process_all_recurring_equity_jobs",
            "admission_bound_windows": dict(state.service_bounds),
            "admission_bound_basis": "stable_eligible_sources_successful_selection_windows",
            "nominal_admission_bound_seconds": {
                source: windows * _EQUITY_WINDOW_SECONDS
                for source, windows in state.service_bounds.items()
            },
            "unique_eligible_count": state.unique_eligible_count,
            "universe_sweep_capacity_floor_seconds": (
                math.ceil(state.unique_eligible_count / state.capacity) * _EQUITY_WINDOW_SECONDS
            ),
            "freshness_guaranteed": False,
            "service_limitations": [
                "scheduler_delays_locks_and_expired_viewer_leases_can_extend_admission",
                "admission_is_not_acquisition_success_or_fresh_provider_evidence",
                "quote_and_intraday_share_targets_but_keep_independent_results",
            ],
        }
        result = materialize_us_intraday_capability(
            capability,
            configured_symbols=",".join(state.symbols),
            max_symbols=len(state.symbols), max_provider_calls=provider_calls,
            max_external_calls=reservation, lane_id="equity_active",
            instrument_type="stock", universe_owner="scheduler_priority_round_robin",
            profile=replace(US_RECURRING_MATERIALIZER_PROFILE,
                            intraday_bars=settings.scheduler_us_intraday_materializer_bars),
            now=requested_at, run_lock=_SCHEDULED_US_ACTIVE_LANE_LOCK,
            selection_metadata=selection,
        )
        duration = result.get("duration_ms")
        if result.get("requested_count") and duration and result.get("external_call_count"):
            state.seconds_per_symbol[capability] = duration / (1000 * result["requested_count"])
        return result
    finally:
        _EQUITY_SELECTION_LOCK.release()


_EOD_DIAGNOSTICS_LOCK = Lock()
_EOD_LAST_DECISION: dict[str, Any] = {}
_EOD_DURABLE_SNAPSHOT: dict[str, Any] = {"snapshot_available": False, "reason": "not_loaded"}
_EOD_SCHEDULER: Any = None
_EOD_JOB_ID = "us_intraday_completed_session_reconciliation"


def us_eod_runtime_summary() -> dict[str, Any]:
    """Effective in-process configuration and bounded background snapshot; no IO."""
    universe = resolve_us_eod_universe(
        settings.scheduler_us_intraday_reconciliation_symbols,
    )
    with _EOD_DIAGNOSTICS_LOCK:
        decision = deepcopy(_EOD_LAST_DECISION)
        durable = deepcopy(_EOD_DURABLE_SNAPSHOT)
    if durable.get("effective_universe") is not None:
        universe = durable.pop("effective_universe")
    enabled = bool(settings.enable_us_intraday_reconciliation)
    lookup = getattr(_EOD_SCHEDULER, "get_job", None)
    registered = False if _EOD_SCHEDULER is None else lookup(_EOD_JOB_ID) is not None if callable(lookup) else None
    return {
        "contract_version": "omi.us.eod.runtime.v1", "enabled": enabled,
        "configuration_source": "effective_process_settings",
        "configuration_status": "disabled" if not enabled else "invalid_configuration" if not universe["scope_valid"] else "configured" if universe["symbols"] else "empty_scope",
        "symbols": universe["symbols"], "universe": universe,
        "scheduler_registered": registered,
        "max_symbols_per_run": universe["selected_count"],
        "configured_batch_size": settings.scheduler_us_intraday_reconciliation_max_symbols,
        "max_external_calls_per_run": settings.scheduler_us_intraday_reconciliation_max_external_calls,
        "max_attempts_per_target": None, "cooldown_seconds": 900,
        "history_calendar_days": None, "session_scopes": ["regular", "all"], "budget_scope": "durable_job_run",
        "diagnostic_source": "background_canonical_reread_and_job_run_snapshot",
        "snapshot_available": bool(decision), "last_decision": decision,
        "last_decision_in_process_only": True, "persisted_jobs_snapshot": durable,
        "coverage_is_live_read": False,
    }


def _record_eod_decision(result: dict[str, Any]) -> dict[str, Any]:
    with _EOD_DIAGNOSTICS_LOCK:
        _EOD_LAST_DECISION.clear()
        view = dict(result)
        if "results" in view:
            view["result_count"] = len(view["results"])
            view["results"] = view["results"][:20]
            view["results_truncated"] = len(view["results"]) < view["result_count"]
        _EOD_LAST_DECISION.update(deepcopy(view))
    return result


def _eod_configured_symbols(now):
    configured = settings.scheduler_us_intraday_reconciliation_symbols
    if settings.enable_us_dynamic_equity_materializer_universe:
        sources = _equity_source_symbols(now=now)
        configured = ",".join(dict.fromkeys([*configured.split(","),
            *(symbol for values in sources.values() for symbol in values)]))
    return configured


def _load_eod_durable_snapshot(*, now: datetime) -> None:
    configured = _eod_configured_symbols(now)
    snapshot = read_us_eod_job_snapshot(configured_symbols=configured, now=now, session_factory=SessionLocal)
    snapshot["effective_universe"] = resolve_us_eod_universe(configured)
    with _EOD_DIAGNOSTICS_LOCK:
        _EOD_DURABLE_SNAPSHOT.clear()
        _EOD_DURABLE_SNAPSHOT.update(snapshot)


def reconcile_us_completed_intraday_bars(
    *, now: datetime | None = None, should_pause: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Latest completed date plus bounded recoverable backlog, explicit scope only."""
    requested_at = now or datetime.now(timezone.utc)
    if not settings.enable_us_intraday_reconciliation:
        return _record_eod_decision({"status": "skipped", "reason": "disabled", "checked_at": requested_at.isoformat()})
    paused = False

    def pause_observed() -> bool:
        nonlocal paused
        paused = paused or (should_pause is not None and should_pause())
        return paused

    if pause_observed():
        return _record_eod_decision({"status": "skipped", "reason": "scheduler_pause", "checked_at": requested_at.isoformat()})
    configured = _eod_configured_symbols(requested_at)
    universe = resolve_us_eod_universe(configured)
    if not universe["scope_valid"]:
        return _record_eod_decision({"status": "blocked", "reason": "invalid_configuration", "universe": universe})
    local_day = requested_at.astimezone(US_MARKET_TIMEZONE).date()
    # Existing dated obligations remain recoverable after weekends, outages or
    # a process restart. New demand starts with the most recent completed sessions.
    from app.us_market.trading_calendar import previous_us_trading_day
    from app.us_market.intraday_materializer import pending_us_intraday_dates
    backlog = pending_us_intraday_dates(universe["symbols"], through=local_day, session_factory=SessionLocal)
    days = sorted({local_day, previous_us_trading_day(local_day, include_value=False), *backlog}, reverse=True)
    results = []
    reserved = 0
    limit = settings.scheduler_us_intraday_reconciliation_max_external_calls
    scopes_checked = []
    for day in days:
        if pause_observed():
            break
        if not is_us_trading_day(day):
            continue
        for scope in ("all", "regular"):
            if pause_observed():
                break
            try:
                completed_intraday_window(day, now=requested_at, session_scope=scope)
            except ValueError:
                continue
            targets = (universe["symbols"] if day >= previous_us_trading_day(local_day, include_value=False)
                       else backlog.get(day, ()))
            if not targets or (limit is not None and reserved >= limit):
                continue
            batch_size = settings.scheduler_us_intraday_reconciliation_max_symbols or len(targets)
            for offset in range(0, len(targets), batch_size):
                if pause_observed() or (limit is not None and reserved >= limit):
                    break
                batch = targets[offset:offset + batch_size]
                result = reconcile_us_intraday_session(
                    configured_symbols=",".join(batch), trade_date=day, session_scope=scope,
                    max_symbols=len(batch), max_external_calls=None if limit is None else limit - reserved,
                    now=requested_at, publish=_publish_intraday_consumer_read_models,
                    **({"should_pause": pause_observed} if should_pause is not None else {}),
                )
                reserved += result["reserved_external_call_count"]
                results.extend(result["results"])
            if pause_observed():
                break
            scopes_checked.append((day.isoformat(), scope))
    counts: dict[str, int] = {}
    for item in results:
        reason = item.get("reason", "unknown")
        counts[reason] = counts.get(reason, 0) + 1
    summary = {
        "checked_at": requested_at.isoformat(), "status": "success" if results and not paused and all(i.get("postcondition_satisfied") for i in results) else "partial" if results else "skipped",
        "reason": "scheduler_pause" if paused else "bounded_completed_session_audit" if days else "no_eligible_completed_session",
        "trade_dates": list(dict.fromkeys(day for day, _scope in scopes_checked)),
        "reserved_external_call_count": reserved, "results": results,
        "effective_symbol_count": len(universe["symbols"]),
        "universe_source": "configured_and_active_equity_demand" if settings.enable_us_dynamic_equity_materializer_universe else "configured",
        "job_run_count": len({i["job_id"] for i in results if i.get("job_id")}),
        "reason_counts": counts,
        "scopes_checked": scopes_checked,
        "succeeded_count": sum(bool(i.get("postcondition_satisfied")) for i in results),
        "failed_count": sum(not i.get("postcondition_satisfied") for i in results),
        "retention_policy": "resume_persisted_dates_with_provider_reach",
    }
    if paused:
        logger.info("US completed-session reconciliation yielded to the owned restart after %s symbols.", len(results))
    else:
        _load_eod_durable_snapshot(now=requested_at)
    return _record_eod_decision(summary)


def _rotating_index_batch(capability: str) -> tuple[str, int, int]:
    configured = list(
        dict.fromkeys(
            value.strip()
            for value in settings.scheduler_us_index_quote_symbols.split(",")
            if value.strip()
        )
    )[: settings.scheduler_us_index_quote_max_symbols]
    if not configured:
        return "", 0, 60
    batch_size = min(
        settings.scheduler_us_index_quote_batch_size
        if capability == "quote.snapshot"
        else settings.scheduler_us_index_intraday_batch_size,
        len(configured),
    )
    with _INDEX_BATCH_STATE_LOCK:
        start = _INDEX_BATCH_OFFSETS[capability] % len(configured)
        batch = [
            configured[(start + offset) % len(configured)]
            for offset in range(batch_size)
        ]
    cycle_count = (len(configured) + batch_size - 1) // batch_size
    full_cycle_seconds = (
        settings.scheduler_us_quote_materializer_interval_seconds
        if capability == "quote.snapshot"
        else settings.scheduler_us_index_intraday_materializer_interval_seconds
    )
    run_interval_seconds = max(5, full_cycle_seconds // cycle_count)
    return ",".join(batch), batch_size, run_interval_seconds


def _advance_index_batch(capability: str, batch_size: int) -> None:
    configured_count = len(
        list(
            dict.fromkeys(
                value.strip()
                for value in settings.scheduler_us_index_quote_symbols.split(",")
                if value.strip()
            )
        )[: settings.scheduler_us_index_quote_max_symbols]
    )
    if configured_count == 0 or batch_size == 0:
        return
    with _INDEX_BATCH_STATE_LOCK:
        _INDEX_BATCH_OFFSETS[capability] = (
            _INDEX_BATCH_OFFSETS[capability] + batch_size
        ) % configured_count


def _equity_canary_universe() -> tuple[str, str]:
    active_symbols = set(active_us_equity_viewer_symbols())
    configured = [
        symbol.strip()
        for symbol in settings.scheduler_us_intraday_materializer_symbols.split(",")
        if symbol.strip() and symbol.strip().upper() not in active_symbols
    ]
    owner = (
        "configuration_canary_minus_active_viewers"
        if active_symbols
        else "configuration_canary"
    )
    return ",".join(configured), owner


def _active_equity_materializer_universe(
    *,
    now: datetime | None = None,
) -> tuple[str, str]:
    ordered = list(active_us_equity_viewer_symbols(now=now))
    owner_parts = ["active_viewer"] if ordered else []

    configured = settings.scheduler_us_active_equity_materializer_symbols
    # Dynamic sources are selected only by the shared opt-in rotation above.
    if configured.strip():
        ordered.extend(configured.split(","))
        owner_parts.append("configuration_dynamic")
    return ",".join(ordered), "+".join(owner_parts) or "active_equity_empty"


def collect_us_quote_snapshots(*, now: datetime | None = None) -> dict[str, Any]:
    if settings.enable_us_dynamic_equity_materializer_universe:
        return _collect_rotating_equities("quote.snapshot", now=now)
    configured_symbols, universe_owner = _equity_canary_universe()
    result = materialize_us_intraday_capability(
        "quote.snapshot",
        configured_symbols=configured_symbols,
        max_symbols=settings.scheduler_us_intraday_materializer_max_symbols,
        max_provider_calls=settings.scheduler_us_intraday_materializer_max_provider_calls,
        max_external_calls=settings.scheduler_us_intraday_materializer_max_external_calls,
        lane_id="equity_canary",
        instrument_type="stock",
        universe_owner=universe_owner,
        now=now,
        run_lock=_SCHEDULED_US_CANARY_LANE_LOCK,
    )
    logger.info(
        "US Quote materializer status=%s requested=%s refreshed=%s failed=%s "
        "calls=%s duration_ms=%s reason=%s.",
        result["status"],
        result["requested_count"],
        result["refreshed_count"],
        result["failed_count"],
        result["external_call_count"],
        result["duration_ms"],
        result.get("reason"),
    )
    return result


def _collect_dynamic_intraday_bars(now, *, expand_market=False):
    requested_at = now or datetime.now(timezone.utc)
    windows = []
    status = "not_due"
    local_now = requested_at.astimezone(US_MARKET_TIMEZONE)
    day = local_now.date()
    eligible_day = is_us_trading_day(day)
    if expand_market and (not eligible_day or local_now.time() < wall_time(4, 16)):
        # Prior released pages can still need work through the night and on
        # exchange holidays. Only switch once the next SIP minute can be read.
        from app.us_market.trading_calendar import previous_us_trading_day
        day = previous_us_trading_day(day, include_value=False)
        eligible_day = True
    if (settings.us_canonical_market_data_mode == "on" and settings.alpaca_api_key_id and settings.alpaca_api_secret_key
            and eligible_day
            and _SCHEDULED_US_CANARY_LANE_LOCK.acquire(blocking=False)):
        try:
            demand = _equity_source_symbols(now=requested_at)
            symbols = tuple(dict.fromkeys(s for group in demand.values() for s in group))
            deadline = (time.monotonic() + settings.scheduler_us_intraday_materializer_interval_seconds
                        if expand_market else None)
            windows = _collect_released_equity_minutes(requested_at, symbols, _RELEASED_MINUTES,
                                                       market_deadline=deadline, trade_day=day)
            if windows:
                status = "persisted"
                logger.info("US released SIP minutes %s", windows)
        except Exception:
            status = "partial"
            logger.exception("US released SIP window incomplete; committed pages remain available")
        finally:
            _SCHEDULED_US_CANARY_LANE_LOCK.release()
    result = _collect_rotating_equities("intraday.bars", now=now)
    result["released_sip_status"] = status
    result["released_sip_windows"] = windows
    result["external_call_count"] += sum(window["external_calls"] for window in windows)
    return _publish_intraday_consumer_read_models(result)


def collect_us_intraday_bars(*, now: datetime | None = None) -> dict[str, Any]:
    if settings.enable_us_dynamic_equity_materializer_universe:
        return _collect_dynamic_intraday_bars(now, expand_market=True)
    configured_symbols, universe_owner = _equity_canary_universe()
    result = materialize_us_intraday_capability(
        "intraday.bars",
        configured_symbols=configured_symbols,
        max_symbols=settings.scheduler_us_intraday_materializer_max_symbols,
        max_provider_calls=settings.scheduler_us_intraday_materializer_max_provider_calls,
        max_external_calls=settings.scheduler_us_intraday_materializer_max_external_calls,
        lane_id="equity_canary",
        instrument_type="stock",
        universe_owner=universe_owner,
        profile=replace(
            US_RECURRING_MATERIALIZER_PROFILE,
            intraday_bars=settings.scheduler_us_intraday_materializer_bars,
        ),
        now=now,
        run_lock=_SCHEDULED_US_CANARY_LANE_LOCK,
    )
    logger.info(
        "US Intraday materializer status=%s requested=%s refreshed=%s failed=%s "
        "calls=%s duration_ms=%s reason=%s.",
        result["status"],
        result["requested_count"],
        result["refreshed_count"],
        result["failed_count"],
        result["external_call_count"],
        result["duration_ms"],
        result.get("reason"),
    )
    return result


def collect_us_active_quote_snapshots(*, now: datetime | None = None) -> dict[str, Any]:
    if settings.enable_us_dynamic_equity_materializer_universe:
        return _collect_rotating_equities("quote.snapshot", now=now)
    configured_symbols, universe_owner = _active_equity_materializer_universe(now=now)
    return materialize_us_intraday_capability(
        "quote.snapshot",
        configured_symbols=configured_symbols,
        max_symbols=settings.scheduler_us_active_equity_materializer_max_symbols,
        max_provider_calls=settings.scheduler_us_active_equity_materializer_max_provider_calls,
        max_external_calls=settings.scheduler_us_active_equity_materializer_max_external_calls,
        lane_id="equity_active",
        instrument_type="stock",
        universe_owner=universe_owner,
        now=now,
        run_lock=_SCHEDULED_US_ACTIVE_LANE_LOCK,
    )


def _publish_intraday_consumer_read_model(symbol: str) -> None:
    """Publish one cache-only projection without extending a producer job."""

    started_at = time.monotonic()
    with _READ_MODEL_PUBLISH_LOCK:
        task = _READ_MODEL_PUBLISH_TASKS.get(symbol)
        if task is None or task.thread is not current_thread():
            raise RuntimeError("Publisher requires its registered thread owner")
    db = None
    try:
        with _READ_MODEL_PUBLISH_LOCK:
            if _READ_MODEL_PUBLISH_CLOSED:
                task.skipped = True
                return
            # SessionLocal only constructs a lazy Session, with no connection or
            # SQL here. Serialize construction with the terminal admission fence.
            # Queries, rollback and close must remain outside this short lock.
            db = task.session = SessionLocal()
        from app.us_market.intraday_projection import get_us_intraday_trend

        get_us_intraday_trend(
            symbol=symbol,
            session_scope="regular",
            interval="1m",
            db=db,
            bypass_read_cache=True,
        )
        logger.info(
            "US intraday read-model publish completed symbol=%s duration_ms=%s.",
            symbol,
            int((time.monotonic() - started_at) * 1000),
        )
    except BaseException as exc:
        with _READ_MODEL_PUBLISH_LOCK:
            task.failed = True
        if db is not None:
            try:
                db.rollback()
            except BaseException:
                logger.exception("US intraday publisher rollback failed symbol=%s.", symbol)
        logger.warning(
            "US intraday read-model publish failed symbol=%s error_type=%s.",
            symbol,
            type(exc).__name__,
        )
    finally:
        if db is not None:
            try:
                db.close()
            except BaseException:
                with _READ_MODEL_PUBLISH_LOCK:
                    task.failed = True
                    task.ownership_failed = True
                logger.exception("US intraday publisher close failed symbol=%s.", symbol)
            else:
                with _READ_MODEL_PUBLISH_LOCK:
                    task.session_closed = True
        with _READ_MODEL_PUBLISH_LOCK:
            task.finished = True


def _schedule_intraday_consumer_read_model(symbol: str) -> bool:
    """Start one bounded daemon publisher and deduplicate in-flight symbols."""

    with _READ_MODEL_PUBLISH_LOCK:
        _reap_intraday_publishers_locked()
        if (
            _READ_MODEL_PUBLISH_CLOSED
            or _READ_MODEL_PUBLISH_PAUSE is not None
            or symbol in _READ_MODEL_PUBLISH_TASKS
            or len(_READ_MODEL_PUBLISH_TASKS)
            >= _READ_MODEL_PUBLISH_MAX_IN_FLIGHT
        ):
            return False
        task = _ReadModelPublishTask()
        _READ_MODEL_PUBLISH_TASKS[symbol] = task
        try:
            task.thread = Thread(
                target=_publish_intraday_consumer_read_model,
                args=(symbol,),
                name=f"us-intraday-read-model-{symbol}",
                daemon=True,
            )
            task.thread.start()
        except BaseException:
            # A failed start is not proof that no thread was launched. Retain
            # the reference and fail the drain; never release uncertain ownership.
            task.failed = True
            task.ownership_failed = True
            raise
    return True


def _publish_intraday_consumer_read_models(result: dict[str, Any]) -> dict[str, Any]:
    """Schedule bounded cache-only projections after persisted producer truth."""

    successful_symbols = [
        str(item.get("symbol") or "")
        for item in result.get("results", [])
        if (item.get("status") == "success" or item.get("consumer_cache_invalidated")) and item.get("symbol")
    ]
    scheduled = [
        symbol
        for symbol in successful_symbols
        if _schedule_intraday_consumer_read_model(symbol)
    ]
    result["consumer_cache_publish_scheduled_count"] = len(scheduled)
    result["consumer_cache_publish_scheduled_symbols"] = scheduled
    result["consumer_cache_publish_deferred_symbols"] = [
        symbol for symbol in successful_symbols if symbol not in scheduled
    ]
    return result


def collect_us_active_intraday_bars(*, now: datetime | None = None) -> dict[str, Any]:
    if settings.enable_us_dynamic_equity_materializer_universe:
        return _collect_dynamic_intraday_bars(now)
    configured_symbols, universe_owner = _active_equity_materializer_universe(now=now)
    result = materialize_us_intraday_capability(
        "intraday.bars",
        configured_symbols=configured_symbols,
        max_symbols=settings.scheduler_us_active_equity_materializer_max_symbols,
        max_provider_calls=settings.scheduler_us_active_equity_materializer_max_provider_calls,
        max_external_calls=settings.scheduler_us_active_equity_materializer_max_external_calls,
        lane_id="equity_active",
        instrument_type="stock",
        universe_owner=universe_owner,
        profile=replace(
            US_RECURRING_MATERIALIZER_PROFILE,
            intraday_bars=settings.scheduler_us_intraday_materializer_bars,
        ),
        now=now,
        run_lock=_SCHEDULED_US_ACTIVE_LANE_LOCK,
    )
    return _publish_intraday_consumer_read_models(result)


def collect_us_index_quote_snapshots(*, now: datetime | None = None) -> dict[str, Any]:
    configured_symbols, batch_size, _run_interval = _rotating_index_batch(
        "quote.snapshot"
    )
    result = materialize_us_intraday_capability(
        "quote.snapshot",
        configured_symbols=configured_symbols,
        max_symbols=max(batch_size, 1),
        max_provider_calls=2,
        max_external_calls=min(
            settings.scheduler_us_index_quote_max_external_calls,
            max(batch_size * 2, 1),
        ),
        lane_id="index_current",
        instrument_type="index",
        universe_owner="configuration_round_robin",
        now=now,
        run_lock=_SCHEDULED_US_INDEX_LANE_LOCK,
    )
    if result.get("reason") != "materializer_run_in_flight":
        _advance_index_batch("quote.snapshot", batch_size)
    logger.info(
        "US Index Quote materializer status=%s requested=%s refreshed=%s failed=%s "
        "calls=%s duration_ms=%s reason=%s.",
        result["status"],
        result["requested_count"],
        result["refreshed_count"],
        result["failed_count"],
        result["external_call_count"],
        result["duration_ms"],
        result.get("reason"),
    )
    return result


def collect_us_index_intraday_bars(*, now: datetime | None = None) -> dict[str, Any]:
    configured_symbols, batch_size, _run_interval = _rotating_index_batch(
        "intraday.bars"
    )
    result = materialize_us_intraday_capability(
        "intraday.bars",
        configured_symbols=configured_symbols,
        max_symbols=max(batch_size, 1),
        max_provider_calls=2,
        max_external_calls=min(
            settings.scheduler_us_index_intraday_max_external_calls,
            max(batch_size * 2, 1),
        ),
        lane_id="index_current",
        instrument_type="index",
        universe_owner="configuration_round_robin",
        profile=replace(
            US_RECURRING_MATERIALIZER_PROFILE,
            intraday_bars=settings.scheduler_us_index_intraday_materializer_bars,
        ),
        now=now,
        run_lock=_SCHEDULED_US_INDEX_LANE_LOCK,
    )
    if result.get("reason") != "materializer_run_in_flight":
        _advance_index_batch("intraday.bars", batch_size)
    logger.info(
        "US Index Intraday materializer status=%s requested=%s refreshed=%s "
        "failed=%s calls=%s duration_ms=%s reason=%s.",
        result["status"],
        result["requested_count"],
        result["refreshed_count"],
        result["failed_count"],
        result["external_call_count"],
        result["duration_ms"],
        result.get("reason"),
    )
    return _publish_intraday_consumer_read_models(result)


def cleanup_us_quote_snapshots(
    *,
    now: datetime | None = None,
    session_factory: Callable[[], Any] = SessionLocal,
) -> dict[str, object]:
    db = session_factory()
    try:
        result = prune_expired_us_quote_snapshots(
            db,
            now=now,
            retention_days=settings.us_quote_snapshot_retention_days,
            max_rows=settings.scheduler_us_quote_cleanup_max_rows,
        )
        logger.info(
            "US Quote retention status=%s deleted=%s remaining_expired=%s.",
            result["status"],
            result["deleted_count"],
            result["remaining_expired"],
        )
        return result
    finally:
        db.close()


def snapshot_us_source_health_job(
    *,
    now: datetime | None = None,
    session_factory: Callable[[], Any] = SessionLocal,
) -> dict[str, Any]:
    """Persist a bounded cache-only health observation; never performs provider IO."""

    db = session_factory()
    try:
        payload = snapshot_us_source_health(db, now=now)
        return {
            "status": "success",
            "generated_at": payload.get("generated_at"),
            "summary": payload.get("summary") or {},
            "provider_io_performed": False,
        }
    finally:
        db.close()


def add_us_intraday_materializer_jobs(scheduler: Any) -> bool:
    global _EOD_SCHEDULER
    _EOD_SCHEDULER = scheduler
    if not us_intraday_materializer_jobs_requested():
        return False

    now = datetime.now(timezone.utc)
    registered = False
    if settings.enable_us_intraday_reconciliation:
        _load_eod_durable_snapshot(now=now)
        scheduler.add_job(
            reconcile_us_completed_intraday_bars,
            trigger="interval", seconds=900,
            id="us_intraday_completed_session_reconciliation",
            kwargs=({"should_pause": scheduler.restart_pause_requested}
                    if hasattr(scheduler, "restart_pause_requested") else {}),
            replace_existing=True, coalesce=True, max_instances=1,
            next_run_time=now + timedelta(seconds=120),
        )
        registered = True
    if settings.enable_us_intraday_materializer:
        # Active viewers get an independent owner lane, so long-running index
        # work cannot starve a viewed stock. Quote and intraday serialize
        # inside each owner lane, bounding concurrent provider parsing and
        # SQLite persistence to active, canary, and index work at most.
        scheduler.add_job(
            collect_us_active_quote_snapshots,
            trigger="interval",
            seconds=settings.scheduler_us_quote_materializer_interval_seconds,
            id="us_active_quote_snapshot_materialization",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=now + timedelta(seconds=5),
        )
        scheduler.add_job(
            collect_us_quote_snapshots,
            trigger="interval",
            seconds=settings.scheduler_us_quote_materializer_interval_seconds,
            id="us_quote_snapshot_materialization",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=now + timedelta(seconds=15),
        )
        scheduler.add_job(
            collect_us_active_intraday_bars,
            trigger="interval",
            seconds=settings.scheduler_us_intraday_materializer_interval_seconds,
            id="us_active_intraday_bar_materialization",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=now + timedelta(seconds=35),
        )
        scheduler.add_job(
            collect_us_intraday_bars,
            trigger="interval",
            seconds=settings.scheduler_us_intraday_materializer_interval_seconds,
            id="us_intraday_bar_materialization",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=now + timedelta(seconds=55),
        )
        registered = True
    if settings.enable_us_index_quote_materializer:
        _symbols, _batch_size, quote_run_interval = _rotating_index_batch(
            "quote.snapshot"
        )
        with _INDEX_BATCH_STATE_LOCK:
            _INDEX_BATCH_OFFSETS["quote.snapshot"] = 0
        scheduler.add_job(
            collect_us_index_quote_snapshots,
            trigger="interval",
            seconds=quote_run_interval,
            id="us_index_quote_snapshot_materialization",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=now + timedelta(seconds=30),
        )
        registered = True
    if settings.enable_us_index_intraday_materializer:
        _symbols, _batch_size, intraday_run_interval = _rotating_index_batch(
            "intraday.bars"
        )
        intraday_start_delay = 85.0
        if settings.enable_us_index_quote_materializer:
            # Maximize the minimum separation of the two periodic trigger grids.
            # Keep startup >=85s and all recurring intervals/budgets unchanged.
            # Work lasting longer than this half-GCD gap can still hit the lock.
            phase_period = math.gcd(quote_run_interval, intraday_run_interval)
            intraday_start_delay += (
                30 + phase_period / 2 - intraday_start_delay
            ) % phase_period
        with _INDEX_BATCH_STATE_LOCK:
            _INDEX_BATCH_OFFSETS["intraday.bars"] = 0
        scheduler.add_job(
            collect_us_index_intraday_bars,
            trigger="interval",
            seconds=intraday_run_interval,
            id="us_index_intraday_bar_materialization",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=now + timedelta(seconds=intraday_start_delay),
        )
        registered = True
    if settings.enable_us_quote_retention_scheduler:
        scheduler.add_job(
            cleanup_us_quote_snapshots,
            trigger="cron",
            hour=3,
            minute=15,
            timezone=US_MARKET_TIMEZONE,
            id="us_quote_snapshot_retention",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        registered = True
    if settings.enable_us_source_health_snapshot_scheduler:
        scheduler.add_job(
            snapshot_us_source_health_job,
            trigger="interval",
            seconds=settings.scheduler_us_source_health_snapshot_interval_seconds,
            id="us_source_health_snapshot",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=now + timedelta(seconds=110),
        )
        registered = True
    return registered


def us_intraday_materializer_jobs_requested() -> bool:
    """Return whether any independently owned US intraday job is requested."""

    return any(
        (
            settings.enable_us_intraday_materializer,
            settings.enable_us_intraday_reconciliation,
            settings.enable_us_index_quote_materializer,
            settings.enable_us_index_intraday_materializer,
            settings.enable_us_quote_retention_scheduler,
            settings.enable_us_source_health_snapshot_scheduler,
        )
    )


__all__ = [
    "add_us_intraday_materializer_jobs",
    "cleanup_us_quote_snapshots",
    "collect_us_active_intraday_bars",
    "collect_us_active_quote_snapshots",
    "collect_us_index_quote_snapshots",
    "collect_us_index_intraday_bars",
    "collect_us_intraday_bars",
    "collect_us_quote_snapshots",
    "snapshot_us_source_health_job",
    "us_intraday_materializer_jobs_requested",
]
