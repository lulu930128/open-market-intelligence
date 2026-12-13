"""Selection and cadence only; canonical JobRun owns every fetch/repair."""
from __future__ import annotations

from datetime import datetime, time, timedelta
import logging
from collections import deque
from threading import Event
from typing import Any, Callable

from app.config import settings
from app.db.models import JobRun
from app.db.session import SessionLocal
from app.jobs.service import MARKET_BACKGROUND_MAX_IN_FLIGHT, available_background_slots
from app.jobs.taiwan_intraday_demand import (
    JOB_TYPE, PREFIX, _reread, dispatch_due_materializations,
    enqueue_intraday_materialization_demand, materialization_request,
)
from app.market.trading_calendar import TAIWAN_TZ, is_taiwan_trading_day, taiwan_market_session_phase
from app.market.tw_intraday_universe import resolve_taiwan_intraday_target_universe, resolve_taiwan_tier_a_target_plan
from app.jobs.taiwan_intraday_repair import AuditSlice, audit_completed_sessions, checkpoint, save_checkpoint

logger = logging.getLogger(__name__)
TAIWAN_INTRADAY_CLOSE_TAIL_RETRY_MINUTES = (25, 30, 33)
TAIWAN_INTRADAY_CLOSE_TAIL_TRIGGER_SECOND = 5
TAIWAN_INTRADAY_CLOSE_TAIL_COOLDOWN_SECONDS = 120
BACKGROUND_ORIGINS = {"scheduler", "close_tail", "completed_session_repair"}
TAIWAN_INTRADAY_ADMISSION_POLL_SECONDS = 15
_due_targets_waiting = Event()
_CADENCE_JOB_ID = "taiwan_intraday_bar_materialization"


def wake_due_targets_on_capacity(scheduler, *, now: datetime):
    """Advance the existing coalesced cadence only while this session has unadmitted work."""
    if not _due_targets_waiting.is_set() or scheduler is None or scheduler.restart_pause_requested():
        return
    local = now.astimezone(TAIWAN_TZ)
    if taiwan_market_session_phase(local) not in {"regular", "closing_auction"}:
        _due_targets_waiting.clear()
        return
    job = scheduler.get_job(_CADENCE_JOB_ID)
    if job is not None and job.next_run_time is not None and local < job.next_run_time:
        scheduler.modify_job(_CADENCE_JOB_ID, next_run_time=local)


def _background_slots(db, *, now: datetime | None = None) -> int:
    active = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE,
        JobRun.target.like(PREFIX + "%"), JobRun.status.in_(("queued", "running"))).all()
    # A due current symbol can enter the bounded JobRun queue even when a
    # historical callback is running. Both still share the real semaphore.
    count = sum(
        (request := materialization_request(job) or {}).get("consumer") in BACKGROUND_ORIGINS
        and not (now is not None and request["consumer"] == "completed_session_repair")
        for job in active
    )
    remaining = max(0, MARKET_BACKGROUND_MAX_IN_FLIGHT - count)
    # Historical obligations are already durable in the repair table. Do
    # not start their timeout while non-TW tasks occupy every worker.
    return min(remaining, available_background_slots()) if now is None else remaining


def _checkpoint(db, target):
    return checkpoint(db, target)


def _submit_batch(db, symbols, *, now, origin, enqueuer, target_plan=None):
    results = []
    slots = _background_slots(db, now=now)
    row, state = _checkpoint(db, f"tw-cadence:{origin}:{now.date()}")
    if target_plan is not None:
        # Retain the exact selection considered by this cadence, without
        # resetting due times, work identity, retry or external-call budgets.
        state["target_selection"] = {
            "observed_at": now.isoformat(),
            "contract_version": target_plan.get("contract_version"),
            "operation_profile": target_plan.get("operation_profile"),
            "max_symbols": target_plan.get("max_symbols"),
            "candidate_count": target_plan.get("candidate_count"),
            "selected_count": len(symbols),
            "diagnostics": target_plan.get("selection_diagnostics", []),
        }
    cursor = int(state.get("cursor", 0)) % max(len(symbols), 1)
    ordered = symbols[cursor:] + symbols[:cursor]
    if origin == "scheduler":
        slots = min(slots, settings.scheduler_taiwan_intraday_bar_max_symbols)
        # The configured interval is a per-target revisit period, not a delay
        # between tiny batches. Persist deadlines in the existing daily ledger;
        # earliest due wins, with the canonical source order breaking ties.
        # Initial deadlines intentionally ignore the legacy round-robin cursor.
        deadlines = state.get("next_due_at", {})
        deadlines = {symbol: deadlines.get(symbol, now.isoformat()) for symbol in symbols}
        active = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE,
            JobRun.target.like(PREFIX + "%"), JobRun.status.in_(("queued", "running"))).all()
        active_symbols = {
            request["stock_id"] for job in active
            if (request := materialization_request(job))
            and request["trade_date"] == now.date().isoformat()
        }
        ordered = sorted((symbol for symbol in symbols if symbol not in active_symbols
            and datetime.fromisoformat(deadlines[symbol]) <= now),
            key=lambda symbol: datetime.fromisoformat(deadlines[symbol]))
        # Keep configured/held/live research timely under watchlist pressure.
        # Both lanes share the same real worker slots. When only one slot is
        # available the last admitted lane still rotates across polls.
        priority = {item["stock_id"] for item in (target_plan or {}).get("targets", ())
                    if set(item["origins"]) & {"configured", "holding", "active_lease"}}
        lanes = (deque(s for s in ordered if s in priority),
                 deque(s for s in ordered if s not in priority))
        lane = 1 if state.get("last_admission_priority") else 0
        ordered = []
        while lanes[0] or lanes[1]:
            if not lanes[lane]:
                lane = 1 - lane
            ordered.append(lanes[lane].popleft())
            lane = 1 - lane
        state["next_due_at"] = deadlines
    for symbol in ordered:
        if slots <= 0:
            if origin == "scheduler":
                _due_targets_waiting.set()
            break
        job = None
        try:
            job, created = enqueuer(db, stock_id=symbol, requested_at=now,
                trade_date=now.date().isoformat(), consumer=origin,
                timeout_seconds=120, max_external_calls=2)
            if job is not None:
                results.append({"stock_id": symbol, "job_id": job.id, "status": job.status, "created": created})
                if job.status in {"queued", "running"}:
                    slots -= 1
        except (ValueError, RuntimeError) as exc:
            db.rollback()
            logger.warning("Taiwan admission failed %s: %s", symbol, type(exc).__name__)
            results.append({"stock_id": symbol, "status": "failed", "reason": str(exc)})
        if origin == "scheduler" and job is not None:
            state["last_admission_priority"] = symbol in priority
            # The next completed minute can change the requested coverage.
            # An admission failure has no durable owner and stays due. Queued
            # episodes keep their identity and their provider-specific backoff.
            interval = max(60, int(settings.scheduler_taiwan_intraday_bar_interval_seconds))
            anchor = now.replace(second=0, microsecond=0) if interval == 60 else now
            deadlines[symbol] = (anchor + timedelta(seconds=interval)).isoformat()
        cursor += 1
    else:
        if origin == "scheduler":
            _due_targets_waiting.clear()
    state["cursor"] = cursor % max(len(symbols), 1)
    save_checkpoint(db, row, state, now)
    return results


def collect_taiwan_intraday_bars(*, now: datetime | None = None,
    session_factory: Callable = SessionLocal,
    universe_resolver: Callable = resolve_taiwan_intraday_target_universe,
    enqueuer: Callable = enqueue_intraday_materialization_demand) -> dict:
    local = (now or datetime.now(TAIWAN_TZ)).astimezone(TAIWAN_TZ)
    phase = taiwan_market_session_phase(local)
    if not is_taiwan_trading_day(local.date()) or phase not in {"regular", "closing_auction"}:
        return {"status": "skipped", "reason": "outside_taiwan_intraday_acquisition_window",
                "phase": phase, "requested_count": 0, "refreshed_count": 0, "results": []}
    with session_factory() as db:
        universe = universe_resolver(db)
        symbols = list(dict.fromkeys(universe.get("symbols") or []))
        results = _submit_batch(db, symbols, now=local, origin="scheduler", enqueuer=enqueuer,
                                target_plan=universe)
        dispatch_due_materializations(db, requested_at=local)
        return {"status": "pending" if results else "skipped", "phase": phase,
                "requested_count": len(symbols), "submitted_count": len(results),
                "refreshed_count": 0, "universe": universe, "results": results}


def reconcile_taiwan_intraday_close_tails(*, now: datetime | None = None,
    session_factory: Callable = SessionLocal, universe_resolver: Callable | None = None,
    enqueuer: Callable = enqueue_intraday_materialization_demand) -> dict:
    local = (now or datetime.now(TAIWAN_TZ)).astimezone(TAIWAN_TZ)
    if not is_taiwan_trading_day(local.date()) or not time(13, 25) <= local.time().replace(tzinfo=None) < time(13, 35):
        return {"status": "skipped", "reason": "outside_taiwan_intraday_close_tail_window", "results": []}
    with session_factory() as db:
        resolver = universe_resolver or resolve_taiwan_tier_a_target_plan
        universe = resolver(db, max_symbols=settings.scheduler_taiwan_intraday_close_tail_max_symbols,
            **({"operation_profile": "production_session_close"} if universe_resolver is None else {}))
        symbols = list(dict.fromkeys(universe.get("symbols") or []))[:settings.scheduler_taiwan_intraday_close_tail_max_symbols]
        results = _submit_batch(db, symbols, now=local, origin="close_tail", enqueuer=enqueuer,
                                target_plan=universe)
        dispatch_due_materializations(db, requested_at=local)
        return {"status": "pending" if results else "skipped", "trade_date": local.date().isoformat(),
                "requested_count": len(symbols), "submitted_count": len(results), "results": results}


def audit_completed_taiwan_intraday_coverage(*, now: datetime | None = None,
    session_factory: Callable = SessionLocal,
    enqueuer: Callable = enqueue_intraday_materialization_demand,
    should_pause: Callable = lambda: False,
    submit_read: Callable | None = None) -> dict:
    """Freeze/audit normal ingestion, then resume only residual recovery."""
    local = (now or datetime.now(TAIWAN_TZ)).astimezone(TAIWAN_TZ)
    budget = AuditSlice(should_pause, submit_read=submit_read)
    if should_pause():
        return {"status": "skipped", "reason": "scheduler_pause"}
    with session_factory() as db:
        dispatch_due_materializations(db, requested_at=local,
            should_yield=lambda: budget.yield_reason() is not None)
        reason = budget.yield_reason()
        if reason is not None:
            # The dispatched items have finished their own transactions.
            # Preserve remaining work for the next cadence; do not enter a
            # large audit while the scheduler is draining.
            return {"status": "partial", "reason": reason,
                    "coverage_scan_complete": False, "lifecycle_complete": False,
                    "data_complete": False, "repair_complete": False}
        return audit_completed_sessions(db, now=local, reread=_reread,
            enqueuer=enqueuer, background_slots=_background_slots, budget=budget)


def resume_taiwan_materializations() -> None:
    with SessionLocal() as db:
        dispatch_due_materializations(db, requested_at=datetime.now(TAIWAN_TZ))


def add_taiwan_intraday_bar_jobs(scheduler: Any) -> bool:
    if not settings.enable_taiwan_intraday_bar_scheduler:
        return False
    for function, job_id, seconds in (
        (collect_taiwan_intraday_bars, _CADENCE_JOB_ID, TAIWAN_INTRADAY_ADMISSION_POLL_SECONDS),
        (audit_completed_taiwan_intraday_coverage, "taiwan_intraday_completed_coverage",
         settings.scheduler_taiwan_completed_materialization_interval_seconds),
        (resume_taiwan_materializations, "taiwan_intraday_materialization_retry", 15),
    ):
        scheduler.add_job(function, trigger="interval", seconds=seconds, id=job_id,
            kwargs=({"should_pause": scheduler.restart_pause_requested,
                     "submit_read": getattr(scheduler, "submit_coverage_read", None)}
                    if function is audit_completed_taiwan_intraday_coverage
                    and hasattr(scheduler, "restart_pause_requested") else {}),
            replace_existing=True, coalesce=True, max_instances=1,
            next_run_time=datetime.now(TAIWAN_TZ) + timedelta(seconds=10))
    for minute in TAIWAN_INTRADAY_CLOSE_TAIL_RETRY_MINUTES:
        scheduler.add_job(reconcile_taiwan_intraday_close_tails, trigger="cron", day_of_week="mon-fri",
            hour=13, minute=minute, second=TAIWAN_INTRADAY_CLOSE_TAIL_TRIGGER_SECOND,
            id=f"taiwan_intraday_close_tail_13{minute:02d}", replace_existing=True, coalesce=True, max_instances=1)
    return True
