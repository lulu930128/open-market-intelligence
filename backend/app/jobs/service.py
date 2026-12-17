from collections.abc import Callable
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import logging
from math import isfinite
import re
from threading import BoundedSemaphore, RLock
import time
from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, load_only

from app.config import settings
from app.db.models import JobRun, utc_now
from app.db.session import SessionLocal
from app.db.write_coordination import SqliteWriteBusyError, run_with_sqlite_write_retry
from app.jobs.cooperative import JobPaused, JobStopToken, current_job_stop
from app.jobs.resumption import QUEUED_TASKS, RESUME_KEY, decode, describe, validate
from app.utils.backfill_checkpoint import BackfillContextChanged


logger = logging.getLogger(__name__)

_runtime_scheduler = None
_UNSET = object()


def _paused_retry_due(descriptor):
    checkpoint = descriptor.get("checkpoint") or {}
    if checkpoint.get("safe_point") == "volume_history_retry":
        return datetime.fromisoformat(checkpoint["next_retry_at"]).timestamp()
    if checkpoint.get("owner") == "tpex_price_month":
        history = (checkpoint.get("state") or {}).get("results") or []
        return history[-1].get("provider_retry_at") if history else None
    if _paused_history(descriptor):
        result = descriptor.get("previous_result") or {}
        value = result.get("next_retry_at")
        if value and result.get("next_action") in {"WAIT_RETRY", "REVIEW_CANONICAL_READBACK_FAILURE"}:
            return datetime.fromisoformat(value).timestamp()
    return None


def _schedule_paused_retry(job_id, descriptor):
    due = _paused_retry_due(descriptor)
    with _executor_lock:
        scheduler = _runtime_scheduler
        if scheduler is not None and due is not None:
            prefix = "job_retry" if _paused_history(descriptor) or (descriptor.get("checkpoint") or {}).get("safe_point") == "volume_history_retry" else "tpex_daily_retry"
            scheduler.add_job(_resume_ready_tasks, "date", run_date=datetime.fromtimestamp(due, timezone.utc),
                              id=f"{prefix}_{job_id}", replace_existing=True, misfire_grace_time=None)


def attach_tpex_retry_scheduler(scheduler):
    global _runtime_scheduler
    with _executor_lock:
        _runtime_scheduler = scheduler
        paused = list(_paused_tasks.items())
    for job_id, descriptor in paused:
        _schedule_paused_retry(job_id, descriptor)


def detach_tpex_retry_scheduler(scheduler):
    global _runtime_scheduler
    with _executor_lock:
        if _runtime_scheduler is scheduler:
            _runtime_scheduler = None

ACTIVE_STATUSES = {"queued", "running", "paused"}
TERMINAL_STATUSES = {"success", "error"}
ProgressCallback = Callable[[int | None, int | None, str | None], None]
JobWorker = Callable[[Session, ProgressCallback], Any]
JobTask = Callable[..., None]
SUMMARY_COUNT_KEYS = (
    "requested_count",
    "requested_stock_count",
    "requested_symbol_count",
    "attempted_count",
    "total_count",
    "total_symbol_count",
    "symbol_count",
    "success_count",
    "saved_count",
    "evaluated_count",
    "initialized_evaluation_count",
    "initialized_path_count",
    "initialization_pending_count",
    "due_count_before",
    "attempted_evaluation_count",
    "attempted_path_count",
    "finalized_count",
    "awaiting_daily_bar_count",
    "unevaluable_count",
    "remaining_due_count",
    "current_count",
    "partial_count",
    "stale_count",
    "missing_count",
    "universe_count",
    "refreshed_symbol_count",
    "complete_symbol_count",
    "partial_symbol_count",
    "failed_symbol_count",
    "partial_success_count",
    "warning_count",
    "error_count",
    "failed_count",
    "symbol_error_count",
    "resource_attempt_count",
    "resource_success_count",
    "resource_error_count",
    "inserted_count",
    "updated_count",
    "fetched_count",
    "skipped_existing_count",
    "skipped_count",
    "stock_count",
    "created_source_count",
    "source_attempt_count",
    "source_success_count",
    "source_error_count",
    "quality_rows_created",
    "quality_rows_updated",
    "rows_read",
    "profiles_written",
    "profiles_deleted",
    "candidate_session_count",
    "high_coverage_session_count",
)
FAILED_RESULT_ITEM_LIMIT = 4

_executor: ThreadPoolExecutor | None = None
_executor_lock = RLock()
_admission_closed = False
_admission_pause = None
_active_enqueues = 0


@dataclass
class PendingJobTask:
    lane: str
    job_id: int
    task_name: str
    submitted_at: float
    started_at: float | None = None
    finished_at: float | None = None
    stop: JobStopToken = field(default_factory=JobStopToken)
    fixed_history: bool = False
    yielding_history_slot: bool = False


_pending_tasks: dict[Future, PendingJobTask] = {}
# A positive worker outcome awaiting ledger persistence. A slow or unobserved
# worker can never be inferred dead from its age or absence from this map.
_deferred_failures: dict[int, tuple[str, Any]] = {}
_paused_tasks: dict[int, dict[str, Any]] = {}
_resuming_jobs: set[int] = set()
# The selected continuation owns the sole history slot even while its durable
# descriptor is validated outside the fence. This is executor capacity, not a
# second job ledger; the reservation is released by that submit's finally.
_history_reservation: int | None = None
_last_history_was_fixed = False
PENDING_TASK_DIAGNOSTIC_LIMIT = 12
_task_failures = 0
# Historical durable-outcome uncertainty, not a count of executing writers.
# Keep it after execution ends; Session/SQLite owners separately prove closure.
_enqueue_failures = 0
_materialization_executors: dict[str, ThreadPoolExecutor] = {}
_US_BACKGROUND_TASKS = frozenset({
    ("app.jobs.us_watchlist_research", "run_scan"),
    ("app.jobs.backfill_tasks", "run_us_watchlist_resource_refresh_job"),
    ("app.jobs.backfill_tasks", "run_us_priority_ohlc_reconcile_job"),
})


def _background_capacity(*, postgres: bool, taiwan: int) -> tuple[int, int]:
    # The SQLite single writer still serializes these stages. In production
    # two US operations (priority history and EOD) held both slots past the
    # entire TW episode. Size the same pool for one concurrent invocation per
    # US owner (including grouped EOD) plus the TW materialization allocation.
    return (taiwan, taiwan + len(_US_BACKGROUND_TASKS) + 1) if postgres else (2, 2)


MARKET_BACKGROUND_MAX_IN_FLIGHT, _BACKGROUND_WORKERS = _background_capacity(
    postgres=settings.postgres_publication_id is not None,
    taiwan=settings.taiwan_completed_materialization_concurrency,
)


def available_background_slots() -> int:
    """Advisory only. The semaphore is authoritative at submit."""
    with _executor_lock:
        used = sum(task.lane == "market_background" for task in _pending_tasks.values())
        return max(0, _BACKGROUND_WORKERS - used)


_RESEARCH_IN_FLIGHT = 2
_materialization_slots = {
    "market_interactive": BoundedSemaphore(8),
    "market_background": BoundedSemaphore(_BACKGROUND_WORKERS),
    "market_completed": BoundedSemaphore(settings.taiwan_completed_materialization_concurrency),
    "research": BoundedSemaphore(_RESEARCH_IN_FLIGHT),
}
_enqueue_lock = RLock()


class JobRunNotFoundError(Exception):
    pass


class JobAdmissionClosed(RuntimeError):
    pass


class JobExecutionCapacityFull(RuntimeError):
    """No callable was submitted; the durable owner may defer within its bounds."""


@dataclass(frozen=True)
class JobDrainResult:
    admission_closed: bool
    pending_by_lane: dict[str, int]
    active_enqueues: int
    task_failures: int
    unresolved_enqueues: int = 0

    @property
    def drained(self) -> bool:
        # Execution drain does not certify durable job completion/reconciliation.
        return self.admission_closed and not self.pending_by_lane and not self.active_enqueues


def job_admission_closed() -> bool:
    """Cooperative stop signal between work items. Enqueue still checks its own admission."""
    with _executor_lock:
        return _admission_closed or _admission_pause is not None


def require_job_admission() -> None:
    if job_admission_closed():
        raise JobAdmissionClosed("JOB_ADMISSION_CLOSED: new process lifecycle required")


def pause_jobs_if_idle():
    global _admission_pause
    with _executor_lock:
        if _admission_closed or _admission_pause is not None:
            raise JobAdmissionClosed("Job quiescence unavailable")
        if _pending_tasks or _active_enqueues:
            return None
        _admission_pause = object()
        return _admission_pause


def request_job_pause():
    """One reversible admission/signal fence, shared with terminal drain."""
    global _admission_pause
    with _executor_lock:
        if _admission_closed:
            raise JobAdmissionClosed("Job drain is terminal")
        if _admission_pause is None:
            _admission_pause = object()
        for task in _pending_tasks.values():
            task.stop.requested.set()
        return _admission_pause


def jobs_paused(lease) -> bool:
    with _executor_lock:
        return (lease is not None and lease is _admission_pause
                and not _pending_tasks and not _active_enqueues)


def observe_job_quiescence() -> dict[str, Any]:
    """Memory-only diagnosis of the existing job owner; never clears a failure.

    A failed enqueue may have committed an unknown durable JobRun. Only a
    separate, explicit reconciliation may resolve that uncertainty. Historical
    uncertainty alone does not keep an idle execution owner alive; downstream
    Session/SQLite gates must still prove writer closure. This observation is
    not restart authority or evidence that the durable obligation completed.
    """
    with _executor_lock:
        pending_by_lane: dict[str, int] = {}
        completed_by_lane: dict[str, int] = {}
        cancelled_by_lane: dict[str, int] = {}
        tasks: list[dict[str, Any]] = []
        observed_at = time.monotonic()
        unfinished_count = 0
        for future, task in _pending_tasks.items():
            raw_lane = task.lane
            lane = raw_lane if raw_lane in {"default", "fixed_research"} or raw_lane in _materialization_slots else "other"
            pending_by_lane[lane] = pending_by_lane.get(lane, 0) + 1
            done = future.done()
            if done:
                completed_by_lane[lane] = completed_by_lane.get(lane, 0) + 1
            else:
                unfinished_count += 1
            if future.cancelled():
                cancelled_by_lane[lane] = cancelled_by_lane.get(lane, 0) + 1
            if len(tasks) < PENDING_TASK_DIAGNOSTIC_LIMIT:
                finished_at = task.finished_at if task.finished_at is not None else observed_at
                queue_end = task.started_at if task.started_at is not None else finished_at
                tasks.append({
                    "job_id": task.job_id,
                    "task_name": task.task_name,
                    "execution_lane": lane,
                    "state": "done" if done else "running" if future.running() else "queued",
                    "cooperation": ("CHECKPOINT_CAPABLE" if task.stop.safe_point else
                                    "UNCOOPERATIVE/UNKNOWN" if task.started_at else "NOT_STARTED"),
                    "stop_requested": task.stop.requested.is_set(),
                    "queue_wait_seconds": round(max(0.0, queue_end - task.submitted_at), 3),
                    "execution_seconds": None if task.started_at is None else round(
                        max(0.0, finished_at - task.started_at), 3),
                })
        reason = (
            "ADMISSION_CLOSED" if _admission_closed else
            "ACTIVE_ENQUEUE" if _active_enqueues else
            "PENDING_FUTURES" if pending_by_lane else
            "UNRESOLVED_ENQUEUE" if _enqueue_failures else
            "ALREADY_PAUSED" if _admission_pause is not None else "IDLE"
        )
        return {
            "reason": reason,
            "admission_closed": _admission_closed,
            "admission_paused": _admission_pause is not None,
            "pending_by_lane": dict(sorted(pending_by_lane.items())),
            "completed_pending_by_lane": dict(sorted(completed_by_lane.items())),
            "cancelled_pending_by_lane": dict(sorted(cancelled_by_lane.items())),
            "active_enqueues": _active_enqueues,
            "unresolved_enqueues": _enqueue_failures,
            "execution_quiescent": not _pending_tasks and not _active_enqueues,
            "reconciliation_required": bool(_enqueue_failures),
            "task_failures": _task_failures,
            "unfinished_future_count": unfinished_count,
            "completed_pending_count": sum(completed_by_lane.values()),
            "tasks": tasks,
            "tasks_omitted": max(0, len(_pending_tasks) - len(tasks)),
            "default_executor_max_workers": getattr(_executor, "_max_workers", None),
        }


def resume_jobs(lease):
    global _admission_pause
    with _executor_lock:
        if lease is None or lease is not _admission_pause or _admission_closed:
            raise JobAdmissionClosed("Invalid job quiescence lease")
        _admission_pause = None
        for task in _pending_tasks.values():
            task.stop.requested.clear()
    _resume_ready_tasks()


@contextmanager
def _enqueue_admission():
    global _active_enqueues
    with _executor_lock:
        require_job_admission()
        _active_enqueues += 1
    try:
        yield
    finally:
        with _executor_lock:
            _active_enqueues -= 1


def begin_job_drain() -> None:
    global _admission_closed
    with _executor_lock:
        _admission_closed = True
        for task in _pending_tasks.values():
            task.stop.requested.set()


def job_drain_status() -> JobDrainResult:
    with _executor_lock:
        lanes: dict[str, int] = {}
        for task in _pending_tasks.values():
            lane = task.lane
            lanes[lane] = lanes.get(lane, 0) + 1
        return JobDrainResult(_admission_closed, lanes, _active_enqueues, _task_failures, _enqueue_failures)


async def drain_job_executor(*, deadline: float) -> JobDrainResult:
    begin_job_drain()
    while not (result := job_drain_status()).drained:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        await asyncio.sleep(min(0.01, remaining))
    shutdown_job_executor(wait=False)
    return job_drain_status()


class JobExecutionError(Exception):
    """Fail a tracked job while preserving structured outcome evidence."""

    def __init__(self, message: str, *, result: Any = None) -> None:
        super().__init__(message)
        self.result = result


def _json_default(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()

    return str(value)


def _to_json(value: Any) -> str | None:
    if value is None:
        return None

    return json.dumps(value, ensure_ascii=False, default=_json_default, sort_keys=True)


def _from_json(value: str | None) -> Any:
    if value is None:
        return None

    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _loaded_attr(item: Any, attr_name: str) -> Any:
    state = sa_inspect(item, raiseerr=False)
    if state is not None and attr_name in state.unloaded:
        return None

    return getattr(item, attr_name, None)


def _summary_string(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()

    return None


def _summary_number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None

    return value if isinstance(value, (int, float)) else None


def _compact_result_item(item: dict[str, Any]) -> dict[str, Any]:
    compact: dict[str, Any] = {}
    for key in (
        "stock_id",
        "stock_name",
        "symbol",
        "source_name",
        "category",
        "resource",
        "trade_date",
        "status",
        "message",
        "error_message",
    ):
        value = item.get(key)
        if value is not None:
            compact[key] = value

    return compact


def _failed_result_items(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []

    failed: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue

        status_value = _summary_string(row.get("status"))
        error_message = _summary_string(row.get("error_message")) or _summary_string(row.get("message"))
        nested_failed: list[dict[str, Any]] = []
        for key, value in row.items():
            if not isinstance(value, dict):
                continue
            nested_status = _summary_string(value.get("status"))
            nested_error_message = (
                _summary_string(value.get("error_message")) or _summary_string(value.get("message"))
            )
            if nested_status not in {"error", "partial_success"} and not _summary_string(value.get("error_message")):
                continue
            compact_nested = _compact_result_item(
                {
                    **value,
                    "symbol": value.get("symbol") or row.get("symbol"),
                    "resource": value.get("resource") or key,
                    "status": nested_status or value.get("status") or "error",
                }
            )
            if nested_error_message and "error_message" not in compact_nested:
                compact_nested["error_message"] = nested_error_message
            nested_failed.append(compact_nested)

        if status_value not in {"error", "partial_success"} and not _summary_string(row.get("error_message")):
            failed.extend(nested_failed[: max(FAILED_RESULT_ITEM_LIMIT - len(failed), 0)])
            if len(failed) >= FAILED_RESULT_ITEM_LIMIT:
                break
            continue

        compact = _compact_result_item(row)
        if error_message and "error_message" not in compact:
            compact["error_message"] = error_message
        failed.append(compact)
        failed.extend(nested_failed[: max(FAILED_RESULT_ITEM_LIMIT - len(failed), 0)])

        if len(failed) >= FAILED_RESULT_ITEM_LIMIT:
            break

    return failed


def _error_items(errors: Any) -> list[dict[str, Any]]:
    if not isinstance(errors, list):
        return []

    items: list[dict[str, Any]] = []
    for row in errors[:FAILED_RESULT_ITEM_LIMIT]:
        if not isinstance(row, dict):
            continue

        compact = _compact_result_item({**row, "status": row.get("status") or "error"})
        message = _summary_string(row.get("error_message")) or _summary_string(row.get("message"))
        if message and "error_message" not in compact:
            compact["error_message"] = message
        items.append(compact)

    return items


def _summarize_result(value: Any) -> Any:
    if not isinstance(value, dict):
        return value

    summary: dict[str, Any] = {}
    status_value = _summary_string(value.get("status"))
    message_value = _summary_string(value.get("message"))

    if status_value:
        summary["status"] = status_value
    if message_value:
        summary["message"] = message_value
    for key in ("postcondition_met", "continuation_required"):
        if isinstance(value.get(key), bool):
            summary[key] = value[key]

    for key in SUMMARY_COUNT_KEYS:
        if (number_value := _summary_number(value.get(key))) is not None:
            summary[key] = number_value

    rows = value.get("results")
    if isinstance(rows, list):
        summary["result_count"] = len(rows)
        failed_rows = _failed_result_items(rows)
        if failed_rows:
            summary["results"] = failed_rows

    errors = value.get("errors")
    if isinstance(errors, list):
        summary["errors_count"] = len(errors)
        if "error_count" not in summary and errors:
            summary["error_count"] = len(errors)
        if "results" not in summary:
            error_rows = _error_items(errors)
            if error_rows:
                summary["results"] = error_rows

    return summary or None


def _to_result_summary_json(result: Any) -> str | None:
    return _to_json(_summarize_result(result))


def _public_job_status(lifecycle: str, result: Any) -> str:
    """Keep execution receipts separate from fulfillment of the requested work."""
    data = result if isinstance(result, dict) else {}
    domain = str(data.get("status") or "").strip().lower()
    if lifecycle in {"queued", "running"}:
        return lifecycle
    if domain in {"cancelled", "expired"}:
        return domain
    if domain in {"failed", "error", "blocked", "unavailable"}:
        return "failed"
    if domain in {"partial", "partial_success", "source_exhausted", "data_blocked"}:
        return "partial"
    if lifecycle == "error":
        return "failed"
    if lifecycle != "success":
        return lifecycle
    if data.get("postcondition_met") is False or data.get("continuation_required") is True:
        return "partial"
    if data.get("postcondition_met") is not True and any(
        (_summary_number(data.get(key)) or 0) > 0 for key in ("error_count", "failed_count")
    ):
        return "partial"
    return "completed"


def _completion_message(result: Any, public_status: str) -> str:
    if isinstance(result, dict) and (message := _summary_string(result.get("message"))):
        return message
    if public_status == "completed":
        return "Job completed."
    return f"Execution ended with business status {public_status}."


def serialize_job(job: JobRun, *, include_payload: bool = True) -> dict[str, Any]:
    if include_payload:
        request = _from_json(getattr(job, "request_json", None))
        result = _from_json(getattr(job, "result_json", None))
    else:
        request = None
        summary_json = _loaded_attr(job, "result_summary_json")
        if summary_json is not None:
            result = _from_json(summary_json)
        else:
            result_json = _loaded_attr(job, "result_json")
            result = _summarize_result(_from_json(result_json)) if result_json is not None else None

    if isinstance(result, dict) and RESUME_KEY in result:
        # Continuation code/arguments are private persistence, not API payload.
        result = {key: value for key, value in result.items() if key != RESUME_KEY}
    public_status = _public_job_status(str(job.status), result)
    message = job.message
    if job.status == "success" and public_status != "completed" and message == "Job completed.":
        message = _completion_message(result, public_status)

    return {
        "id": job.id,
        "job_type": job.job_type,
        "status": job.status,
        "public_status": public_status,
        "target": job.target,
        "progress_current": job.progress_current,
        "progress_total": job.progress_total,
        "message": message,
        "error_message": job.error_message,
        "request": request,
        "result": result,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "ended_at": job.ended_at,
        "updated_at": job.updated_at,
    }


def get_job(db: Session, job_id: int) -> JobRun:
    job = db.query(JobRun).filter(JobRun.id == job_id).first()

    if job is None:
        raise JobRunNotFoundError(f"Job id={job_id} not found.")

    return job


def list_jobs(
    db: Session,
    status: str | None = None,
    job_type: str | None = None,
    limit: int = 50,
    include_payload: bool = True,
) -> list[JobRun]:
    query = db.query(JobRun)

    if not include_payload:
        query = query.options(
            load_only(
                JobRun.id,
                JobRun.job_type,
                JobRun.status,
                JobRun.target,
                JobRun.progress_current,
                JobRun.progress_total,
                JobRun.message,
                JobRun.error_message,
                JobRun.result_summary_json,
                JobRun.created_at,
                JobRun.started_at,
                JobRun.ended_at,
                JobRun.updated_at,
            )
        )

    if status:
        query = query.filter(JobRun.status == status)

    if job_type:
        query = query.filter(JobRun.job_type == job_type)

    return (
        query.order_by(JobRun.created_at.desc(), JobRun.id.desc())
        .limit(limit)
        .all()
    )


def find_active_job(
    db: Session,
    job_type: str,
    target: str | None = None,
    request: Any = None,
) -> JobRun | None:
    request_json = _to_json(request)
    query = db.query(JobRun).filter(
        JobRun.job_type == job_type,
        JobRun.status.in_(ACTIVE_STATUSES),
        JobRun.target == target,
    )

    if request_json is None:
        query = query.filter(JobRun.request_json.is_(None))
    else:
        query = query.filter(JobRun.request_json == request_json)

    return query.order_by(JobRun.created_at.desc(), JobRun.id.desc()).first()


def find_active_job_by_target(
    db: Session,
    job_type: str,
    target: str | None = None,
    *,
    tw_eod_date: date | None = None,
    tw_requires_repair: bool = False,
) -> JobRun | None:
    """Find an active lease regardless of request metadata differences."""

    candidates = (
        db.query(JobRun)
        .filter(
            JobRun.job_type == job_type,
            JobRun.status.in_(ACTIVE_STATUSES),
            JobRun.target == target,
        )
        .order_by(JobRun.created_at.desc(), JobRun.id.desc())
    )
    if tw_eod_date is not None:
        for candidate in candidates:
            request = json.loads(candidate.request_json or "{}")
            if (request.get("expected_trade_date") in {None, tw_eod_date.isoformat()}
                    and (not tw_requires_repair or request.get("repair", True))):
                return candidate
        return None
    return candidates.first()


def find_recent_successful_job(
    db: Session,
    job_type: str,
    target: str | None = None,
    request: Any = None,
    *,
    within_seconds: float,
) -> JobRun | None:
    if within_seconds <= 0:
        return None

    request_json = _to_json(request)
    query = db.query(JobRun).filter(
        JobRun.job_type == job_type,
        JobRun.status == "success",
        JobRun.target == target,
        JobRun.ended_at.isnot(None),
        JobRun.ended_at >= utc_now() - timedelta(seconds=within_seconds),
    )
    if request_json is None:
        query = query.filter(JobRun.request_json.is_(None))
    else:
        query = query.filter(JobRun.request_json == request_json)

    return query.order_by(JobRun.ended_at.desc(), JobRun.id.desc()).first()


def create_job_record(
    db: Session,
    job_type: str,
    target: str | None = None,
    request: Any = None,
    progress_total: int = 1,
    message: str | None = None,
) -> JobRun:
    job = JobRun(
        job_type=job_type,
        status="queued",
        target=target,
        progress_current=0,
        progress_total=max(progress_total, 1),
        message=message,
        request_json=_to_json(request),
    )

    db.add(job)
    return job


def create_job(
    db: Session,
    *,
    job_type: str,
    target: str | None = None,
    request: Any = None,
    progress_total: int = 1,
    message: str | None = "Queued.",
) -> JobRun:
    job = create_job_record(
        db=db,
        job_type=job_type,
        target=target,
        request=request,
        progress_total=progress_total,
        message=message,
    )
    db.commit()
    db.refresh(job)
    return job


def _get_executor() -> ThreadPoolExecutor:
    global _executor

    with _executor_lock:
        require_job_admission()
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=max(settings.job_worker_max_concurrency, 1),
                thread_name_prefix="omi-job",
            )
            logger.info("JOB_DEFAULT_EXECUTOR max_workers=%s", _executor._max_workers)

        return _executor


def _log_unhandled_task_exception(future) -> None:
    if future.cancelled():
        return

    try:
        exc = future.exception()
    except Exception as callback_exc:
        logger.exception("Failed to inspect background job future: %s", callback_exc)
        return

    if exc is not None:
        logger.error(
            "Background job task crashed outside job tracking.",
            exc_info=(type(exc), exc, exc.__traceback__),
        )


class JobQuiescenceUnknown(RuntimeError):
    pass


def _persist_job_pause(job_id, task, task_args, lane, checkpoint, *, reason="restart_paused"):
    """Future stays live through durable disposition AND Session close."""
    try:
        def persist(db):
            descriptor = describe(task, task_args, lane)
            job = get_job(db, job_id)
            previous = _from_json(job.result_json)
            # A repeatedly paused queued continuation retains its original state.
            prior = previous.get(RESUME_KEY) if isinstance(previous, dict) else None
            saved_checkpoint = checkpoint
            if prior and checkpoint == {"safe_point": "not_started"}:
                # A continuation can be queued twice before it starts. Retain
                # its committed cursor, never downgrade it to a fresh replay.
                saved_checkpoint = prior["checkpoint"]
            descriptor.update(previous_status=(prior["previous_status"]
                              if prior and (job.status == "paused" or checkpoint == {"safe_point": "not_started"})
                              else job.status),
                              previous_result=prior["previous_result"] if prior else previous,
                              checkpoint=saved_checkpoint)
            if (_paused_history(descriptor) and checkpoint == {"safe_point": "not_started"}
                    and job.status == "running"):
                # The owner's completed slice is already durable in previous_result.
                descriptor["previous_status"] = "queued"
            validate(descriptor)
            job.status = "paused"
            job.message = ("Work slice complete; durable continuation pending."
                           if reason == "work_slice" else
                           "SQLite writer busy; resume the same uncompleted scope."
                           if reason == "sqlite_contention" else
                           "Waiting for admitted child outcomes; durable continuation pending."
                           if reason == "children_pending" else
                           "TPEx dated report retry pending; retained completed dates."
                           if reason == "tpex_daily_provider_retry" else
                           "Waiting for default executor capacity; durable continuation pending."
                           if reason == "default_capacity" else
                           "Waiting for market background capacity; durable continuation pending."
                           if reason == "market_background_capacity" else
                           "Waiting for research executor capacity; durable continuation pending."
                           if reason == "research_capacity" else "Restart paused; durable continuation pending.")
            job.error_message = None
            job.ended_at = None
            job.updated_at = utc_now()
            if "current" in saved_checkpoint:
                job.progress_current = saved_checkpoint["current"]
                job.progress_total = max(saved_checkpoint["total"], 1)
            result = {"status": "partial", "reason": reason, RESUME_KEY: descriptor}
            if saved_checkpoint.get("safe_point") == "volume_history_retry":
                job.message = "Taiwan volume history provider retry scheduled; original dates and receipts retained."
                result.update({key: saved_checkpoint[key] for key in ("next_retry_at", "remaining_dates",
                    "external_call_count", "raw_result_ids", "attempted_dates", "retryable_venues")})
            job.result_json = _to_json(result)
            job.result_summary_json = _to_result_summary_json(result)
            queued = _history_queue_descriptor(descriptor, job)
            db.commit()
            return queued

        with SessionLocal() as db:
            descriptor = _publish_job_transition(db, lambda: persist(db))
        with _executor_lock:
            _paused_tasks[job_id] = descriptor
        _schedule_paused_retry(job_id, descriptor)
    except Exception as exc:
        raise JobQuiescenceUnknown("JOB_PAUSE_PERSISTENCE_UNKNOWN") from exc


def _us_market_background(identity, args):
    return (identity in _US_BACKGROUND_TASKS or (identity == ("app.jobs.eod_coverage", "run_eod_coverage_reconcile_job")
          and bool(args) and args[0] == "US"))


def _task_execution_lane(task, requested="default", task_args=()):
    # Research computation must not wait behind long provider backfills.
    # The owner routing also applies to durable, not-yet-started claims.
    if (getattr(task, "__module__", None), getattr(task, "__name__", None)) in {
            ("app.jobs.tw_program_nomination", "run_analysis"),
            ("app.jobs.us_program_nomination", "run_analysis")}:
        return "research"
    if (getattr(task, "__module__", None), getattr(task, "__name__", None)) == ("app.jobs.tw_fixed_research", "run_research"):
        return "fixed_research"
    if _us_market_background((getattr(task, "__module__", None), getattr(task, "__name__", None)), task_args):
        return "market_background"
    return requested


def _restore_paused_job(job_id, task, task_args, lane):
    with SessionLocal() as db:
        job = get_job(db, job_id)
        result = _from_json(job.result_json)
        descriptor = result[RESUME_KEY]
        restored_task, restored_args = validate(descriptor)
        if (restored_task is not task or restored_args != task_args
                or _task_execution_lane(restored_task, descriptor["lane"], restored_args) != lane):
            raise JobQuiescenceUnknown("JOB_RESUME_DESCRIPTOR_CHANGED")
        if job.status != "paused":
            raise JobQuiescenceUnknown("JOB_RESUME_STATE_CHANGED")
        if descriptor["checkpoint"].get("job_id", job_id) != job_id:
            raise JobQuiescenceUnknown("JOB_RESUME_PROVENANCE_CHANGED")
        job.status = descriptor["previous_status"]
        keep_quantity_checkpoint = (
            descriptor["module"] == "app.jobs.backfill_tasks"
            and descriptor["name"] in {"run_twse_daily_price_job", "run_tpex_daily_price_job"}
            and len(task_args) == 7 and task_args[-1] is True
        )
        if not keep_quantity_checkpoint:
            job.result_json = _to_json(descriptor["previous_result"])
            job.result_summary_json = _to_result_summary_json(descriptor["previous_result"])
        job.message = "Resuming after restart pause."
        job.updated_at = utc_now()
        db.commit()

    return descriptor["checkpoint"]


def _is_tw_eod(identity, args):
    return (identity == ("app.jobs.eod_coverage", "run_eod_coverage_reconcile_job")
            and bool(args) and args[0] == "TW")


def _priority_tw_eod(identity, args):
    if not _is_tw_eod(identity, args):
        return False
    target = args[2] if len(args) > 2 else None
    if target is None:
        return True
    if isinstance(target, dict):
        target = decode(target)  # The durable queue stores a typed date.
    from app.market.taiwan_rules import expected_daily_price_date
    now = utc_now()
    return target in (expected_daily_price_date(now=now), expected_daily_price_date(now=now, allow_early_regular=True))


def _tw_eod_waiting():
    # Called under the executor fence. Inspect the existing submitted Futures,
    # not just paused obligations; FIFO order alone cannot provide priority.
    return any(pending.lane == "default" and pending.started_at is None
               and _priority_tw_eod(pending.stop.task_identity, pending.stop.task_args)
               for pending in _pending_tasks.values())


def _is_history(identity):
    return identity == ("app.jobs.taiwan_historical_input_repair", "run_taiwan_historical_input_repair_job")


def history_capacity_requested() -> bool:
    """Yield at a committed acquisition boundary when another default task actually waits."""
    with _executor_lock:
        running = sum(task.lane == "default" and task.started_at is not None for task in _pending_tasks.values())
        if _executor is None or running < _executor._max_workers:
            return False
        if any(task.lane == "default" and task.started_at is None
               and not _is_history(task.stop.task_identity) for task in _pending_tasks.values()):
            return True
        token = current_job_stop.get()
        if token is None or _history_reservation is not None:
            return False
        active = [task for task in _pending_tasks.values() if _is_history(task.stop.task_identity)]
        if len(active) < _executor._max_workers or any(task.yielding_history_slot for task in active):
            return False
        next_id = _next_history_candidate()
        if next_id is None:
            return False
        wanted_fixed = _paused_tasks[next_id].get("fixed_research_input") is True
        # A general repair keeps its place while the other occupied workers
        # can yield to additional fixed obligations, one committed handoff at
        # a time. A single worker uses its already-selected fair FIFO turn.
        if wanted_fixed:
            general_count = sum(not task.fixed_history for task in active)
            if general_count == 0 or (general_count == 1 and len(active) > 1):
                return False
        elif any(not task.fixed_history for task in active):
            return False
        for task in active:
            if task.stop is token and task.fixed_history != wanted_fixed:
                task.yielding_history_slot = True
                return True
        return False


def _history_slot_busy(resuming_job=None):
    # The reservation protects an in-flight admission. Each accepted history
    # Future consumes one slot in the configured default JobService executor.
    if _history_reservation is not None and _history_reservation != resuming_job:
        return True
    occupied = sum(task.lane == "default" and _is_history(task.stop.task_identity)
                   for task in _pending_tasks.values())
    workers = _executor._max_workers if _executor is not None else max(1, settings.job_worker_max_concurrency)
    return occupied >= workers


def _paused_history(descriptor):
    return descriptor["lane"] == "default" and _is_history((descriptor["module"], descriptor["name"]))


def _history_queue_descriptor(descriptor, job):
    # Runtime-only admission hint from the original JobRun. The persisted v1
    # descriptor is unchanged, including on rollback to an earlier release.
    if "fixed_research_input" in descriptor:
        descriptor = {key: value for key, value in descriptor.items() if key != "fixed_research_input"}
    if _paused_history(descriptor) and _is_fixed_repair_request(_from_json(job.request_json)):
        return {**descriptor, "fixed_research_input": True}
    return descriptor


def _is_fixed_repair_request(request):
    return isinstance(request, dict) and request.get("repair_scope") in ("fixed_postclose", "fixed_monthly_report")


def prioritize_attached_analysis(job_id, creation_id, evidence_hash):
    """A fixed owner's verified attachment only changes placement of an existing paused Job."""
    with _executor_lock:
        descriptor = _paused_tasks.get(job_id)
        if (not descriptor or descriptor["lane"] != "research" or
                (descriptor["module"], descriptor["name"]) != ("app.jobs.tw_program_nomination", "run_analysis")):
            return
        args = decode(descriptor["args"])
        if (len(args) == 1 and isinstance(args[0], dict) and args[0].get("creation_id") == creation_id
                and args[0].get("evidence_hash") == evidence_hash):
            descriptor["fixed_analysis_priority"] = True


def _submit_requested_task(task, job_id, task_args, request):
    if (_is_history((getattr(task, "__module__", None), getattr(task, "__name__", None)))
            and _is_fixed_repair_request(request)):
        submit_job_task(task, job_id, *task_args, _fixed_history=True)
    else:
        submit_job_task(task, job_id, *task_args)


def _next_history_candidate():
    """Select due work under the executor fence. Each class retains FIFO order."""
    oldest = {}
    now = time.time()
    for job_id, descriptor in _paused_tasks.items():
        if _paused_history(descriptor) and (_paused_retry_due(descriptor) or 0) <= now:
            oldest.setdefault(descriptor.get("fixed_research_input") is True, job_id)
            if len(oldest) == 2:
                break
    if len(oldest) < 2:
        return next(iter(oldest.values()), None)
    active = {task.fixed_history for task in _pending_tasks.values() if _is_history(task.stop.task_identity)}
    workers = _executor._max_workers if _executor is not None else max(1, settings.job_worker_max_concurrency)
    if workers == 1 and _last_history_was_fixed:
        return next(iter(oldest.values()))
    if True not in active:
        return oldest[True]
    if False not in active:
        return oldest[False]
    return oldest[True]

def _owner_children_ready(descriptor):
    """Read bounded dependency outcomes outside the executor fence.

    Only the validated bootstrap checkpoint can wait for existing JobRuns.
    Child owners retain all admission, deadline, quota and completion authority.
    A failed/missing child wakes the parent to persist its own failed outcome.
    """
    validate(descriptor)
    checkpoint = descriptor["checkpoint"]
    child_ids = [entry["outcome"]["job_id"] for entry in checkpoint["state"]["results"]]
    with SessionLocal() as db:
        statuses = dict(db.query(JobRun.id, JobRun.status).filter(JobRun.id.in_(child_ids)).all())
    pending = {"queued", "running", "paused"}
    return (len(statuses) != len(child_ids)
            or any(status not in pending | {"success"} for status in statuses.values())
            or all(status == "success" for status in statuses.values()))


def _resume_ready_tasks():
    """Check dependencies outside the fence; reserve then validate/submit.

    Pending dependencies stay registered during their read. A concurrent child
    completion can therefore wake the parent without a lost-wakeup reservation.
    No waiting Future, polling timer or second dispatch owner is introduced.
    """
    global _active_enqueues, _history_reservation
    with _executor_lock:
        # Existing durable obligations are the backlog. Admit TW EOD before
        # historical repairs instead of filling the executor's FIFO on rearm.
        # Completion releases the slot and wakes this same dispatcher under
        # the same fence. Skip the entire saturated lane before sorting; other
        # lanes must not walk thousands of paused research jobs per callback.
        research_full = sum(t.lane == "research" for t in _pending_tasks.values()) >= _RESEARCH_IN_FLIGHT
        eligible = (jid for jid, item in _paused_tasks.items() if not research_full or item["lane"] != "research")
        candidates = sorted(eligible, key=lambda job_id: (not _priority_tw_eod(
            (_paused_tasks[job_id]["module"], _paused_tasks[job_id]["name"]), _paused_tasks[job_id]["args"]["value"]),
            not _paused_tasks[job_id].get("fixed_analysis_priority", False)))
        first_history = _next_history_candidate()
        if first_history is not None:
            position = next(index for index, job_id in enumerate(candidates) if _paused_history(_paused_tasks[job_id]))
            candidates.remove(first_history)
            candidates.insert(position, first_history)
    attempted = set()
    saturated_lanes = set()
    for index, job_id in enumerate(candidates):
        with _executor_lock:
            candidate = _paused_tasks.get(job_id)
            if _admission_closed or _admission_pause is not None:
                return
        if candidate is None or candidate["lane"] in saturated_lanes:
            continue
        due = _paused_retry_due(candidate)
        if due is not None and due > time.time():
            continue
        if (candidate["checkpoint"]["safe_point"] == "owner_children_pending"
                and not _owner_children_ready(candidate)):
            continue
        with _executor_lock:
            if _admission_closed or _admission_pause is not None:
                return
            if (_paused_tasks.get(job_id) is not candidate or job_id in _resuming_jobs
                    or any(t.job_id == job_id for t in _pending_tasks.values())):
                continue
            candidate = _paused_tasks[job_id]
            if candidate["lane"] == "research" and sum(
                    t.lane == "research" for t in _pending_tasks.values()) >= _RESEARCH_IN_FLIGHT:
                # Other lanes can complete repeatedly while both slots are in
                # use. Do not rotate the oldest waiting analysis on each wake.
                saturated_lanes.add("research")
                continue
            if _paused_history(candidate) and _history_slot_busy():
                continue  # Known full: no validate/submit/capacity-exception replay.
            if (candidate["lane"] == "default" and _tw_eod_waiting()
                    and not _us_market_background((candidate["module"], candidate["name"]), candidate["args"]["value"])
                    and not _priority_tw_eod((candidate["module"], candidate["name"]),
                                       candidate["args"]["value"])):
                continue
            if _paused_history(candidate) and job_id != _next_history_candidate():
                # An earlier candidate may have yielded while EOD was queued.
                # If EOD starts mid-pass, do not let this stale list position
                # overtake that earlier obligation; its completion will rearm.
                continue
            # Keep its FIFO position until a Future actually owns execution.
            # EOD arriving during validation cannot demote it behind fresh work.
            descriptor = (candidate if _paused_history(candidate) or candidate["lane"] == "research"
                          else _paused_tasks.pop(job_id))
            _resuming_jobs.add(job_id)
            if _paused_history(descriptor):
                _history_reservation = job_id
            _active_enqueues += 1
            attempted.add(job_id)
        lane_full = False
        try:
            task, args = validate(descriptor)
            submit_job_task(task, job_id, *args, execution_lane=descriptor["lane"], _resuming=True)
        except BaseException as exc:
            with _executor_lock:
                _paused_tasks[job_id] = descriptor
            if isinstance(exc, JobExecutionCapacityFull) and str(exc) == "TW_HISTORICAL_REPAIR_DEFERRED":
                continue  # No Future or IO; try other obligations, then callback rearm.
            if isinstance(exc, JobAdmissionClosed):
                # Restart abort can reopen the reversible gate before finally
                # releases our reservation. Let its retained wakeup iterate;
                # a still-closed/paused gate exits at the next fenced check.
                continue
            if str(exc) == "MARKET_MATERIALIZATION_QUEUE_FULL":
                if descriptor["lane"] == "research" or _us_market_background((descriptor["module"], descriptor["name"]), descriptor["args"]["value"]):
                    saturated_lanes.add(descriptor["lane"])
                    lane_full = True
                    continue  # Other lanes can still accept their waiting work.
                return  # Still durable; next rearm/completion can dispatch it.
            raise
        finally:
            with _executor_lock:
                _resuming_jobs.remove(job_id)
                if _history_reservation == job_id:
                    _history_reservation = None
                _active_enqueues -= 1
                if not _admission_closed and _admission_pause is None:
                    if (lane_full and descriptor["lane"] == "research"
                            and sum(t.lane == "research" for t in _pending_tasks.values()) < _RESEARCH_IN_FLIGHT):
                        # Completion raced validation and skipped our reserved ID.
                        saturated_lanes.discard("research")
                        lane_full = False
                    # This also runs on capacity-rejection exits: EOD may have
                    # finished while our reservation suppressed its callback.
                    # Append only when capacity is now available, never recurse
                    # or busy-retry against a still-waiting EOD/history Future.
                    can_rearm = (not _paused_history(descriptor)
                                 or not _history_slot_busy() and not _tw_eod_waiting())
                    if (can_rearm and not lane_full and job_id in _paused_tasks
                            and not any(t.job_id == job_id for t in _pending_tasks.values())):
                        candidates.append(job_id)
                    if _paused_history(descriptor) and can_rearm:
                        # Changing the set of served classes can make a skipped
                        # FIFO item eligible in this same pass. Fill the worker
                        # now instead of waiting for a running Future to end.
                        winner = _next_history_candidate()
                        if winner is not None and winner not in attempted and winner not in candidates[index + 1:]:
                            candidates.append(winner)
                        candidates.extend(other for other in _paused_tasks
                                          if other not in candidates and other not in attempted)


def read_job_domain_receipt(job: JobRun) -> dict[str, Any]:
    """Pure projection of one held JobRun; never restore, query or dispatch.

    A paused result is a lifecycle envelope, not the last domain result. Use
    the same descriptor/provenance validation as the existing paused reader.
    Invalid or unobserved domain evidence stays unknown rather than empty.
    """
    projection = {"domain_result": None, "domain_observation_status": "unknown",
                  "receipt_source": "unknown", "pause_reason": None, "receipt_error": None}
    try:
        result = _from_json(job.result_json)
        if not isinstance(result, dict):
            raise ValueError("JOB_DOMAIN_RESULT_NOT_OBSERVED")
        if job.status == "paused":
            projection["pause_reason"] = result.get("reason")
            descriptor = result.get(RESUME_KEY)
            validate(descriptor)
            checkpoint = descriptor["checkpoint"]
            if "job_id" in checkpoint and checkpoint["job_id"] != job.id:
                raise ValueError("JOB_RESUME_PROVENANCE_CHANGED")
            result = descriptor["previous_result"]
            projection["receipt_source"] = "paused.previous_result"
        else:
            projection["receipt_source"] = "job.result_json"
        if not isinstance(result, dict) or not result:
            raise ValueError("JOB_DOMAIN_RESULT_NOT_OBSERVED")
        projection.update(domain_result=result, domain_observation_status="observed")
    except (ValueError, TypeError, KeyError) as error:
        projection["receipt_error"] = str(error)[:160]
    return projection


def read_paused_job_obligations(db: Session) -> dict[int, dict[str, Any]]:
    """Validate durable obligations without writes, admission changes or submit."""
    obligations = {}
    for job in db.query(JobRun).filter(JobRun.status == "paused").order_by(JobRun.updated_at, JobRun.id).all():
        result = _from_json(job.result_json)
        if not isinstance(result, dict) or RESUME_KEY not in result:
            raise JobQuiescenceUnknown("JOB_RESUME_OBLIGATION_UNKNOWN")
        validate(result[RESUME_KEY])
        checkpoint = result[RESUME_KEY]["checkpoint"]
        if "job_id" in checkpoint and checkpoint["job_id"] != job.id:
            raise JobQuiescenceUnknown("JOB_RESUME_PROVENANCE_CHANGED")
        obligations[job.id] = _history_queue_descriptor(result[RESUME_KEY], job)
    return obligations


def resume_job_obligations(obligations: dict[int, dict[str, Any]]) -> int:
    """Explicit ready-background-leader command; never a GET/read side effect."""
    with _enqueue_admission():
        for descriptor in obligations.values():
            validate(descriptor)
        with _executor_lock:
            for job_id, descriptor in obligations.items():
                if job_id not in _resuming_jobs and not any(t.job_id == job_id for t in _pending_tasks.values()):
                    _paused_tasks[job_id] = descriptor
        for job_id, descriptor in obligations.items():
            _schedule_paused_retry(job_id, descriptor)
        _resume_ready_tasks()
        return len(obligations)


def recover_paused_jobs(db: Session) -> int:
    """Explicit recovery command for an already-ready background owner."""
    return resume_job_obligations(read_paused_job_obligations(db))


def submit_job_task(task: JobTask, job_id: int, *task_args: Any,
                    execution_lane: str = "default", _resuming: bool = False, _fixed_history: bool = False) -> None:
    global _last_history_was_fixed
    execution_lane = _task_execution_lane(task, execution_lane, task_args)
    # Submit and register under the same fence. Immediate callbacks may re-enter.
    with _executor_lock:
        require_job_admission()
        if (execution_lane == "default"
                and _is_history((getattr(task, "__module__", None), getattr(task, "__name__", None)))
                and (_tw_eod_waiting()
                     or _history_slot_busy(resuming_job=job_id)
                     or not _resuming and any(_paused_history(value) for value in _paused_tasks.values()))):
            # Keep at most the executor capacity in history Futures. Waiting for ALL
            # normal work to disappear starves history under continuous updates.
            # Excess repairs retain the same durable pause owner; EOD still has
            # pre-start priority below. Executor/provider budgets do not change.
            raise JobExecutionCapacityFull("TW_HISTORICAL_REPAIR_DEFERRED")
        slots = None
        if execution_lane not in {"default", "fixed_research"}:
            slots = _materialization_slots.get(execution_lane)
            if slots is None:
                raise ValueError("Unknown job execution lane")
            if not slots.acquire(blocking=False):
                raise JobExecutionCapacityFull("MARKET_MATERIALIZATION_QUEUE_FULL")
        try:
            resumed_descriptor = _paused_tasks.get(job_id) if _resuming else None
            if execution_lane == "default":
                executor = _get_executor()
            else:
                executor = _materialization_executors.get(execution_lane)
                if executor is None:
                    # The PG Journal reserves only the final write. Compute
                    # both admitted analyses without increasing in-flight IO.
                    workers = (settings.taiwan_completed_materialization_concurrency
                               if execution_lane == "market_completed"
                               else settings.taiwan_fixed_research_concurrency if execution_lane == "fixed_research"
                               else _RESEARCH_IN_FLIGHT if execution_lane == "research" and settings.postgres_publication_id
                               else _BACKGROUND_WORKERS
                               if execution_lane == "market_background" else 1)
                    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"omi-{execution_lane}")
                    _materialization_executors[execution_lane] = executor
            # Only source identifiers are retained, never arguments or repr(task).
            raw_name = getattr(task, "__name__", "")
            task_name = raw_name if isinstance(raw_name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,95}", raw_name) else "job_task"
            tracked = PendingJobTask(execution_lane, job_id, task_name, time.monotonic())
            tracked.fixed_history = _fixed_history or (resumed_descriptor or {}).get("fixed_research_input") is True
            tracked.stop.task_identity = (getattr(task, "__module__", None), raw_name)
            tracked.stop.task_args = task_args
            tracked.stop.job_id = job_id

            def run_task():
                with _executor_lock:
                    pause_before_start = _admission_closed or _admission_pause is not None
                    defer_to_eod = (not pause_before_start and execution_lane == "default"
                                    and tracked.stop.task_identity in QUEUED_TASKS
                                    and not _priority_tw_eod(tracked.stop.task_identity, task_args)
                                    and _tw_eod_waiting())
                    if not pause_before_start and not defer_to_eod:
                        tracked.started_at = time.monotonic()
                context = current_job_stop.set(tracked.stop)
                try:
                    if pause_before_start:
                        # This owner already claimed queued -> running before
                        # submit. Return only the unstarted claim to its own
                        # dispatcher, preserving deadline/quota/backoff.
                        from app.jobs.taiwan_intraday_demand import run_consumer_demand, requeue_unstarted_consumer_demand
                        if task is run_consumer_demand:
                            requeue_unstarted_consumer_demand(job_id)
                            return
                        _persist_job_pause(job_id, task, task_args, execution_lane,
                                           {"safe_point": "not_started"})
                        return
                    if defer_to_eod:
                        # A FIFO Future already owns this dispatch. Preserve its
                        # same-id durable obligation without starting any IO;
                        # completion rearms it after the waiting EOD has begun.
                        _persist_job_pause(job_id, task, task_args, execution_lane,
                                           {"safe_point": "not_started"}, reason="default_capacity")
                        return
                    if _resuming:
                        try:
                            tracked.stop.resume_checkpoint = _restore_paused_job(
                                job_id, task, task_args, execution_lane)
                        except Exception as exc:
                            raise JobQuiescenceUnknown("JOB_RESUME_CLAIM_UNKNOWN") from exc
                    return task(job_id, *task_args)
                except JobPaused as paused:
                    _persist_job_pause(job_id, task, task_args, execution_lane, paused.checkpoint,
                                       reason=paused.reason)
                except BackfillContextChanged as exc:
                    # Preserve the durable obligation but block automatic retry
                    # in this process. A changed universe is not completion.
                    if tracked.stop.resume_checkpoint is not None:
                        _persist_job_pause(job_id, task, task_args, execution_lane,
                                           tracked.stop.resume_checkpoint)
                        with _executor_lock:
                            _paused_tasks.pop(job_id, None)
                    raise JobQuiescenceUnknown("JOB_PERIOD_CONTEXT_CHANGED") from exc
                finally:
                    current_job_stop.reset(context)
                    with _executor_lock:
                        tracked.finished_at = time.monotonic()

            future = executor.submit(run_task)
        except BaseException:
            if slots is not None:
                slots.release()
            raise
        _pending_tasks[future] = tracked
        if _is_history(tracked.stop.task_identity):
            _last_history_was_fixed = tracked.fixed_history and any(
                _paused_history(value) and not value.get("fixed_research_input") for value in _paused_tasks.values())
        if _resuming and _paused_tasks.get(job_id) is resumed_descriptor:
            # Immediate execution may already have persisted a NEW pause. Only
            # retire the selected descriptor; retain that new wakeup verbatim.
            _paused_tasks.pop(job_id, None)

        def completed(done: Future) -> None:
            global _task_failures, _enqueue_failures, _active_enqueues
            try:
                _log_unhandled_task_exception(done)
            finally:
                with _executor_lock:
                    if not done.cancelled() and done.exception() is not None:
                        _task_failures += 1
                        # Tracked failures already persist their terminal state.
                        # An escaping exception has no proven durable outcome.
                        _enqueue_failures += 1
                    if done.cancelled():
                        # Cancellation has no proven durable disposition.
                        _enqueue_failures += 1
                    if slots is not None:
                        slots.release()
                    _active_enqueues += 1  # Callback itself is still owned work.
                    _pending_tasks.pop(done, None)
                try:
                    _resume_ready_tasks()
                    if execution_lane == "market_background" and not _admission_closed and _admission_pause is None:
                        from app.jobs.taiwan_intraday_demand import wake_background_capacity_waiters
                        from app.jobs.taiwan_intraday_bar_scheduler import wake_due_targets_on_capacity
                        wake_background_capacity_waiters()
                        wake_due_targets_on_capacity(_runtime_scheduler, now=utc_now())
                except Exception:
                    with _executor_lock:
                        _enqueue_failures += 1
                    logger.exception("Job continuation admission failed; obligation retained.")
                finally:
                    with _executor_lock:
                        _active_enqueues -= 1

    future.add_done_callback(completed)


def enqueue_job(
    db: Session,
    *,
    job_type: str,
    target: str | None = None,
    request: Any = None,
    progress_total: int = 1,
    message: str | None = "Queued.",
    task: JobTask,
    task_args: tuple[Any, ...] = (),
    dedupe_active: bool | None = None,
    dedupe_by_target: bool = False,
    reuse_success_within_seconds: float = 0,
) -> tuple[JobRun, bool]:
    global _enqueue_failures
    with _enqueue_admission():
        try:
            return _enqueue_job(
                db, job_type=job_type, target=target, request=request,
                progress_total=progress_total, message=message, task=task,
                task_args=task_args, dedupe_active=dedupe_active, dedupe_by_target=dedupe_by_target,
                reuse_success_within_seconds=reuse_success_within_seconds,
            )
        except BaseException:
            # Commit/refresh/compensation may have failed after a durable insert.
            # Rollback alone cannot prove that no queued record remains.
            with _executor_lock:
                _enqueue_failures += 1
            db.rollback()
            raise


def _enqueue_job(
    db: Session, *, job_type: str, target: str | None, request: Any,
    progress_total: int, message: str | None, task: JobTask,
    task_args: tuple[Any, ...], dedupe_active: bool | None, dedupe_by_target: bool,
    reuse_success_within_seconds: float,
) -> tuple[JobRun, bool]:
    should_dedupe = settings.job_dedupe_active if dedupe_active is None else dedupe_active

    # Keep the read-then-create decision atomic inside one application process.
    # This closes the common duplicate-submit race caused by concurrent React
    # effects or multiple UI panels requesting the exact same refresh.
    # A scheduled reconciliation owns a target across polls. Timestamps
    # and remaining work describe that poll, not a distinct execution.
    with (job_target_transaction(db) if dedupe_by_target else _enqueue_lock):
        if dedupe_by_target or should_dedupe:
            existing = (find_active_job_by_target(db, job_type, target) if dedupe_by_target else
                        find_active_job(db=db, job_type=job_type, target=target, request=request))
            if existing is None:
                existing = find_recent_successful_job(
                    db=db,
                    job_type=job_type,
                    target=target,
                    request=request,
                    within_seconds=reuse_success_within_seconds,
                )

            if existing is not None:
                return existing, False

        job = create_job(
            db=db,
            job_type=job_type,
            target=target,
            request=request,
            progress_total=progress_total,
            message=message,
        )

    try:
        _submit_requested_task(task, job.id, task_args, request)
    except JobExecutionCapacityFull as exc:
        lane = _task_execution_lane(task, task_args=task_args)
        if str(exc) != "TW_HISTORICAL_REPAIR_DEFERRED" and not (
                lane in ("research", "market_background") and str(exc) == "MARKET_MATERIALIZATION_QUEUE_FULL"):
            raise
        _persist_job_pause(job.id, task, task_args, lane, {"safe_point": "not_started"},
                           reason={"research": "research_capacity", "market_background": "market_background_capacity"}.get(
                               lane, "default_capacity"))
        db.refresh(job)
        _resume_ready_tasks()  # Retain a completion racing pause persistence.
    except JobAdmissionClosed:
        # The enqueue was admitted before PREPARE, but committed after its fence.
        # It has never executed provider IO and needs a durable continuation.
        _persist_job_pause(job.id, task, task_args, _task_execution_lane(task, task_args=task_args), {"safe_point": "not_started"})
        db.refresh(job)
    except Exception as exc:
        fail_job(db, job.id, error_message=f"Failed to submit job: {exc}")
        db.refresh(job)

    return job, True


@contextmanager
def job_target_transaction(db: Session, *, max_wait_seconds: float | None = None):
    """Serialize a durable target decision before enqueue/continuation.

    Acquire the existing enqueue lock before SQLite's writer reservation, in
    the same order as enqueue_job. Never hold a DB writer while waiting for
    another enqueue that is itself waiting to commit.
    """
    if max_wait_seconds is not None and (isinstance(max_wait_seconds, bool)
            or not isinstance(max_wait_seconds, (int, float))
            or not isfinite(max_wait_seconds) or max_wait_seconds <= 0):
        raise ValueError("max_wait_seconds must be positive and finite")
    deadline = time.monotonic() + max_wait_seconds if max_wait_seconds is not None else None
    with _enqueue_admission():
        acquired = (_enqueue_lock.acquire() if deadline is None else
                    _enqueue_lock.acquire(timeout=max(0, deadline - time.monotonic())))
        if not acquired:
            raise JobExecutionCapacityFull("JOB_TARGET_ADMISSION_BUSY")
        try:
            if db.new or db.dirty or db.deleted:
                raise RuntimeError("JOB_TARGET_UNEXPECTED_WRITES")
            try:
                db.rollback()
                if db.get_bind().dialect.name == "postgresql":
                    from app.db.postgres_coordination import reserve_jobs
                    if not reserve_jobs(db.connection(), deadline=deadline):
                        raise JobExecutionCapacityFull("JOB_TARGET_ADMISSION_BUSY")
                elif deadline is None:
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise JobExecutionCapacityFull("JOB_TARGET_ADMISSION_BUSY")
                    connection = db.connection()
                    previous_timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
                    try:
                        connection.exec_driver_sql(f"PRAGMA busy_timeout={max(1, int(remaining * 1000))}")
                        try:
                            connection.exec_driver_sql("BEGIN IMMEDIATE")
                        except OperationalError as exc:
                            if ((getattr(exc.orig, "sqlite_errorcode", 0) or 0) & 255) in {5, 6}:
                                # Only acquisition failed; no business mutation
                                # or worker submission has happened inside yield.
                                raise JobExecutionCapacityFull("JOB_TARGET_ADMISSION_BUSY") from exc
                            raise
                    finally:
                        # Restore before yielding: the owner may commit/close
                        # this connection. Never change subsequent DB policy.
                        connection.exec_driver_sql(f"PRAGMA busy_timeout={int(previous_timeout)}")
                yield
            finally:
                db.rollback()
        finally:
            _enqueue_lock.release()


def continue_job(db: Session, *, job_id: int, task: JobTask,
                 expected_result_json=_UNSET, expected_request_json=_UNSET, request: dict | None = None) -> bool:
    """Rearm one terminal JobRun, retaining its durable owner checkpoint.

    The caller owns eligibility/cooldown. CAS prevents simultaneous continuation;
    the existing admission fence and queued-pause codec still own execution.
    """
    with _enqueue_admission():
        job = get_job(db, job_id)
        previous = _from_json(job.result_json)
        effective_request = request if request is not None else _from_json(job.request_json)
        target = db.query(JobRun).filter(JobRun.id == job_id, JobRun.status.in_(TERMINAL_STATUSES))
        if expected_result_json is not _UNSET:
            target = target.filter(JobRun.result_json == expected_result_json)
        if expected_request_json is not _UNSET:
            target = target.filter(JobRun.request_json == expected_request_json)
        changed = target.update({
                JobRun.status: "queued", JobRun.ended_at: None,
                JobRun.error_message: None, JobRun.updated_at: utc_now(),
                JobRun.message: "Queued bounded continuation.",
                **({JobRun.request_json: _to_json(request)} if request is not None else {}),
            }, synchronize_session=False)
        db.commit()
        if not changed:
            return False
        try:
            _submit_requested_task(task, job_id, (), effective_request)
        except JobExecutionCapacityFull as exc:
            if str(exc) != "TW_HISTORICAL_REPAIR_DEFERRED":
                raise
            _persist_job_pause(job_id, task, (), "default", {"safe_point": "not_started"},
                               reason="default_capacity")
            _resume_ready_tasks()
        except JobAdmissionClosed:
            _persist_job_pause(job_id, task, (), _task_execution_lane(task), {"safe_point": "not_started"})
        except Exception as exc:
            fail_job(db, job_id, error_message=f"Failed to submit continuation: {exc}", result=previous)
        return True


def shutdown_job_executor(wait: bool = False) -> None:
    # Permanently fence this process and retain executor identity. Runtime uses
    # async drain_job_executor. A timeout never cancels a running transaction.
    begin_job_drain()
    if wait:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("Use async drain_job_executor on the event loop")
        deadline = time.monotonic() + 30.0
        while not job_drain_status().drained:
            if time.monotonic() >= deadline:
                raise TimeoutError("Job executor drain deadline exceeded")
            time.sleep(0.01)
    with _executor_lock:
        executors = list(_materialization_executors.values())
        if _executor is not None:
            executors.append(_executor)
    for executor in executors:
        executor.shutdown(wait=False, cancel_futures=False)
    from app.jobs.postgres_readers import research_readers
    research_readers.shutdown()


def mark_interrupted_jobs(db: Session) -> int:
    from app.jobs.backfill_tasks import interrupted_quantity_descriptor
    from app.jobs.taiwan_intraday_demand import is_restart_handoff
    from app.jobs.job_types import TAIWAN_HISTORICAL_INPUT_REPAIR_JOB_TYPE

    jobs = (
        db.query(JobRun)
        .filter(JobRun.status.in_({"queued", "running"}))
        .all()
    )

    if not jobs:
        return 0

    now = utc_now()

    interrupted = 0
    for job in jobs:
        if is_restart_handoff(job):
            continue
        if job.job_type == TAIWAN_HISTORICAL_INPUT_REPAIR_JOB_TYPE:
            from app.jobs.taiwan_historical_input_repair import run_taiwan_historical_input_repair_job
            descriptor = describe(run_taiwan_historical_input_repair_job, (), "default")
            descriptor.update(previous_status="queued", previous_result=_from_json(job.result_json),
                              checkpoint={"safe_point": "not_started"})
            validate(descriptor)
            result = {"status": "partial", "reason": "restart_paused", RESUME_KEY: descriptor}
            job.status = "paused"
            job.result_json = _to_json(result)
            job.result_summary_json = _to_result_summary_json(result)
            job.updated_at = now
            continue
        descriptor = interrupted_quantity_descriptor(db, job)
        if descriptor is not None:
            result = {"status": "partial", "reason": "restart_quantity_recovery", RESUME_KEY: descriptor}
            job.status = "paused"
            job.result_json = _to_json(result)
            job.result_summary_json = _to_result_summary_json(result)
            job.message = "Resuming original missing-only daily price obligation after restart."
            job.updated_at = now
            continue
        interrupted += 1
        job.status = "error"
        job.error_message = "Job interrupted by application restart."
        job.message = "Job stopped before completion."
        job.ended_at = now
        job.updated_at = now

    db.commit()
    return interrupted


def start_job(db: Session, job_id: int, message: str | None = None, *, refresh: bool = True) -> JobRun:
    job = get_job(db, job_id)
    now = utc_now()
    job.status = "running"
    job.started_at = job.started_at or now
    job.updated_at = now

    if message is not None:
        job.message = message

    db.commit()
    if refresh:
        db.refresh(job)
    return job


def update_progress(
    db: Session,
    job_id: int,
    current: int | None = None,
    total: int | None = None,
    message: str | None = None,
    *,
    refresh: bool = True,
) -> JobRun:
    job = get_job(db, job_id)
    job.status = "running"
    job.updated_at = utc_now()

    if current is not None:
        job.progress_current = max(current, 0)

    if total is not None:
        job.progress_total = max(total, 1)

    if message is not None:
        job.message = message

    db.commit()
    if refresh:
        db.refresh(job)
    return job


def complete_job(
    db: Session,
    job_id: int,
    result: Any = None,
    message: str | None = None,
) -> JobRun:
    job = get_job(db, job_id)
    now = utc_now()
    job.status = "success"
    public_status = _public_job_status(job.status, result)
    if public_status == "completed":
        job.progress_current = max(job.progress_current, job.progress_total)
    job.message = message or _completion_message(result, public_status)
    job.error_message = None
    job.result_json = _to_json(result)
    job.result_summary_json = _to_result_summary_json(result)
    job.ended_at = now
    job.updated_at = now

    db.commit()
    db.refresh(job)
    return job


def fail_job(
    db: Session,
    job_id: int,
    error_message: str,
    result: Any = None,
) -> JobRun:
    db.rollback()
    job = get_job(db, job_id)
    _set_failed(job, error_message, result)
    db.commit()
    db.refresh(job)
    return job


def _set_failed(job: JobRun, error_message: str, result: Any) -> None:
    job.status = "error"
    job.error_message = error_message
    job.message = "Job failed."
    job.result_json = _to_json(result)
    job.result_summary_json = _to_result_summary_json(result)
    job.ended_at = job.updated_at = utc_now()


def _record_worker_failure(db, job_id, message, result=None):
    try:
        run_with_sqlite_write_retry(db, lambda: fail_job(db, job_id, error_message=message, result=result))
    except SqliteWriteBusyError:
        defer_tw_worker_failure(job_id, message, result)
        raise


def defer_tw_worker_failure(job_id, message, result):
    """Only the exact registered worker can attest its own failed terminal write."""
    token = current_job_stop.get()
    if token is None or token.job_id != job_id:
        return
    if (_is_tw_eod(token.task_identity, token.task_args) or
            token.task_identity == ("app.jobs.taiwan_intraday_demand", "run_consumer_demand")):
        with _executor_lock:
            _deferred_failures[job_id] = (message, result)


def deferred_worker_failure_ids() -> tuple[int, ...]:
    with _executor_lock:
        return tuple(_deferred_failures)


def reconcile_failed_worker(db: Session, job: JobRun) -> bool:
    """Called inside target admission, before returning an active duplicate."""
    job_id = job.id
    with _executor_lock:
        failure = _deferred_failures.get(job_id)
        if failure is None:
            return False
        if job.status not in ACTIVE_STATUSES:
            # Another disposition already committed under this Job ID.
            _deferred_failures.pop(job_id, None)
            return False
    # Keep the caller's BEGIN IMMEDIATE reservation through disposition.
    _set_failed(job, *failure)
    db.commit()
    with _executor_lock:
        _deferred_failures.pop(job_id, None)
    return True


def _publish_job_transition(db: Session, action):
    if db.get_bind().dialect.name != "sqlite":
        return action()
    if db.new or db.dirty or db.deleted or (
        db.in_transaction() and db.connection().connection.driver_connection.in_transaction
    ):
        # Preserve the existing atomic commit if the worker already flushed or
        # staged domain writes. Never roll them back to retry a journal update.
        return action()
    return run_with_sqlite_write_retry(db, action, reset_session_before_attempt=True, reserve_writer=True, reserve_job_target=True)


def run_tracked_job(job_id: int, worker: JobWorker, *, expected_job_type: str | None = None) -> None:
    db = SessionLocal()

    def progress(
        current: int | None = None,
        total: int | None = None,
        message: str | None = None,
    ) -> None:
        _publish_job_transition(db, lambda: update_progress(
            db=db,
            job_id=job_id,
            current=current,
            total=total,
            message=message,
            refresh=False,
        ))

    try:
        if expected_job_type is not None:
            bound = db.get(JobRun, job_id)
            if bound is None or bound.job_type != expected_job_type:
                logger.error("Worker identity mismatch job=%s expected=%s", job_id, expected_job_type)
                return
        # The worker consumes neither returned row. A post-commit refresh would
        # autobegin and keep a connection checked out across provider calls.
        _publish_job_transition(db, lambda: start_job(db, job_id, message="Job started.", refresh=False))
        result = worker(db, progress)
        _publish_job_transition(db, lambda: complete_job(db, job_id, result=result))
    except (BackfillContextChanged, JobPaused):
        raise
    except JobExecutionError as exc:
        message, failed_result = str(exc), exc.result
        _record_worker_failure(db, job_id, message, result=failed_result)
        logger.warning("Tracked job %s failed its outcome contract: %s", job_id, exc)
    except Exception as exc:
        message = str(exc)
        _record_worker_failure(db, job_id, message)
        logger.exception("Tracked job %s failed.", job_id)
    finally:
        try:
            db.close()
        except Exception as exc:
            raise JobQuiescenceUnknown("JOB_SESSION_CLOSE_UNKNOWN") from exc
