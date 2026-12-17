"""Single-instrument consumer episodes on the canonical Taiwan bootstrap job.

SQLite admission is cross-connection safe. Dispatch/recovery still require one
runtime owner (the application's existing interrupted-job startup policy).
Viewer acquisition retries require a subsequent valid viewer heartbeat. An
unstarted capacity handoff can resume through the original command dispatcher
within its unchanged deadline. Reads never dispatch or grant an IO budget.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from threading import Event
from typing import Callable

from sqlalchemy import case, func, text, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.db.query_expressions import json_integer
from app.db.models import JobRun, StockMaster, TaiwanIntradayRepairItem, TaiwanIntradaySchedulerState
from app.db.write_coordination import SqliteWriteBusyError, run_with_sqlite_write_retry
from app.jobs import service as jobs
from app.jobs.job_types import TAIWAN_INTRADAY_BAR_BOOTSTRAP_JOB_TYPE as JOB_TYPE
from app.market.trading_calendar import TAIWAN_TZ, is_taiwan_trading_day, taiwan_market_session_phase, taiwan_presentation_session
from app.market.tw_bar_service import TaiwanBarService, missing_taiwan_bar_ranges
from app.market.tw_intraday_acquisition import TaiwanIntradayAcquisitionExecutor
from app.market.tw_intraday_platform import refresh_taiwan_intraday_bars
from app.market.tw_intraday_capabilities import MATERIALIZATION_TARGET_PREFIX as PREFIX, minute_materialization_target
from app.market.tw_instrument import resolve_taiwan_instrument
from app.market_data.contracts import InstrumentType
from app.market_data.policies import RealtimePolicy
from app.market_data.integration_contracts import RequestBounds
from app.market_data.gateway import PostAcquisitionError


INDEX_NAME = "uq_job_run_tw_intraday_active_demand"
VERSION = "tw.intraday.demand.v1"
RETRY_DELAYS = (15, 30)
_background_capacity_wait = Event()
ORIGINS = {"viewer", "ai", "scheduler", "close_tail", "completed_session_repair", "completed_session", "operator", "front"}
COMPLETED_BACKOFF_KEY = "tw-completed-materialization:backoff"
RESTART_HANDOFF_KEY = "restart_unstarted_v1"
FAILURE_STAGES = frozenset({"admission", "dispatch", "pre_reread", "acquisition", "persistence", "validation", "reread_resolve", "post_reread", "finalization"})
FAILURE_TYPES = frozenset({"Exception", "TimeoutError", "ConnectionError", "JSONDecodeError", "ValueError", "TypeError", "KeyError", "RuntimeError", "OperationalError", "IntegrityError", "ValidationError", "JobExecutionCapacityFull"})
FAILURE_REASONS = frozenset({"TW_INTRADAY_DEMAND_SUBMIT_FAILED", "TW_INTRADAY_DEMAND_TIMEOUT", "TW_INTRADAY_DEMAND_ACQUISITION_FAILED", "CANONICAL_PERSISTENCE_REJECTED", "TW_INTRADAY_DEMAND_FAILED"})


def safe_demand_failure(value: object) -> dict | None:
    """Allowlisted diagnostic projection; never expose exception text or paths."""
    def allowed(item: object, values) -> str | None:
        return item if isinstance(item, str) and item in values else None
    if not isinstance(value, dict) or allowed(value.get("reason_code"), FAILURE_REASONS) is None:
        return None
    attempt = value.get("attempt_count")
    return {
        "reason_code": value["reason_code"],
        "stage": allowed(value.get("stage"), FAILURE_STAGES),
        "subphase": allowed(value.get("subphase"), {"parse", "provider_or_parse", "queue_full", "submit"}),
        "error_type": allowed(value.get("error_type"), FAILURE_TYPES),
        "attempt_count": attempt if type(attempt) is int and 0 <= attempt <= 3 else None,
    }


def _record_failure(result: dict, *, reason: str, stage: str, exc: Exception | None = None,
                    subphase: str | None = None) -> None:
    cause = exc.__cause__ if isinstance(exc, PostAcquisitionError) and exc.__cause__ else exc
    name = type(cause).__name__ if cause is not None else None
    result["last_failure"] = safe_demand_failure({
        "reason_code": reason, "stage": stage,
        "subphase": "parse" if isinstance(cause, json.JSONDecodeError) else subphase,
        "error_type": name if name in FAILURE_TYPES else "Exception" if cause else None,
        "attempt_count": result.get("attempt_count", 0),
    })


def is_restart_handoff(job: JobRun) -> bool:
    """Only an original-owner queued disposition survives startup cleanup."""
    request, result = materialization_request(job), _decode(job.result_json)
    return (job.status == "queued" and request is not None
            and result.get(RESTART_HANDOFF_KEY) is True and _valid_handoff_budget(request, result))


def _valid_handoff_budget(request: dict, result: dict) -> bool:
    for key, limit in (("attempt_count", "max_attempts"), ("external_call_budget_used", "max_external_calls")):
        if type(result.get(key)) is not int or not 0 <= result[key] <= request[limit]:
            return False
    actual = result.get("external_call_count")
    if actual is not None and (type(actual) is not int or not 0 <= actual <= result["external_call_budget_used"]):
        return False
    try:
        retry = result.get("next_retry_at")
        if retry is not None and datetime.fromisoformat(retry).utcoffset() is None:
            return False
    except (TypeError, ValueError):
        return False
    return True


def _requeue_unstarted(db: Session, job: JobRun, *,
                       capacity_failure: jobs.JobExecutionCapacityFull | None = None) -> None:
    job_id = job.id
    for _ in range(5):
        # The claim is already committed and no callable was submitted. End
        # the refresh's read snapshot before reserving this writer transaction;
        # a competing SQLite writer must not strand the unstarted running claim.
        db.rollback()
        try:
            if db.get_bind().dialect.name == "postgresql":
                from app.db.postgres_coordination import reserve_jobs
                if not reserve_jobs(db.connection()):
                    raise TimeoutError("TW_INTRADAY_UNSTARTED_CLAIM_BUSY")
            else:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError as exc:
            db.rollback()
            if getattr(exc.orig, "sqlite_errorcode", 0) & 255 in {5, 6}:
                continue
            raise
        job = db.get(JobRun, job_id, populate_existing=True)
        request = materialization_request(job)
        if request is None or job.status != "running" or not _valid_handoff_budget(request, _decode(job.result_json)):
            raise RuntimeError("TW_INTRADAY_UNSTARTED_CLAIM_CHANGED")
        original = job.result_json
        result = _decode(original)
        result[RESTART_HANDOFF_KEY] = True
        if capacity_failure is not None:
            # Capacity refusal precedes callable submission. Preserve this
            # episode, consumed quota and provider cooldown; only defer dispatch.
            retry_at = _now()
            for key in ("next_retry_at", "retry_not_before_at"):
                if result.get(key):
                    retry_at = max(retry_at, _aware(datetime.fromisoformat(result[key])))
            result.update(next_retry_at=retry_at.isoformat(), reason_code="TW_INTRADAY_DEMAND_CAPACITY_WAIT")
            result.pop("status", None)
            _record_failure(result, reason="TW_INTRADAY_DEMAND_SUBMIT_FAILED",
                stage="dispatch", subphase="queue_full", exc=capacity_failure)
        changed = db.execute(update(JobRun).where(
            JobRun.id == job.id, JobRun.status == "running",
            JobRun.request_json == job.request_json, JobRun.result_json == original,
        ).values(status="queued", result_json=json.dumps(result), updated_at=_now(),
                 started_at=job.started_at if result.get("attempt_count") else None,
                 message="Unstarted attempt returned to original demand dispatcher."),
            execution_options={"synchronize_session": False}).rowcount
        db.commit()
        db.refresh(job)
        if changed == 1:
            if capacity_failure is not None and request["consumer"] in {"scheduler", "close_tail", "completed_session_repair"}:
                _background_capacity_wait.set()
            return
        # A concurrent goal merge must not strand an unsubmitted running claim.
        # Revalidate the same episode; never replace its request or budget.
    raise RuntimeError("TW_INTRADAY_UNSTARTED_CLAIM_CHANGED")


def requeue_unstarted_consumer_demand(job_id: int) -> None:
    """Invoked only by JobService before this submitted callable has started."""
    with jobs.SessionLocal() as db:
        _requeue_unstarted(db, jobs.get_job(db, job_id))


def completed_lane_backoff(db: Session) -> datetime | None:
    """Durable lane throttle, never acquired or changed by a read."""
    row = db.get(TaiwanIntradaySchedulerState, COMPLETED_BACKOFF_KEY, populate_existing=True)
    value = _decode(row.state_json).get("retry_not_before_at") if row else None
    return datetime.fromisoformat(value) if value else None


def _record_completed_backoff(db: Session, until: datetime) -> None:
    # Earlier workers can leave an explicit local offset in the checkpoint.
    # Compare instants rather than sorting their string representations.
    until = until.astimezone(timezone.utc)
    payload = json.dumps({"retry_not_before_at": until.isoformat()})
    insert_state = insert
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as insert_state
    statement = insert_state(TaiwanIntradaySchedulerState).values(key=COMPLETED_BACKOFF_KEY,
        state_json=payload, revision=0, updated_at=_now())
    _commit_episode_update(db, statement.on_conflict_do_update(index_elements=["key"],
        set_={"state_json": payload, "revision": TaiwanIntradaySchedulerState.revision + 1,
              "updated_at": _now()},
        where=func.julianday(func.json_extract(TaiwanIntradaySchedulerState.state_json, "$.retry_not_before_at"))
        < func.julianday(until.isoformat())))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Taiwan intraday demand time must be timezone-aware")
    return value


def _decode(value: str | None) -> dict:
    try:
        parsed = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _target(request: dict) -> str:
    return minute_materialization_target(request["venue"], request["stock_id"], request["trade_date"])


def materialization_request(job: JobRun) -> dict | None:
    """Validate one canonical series identity, including legacy v1 episodes."""
    request = _decode(job.request_json)
    try:
        if (
            job.job_type != JOB_TYPE
            or request.get("contract_version") != VERSION
            or request.get("market") != "TW"
            or request.get("venue") not in {"TWSE", "TPEX"}
            or not isinstance(request.get("stock_id"), str)
            or not 4 <= len(request["stock_id"]) <= 12
            or not request["stock_id"].isascii()
            or not request["stock_id"].isalnum()
            or request.get("dataset") != "tw.intraday.1m"
            or request.get("operation") != "tw.refresh_intraday_bars"
            or request.get("interval") != "1m"
            or request.get("consumer") not in ORIGINS
            or request.get("mode", "current_session") not in {"current_session", "completed_session", "completed_session_repair"}
            or request.get("realtime_policy", "prefer_live") not in {"prefer_live", "require_live"}
            or request.get("max_attempts") not in {1, 3}
            or not isinstance(request.get("max_external_calls"), int)
            or not 1 <= request["max_external_calls"] <= 6
            or "symbols" in request
            or job.target != _target(request)
        ):
            return None
        date.fromisoformat(request["trade_date"])
        if "repair_days" in request:
            from app.market.tw_intraday_platform import COMPLETED_SESSIONS_PER_PAGE
            days = request["repair_days"]
            if (request["consumer"] != "completed_session_repair" or not isinstance(days, list)
                    or not 1 < len(days) <= COMPLETED_SESSIONS_PER_PAGE or request["trade_date"] not in days
                    or [date.fromisoformat(d).isoformat() for d in days] != sorted(set(days))):
                return None
        _aware(datetime.fromisoformat(request["expires_at"]))
    except (ValueError, TypeError, KeyError):
        return None
    return request


def consumer_request(job: JobRun) -> dict | None:
    # Origin does not change public access to a validated single-instrument job.
    # refresh_status owns the explicit redacted outward field allowlist.
    return materialization_request(job)


def _admit_instrument(db: Session, stock_id: str):
    instrument = resolve_taiwan_instrument(db, stock_id)
    if instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
        raise ValueError("Intraday demand requires one active ordinary stock or ETF")
    master = db.query(StockMaster).filter(StockMaster.stock_id == instrument.symbol).first()
    if master is None or not master.is_active:
        raise ValueError("Intraday demand requires one active ordinary stock or ETF")
    return instrument


def _require_index(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        from app.db.postgres_coordination import has_job_index
        if has_job_index(db, INDEX_NAME):
            return
        raise RuntimeError("TW_INTRADAY_DEMAND_SCHEMA_NOT_READY")
    if db.get_bind().dialect.name != "sqlite":
        raise RuntimeError("TW_INTRADAY_DEMAND_SCHEMA_NOT_READY")
    definition = db.execute(text(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=:name"
    ), {"name": INDEX_NAME}).scalar()
    # Check the actual constraint, not an Alembic version or same-named index.
    normalized = "".join(str(definition or "").lower().split()).replace('"', '')
    expected = (
        "createuniqueindex" + INDEX_NAME + "onjob_run(job_type,target)where"
        "job_type='tw.bootstrap_intraday_base_1m'and"
        "substr(target,1,10)='tw-demand:'andstatusin('queued','running')"
    )
    if normalized != expected:
        raise RuntimeError("TW_INTRADAY_DEMAND_SCHEMA_NOT_READY")


def _reuse_until(job: JobRun, request: dict) -> datetime:
    expires = datetime.fromisoformat(request["expires_at"])
    cooldown = _decode(job.result_json).get("retry_not_before_at")
    return max(expires, datetime.fromisoformat(cooldown)) if cooldown else expires


def _reread(db: Session, request: dict, now: datetime) -> dict:
    target = date.fromisoformat(request["trade_date"])
    completed = now >= datetime.combine(target, time(13, 30), tzinfo=TAIWAN_TZ)
    if completed or target != taiwan_presentation_session(now)["trade_date"]:
        series = TaiwanBarService(db).read_bars(
            instrument_id=request["stock_id"], interval="1m",
            from_time=datetime.combine(target, time(9), tzinfo=TAIWAN_TZ),
            to_time=datetime.combine(target, time(13, 30), tzinfo=TAIWAN_TZ),
            requested_at=now,
        )
        manifest = next((item for item in series.session_resolution if item.trade_date == target), None)
        count = sum(bar.start_at.astimezone(TAIWAN_TZ).date() == target for bar in series.bars)
        ready = bool(manifest and manifest.market_semantics_usable
            and manifest.coverage_status.value == "ready")
        buckets = tuple(item for item in series.bucket_coverage if item.expected_by_trading_policy
            and item.bucket_start.astimezone(TAIWAN_TZ).date() == target)
        return {"reread_trade_date": target.isoformat(), "current_session_bar_count": count,
                "reread_ready": ready, "snapshot_phase": "ready" if ready else "degraded",
                "coverage_status": manifest.coverage_status.value if manifest else "missing",
                "target_covered_bucket_count": sum(item.status.value in {"observed_trade", "verified_no_trade"} for item in buckets),
                "target_expected_bucket_count": len(buckets),
                "verified_no_trade_bucket_count": sum(item.status.value == "verified_no_trade" for item in buckets),
                "missing_ranges": [gap.model_dump(mode="json") for gap in missing_taiwan_bar_ranges(buckets)],
                "snapshot_revision": series.identity.series_revision}
    series = TaiwanBarService(db).read_current_session_bars(
        instrument_id=request["stock_id"], interval="1m", requested_at=now,
        bypass_snapshot_cache=True,
    )
    coverage = series.current_session_coverage
    same_date = bool(coverage and coverage.trade_date.isoformat() == request["trade_date"])
    count = coverage.snapshot_bar_count if same_date else 0
    target_end = datetime.fromisoformat(request["desired_coverage_end_at"]) if request.get("desired_coverage_end_at") else None
    target_buckets = tuple(item for item in series.bucket_coverage
        if item.expected_by_trading_policy and (target_end is None or item.bucket_end <= target_end))
    covered = sum(item.status.value in {"observed_trade", "verified_no_trade"} for item in target_buckets)
    manifest = next((item for item in series.session_resolution if item.trade_date == target), None)
    # A disposition minute outside the instrument's matching schedule still
    # advances the evaluated horizon, without becoming a required trading bar.
    evaluated_to = max((item.bucket_end for item in series.bucket_coverage
                        if item.bucket_start.astimezone(TAIWAN_TZ).date() == target), default=None)
    ready = bool(same_date and target_buckets and covered == len(target_buckets)
        and manifest and manifest.market_semantics_usable
        and (target_end is None or evaluated_to is not None and evaluated_to >= target_end))
    if request.get("realtime_policy") == "require_live":
        # Validate policy through the canonical resolver; never equate full bars with live.
        from app.market.intraday_repository import TaiwanIntradayBarRepository
        from app.market.tw_intraday_platform import build_taiwan_intraday_requirement
        from app.market_data.gateway import MarketDataGateway
        requirement = build_taiwan_intraday_requirement(
            instrument=resolve_taiwan_instrument(db, request["stock_id"]), interval="1m",
            range_value="1d", policy=RealtimePolicy.REQUIRE_LIVE, requested_at=now, acquiring=False)
        resolved = MarketDataGateway().resolve_bars(requirement, reader=TaiwanIntradayBarRepository(db))
        ready = ready and resolved.resolved.health.status.value in {"selected", "fallback"}
    return {
        "reread_trade_date": coverage.trade_date.isoformat() if coverage else None,
        "current_session_bar_count": count,
        "reread_ready": ready,
        "snapshot_phase": coverage.snapshot_phase.value if coverage else "missing",
        "snapshot_revision": coverage.snapshot_revision if same_date else None,
        "target_coverage_end_at": target_end.isoformat() if target_end else None,
        "target_covered_bucket_count": covered,
        "verified_no_trade_bucket_count": sum(item.status.value == "verified_no_trade" for item in target_buckets),
        "missing_ranges": [gap.model_dump(mode="json") for gap in missing_taiwan_bar_ranges(target_buckets)],
        "market_semantics_usable": bool(manifest and manifest.market_semantics_usable),
        "target_expected_bucket_count": len(target_buckets),
        "latest_tail_missing_bucket_count": sum(
            item.status.value == "missing_evidence" for item in series.bucket_coverage
            if target_end is not None and item.bucket_start >= target_end),
    }


def _needs_opening_quote(db, request, result, instrument, now):
    """Ask for first-trade evidence once bars exist after a missing opening."""
    gaps = result.get("missing_ranges") or []
    if (not gaps or not result.get("current_session_bar_count")
            or request["trade_date"] != now.date().isoformat()
            or taiwan_market_session_phase(now) not in {"regular", "closing_auction"}):
        return False
    from app.market.trading_calendar import TAIWAN_SESSION_OPEN_TIME
    if datetime.fromisoformat(gaps[0]["start_at"]).astimezone(TAIWAN_TZ) != datetime.combine(
            now.date(), TAIWAN_SESSION_OPEN_TIME, TAIWAN_TZ):
        return False
    from app.config import settings
    from app.market.public_quote_repository import TaiwanPublicQuoteRepository
    if not settings.fugle_api_key:
        return False
    evidence = TaiwanPublicQuoteRepository(db).load_opening_quote_evidence(
        instrument, trade_date=now.date(), requested_at=now)
    return not any(q.first_trade_at or (q.lineage.provider == "fugle_marketdata"
        and q.last_trade_price is not None) for q in evidence)


def _needs_tpex_regular_activity(db, request, result, instrument, now):
    if (instrument.venue != "TPEX" or instrument.instrument_type.value != "stock"
            or request.get("repair_days") or request.get("consumer") not in {
                "completed_session", "completed_session_repair"}
            or not result.get("current_session_bar_count") or not result.get("missing_ranges")):
        return False
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.taiwan_rules import taiwan_daily_price_release_at

    day = date.fromisoformat(request["trade_date"])
    return (now >= taiwan_daily_price_release_at(day)
            and TaiwanOfficialDailyBarRepository(db).tpex_regular_activity(day, as_of=now) is None)


def _needs_session_total(db, request, result, instrument, now):
    from app.config import settings
    from app.market.intraday_repository import TaiwanIntradayBarRepository
    if (not settings.fugle_api_key or not result.get("current_session_bar_count")
            or not result.get("missing_ranges") or request.get("consumer") not in {
                "completed_session", "completed_session_repair"}):
        return False
    target = date.fromisoformat(request["trade_date"])
    return (taiwan_presentation_session(now)["trade_date"] == target
            and TaiwanIntradayBarRepository(db).missing_completed_total(instrument, target, now))


def _commit_episode_update(db: Session, statement) -> int:
    """Commit one conditional journal write after releasing its evidence-read snapshot."""
    def write():
        changed = db.execute(statement, execution_options={"synchronize_session": False}).rowcount
        db.commit()
        return changed
    return run_with_sqlite_write_retry(db, write, reset_session_before_attempt=True, reserve_writer=True, reserve_job_target=True)


def _finish(db: Session, job: JobRun, result: dict, reason: str, *, queued_only: bool = False) -> None:
    # Admission may strengthen a running goal. Compare the evaluated request at
    # the write boundary; a late goal must never inherit an older success.
    statuses = ("queued",) if queued_only else ("queued", "running")
    for _ in range(5):
        expected_request = job.request_json
        result["reason_code"] = reason
        result["next_retry_at"] = None
        ready = bool(result.get("reread_ready"))
        result["status"] = "success" if ready else "partial" if result.get("current_session_bar_count", 0) else "failed"
        finished_at = _now().astimezone(timezone.utc)
        changed = _commit_episode_update(db, update(JobRun).where(
            JobRun.id == job.id, JobRun.status.in_(statuses),
            JobRun.request_json == expected_request,
        ).values(status="success" if ready else "error", result_json=json.dumps(result),
                 error_message=None if ready else reason, message=None, ended_at=finished_at, updated_at=finished_at,
                 result_summary_json=jobs._to_result_summary_json(result)))
        db.refresh(job)
        if changed or job.status not in statuses:
            return
        request = materialization_request(job)
        if request is None:
            raise RuntimeError("TW_INTRADAY_DEMAND_INVALID_EPISODE")
        result.update(_reread(db, request, _now()))
        result["reread_count"] = result.get("reread_count", 0) + 1
    # Continually changing requests cannot manufacture a success. Preserve the
    # remaining budget and let the command dispatcher resume the same episode.
    result.update(reread_ready=False, next_retry_at=_now().isoformat())
    _commit_episode_update(db, update(JobRun).where(
        JobRun.id == job.id, JobRun.status.in_(statuses), JobRun.result_json == job.result_json,
    ).values(status="queued", result_json=json.dumps(result), updated_at=_now()))
    db.refresh(job)


def _current_work_needs_background_slots(db, now):
    # The semaphore remains authoritative at submit. Reserve room only for
    # actual due current work sharing this executor, including queued demand.
    origin = func.json_extract(case((func.json_valid(JobRun.request_json) == 1, JobRun.request_json)), "$.consumer")
    active = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target.like(PREFIX + "%"),
        JobRun.status.in_(("queued", "running")),
        (JobRun.status == "running") | origin.in_(("scheduler", "close_tail"))).all()
    occupied = waiting = 0
    for job in active:
        request = materialization_request(job)
        if not request or request["consumer"] not in {"scheduler", "close_tail", "completed_session_repair"}:
            continue
        if job.status == "running":
            occupied += 1
        elif request["consumer"] != "completed_session_repair" and now < datetime.fromisoformat(request["expires_at"]):
            due = _decode(job.result_json).get("next_retry_at")
            if not due or datetime.fromisoformat(due) <= now:
                waiting += 1
    return waiting > 0 and occupied + waiting >= jobs.MARKET_BACKGROUND_MAX_IN_FLIGHT


def _dispatch(db: Session, job: JobRun, now: datetime) -> bool:
    # SQLite strips offsets: normalize before persistence, not after reread.
    now = _aware(now).astimezone(timezone.utc)
    result = _decode(job.result_json)
    request = materialization_request(job)
    if request is None:
        return False
    if now >= datetime.fromisoformat(request["expires_at"]):
        _finish(db, job, result, "TW_INTRADAY_DEMAND_EXPIRED", queued_only=True)
        return False
    next_retry = result.get("next_retry_at")
    if next_retry and now < datetime.fromisoformat(next_retry):
        return False
    if (request["consumer"] == "completed_session_repair"
            and _current_work_needs_background_slots(db, now)):
        return False
    # Only one caller may dispatch this attempt, even across Sessions/processes.
    # The scheduler's observation can precede creation by an entire audit
    # slice. Keep that cutoff for the goal and use the actual admission clock.
    dispatched_at = _now().astimezone(timezone.utc)
    changed = _commit_episode_update(db, update(JobRun).where(
        JobRun.id == job.id, JobRun.status == "queued",
        JobRun.result_json == job.result_json,
    ).values(status="running", message=None, started_at=job.started_at or dispatched_at, updated_at=dispatched_at))
    db.refresh(job)
    if not changed:
        return False
    try:
        request = materialization_request(job) or {}
        background = request.get("consumer") in {"scheduler", "close_tail", "completed_session_repair"}
        jobs.submit_job_task(run_consumer_demand, job.id,
            execution_lane=("market_completed" if request.get("consumer") == "completed_session"
                            else "market_background" if background else "market_interactive"))
    except jobs.JobAdmissionClosed:
        _requeue_unstarted(db, job)
    except jobs.JobExecutionCapacityFull as exc:
        _requeue_unstarted(db, job, capacity_failure=exc)
        # A full lane must not consume the dispatch limit of independent lanes.
        return False
    except Exception as exc:
        reason = "TW_INTRADAY_DEMAND_SUBMIT_FAILED"
        # Only this exact JobService code identifies capacity rejection. Other
        # RuntimeErrors retain their type without exposing arbitrary messages.
        subphase = ("queue_full" if type(exc) is RuntimeError
            and str(exc) == "MARKET_MATERIALIZATION_QUEUE_FULL" else "submit")
        _record_failure(result, reason=reason, stage="dispatch", subphase=subphase, exc=exc)
        jobs.logger.warning("Taiwan demand %s submit failed: %s", job.id, result["last_failure"])
        _finish(db, job, result, reason)
    return True


def _observed_repair_gap(item, request, now):
    """Reuse only the negative read that led to this admission, never proof of success."""
    if (item is None or request["consumer"] != "completed_session_repair"
            or item.stock_id != request["stock_id"] or item.trade_date.isoformat() != request["trade_date"]
            or item.status != "pending" or item.last_reason != "CANONICAL_COVERAGE_INCOMPLETE"
            or item.acquisition_lane != "repair" or not item.scanned_at):
        return None
    scanned = item.scanned_at
    if scanned.tzinfo is None:
        scanned = scanned.replace(tzinfo=TAIWAN_TZ)
    if scanned != now:
        return None
    coverage = _decode(item.coverage_json)
    if coverage.get("reread_ready") is False and coverage.get("reread_trade_date") == request["trade_date"]:
        return coverage
    return None


def enqueue_intraday_materialization_demand(
    db: Session, *, stock_id: str, requested_at: datetime,
    consumer: str, timeout_seconds: float = 180, max_external_calls: int = 6,
    trade_date: str | None = None,
    policy: str = "prefer_live",
    desired_coverage_end_at: datetime | None = None,
    preceding_sessions: int = 0,
    repair_days: tuple[date, ...] = (),
    observed_repair: TaiwanIntradayRepairItem | None = None,
    _admission_retry: int = 0,
) -> tuple[JobRun | None, bool]:
    now = _aware(requested_at).astimezone(TAIWAN_TZ)
    if consumer not in ORIGINS:
        raise ValueError("Unsupported intraday consumer")
    if timeout_seconds < 1 or max_external_calls < 1:
        raise ValueError("Intraday demand requires a positive caller budget")
    target_date = date.fromisoformat(trade_date) if trade_date else taiwan_presentation_session(now)["trade_date"]
    if target_date > now.date() or not is_taiwan_trading_day(target_date):
        raise ValueError("TW_INTRADAY_INVALID_TRADE_DATE")
    session_end = datetime.combine(target_date, time(13, 30), tzinfo=TAIWAN_TZ)
    completed = now >= session_end
    if preceding_sessions and (not completed or consumer != "front" or preceding_sessions < 0):
        raise ValueError("Only completed chart sessions may wait behind earlier sessions")
    if consumer == "completed_session" and not completed:
        raise ValueError("TW_INTRADAY_SESSION_NOT_COMPLETED")
    if not completed and taiwan_market_session_phase(now) not in {"regular", "closing_auction"}:
        return None, False
    if policy not in {"prefer_live", "require_live"}:
        raise ValueError("Unsupported intraday policy")
    if completed and policy == "require_live":
        raise ValueError("TW_INTRADAY_COMPLETED_SESSION_NOT_LIVE")
    coverage_end = min(session_end, now.replace(second=0, microsecond=0))
    if desired_coverage_end_at is not None:
        coverage_end = min(coverage_end, _aware(desired_coverage_end_at).astimezone(TAIWAN_TZ))
    if coverage_end <= datetime.combine(target_date, time(9), tzinfo=TAIWAN_TZ):
        return None, False
    normalized = str(stock_id).strip()
    if not normalized:
        raise ValueError("Intraday demand requires one active ordinary stock")
    try:
        instrument = _admit_instrument(db, normalized)
    except ValueError as exc:
        raise ValueError("Intraday demand requires one active ordinary stock or ETF") from exc
    _require_index(db)
    request = {
        "contract_version": VERSION, "market": "TW", "venue": instrument.venue,
        "instrument_type": instrument.instrument_type.value,
        "stock_id": instrument.symbol, "trade_date": target_date.isoformat(),
        "mode": ("completed_session" if consumer == "completed_session"
                 else "completed_session_repair" if completed else "current_session"),
        "desired_coverage_end_at": coverage_end.isoformat(), "realtime_policy": policy,
        "postcondition_version": "tw.materialization.coverage.v1",
        "dataset": "tw.intraday.1m", "interval": "1m", "consumer": consumer,
        "operation": "tw.refresh_intraday_bars",
        # A single interactive worker drains a chart from the latest session.
        # Queue time must not silently consume every older day's IO allowance.
        "expires_at": (now + timedelta(seconds=min(timeout_seconds, 180) * (1 + preceding_sessions))).isoformat(),
        "max_attempts": 3 if consumer in {"viewer", "scheduler", "close_tail", "completed_session_repair"} else 1,
        "max_external_calls": min(max_external_calls, 6 if consumer in {"viewer", "scheduler", "close_tail", "completed_session_repair"} else 2),
    }
    if repair_days:
        from app.market.tw_intraday_platform import COMPLETED_SESSIONS_PER_PAGE
        if (consumer != "completed_session_repair" or not completed or target_date not in repair_days
                or not 1 < len(repair_days) <= COMPLETED_SESSIONS_PER_PAGE
                or tuple(sorted(set(repair_days))) != repair_days):
            raise ValueError("TW_INTRADAY_INVALID_REPAIR_PAGE")
        # This is a receipt window only. Job identity and postcondition stay
        # single-day, and each adjacent obligation still requires its own audit.
        request["repair_days"] = [d.isoformat() for d in repair_days]
    target = _target(request)
    backoff_until = None
    existing = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target == target).order_by(JobRun.id.desc()).first()
    if existing is not None:
        original = consumer_request(existing)
        if original is None:
            raise RuntimeError("TW_INTRADAY_DEMAND_INVALID_EPISODE")
        expires = _reuse_until(existing, original)
        if (existing.status in {"queued", "running"} and now < expires
                and original.get("desired_coverage_end_at")
                and datetime.fromisoformat(original["desired_coverage_end_at"]) >= coverage_end
                and (policy != "require_live" or original.get("realtime_policy") == "require_live")
                and (not completed or original["mode"].startswith("completed_session"))):
            # The same live episode already owns this goal. Its worker rereads
            # canonical coverage on completion. Avoid another market read and
            # a no-op request UPDATE on every polling admission.
            if existing.status == "queued" and consumer != "ai":
                _dispatch(db, existing, now)
            return existing, False
    # The worker still rereads before any provider IO and after commit.
    evidence = _observed_repair_gap(observed_repair, request, now) or _reread(db, request, now)
    if existing is not None:
        previous_backoff = _decode(existing.result_json).get("retry_not_before_at")
        if previous_backoff and now < datetime.fromisoformat(previous_backoff):
            backoff_until = previous_backoff
        if existing.status in {"queued", "running"}:
            # Strengthen only unsatisfied goals. Never extend the owner's budget/deadline.
            # CAS includes the request so a worker terminalizing cannot lose a new goal.
            for _ in range(5):
                original = materialization_request(existing)
                old_end = datetime.fromisoformat(original.get("desired_coverage_end_at", coverage_end.isoformat()))
                merged = {**original, "desired_coverage_end_at": max(old_end, coverage_end).isoformat()}
                if policy == "require_live":
                    merged["realtime_policy"] = policy
                if completed:
                    merged["mode"] = "completed_session_repair"
                changed = _commit_episode_update(db, update(JobRun).where(JobRun.id == existing.id,
                    JobRun.status.in_(("queued", "running")), JobRun.request_json == existing.request_json
                ).values(request_json=json.dumps(merged)))
                db.refresh(existing)
                if changed or existing.status not in {"queued", "running"}:
                    break
            else:
                raise RuntimeError("TW_INTRADAY_DEMAND_GOAL_MERGE_CONTENTION")
            if existing.status not in {"queued", "running"}:
                # A terminalization winner cannot satisfy an unmerged goal.
                if existing.status == "success" and evidence["reread_ready"]:
                    return existing, False
                expires = now
        elif existing.status == "success":
            # Evidence reuse is distinct from acquisition admission/backoff.
            if evidence["reread_ready"]:
                return existing, False
            expires = now
        elif evidence["reread_ready"]:
            # A stream can satisfy evidence during acquisition backoff. Record a
            # new zero-IO completion without granting another provider budget.
            expires = now
        if now < expires:
            if existing.status == "queued" and consumer != "ai":
                _dispatch(db, existing, now)
            return existing, False
        if existing.status == "running":
            # Do not expire a running callback and admit an overlapping writer.
            # The runtime owner finishes it; startup cleanup handles interruption.
            return existing, False
        if existing.status == "queued":
            _finish(db, existing, _decode(existing.result_json), "TW_INTRADAY_DEMAND_EXPIRED", queued_only=True)
    result = {
        "attempt_count": 0, "external_call_budget_used": 0,
        "external_call_count": 0, "bars_written_count": 0,
        "provider_failure_count": 0, "provider_backoff_count": 0,
        "reread_count": 0, "next_retry_at": None,
    }
    result.update(evidence)
    if preceding_sessions:
        result[RESTART_HANDOFF_KEY] = True
    result["reread_count"] = 1
    if backoff_until:
        result["retry_not_before_at"] = backoff_until
    def insert_episode():
        job = jobs.create_job_record(db, JOB_TYPE, target=target, request=request, progress_total=request["max_attempts"])
        job.created_at = job.updated_at = _now().astimezone(timezone.utc)
        job.result_json = json.dumps(result)
        db.flush()
        # The winner can finish between the admission SELECT and this INSERT.
        # Under the acquired SQLite writer lock, preserve its episode cooldown
        # instead of creating another immediately successful/failed job.
        previous = db.query(JobRun).filter(
            JobRun.job_type == JOB_TYPE, JobRun.target == target, JobRun.id < job.id,
        ).order_by(JobRun.id.desc()).first()
        prior_request = consumer_request(previous) if previous is not None else None
        if prior_request is not None and (
            (previous.status == "success" and evidence["reread_ready"])
            or (previous.status != "success" and not evidence["reread_ready"] and now < _reuse_until(previous, prior_request))
        ):
            previous_id = previous.id
            db.rollback()
            return previous_id, False
        job_id = job.id
        db.commit()
        return job_id, True
    try:
        job_id, created = run_with_sqlite_write_retry(db, insert_episode, reset_session_before_attempt=True,
                                                      reserve_writer=True, reserve_job_target=True)
        job = jobs.get_job(db, job_id)
        if not created:
            return job, False
    except IntegrityError:
        db.rollback()
        winner = jobs.find_active_job_by_target(db, JOB_TYPE, target)
        if winner is None:
            # The winning worker may already have terminalized while this
            # connection rolled back its conflicting insert.
            winner = db.query(JobRun).filter(
                JobRun.job_type == JOB_TYPE, JobRun.target == target,
            ).order_by(JobRun.id.desc()).first()
        if winner is None or consumer_request(winner) is None:
            raise
        # The concurrent winner may carry an earlier/weaker goal or may have
        # terminalized. Re-enter the bounded admission check to merge/reread;
        # returning it directly could falsely satisfy this caller's new goal.
        if _admission_retry >= 4:
            raise RuntimeError("TW_INTRADAY_DEMAND_ADMISSION_CONTENTION")
        return enqueue_intraday_materialization_demand(
            db, stock_id=stock_id, requested_at=requested_at, consumer=consumer,
            timeout_seconds=timeout_seconds, max_external_calls=max_external_calls,
            trade_date=trade_date, policy=policy,
            desired_coverage_end_at=desired_coverage_end_at, preceding_sessions=preceding_sessions,
            repair_days=repair_days, _admission_retry=_admission_retry + 1,
        )
    if evidence["reread_ready"]:
        _finish(db, job, result, "CANONICAL_COVERAGE_READY")
    elif backoff_until:
        _finish(db, job, result, "TW_INTRADAY_DEMAND_PROVIDER_BACKOFF")
    else:
        _dispatch(db, job, now)
    return job, True


def enqueue_consumer_demand(db: Session, *, stock_id: str, requested_at: datetime,
                            consumer: str, timeout_seconds: float = 180,
                            max_external_calls: int = 6, trade_date: str | None = None,
                            policy: str = "prefer_live") -> tuple[JobRun | None, bool]:
    """Consumer command facade; historical requests share the same durable owner."""
    if consumer not in {"viewer", "ai"}:
        raise ValueError("Unsupported intraday consumer")
    return enqueue_intraday_materialization_demand(db, stock_id=stock_id,
        requested_at=requested_at, consumer=consumer, timeout_seconds=timeout_seconds,
        max_external_calls=max_external_calls, trade_date=trade_date, policy=policy)


def _completed_demand_reread(db, request, now):
    """Reuse the audit's canonical day read, never its admission or acquisition."""
    from app.jobs.postgres_readers import completed_read
    from app.jobs.taiwan_intraday_repair import _coverage_revision, _matches_coverage, _read_completed_coverage

    target = date.fromisoformat(request["trade_date"])
    if (request.get("consumer") in {"completed_session", "completed_session_repair"}
            and now >= datetime.combine(target, time(13, 30), tzinfo=TAIWAN_TZ)):
        symbol = request["stock_id"]
        result = completed_read(db, _read_completed_coverage, symbol, target, now)
        canonical = dict(stock_id=symbol, trade_date=target.isoformat(), realtime_policy="prefer_live")
        if result and _matches_coverage(result, canonical, now, _coverage_revision(db, symbol)):
            return result[3]
    return _reread(db, request, now)


def run_consumer_demand(job_id: int) -> None:
    db = jobs.SessionLocal()
    result = {}
    stage = "admission"
    try:
        job = jobs.get_job(db, job_id)
        request = consumer_request(job)
        if request is None or job.status != "running":
            return
        instrument = _admit_instrument(db, request["stock_id"])
        if instrument.venue != request["venue"]:
            _finish(db, job, _decode(job.result_json), "TW_INTRADAY_DEMAND_INSTRUMENT_UNAVAILABLE")
            return
        now = _now()
        result = _decode(job.result_json)
        result.pop(RESTART_HANDOFF_KEY, None)
        remaining = int((datetime.fromisoformat(request["expires_at"]) - now).total_seconds())
        calls = min(2, request["max_external_calls"] - result.get("external_call_budget_used", 0))
        repair_days = tuple(date.fromisoformat(d) for d in request.get("repair_days", ()))
        if repair_days:
            # Exactly one planned resource serves this page.
            calls = min(calls, 1)
        if remaining < 1 or calls < 1:
            _finish(db, job, result, "TW_INTRADAY_DEMAND_EXPIRED")
            return
        stage = "pre_reread"
        result.update(_completed_demand_reread(db, request, now))
        result["reread_count"] += 1
        if result["reread_ready"]:
            _finish(db, job, result, "CANONICAL_CURRENT_SESSION_READY")
            return
        before_coverage = {key: result.get(key) for key in (
            "snapshot_revision", "target_covered_bucket_count", "target_expected_bucket_count")}
        before_gaps = result.get("missing_ranges")
        if request["consumer"] in {"completed_session", "completed_session_repair"}:
            backoff = completed_lane_backoff(db)
            if backoff and now < backoff:
                result["retry_not_before_at"] = backoff.isoformat()
                _finish(db, job, result, "TW_INTRADAY_DEMAND_PROVIDER_BACKOFF")
                return
        result["attempt_count"] += 1
        # Reserve the maximum before IO; failure/unknown usage cannot mint quota.
        result["external_call_budget_used"] += calls
        result["next_retry_at"] = None
        if not _commit_episode_update(db, update(JobRun).where(JobRun.id == job_id, JobRun.status == "running",
                JobRun.result_json == job.result_json).values(result_json=json.dumps(result),
                                                              progress_current=result["attempt_count"])):
            return
        # The pre-read and queue/DB latency consume the same caller deadline.
        duration = min(40, int((datetime.fromisoformat(request["expires_at"]) - _now()).total_seconds()))
        if duration < 1:
            _finish(db, job, result, "TW_INTRADAY_DEMAND_EXPIRED")
            return
        deadline = monotonic() + duration
        completed = now >= datetime.combine(date.fromisoformat(request["trade_date"]), time(13, 30), tzinfo=TAIWAN_TZ)
        reason = "COMPLETED_SESSION_COVERAGE_INCOMPLETE" if completed else "CURRENT_SESSION_BASELINE_NOT_READY"
        qualified_response = False
        stage = "acquisition"
        remaining_calls = calls
        try:
            opening_quote = _needs_opening_quote(db, request, result, instrument, now)
            regular_activity = completed and _needs_tpex_regular_activity(db, request, result, instrument, now)
            closing_total = completed and not regular_activity and _needs_session_total(db, request, result, instrument, now)
            result.update(last_route_attempts=[], last_acquisition_limitations=[], last_raw_result_ids=[])
            # One scoped opening quote may settle the prefix. Use the remainder
            # of this same admission for bars only if the canonical reread needs them.
            while remaining_calls:
                route_calls = 1 if opening_quote or closing_total or regular_activity else remaining_calls
                remaining_calls -= route_calls
                if regular_activity:
                    from app.market.daily_ohlcv_platform import acquire_tpex_regular_activity

                    acquisition, persistence = acquire_tpex_regular_activity(
                        db, trade_date=date.fromisoformat(request["trade_date"]),
                        requested_at=now, timeout_seconds=duration)
                    result["acquisition_purpose"] = "tpex_regular_session_total"
                elif closing_total:
                    from app.market.public_quote_platform import acquire_taiwan_session_close
                    acquired = acquire_taiwan_session_close(db, stock_id=request["stock_id"], requested_at=now,
                        board_lot_evidence=True, timeout_seconds=duration, max_external_calls=1)
                    result["acquisition_purpose"] = "completed_board_lot_total"
                elif opening_quote:
                    from app.market.public_quote_acquisition import TaiwanPublicQuoteAcquisitionExecutor
                    from app.market.public_quote_platform import acquire_taiwan_public_last_trade_quote
                    from app.market.tw_realtime_capabilities import FUGLE_HTTP_QUOTE_DESCRIPTOR
                    acquired = acquire_taiwan_public_last_trade_quote(db, stock_id=request["stock_id"],
                        requested_at=now, policy=RealtimePolicy.REQUIRE_LIVE, max_external_calls=1,
                        acquisition=TaiwanPublicQuoteAcquisitionExecutor(clock=_now),
                        descriptors=(FUGLE_HTTP_QUOTE_DESCRIPTOR,),
                        timeout_seconds=duration)
                    result["acquisition_purpose"] = "opening_trade_evidence"
                else:
                    acquired = refresh_taiwan_intraday_bars(
                        db, stock_id=request["stock_id"], interval="1m", range_value="1d",
                        requested_at=now,
                        target_trade_date=date.fromisoformat(request["trade_date"]),
                        desired_coverage_end_at=(datetime.fromisoformat(request["desired_coverage_end_at"])
                            if request.get("desired_coverage_end_at") else None),
                        policy=RealtimePolicy(request.get("realtime_policy", "prefer_live")),
                        acquisition_bounds=RequestBounds(
                            max_provider_attempts=route_calls, max_external_calls=route_calls,
                            timeout_seconds=duration, max_candidates=3, max_rows=5000,
                        ),
                        acquisition=TaiwanIntradayAcquisitionExecutor(clock=_now, deadline_monotonic=deadline),
                        **({"repair_days": repair_days} if repair_days else {}),
                    )
                if not regular_activity:
                    acquisition, persistence = getattr(acquired, "acquisition", None), acquired.persistence
                actual_calls = getattr(acquisition, "external_calls", None)
                written = 0 if opening_quote or closing_total or regular_activity else getattr(persistence, "observations_written", None)
                result["external_call_count"] = (
                    result["external_call_count"] + actual_calls
                    if result["external_call_count"] is not None and actual_calls is not None else None
                )
                result["bars_written_count"] = (
                    result["bars_written_count"] + written
                    if result["bars_written_count"] is not None and written is not None else None
                )
                delays = [
                    int(code.split(":", 1)[1])
                    for code in getattr(acquisition, "limitations", ())
                    if str(code).startswith("PROVIDER_RETRY_AFTER_SECONDS:")
                    and str(code).split(":", 1)[1].isdigit()
                ]
                if acquisition is not None:
                    result.setdefault("last_route_attempts", []).extend([
                        item.model_dump(mode="json") for item in getattr(acquisition, "resource_attempts", ())
                    ])
                    result.setdefault("last_acquisition_limitations", []).extend(getattr(acquisition, "limitations", ()))
                    result.setdefault("last_raw_result_ids", []).extend(getattr(persistence, "raw_result_ids", ()))
                # A dated route can return valid bars and leave the Gateway
                # postcondition partial. That is still a successful sample for
                # detecting an unchanged gap after a committed reread.
                qualified_response = (persistence.committed is True and (
                    getattr(acquisition, "status", None) == "completed" or (
                        getattr(acquisition, "status", None) == "partial"
                        and any(code.startswith("ROUTE_REQUIREMENT_UNSATISFIED:") for code in acquisition.limitations)
                        and ((written or 0) + (getattr(persistence, "observations_unchanged", 0) or 0)) > 0
                    )))
                if repair_days and qualified_response:
                    result["receipt_window"] = request["repair_days"]
                    result["coverage_scope"] = request["trade_date"]
                if (getattr(acquisition, "status", None) == "failed"
                        or "PROVIDER_REQUEST_OR_PARSE_FAILED" in getattr(acquisition, "limitations", ())):
                    result["provider_failure_count"] = result.get("provider_failure_count", 0) + 1
                    reason = "TW_INTRADAY_DEMAND_ACQUISITION_FAILED"
                    _record_failure(result, reason=reason, stage="acquisition", subphase="provider_or_parse")
                if delays:
                    result["provider_backoff_count"] = result.get("provider_backoff_count", 0) + 1
                    result["retry_not_before_at"] = (_now() + timedelta(seconds=max(delays))).isoformat()
                    # Keep a dated empty response's Retry-After on the same
                    # symbol/day. It cannot hold unrelated live-window routes.
                    no_data = ("FUGLE_HISTORY_NO_DATA" in getattr(acquisition, "limitations", ())
                               and len(delays) == 1 and "FUGLE_RATE_LIMITED" not in acquisition.limitations)
                    if not no_data and request["consumer"] in {"completed_session", "completed_session_repair"}:
                        _record_completed_backoff(db, datetime.fromisoformat(result["retry_not_before_at"]))
                    reason = "TW_INTRADAY_DEMAND_PROVIDER_BACKOFF"
                if persistence.attempted and not persistence.committed:
                    reason = "CANONICAL_PERSISTENCE_REJECTED"
                    _record_failure(result, reason=reason, stage="persistence")
                if not (opening_quote or regular_activity) or not remaining_calls:
                    break
                result.update(_reread(db, request, _now()))
                result["reread_count"] += 1
                duration = int(deadline - monotonic())
                if result["reread_ready"] or delays or duration < 1 or not persistence.committed:
                    break
                opening_quote = regular_activity = False
            result["external_call_budget_used"] -= remaining_calls
        except Exception as exc:
            db.rollback()
            # Keep the dispatched role reserved if consumption is unknown.
            result["external_call_budget_used"] -= remaining_calls
            actual_calls = exc.acquisition.external_calls if isinstance(exc, PostAcquisitionError) else None
            result["external_call_count"] = (
                result["external_call_count"] + actual_calls
                if result["external_call_count"] is not None and actual_calls is not None else None
            )
            result["bars_written_count"] = None
            reason = "TW_INTRADAY_DEMAND_TIMEOUT" if isinstance(exc, TimeoutError) else "TW_INTRADAY_DEMAND_ACQUISITION_FAILED"
            failure_stage = exc.stage if isinstance(exc, PostAcquisitionError) and exc.stage else "acquisition"
            _record_failure(result, reason=reason, stage=failure_stage, exc=exc)
            from traceback import extract_tb
            from pathlib import Path
            cause = exc.__cause__ or exc
            frames = [(Path(frame.filename).name, frame.name, frame.lineno)
                      for frame in extract_tb(cause.__traceback__)
                      if "app" in Path(frame.filename).parts]
            jobs.logger.warning("Taiwan demand %s failed: %s app_frames=%s", job_id, result["last_failure"], frames)
        now = _now()
        db.refresh(job)
        request = materialization_request(job) or request
        # Auction-only and empty reports deliberately create no minute
        # rows. Make the existing receipt pointers durable before reread.
        if (completed and not result.get("current_session_bar_count")
                and result.get("last_raw_result_ids") and not result.get("bars_written_count")):
            if not _commit_episode_update(db, update(JobRun).where(
                    JobRun.id == job_id, JobRun.status == "running", JobRun.result_json == job.result_json,
            ).values(result_json=json.dumps(result))):
                return
            db.refresh(job)
        stage = "post_reread"
        result.update(_completed_demand_reread(db, request, now))
        result["reread_count"] += 1
        stage = "finalization"
        if result["reread_ready"]:
            _finish(db, job, result, "CANONICAL_CURRENT_SESSION_READY")
            return
        # A fixed completed day with an unchanged canonical revision/coverage
        # cannot benefit from the same successful sparse acquisition 15s later.
        # Keep it incomplete and let the original delayed repair/backoff owner
        # reread/admit later; current-session heartbeat retry is unchanged.
        if repair_days and qualified_response:
            result["next_action"] = "WAIT_ORIGINAL_COMPLETED_SESSION_REPAIR"
            _finish(db, job, result, reason)
            return
        if (completed and qualified_response and before_coverage["snapshot_revision"]
                and type(before_coverage["target_covered_bucket_count"]) is int
                and type(before_coverage["target_expected_bucket_count"]) is int
                and before_coverage["target_expected_bucket_count"] > 0
                and result.get("target_expected_bucket_count") == before_coverage["target_expected_bucket_count"]
                and result.get("target_covered_bucket_count") == before_coverage["target_covered_bucket_count"]
                and (result.get("snapshot_revision") == before_coverage["snapshot_revision"]
                     or (before_gaps and before_gaps == result.get("missing_ranges")))
                and reason == "COMPLETED_SESSION_COVERAGE_INCOMPLETE"):
            result.update(completed_no_progress=True, next_action="WAIT_ORIGINAL_COMPLETED_SESSION_REPAIR")
            _finish(db, job, result, reason)
            return
        attempt = result["attempt_count"]
        delay = RETRY_DELAYS[attempt - 1] if attempt <= len(RETRY_DELAYS) else None
        if delay is not None and result.get("retry_not_before_at"):
            delay = max(delay, (datetime.fromisoformat(result["retry_not_before_at"]) - now).total_seconds())
        if (request["consumer"] in {"viewer", "scheduler", "close_tail", "completed_session_repair"} and attempt < request["max_attempts"]
                and result["external_call_budget_used"] < request["max_external_calls"]
                and delay is not None and now + timedelta(seconds=delay + 1) < datetime.fromisoformat(request["expires_at"])):
            result.update(reason_code=reason, next_retry_at=(now + timedelta(seconds=delay)).isoformat())
            _commit_episode_update(db, update(JobRun).where(JobRun.id == job_id, JobRun.status == "running")
                .values(status="queued", result_json=json.dumps(result),
                        message="Waiting for command dispatch after bounded backoff.", updated_at=now))
        else:
            _finish(db, job, result, reason)
    except Exception as exc:
        db.rollback()
        _record_failure(result, reason="TW_INTRADAY_DEMAND_FAILED", stage=stage, exc=exc)
        jobs.logger.warning("Taiwan consumer demand %s failed: %s", job_id, result["last_failure"])
        # Keep consumed quota/provider evidence even if the canonical reread
        # itself fails. A generic failure must not erase the episode ledger.
        result.update(reread_ready=False, reason_code="TW_INTRADAY_DEMAND_FAILED")
        try:
            finished_at = _now().astimezone(timezone.utc)
            _commit_episode_update(db, update(JobRun).where(JobRun.id == job_id, JobRun.status == "running")
                .values(status="error", error_message="TW_INTRADAY_DEMAND_FAILED", message="Job failed.",
                        result_json=json.dumps(result), result_summary_json=jobs._to_result_summary_json(result),
                        ended_at=finished_at, updated_at=finished_at))
        except SqliteWriteBusyError:
            jobs.defer_tw_worker_failure(job_id, "TW_INTRADAY_DEMAND_FAILED", result)
            raise
    finally:
        db.close()


def _due_materialization_jobs(db: Session, requested_at: datetime, *, background_slot: bool = False) -> list[JobRun]:
    # A long prefix of not-yet-due jobs must not hide runnable work beyond
    # the bounded page. The dispatcher's CAS rechecks each individual job.
    request_json = case((func.json_valid(JobRun.request_json) == 1, JobRun.request_json))
    result_json = case((func.json_valid(JobRun.result_json) == 1, JobRun.result_json))
    expires = func.julianday(func.json_extract(request_json, "$.expires_at"))
    retry = func.julianday(func.json_extract(result_json, "$.next_retry_at"))
    origin = func.json_extract(request_json, "$.consumer")
    expired = expires <= func.julianday(requested_at.isoformat())
    runnable = (retry.is_(None) | (retry <= func.julianday(requested_at.isoformat())))
    autonomous = origin.in_(("scheduler", "close_tail", "completed_session", "completed_session_repair"))
    if background_slot:
        return db.query(JobRun).filter(
            JobRun.job_type == JOB_TYPE, JobRun.target.like(PREFIX + "%"), JobRun.status == "queued",
            origin.in_(("scheduler", "close_tail", "completed_session_repair")), runnable, ~expired,
        ).order_by(JobRun.id).limit(1).all()
    handoff = json_integer(result_json, "$." + RESTART_HANDOFF_KEY) == 1
    # Give each independently bounded executor an early slot on the page.
    # Sixty-four refusals on one semaphore cannot hide another lane's head.
    lane = case((origin == "completed_session", "completed"),
                (origin.in_(("scheduler", "close_tail", "completed_session_repair")), "background"),
                else_="interactive")
    priority = case((origin.in_(("scheduler", "close_tail")), 0), else_=1)
    position = func.row_number().over(partition_by=lane, order_by=(priority, JobRun.id))
    ranked = db.query(JobRun.id, position.label("position")).filter(JobRun.job_type == JOB_TYPE,
        JobRun.target.like(PREFIX + "%"), JobRun.status == "queued",
        expired | (runnable & (autonomous | handoff))).subquery()
    return db.query(JobRun).join(ranked, ranked.c.id == JobRun.id).order_by(
        ranked.c.position, JobRun.id).limit(64).all()


def wake_background_capacity_waiters():
    """The durable queue owns the work; the completion signal only wakes it."""
    if _background_capacity_wait.is_set():
        _background_capacity_wait.clear()
        with jobs.SessionLocal() as db:
            now = _now()
            for job in _due_materialization_jobs(db, now, background_slot=True):
                if _dispatch(db, job, now):
                    _background_capacity_wait.set()


def dispatch_due_materializations(db: Session, *, requested_at: datetime, limit: int = 3,
                                  should_yield: Callable[[], bool] | None = None) -> int:
    """Scheduler command only: bounded recovery with optional cooperative yield.

    Return only after a current item's transactional command has completed.
    Never cancel or roll back work belonging to an admitted job.
    """
    dispatched = 0
    if should_yield is not None and should_yield():
        return 0
    for job_id in jobs.deferred_worker_failure_ids():
        job = db.get(JobRun, job_id)
        if job is not None and materialization_request(job) is not None:
            def reconcile():
                current = db.get(JobRun, job_id, populate_existing=True)
                if not jobs.reconcile_failed_worker(db, current):
                    db.rollback()
            run_with_sqlite_write_retry(db, reconcile, reset_session_before_attempt=True, reserve_writer=True, reserve_job_target=True)
    candidates = _due_materialization_jobs(db, requested_at)
    for job in candidates:
        if should_yield is not None and should_yield():
            break
        request = materialization_request(job)
        if request is None:
            continue
        if requested_at >= datetime.fromisoformat(request["expires_at"]):
            _finish(db, job, _decode(job.result_json), "TW_INTRADAY_DEMAND_EXPIRED", queued_only=True)
        elif is_restart_handoff(job) or request["consumer"] in {"scheduler", "close_tail", "completed_session_repair", "completed_session"}:
            dispatched += int(_dispatch(db, job, requested_at))
            if dispatched >= limit:
                break
    return dispatched
