"""Frozen completed-session ingestion and residual recovery on one obligation ledger.

Acquisition/persistence remain exclusively with the canonical materialization job.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
import hashlib
import logging
from threading import Lock
from time import monotonic

from sqlalchemy import case, func, or_, update
from sqlalchemy.exc import IntegrityError, OperationalError

from app.db.query_expressions import count_value, json_integer
from app.config import settings
from app.db.models import JobRun, StockMaster, TaiwanIntradayRepairItem, TaiwanIntradaySchedulerState
from app.jobs.taiwan_intraday_demand import JOB_TYPE, PREFIX, materialization_request, completed_lane_backoff
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.trading_calendar import (
    TAIWAN_TZ, TAIWAN_EMERGENCY_MARKET_CLOSURES, latest_completed_taiwan_session_date, next_taiwan_trading_day,
    previous_taiwan_trading_day, taiwan_presentation_session,
)
from app.market.tw_instrument import project_taiwan_instrument, resolve_taiwan_instrument
from app.market.tw_intraday_capabilities import minute_materialization_target
from app.market.tw_intraday_platform import (
    COMPLETED_SESSIONS_PER_PAGE, completed_taiwan_intraday_repair_eligibility,
)
from app.market_data.contracts import InstrumentKey, InstrumentType

logger = logging.getLogger(__name__)
AUDIT_PREFIX = "tw-coverage-audit:"
_WAITING_EVIDENCE = "WAITING_FOR_NEW_MINUTE_EVIDENCE"
_EMPTY_REPAIR_MINUTES = (15, 30, 60)
_OLD_EMPTY_REPAIR_MINUTES = 240
SLICE_SIZE = 32
AUDIT_HISTORY_PAGE = 16
FREEZE_SLICE_SIZE = 128
FREEZE_COMMIT_SIZE = 16
AUDIT_SLICE_SECONDS = 5.0
_pass_lock = Lock()


class _AuditYield(Exception):
    """Cooperative return at a transaction boundary, never executor cancellation."""


class AuditSlice:
    def __init__(self, should_pause=lambda: False, *, submit_read=None):
        self.submit_read = submit_read
        self.should_pause = should_pause
        self.started = monotonic()
        self.deadline = self.started + AUDIT_SLICE_SECONDS
        self.metrics = {}

    def record(self, operation, started):
        entry = self.metrics.setdefault(operation, {"count": 0, "ms": 0})
        entry["count"] += 1
        entry["ms"] += round((monotonic() - started) * 1000)

    def report(self, now):
        return {"at": now.isoformat(), "elapsed_ms": round((monotonic() - self.started) * 1000),
                "steps": self.metrics, "yield_reason": self.yield_reason()}

    def yield_reason(self) -> str | None:
        """Observe cooperative yield without raising across a dispatch boundary."""
        if self.should_pause():
            return "scheduler_pause"
        if monotonic() >= self.deadline:
            return "slice_budget"
        return None

    def check(self):
        reason = self.yield_reason()
        if reason is not None:
            raise _AuditYield(reason)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _scheduler_time(value: datetime) -> datetime:
    return value.replace(tzinfo=TAIWAN_TZ) if value.tzinfo is None else value.astimezone(TAIWAN_TZ)


def checkpoint(db, key: str, *, initial: dict | None = None):
    row = db.get(TaiwanIntradaySchedulerState, key)
    if row is None:
        row = TaiwanIntradaySchedulerState(key=key, state_json=json.dumps(initial or {}))
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            row = db.get(TaiwanIntradaySchedulerState, key)
            if row is None:
                raise
    return row, json.loads(row.state_json)


def save_checkpoint(db, row, state, now):
    row.state_json = json.dumps(state)
    row.revision += 1
    row.updated_at = now
    db.commit()


def _eligible(db, symbol: str) -> InstrumentKey | None:
    master = db.query(StockMaster).filter(StockMaster.stock_id == symbol).one_or_none()
    return _eligible_master(symbol, master)


def _eligible_master(symbol, master) -> InstrumentKey | None:
    if master is None or not master.is_active:
        return None
    try:
        instrument = project_taiwan_instrument(symbol, master)
    except ValueError:
        return None
    return instrument if instrument.instrument_type in {InstrumentType.STOCK, InstrumentType.ETF} else None


def _cycle_budget(db, now):
    seconds = settings.scheduler_taiwan_intraday_repair_window_seconds
    start = datetime.fromtimestamp(int(now.timestamp()) // seconds * seconds, tz=TAIWAN_TZ)
    end = start + timedelta(seconds=seconds)
    key = f"tw-repair-window:{start.isoformat()}"
    row = db.get(TaiwanIntradaySchedulerState, key)
    if row is not None:
        return row, json.loads(row.state_json)
    # A new window replenishes throughput, not obligations. Seed any admission
    # already committed in this execution window, regardless of target date.
    episodes = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE,
        JobRun.target.like(PREFIX + "%"), JobRun.created_at >= start.astimezone(timezone.utc),
        JobRun.created_at < end.astimezone(timezone.utc)).all()
    used = sum((materialization_request(job) or {}).get("consumer") == "completed_session_repair"
               for job in episodes)
    return checkpoint(db, key, initial={"window_start": start.isoformat(),
        "window_end": end.isoformat(), "reserved": used})


def _reserve(db, now) -> bool:
    """Conservative, durable admission reservation, including crash uncertainty."""
    for _ in range(4):
        row, state = _cycle_budget(db, now)
        limit = settings.scheduler_taiwan_intraday_repair_max_symbols_per_window
        if limit is not None and state.get("reserved", 0) >= limit:
            return False
        revision = row.revision
        state["reserved"] = int(state.get("reserved", 0)) + 1
        changed = db.execute(update(TaiwanIntradaySchedulerState).where(
            TaiwanIntradaySchedulerState.key == row.key,
            TaiwanIntradaySchedulerState.revision == revision,
        ).values(state_json=json.dumps(state), revision=revision + 1, updated_at=now),
            execution_options={"synchronize_session": False}).rowcount
        db.commit()
        if changed:
            return True
        db.expire_all()
    return False


def _observe(db, item, now, reread, frozen=None, *, masters=None) -> bool:
    """Every resolution, including horizon expiry, first checks canonical truth."""
    # Canonical reads may be expensive. Never flush an attached new item or
    # dirty status before reading: that would retain SQLite's writer lock across
    # the read and block unrelated market writers.
    error = None
    coverage = None
    with db.no_autoflush:
        instrument = (_eligible(db, item.stock_id) if masters is None
                      else _eligible_master(item.stock_id, masters.get(item.stock_id)))
        eligible = instrument is not None
        identity_changed = False
        expected = (frozen or {}).get(item.stock_id)
        if eligible and expected:
            identity_changed = (instrument.venue != expected["venue"]
                                or instrument.instrument_type.value != expected["instrument_type"])
            eligible = not identity_changed
        if eligible:
            try:
                coverage = reread(db, {"stock_id": item.stock_id, "trade_date": item.trade_date.isoformat(),
                                       "realtime_policy": "prefer_live"}, now)
            except (ValueError, RuntimeError) as exc:
                error = type(exc).__name__
    item.updated_at = now
    item.scanned_at = now
    item.next_check_at = now + timedelta(minutes=5)
    if not eligible:
        item.status = "not_applicable"
        item.last_reason = "FROZEN_INSTRUMENT_CHANGED" if identity_changed else "INSTRUMENT_NOT_ELIGIBLE"
        return False
    if error is not None:
        reachable = completed_taiwan_intraday_repair_eligibility(item.trade_date.isoformat(), now=now)["eligible"]
        item.status = "pending" if reachable else "unfillable"
        item.last_reason = (f"CANONICAL_REREAD_FAILED:{error}" if reachable
                            else "OUT_OF_REPAIR_HORIZON_WITH_READ_FAILURE")
        logger.warning("TW repair reread failed %s %s: %s", item.stock_id, item.trade_date, error)
        return False
    item.coverage_json = json.dumps(coverage)
    status_proof = (expected or {}).get("suspension") or (expected or {}).get("departure")
    if (status_proof and coverage.get("reread_trade_date") == item.trade_date.isoformat()
            and coverage.get("current_session_bar_count") == 0):
        item.coverage_json = json.dumps({**coverage, "instrument_status_evidence": status_proof})
        item.status = "not_applicable"
        item.last_reason = status_proof["reason"]
        return False
    if coverage.get("reread_ready") and coverage.get("reread_trade_date") == item.trade_date.isoformat():
        item.status = "complete"
        item.last_reason = "CANONICAL_COVERAGE_READY"
        return False
    reach = completed_taiwan_intraday_repair_eligibility(item.trade_date.isoformat(), now=now)
    if not reach["eligible"]:
        item.status = "unfillable"
        item.last_reason = "OUT_OF_REPAIR_HORIZON"
        return False
    item.status = "pending"
    item.last_reason = "CANONICAL_COVERAGE_INCOMPLETE"
    if item.acquisition_lane == "repair" and coverage.get("current_session_bar_count") and coverage.get("missing_ranges"):
        from app.market.intraday_repository import TaiwanIntradayBarRepository
        sample = TaiwanIntradayBarRepository(db).completed_repair_sample(
            instrument, item.trade_date, now)
        if sample:
            recheck, receipt_ids = sample
            item.next_check_at = recheck
            item.last_reason = _WAITING_EVIDENCE
            item.coverage_json = json.dumps({**coverage, "sampled_raw_result_ids": receipt_ids,
                                             "next_release_check_at": recheck.isoformat()})
            return False
    return True


def _freeze(db, row, state, target, now, budget=None):
    """Freeze candidate membership once; commit resolved members with a cursor.

    The revision is published only after every candidate has been resolved.
    Partial discovery never permits ingestion or claims complete coverage.
    """
    if "universe_revision" in state:
        return
    budget = budget or AuditSlice()
    budget.check()
    if "freeze_candidates" not in state:
        state.update(freeze_candidates=[symbol for (symbol,) in db.query(StockMaster.stock_id)
            .order_by(StockMaster.stock_id).all()], freeze_cursor=0, universe=[],
            started_at=now.isoformat(), coverage_scan_complete=False, lifecycle_complete=False)
        save_checkpoint(db, row, state, now)
    universe = state["universe"]
    start = state["freeze_cursor"]
    candidates = state["freeze_candidates"]
    stop = min(len(candidates), start + FREEZE_SLICE_SIZE)
    for offset in range(start, stop, FREEZE_COMMIT_SIZE):
        budget.check()
        for symbol in candidates[offset:min(offset + FREEZE_COMMIT_SIZE, stop)]:
            try:
                budget.check()
            except _AuditYield:
                if state["freeze_cursor"] > offset:
                    save_checkpoint(db, row, state, now)
                raise
            with db.no_autoflush:
                instrument = _eligible(db, symbol)
                if instrument is not None:
                    universe.append({"stock_id": symbol, "venue": instrument.venue,
                                     "instrument_type": instrument.instrument_type.value})
                    item = db.get(TaiwanIntradayRepairItem, (target, symbol))
                    if item is None:
                        item = TaiwanIntradayRepairItem(trade_date=target, stock_id=symbol,
                            acquisition_lane="normal", status="pending")
                        db.add(item)
                    elif (item.attempt_count == 0 and item.last_job_id is None
                          and item.last_reason in {None, "CANONICAL_COVERAGE_INCOMPLETE", "CANONICAL_COVERAGE_READY"}):
                        item.acquisition_lane = "normal"
                        item.status = "pending"
                    if item.acquisition_lane == "normal":
                        item.scanned_at = None
            state["freeze_cursor"] += 1
        # Commit at most 16 candidates together. Cursor, frozen identities and
        # obligations are atomic; pause commits only the finished partial batch.
        save_checkpoint(db, row, state, now)
    if state["freeze_cursor"] < len(candidates):
        raise _AuditYield("freeze_slice")
    state.pop("freeze_candidates")
    state.pop("freeze_cursor")
    if not universe:
        state.update(universe_unavailable=True, eligible_count=0, coverage_scan_complete=False,
                     lifecycle_complete=False)
        save_checkpoint(db, row, state, now)
        return
    state.pop("universe_unavailable", None)
    material = json.dumps(universe, sort_keys=True, separators=(",", ":"))
    state.update(universe=universe, universe_revision=hashlib.sha256(material.encode()).hexdigest(),
        frozen_at=now.isoformat(), started_at=state.get("started_at", now.isoformat()), trade_date=target.isoformat(),
        eligible_count=len(universe), coverage_scan_complete=False, lifecycle_complete=False)
    save_checkpoint(db, row, state, now)


def _handoff(item, now, reason, job=None):
    item.acquisition_lane = "repair"
    item.status = "pending"
    item.last_reason = reason
    item.next_check_at = now + timedelta(minutes=5)
    if job is not None:
        item.last_job_id = job.id
        retry = json.loads(job.result_json or "{}").get("retry_not_before_at")
        if retry:
            item.next_check_at = max(item.next_check_at, _aware(datetime.fromisoformat(retry))).astimezone(TAIWAN_TZ)


def _normal_slots(db):
    active = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE,
        JobRun.target.like(PREFIX + "%"), JobRun.status.in_(("queued", "running"))).all()
    used = sum((materialization_request(job) or {}).get("consumer") == "completed_session" for job in active)
    return max(0, settings.taiwan_completed_materialization_concurrency - used)


def _scan_normal_members(db, query, now, reread, frozen, budget, batch):
    # Scan every frozen member, including legacy recovery rows, in bounded pages.
    for item in query.filter(TaiwanIntradayRepairItem.scanned_at.is_(None)).order_by(
            TaiwanIntradayRepairItem.stock_id).limit(batch).all():
        budget.check()
        previous_status, previous_due = item.status, item.next_check_at
        _observe(db, item, now, reread, frozen)
        if item.acquisition_lane == "normal":
            item.next_check_at = now
        else:
            # Metadata catch-up includes terminal legacy recovery rows. It must
            # not admit repair, shorten backoff, or take over a live episode.
            if previous_status == "active" and item.status not in {"complete", "not_applicable"}:
                item.status = "active"
            if previous_due is not None:
                item.next_check_at = max(_scheduler_time(previous_due), _scheduler_time(item.next_check_at))
        item.scanned_at = now
        db.commit()


def _normal_materialization(db, target, now, reread, enqueuer, frozen, budget):
    budget.check()
    item = TaiwanIntradayRepairItem
    if db.query(item.stock_id).filter(item.trade_date == target, or_(
        item.scanned_at.is_(None),
        (item.acquisition_lane == "normal") & item.status.in_(("pending", "active")),
    )).first() is None:
        return
    batch = settings.scheduler_taiwan_completed_materialization_batch_size
    query = db.query(TaiwanIntradayRepairItem).filter(TaiwanIntradayRepairItem.trade_date == target,
        TaiwanIntradayRepairItem.stock_id.in_(list(frozen)))
    # Resume already-scanned admissions before spending the shared slice on
    # another metadata page. Otherwise slow canonical reads can consume every
    # slice until the entire market has been scanned, starving current-day IO.
    awaiting_admission = query.filter(
        TaiwanIntradayRepairItem.acquisition_lane == "normal",
        TaiwanIntradayRepairItem.status == "pending",
        TaiwanIntradayRepairItem.scanned_at.is_not(None),
        TaiwanIntradayRepairItem.normal_attempted_at.is_(None),
    ).first() is not None and _normal_slots(db) > 0
    if awaiting_admission:
        # Both sides may consume a whole slice. Use the durable progress of
        # unattempted members to alternate after an admission, so prioritizing
        # acquisition cannot indefinitely starve the remaining market scan.
        last_scan, last_admission = query.with_entities(
            func.max(case((TaiwanIntradayRepairItem.normal_attempted_at.is_(None),
                           TaiwanIntradayRepairItem.scanned_at))),
            func.max(TaiwanIntradayRepairItem.normal_attempted_at),
        ).one()
        if last_admission is not None and (last_scan is None or last_admission >= last_scan):
            awaiting_admission = False
    if not awaiting_admission:
        _scan_normal_members(db, query, now, reread, frozen, budget, batch)
    budget.check()
    # Reconcile before admitting more; never infer coverage from Job success.
    for item in query.filter(TaiwanIntradayRepairItem.acquisition_lane == "normal",
            TaiwanIntradayRepairItem.normal_attempted_at.is_not(None),
            TaiwanIntradayRepairItem.status.in_(("pending", "active"))).order_by(
                TaiwanIntradayRepairItem.stock_id).limit(batch).all():
        budget.check()
        job = _latest_job(db, item)
        if job is not None and job.status in {"queued", "running"}:
            item.status = "active"
            item.last_job_id = job.id
        else:
            _observe(db, item, now, reread, frozen)
            if item.status == "pending":
                _handoff(item, now, "NORMAL_MATERIALIZATION_INCOMPLETE", job)
        db.commit()
    budget.check()
    slots = _normal_slots(db)
    backoff = completed_lane_backoff(db)
    if slots <= 0 or (backoff and now < backoff):
        if awaiting_admission:
            _scan_normal_members(db, query, now, reread, frozen, budget, batch)
        return
    items = query.filter(TaiwanIntradayRepairItem.acquisition_lane == "normal",
        TaiwanIntradayRepairItem.status == "pending", TaiwanIntradayRepairItem.scanned_at.is_not(None),
        TaiwanIntradayRepairItem.normal_attempted_at.is_(None)).order_by(
            TaiwanIntradayRepairItem.stock_id).limit(min(slots, batch)).all()
    for item in items:
        budget.check()
        if _scheduler_time(item.scanned_at) != _scheduler_time(now) and not _observe(db, item, now, reread, frozen):
            db.commit()
            continue
        job = _latest_job(db, item)
        if job is not None:
            # Dedupe includes admissions committed before a coordinator crash.
            result = json.loads(job.result_json or "{}")
            retry = result.get("retry_not_before_at")
            if job.status not in {"queued", "running"} and retry and _aware(datetime.fromisoformat(retry)) > now:
                _handoff(item, now, "EXISTING_PROVIDER_BACKOFF", job)
                db.commit()
                continue
        # This member already consumed its canonical reread. Finishing its
        # admission is one bounded unit, even if that read exceeded the slice.
        if budget.should_pause():
            raise _AuditYield("scheduler_pause")
        item.normal_attempted_at = now
        item.status = "active"
        db.commit()  # Crash uncertainty hands off; normal never retries blindly.
        try:
            job, _ = enqueuer(db, stock_id=item.stock_id, trade_date=target.isoformat(),
                requested_at=now, consumer="completed_session", timeout_seconds=120,
                max_external_calls=2)
            if job is not None:
                item.last_job_id = job.id
            if job is None or job.status not in {"queued", "running"}:
                _observe(db, item, now, reread, frozen)
                if item.status == "pending":
                    _handoff(item, now, "NORMAL_MATERIALIZATION_INCOMPLETE", job)
        except (ValueError, RuntimeError) as exc:
            db.rollback()
            _handoff(item, now, f"NORMAL_ADMISSION_FAILED:{type(exc).__name__}")
            logger.warning("TW normal admission failed %s %s: %s", item.stock_id, target, type(exc).__name__)
        db.commit()

    if awaiting_admission:
        _scan_normal_members(db, query, now, reread, frozen, budget, batch)


def _latest_job(db, item):
    # Recover admission that committed before the backlog could store its id.
    targets = [minute_materialization_target(venue, item.stock_id, item.trade_date)
               for venue in ("TWSE", "TPEX")]
    with db.no_autoflush:
        # IN (..., ...) ORDER BY id can make SQLite walk the entire type index
        # backwards. Each venue has an independently ordered exact-key range.
        ids = [db.query(func.max(JobRun.id)).filter_by(job_type=JOB_TYPE, target=target).scalar()
               for target in targets]
        newest = max((value for value in ids if value is not None), default=None)
        if item.last_job_id is not None and (newest is None or item.last_job_id > newest):
            shared = db.get(JobRun, item.last_job_id, populate_existing=True)
            request = materialization_request(shared) if shared is not None else None
            if (request and request["stock_id"] == item.stock_id
                    and item.trade_date.isoformat() in request.get("repair_days", ())):
                return shared
        job = db.get(JobRun, newest) if newest is not None else None
    return job if job is not None and materialization_request(job) else None


@exchange_calendar_read_scope()
def _history_page(db, item, frozen, now):
    """Group consecutive, due, audited obligations of the same frozen listing."""
    from app.market.tw_intraday_capabilities import FUGLE_MINUTE_HISTORY_START

    day, symbol = item.trade_date, item.stock_id
    presentation = taiwan_presentation_session(now)["trade_date"]
    if not settings.fugle_api_key or not FUGLE_MINUTE_HISTORY_START <= day < presentation or symbol not in frozen:
        return ()
    identity = {key: frozen[symbol][key] for key in ("stock_id", "instrument_type", "venue")}
    candidates = set()
    before = after = day
    for _ in range(COMPLETED_SESSIONS_PER_PAGE - 1):
        before = previous_taiwan_trading_day(before, include_value=False)
        after = next_taiwan_trading_day(after)
        if before >= FUGLE_MINUTE_HISTORY_START:
            candidates.add(before)
        if after < presentation:
            candidates.add(after)
    row = TaiwanIntradayRepairItem
    due = {d for (d,) in db.query(row.trade_date).filter(
        row.stock_id == symbol, row.trade_date.in_(candidates), row.acquisition_lane == "repair",
        row.status == "pending", row.scanned_at.is_not(None),
        row.last_reason.in_(("REOPENED_DATED_ROUTE_AVAILABLE", "CANONICAL_COVERAGE_INCOMPLETE")),
        or_(row.next_check_at.is_(None), row.next_check_at <= now),
    )}
    if not due:
        return ()
    from app.market.intraday_repository import TaiwanIntradayBarRepository
    due -= TaiwanIntradayBarRepository(db).historical_report_days(resolve_taiwan_instrument(db, symbol), due)
    if not due:
        return ()
    owner = TaiwanIntradaySchedulerState
    keys = {f"{AUDIT_PREFIX}{d}": d for d in due}
    states = db.query(owner).filter(owner.key.in_(keys))
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import cast
        from sqlalchemy.dialects.postgresql import JSONB
        doc = cast(owner.state_json, JSONB)
        due = {keys[key] for (key,) in states.with_entities(owner.key).filter(
            doc["universe_revision"].astext.is_not(None), doc["universe"].contains([identity]))}
    else:
        due = {keys[s.key] for s in states if (state := json.loads(s.state_json)).get("universe_revision")
               and any(all(member.get(k) == v for k, v in identity.items()) for member in state["universe"])}
    targets = {minute_materialization_target(identity["venue"], symbol, d): d for d in due}
    for (target,) in db.query(JobRun.target).filter(
            JobRun.job_type == JOB_TYPE, JobRun.target.in_(targets), JobRun.status.in_(("queued", "running"))):
        due.discard(targets[target])
    # A missing target, terminal answer, identity change or active job ends a page.
    page = [day]
    while len(page) < COMPLETED_SESSIONS_PER_PAGE and (after := next_taiwan_trading_day(page[-1])) in due:
        page.append(after)
    while (len(page) < COMPLETED_SESSIONS_PER_PAGE
           and (before := previous_taiwan_trading_day(page[0], include_value=False)) in due):
        page.insert(0, before)
    return tuple(page) if len(page) > 1 else ()


def _share_receipt_window(db, item, job, page, now):
    """Link still-pending neighbours to the admitted operation, never mark them ready."""
    request = materialization_request(job)
    if not request or request.get("repair_days") != [d.isoformat() for d in page]:
        return
    row = TaiwanIntradayRepairItem
    db.execute(update(row).where(row.stock_id == item.stock_id, row.trade_date.in_(set(page) - {item.trade_date}),
        row.acquisition_lane == "repair", row.status == "pending",
        or_(row.next_check_at.is_(None), row.next_check_at <= now),
    ).values(status="active", last_job_id=job.id, updated_at=now, next_check_at=now,
             last_reason="SHARED_RECEIPT_PENDING_REREAD", attempt_count=row.attempt_count + 1),
        execution_options={"synchronize_session": False})


def _coverage_revision(db, stock_id):
    from app.db.models import TaiwanTechnicalInputRevision as Revision
    from app.market.exchange_calendar_cache import exchange_calendar_semantic_revision

    row = db.query(Revision.generation, Revision.intraday_generation).filter_by(stock_id=stock_id).one_or_none()
    return tuple(row or (0, 0)), exchange_calendar_semantic_revision("tw")


def _read_completed_coverage(publication, symbol, target, now):
    from app.jobs.postgres_readers import snapshot_session
    from app.jobs.taiwan_intraday_demand import _reread

    request = {"stock_id": symbol, "trade_date": target.isoformat(), "realtime_policy": "prefer_live"}
    with snapshot_session(publication) as db:
        revision = _coverage_revision(db, symbol)
        coverage = _reread(db, request, now)
        if revision != _coverage_revision(db, symbol):
            return None
        return request, now, revision, coverage


def _coverage_result(task):
    try:
        return task.result()
    except Exception as exc:
        logger.warning("TW audit snapshot unavailable: %s", type(exc).__name__)
        return None


def _matches_coverage(result, request, now, revision):
    return (result and result[0] == request and result[1] == now
            and result[3].get("reread_trade_date") == request["trade_date"]
            and result[2] == revision)


def _consume_coverage(task, db, request, now, reread, budget=None):
    started = monotonic()
    result = _coverage_result(task)
    if result and _matches_coverage(result, request, now, _coverage_revision(db, request["stock_id"])):
        if budget:
            budget.record("snapshot_wait_and_validate", started)
        return result[3]
    if budget:
        budget.record("snapshot_invalidated", started)
    return reread(db, request, now)


@dataclass(frozen=True)
class _ReadyPage:
    """Terminal jobs with positive snapshot reads. No item has been changed yet."""
    rows: tuple


def _repair_identity(item):
    return item.stock_id, item.trade_date, item.status, item.last_job_id, item.updated_at


def _owes_reread(item):
    # The due-time filter has already run. These members have a previous
    # receipt and can become complete without any provider capacity.
    return item.status == "active" or item.last_reason == _WAITING_EVIDENCE


def _settle_ready_page(db, page, target, now, frozen, budget):
    """Revalidate the bounded page in one query after all canonical readers return."""
    from app.db.models import TaiwanTechnicalInputRevision as Revision
    from app.market.exchange_calendar_cache import exchange_calendar_semantic_revision

    if budget.should_pause():
        raise _AuditYield("scheduler_pause")
    started = monotonic()
    item = TaiwanIntradayRepairItem
    results = dict(page.rows)
    calendar = exchange_calendar_semantic_revision("tw")
    rows = db.query(item, StockMaster, Revision.generation, Revision.intraday_generation).join(
        JobRun, JobRun.id == item.last_job_id
    ).outerjoin(StockMaster, StockMaster.stock_id == item.stock_id).outerjoin(
        Revision, Revision.stock_id == item.stock_id
    ).filter(
        item.trade_date == target, item.stock_id.in_([key[0] for key in results]),
        item.acquisition_lane == "repair",
        or_(item.status == "active", (item.status == "pending")
            & (item.last_reason == _WAITING_EVIDENCE) & (item.next_check_at <= now)),
        JobRun.job_type == JOB_TYPE, JobRun.status.in_(("success", "error")), JobRun.ended_at <= now,
    ).order_by(item.stock_id).populate_existing().with_for_update(of=item, skip_locked=True).all()
    masters = {row.stock_id: master for row, master, *_ in rows}
    for row, _, generation, intraday in rows:
        result = results.get(_repair_identity(row))
        request = {"stock_id": row.stock_id, "trade_date": target.isoformat(), "realtime_policy": "prefer_live"}
        revision = ((generation or 0, intraday or 0), calendar)
        if not _matches_coverage(result, request, now, revision) or not result[3].get("reread_ready"):
            # Leave the active obligation due for a fresh read. Never settle a changed snapshot.
            continue
        _observe(db, row, now, lambda *_: result[3], frozen, masters=masters)
    db.commit()
    budget.record("active_page", started)


def _ordered_repair_reads(db, items, slots, now, budget, reread):
    """Overlap the existing canonical reads only. No reservations or writes in readers."""
    from concurrent.futures import wait
    from functools import partial

    submit = getattr(budget, "submit_read", None)
    width = settings.taiwan_completed_coverage_read_workers
    if (not submit or width <= 1 or not items or not settings.postgres_publication_id
            or db.get_bind().dialect.name != "postgresql"):
        yield from ((item, reread) for item in items)
        return

    active = {i.last_job_id for i in items if _owes_reread(i) and i.last_job_id}
    finished = {j for j, in db.query(JobRun.id).filter(
        JobRun.id.in_(active), JobRun.job_type == JOB_TYPE,
        JobRun.status.in_(("success", "error")), JobRun.ended_at <= now)}
    plan = {}
    receipts = set()
    for pos, item in enumerate(items):
        if _owes_reread(item):
            if item.last_job_id not in finished:
                continue
            receipts.add(pos)
        elif slots <= 0:
            continue
        plan[pos] = _repair_identity(item)
    pending = {}
    ready = []

    def dispatch(index):
        nonlocal submit
        if not submit or budget.yield_reason() or index in pending:
            return
        symbol, day, *_ = plan[index]
        try:
            task = submit(_read_completed_coverage, settings.postgres_publication_id, symbol, day, now)
        except Exception as exc:
            logger.warning("TW audit reader unavailable: %s", type(exc).__name__)
            task = None
        if task is None:
            submit = None
        else:
            pending[index] = task

    try:
        # Terminal receipts owe a read even when all acquisition slots are in
        # use. Queue this bounded page together on the existing reader pool.
        # Unclaimed work still follows the available slots and lookahead.
        for index in plan:
            if index in receipts:
                dispatch(index)
        for i, item in enumerate(items):
            if budget.yield_reason():
                # Include completed positive results in the same guarded
                # transaction. Never wait for more work past the slice.
                if not budget.should_pause():
                    for index, task in pending.items():
                        if index < i or index not in receipts or not task.done():
                            continue
                        result = _coverage_result(task)
                        if result and result[3].get("reread_ready"):
                            ready.append((plan[index], result))
                if ready:
                    yield _ReadyPage(tuple(ready))
                    ready.clear()
                budget.check()
            for index in range(i, min(len(items), i + width)):
                if index in plan:
                    dispatch(index)
            if i in pending:
                task = pending[i]
                if i in receipts:
                    started = monotonic()
                    result = _coverage_result(task)
                    budget.record("active_snapshot_wait", started)
                    if result and result[3].get("reread_ready"):
                        ready.append((plan[i], result))
                        continue
            if ready:
                yield _ReadyPage(tuple(ready))
                ready.clear()
            if i in pending:
                db.refresh(item)
                if plan[i] != _repair_identity(item):
                    continue
                yield item, partial(_consume_coverage, task, reread=reread, budget=budget)
            else:
                yield item, reread
        if ready:
            yield _ReadyPage(tuple(ready))
    finally:
        # No active read may outlive the scheduler's quiescence receipt.
        for task in pending.values():
            task.cancel()
        wait([task for task in pending.values() if not task.done()])


def _process_backlog(db, target, now, reread, enqueuer, background_slots, frozen, budget):
    budget.check()
    items = db.query(TaiwanIntradayRepairItem).filter(
        TaiwanIntradayRepairItem.trade_date == target,
        TaiwanIntradayRepairItem.acquisition_lane == "repair",
        TaiwanIntradayRepairItem.status.in_(("pending", "active")),
        or_(TaiwanIntradayRepairItem.next_check_at.is_(None), TaiwanIntradayRepairItem.next_check_at <= now),
    ).order_by(case((TaiwanIntradayRepairItem.status == "active", 0),
                    (TaiwanIntradayRepairItem.last_reason == _WAITING_EVIDENCE, 1), else_=2),
               TaiwanIntradayRepairItem.attempt_count, TaiwanIntradayRepairItem.updated_at,
               TaiwanIntradayRepairItem.stock_id).limit(SLICE_SIZE).all()
    slots = background_slots(db)
    with closing(_ordered_repair_reads(db, items, slots, now, budget, reread)) as reads:
        _settle_backlog(db, target, now, reread, enqueuer, slots, frozen, budget, reads)


def _empty_repair_backoff(db, item, job, now):
    """Pace only consecutive, unchanged, empty prior-day *provider* acquisitions.

    Rechecking local coverage stays on its normal clock. Do not infer no trade
    from missing minutes, or use attempted admissions as proof of empty data.
    """
    age = (now.astimezone(TAIWAN_TZ).date() - item.trade_date).days
    # Keep the latest week on the original schedule. Older, unchanged gaps
    # need five independent empty receipts before a longer provider pause.
    steps = _EMPTY_REPAIR_MINUTES
    if age > 7:
        steps = (*steps, _OLD_EMPTY_REPAIR_MINUTES)
    if (job.status != "error" or job.ended_at is None or age < 1
            or not now - timedelta(minutes=steps[-1]) < _aware(job.ended_at) <= now):
        return False
    coverage = json.loads(item.coverage_json)
    revision = coverage.get("snapshot_revision")
    expected = coverage.get("target_expected_bucket_count")
    if not isinstance(revision, str) or not revision or type(expected) is not int or expected <= 0:
        return False

    def still_missing(data):
        return (data.get("reread_trade_date") == item.trade_date.isoformat()
                and data.get("reread_ready") is False and data.get("coverage_status") == "missing"
                and data.get("snapshot_revision") == revision
                and type(data.get("target_expected_bucket_count")) is int and data["target_expected_bucket_count"] == expected
                and all(type(data.get(k)) is int and data[k] == 0
                        for k in ("current_session_bar_count", "target_covered_bucket_count")))

    seen_ids = set()

    def empty_receipt(row):
        request = materialization_request(row)
        if (not request or request["consumer"] != "completed_session_repair"
                or request.get("mode") != "completed_session_repair" or request.get("repair_days")
                or request["trade_date"] != item.trade_date.isoformat() or request["stock_id"] != item.stock_id
                or row.status != "error" or row.ended_at is None
                or not now - timedelta(hours=24) <= _aware(row.ended_at) <= _aware(job.ended_at)):
            return False
        try:
            data = json.loads(row.result_json or "{}")
        except ValueError:
            return False
        ids = data.get("last_raw_result_ids") if isinstance(data, dict) else None
        if (not isinstance(ids, list) or not ids or not all(type(i) is int and i > 0 for i in ids)
                or not seen_ids.isdisjoint(ids)):
            return False
        seen_ids.update(ids)
        return (still_missing(data)
                and data.get("reason_code") == "COMPLETED_SESSION_COVERAGE_INCOMPLETE"
                and type(data.get("external_call_count")) is int and data["external_call_count"] > 0
                and all(type(data.get(k)) is int and data[k] == 0 for k in ("provider_failure_count", "bars_written_count"))
                and isinstance(data.get("last_acquisition_limitations"), list)
                and "PROVIDER_RETURNED_NO_BARS" in data["last_acquisition_limitations"])

    if not still_missing(coverage) or not empty_receipt(job):
        return False
    # Exact indexed range, including intervening successes or other consumers.
    with db.no_autoflush:
        previous = db.query(JobRun).filter_by(job_type=JOB_TYPE, target=job.target).filter(
            JobRun.id < job.id).order_by(JobRun.id.desc()).limit(len(steps)).all()
    latest = _aware(job.ended_at)
    end = latest
    for prior, minutes in zip(previous, steps):
        if not empty_receipt(prior):
            break
        previous_end = _aware(prior.ended_at)
        if not end - timedelta(hours=6) <= previous_end <= end:
            break
        end = previous_end
        # The first three tiers still require the entire chain within 6h.
        if minutes != _OLD_EMPTY_REPAIR_MINUTES and end < now - timedelta(hours=6):
            continue
        if now < latest + timedelta(minutes=minutes):
            return True
    return False


def _settle_backlog(db, target, now, reread, enqueuer, slots, frozen, budget, reads):
    for entry in reads:
        if isinstance(entry, _ReadyPage):
            _settle_ready_page(db, entry, target, now, frozen, budget)
            continue
        item, canonical_read = entry
        budget.check()
        was_active = item.status == "active"
        if was_active and item.last_job_id is not None:
            current = db.get(JobRun, item.last_job_id, populate_existing=True)
            if current is not None and current.status in {"queued", "running"}:
                request = materialization_request(current)
                if (request and request["stock_id"] == item.stock_id
                        and (request["trade_date"] == target.isoformat()
                             or target.isoformat() in request.get("repair_days", ()))
                        and now < _aware(datetime.fromisoformat(request["expires_at"]))):
                    # The job owns its reread and provider transaction. A
                    # second projection of all minutes here cannot advance it.
                    continue
        # Pending rows are already observed. Do not spend the rest of a
        # dispatch slice repeatedly reading them with no available worker.
        # Expired obligations still require one last canonical read.
        if (not _owes_reread(item) and slots <= 0 and item.scanned_at is not None
                and completed_taiwan_intraday_repair_eligibility(str(target), now=now)["eligible"]):
            break
        started = monotonic()
        repairable = _observe(db, item, now, canonical_read, frozen)
        budget.record("active_observation" if was_active else "pending_observation", started)
        job = _latest_job(db, item) if item.status not in {"complete", "not_applicable"} else None
        if job is not None:
            item.last_job_id = job.id
            # Expiration belongs to the canonical dispatcher, including queued
            # jobs beyond its current bounded slice. Never admit an overlapping
            # episode or close an obligation while that owner still has it.
            if job.status in {"queued", "running"}:
                item.status = "active"
                item.next_check_at = now + timedelta(seconds=settings.scheduler_taiwan_intraday_repair_interval_seconds)
                db.commit()
                continue
            result = json.loads(job.result_json or "{}")
            retry_after = result.get("retry_not_before_at")
            if retry_after and _aware(datetime.fromisoformat(retry_after)) > now:
                item.next_check_at = _aware(datetime.fromisoformat(retry_after)).astimezone(TAIWAN_TZ)
                db.commit()
                continue
            if repairable and not was_active and _empty_repair_backoff(db, item, job, now):
                item.last_reason = "WAITING_AFTER_REPEATED_EMPTY_RECEIPTS"
                db.commit()
                continue
        db.commit()
        # A terminal job releases its active obligation to the pending
        # fairness order. Never renew it from the active-priority slice.
        if was_active:
            continue
        if budget.should_pause():
            raise _AuditYield("scheduler_pause")
        backoff = completed_lane_backoff(db)
        if (not repairable or slots <= 0 or (backoff and now < backoff)
                or not _reserve(db, now)):
            continue
        started = monotonic()
        page = _history_page(db, item, frozen, now)
        budget.record("history_page", started)
        # Save attempted admission before invoking the independently committing
        # Job owner. A crash never loses the coverage obligation or its budget.
        item.attempt_count += 1
        db.commit()
        started = monotonic()
        try:
            job, created = enqueuer(db, stock_id=item.stock_id, trade_date=target.isoformat(),
                requested_at=now, consumer="completed_session_repair", timeout_seconds=120,
                max_external_calls=1 if page else 2, observed_repair=item,
                **({"repair_days": page} if page else {}))
            if job is not None:
                item.last_job_id = job.id
                if created and page:
                    _share_receipt_window(db, item, job, page, now)
                item.status = "active" if job.status in {"queued", "running"} else "pending"
                if item.status == "active":
                    slots -= 1
                    item.next_check_at = now + timedelta(seconds=settings.scheduler_taiwan_intraday_repair_interval_seconds)
                # Even a terminal success must pass an exact-date reread.
                elif job.status == "success":
                    _observe(db, item, now, reread, frozen)
        except (ValueError, RuntimeError) as exc:
            db.rollback()
            item.last_reason = f"ADMISSION_FAILED:{type(exc).__name__}"
            item.status = "pending"
            logger.warning("TW repair admission failed %s %s: %s", item.stock_id, target, type(exc).__name__)
        db.commit()
        budget.record("admission", started)


def _provider_metrics(db, target):
    # Keep the source/time/target predicates ahead of JSON decoding. The same
    # large receipt supplies four measures and must be decoded only once.
    from sqlalchemy import select
    from app.db.query_expressions import parsed_json_document, json_count_field

    scoped = (select(JobRun.request_json, JobRun.result_json)
        .where(JobRun.job_type == JOB_TYPE, JobRun.target.like(f"{PREFIX}%:{target}:tw.intraday.1m:1m"),
               JobRun.created_at >= datetime.combine(target, time.min, TAIWAN_TZ).astimezone(timezone.utc))
        .cte("daily_demands").prefix_with("MATERIALIZED", dialect="postgresql"))
    requests = (select(parsed_json_document(db, scoped.c.request_json).label("request"), scoped.c.result_json)
                .cte("requests").prefix_with("MATERIALIZED", dialect="postgresql"))

    def request_field(key):
        if db.get_bind().dialect.name == "postgresql":
            return requests.c.request[key].astext
        return func.json_extract(requests.c.request, "$." + key)

    reports = (select(parsed_json_document(db, requests.c.result_json).label("document"))
               .where(request_field("trade_date") == target.isoformat(),
                      request_field("consumer").in_(("completed_session", "completed_session_repair")))
               .cte("reports").prefix_with("MATERIALIZED", dialect="postgresql"))
    failure, backoff, attempts = (json_count_field(db, reports.c.document, field) for field in
                                  ("provider_failure_count", "provider_backoff_count", "attempt_count"))
    failures, backoffs, retries, unknown = db.execute(select(
        func.coalesce(func.sum(failure), 0), func.coalesce(func.sum(backoff), 0),
        func.coalesce(func.sum(case((attempts > 1, attempts - 1), else_=0)), 0),
        func.count() - func.count(failure))).one()
    return dict(provider_failure_count=count_value(failures), provider_backoff_count=count_value(backoffs),
                provider_retry_count=count_value(retries), provider_metrics_unknown_jobs=count_value(unknown))


def _summary(db, row, state, target, now, *, sample_providers=True):
    members = [item["stock_id"] for item in state.get("universe", [])]
    query = db.query(TaiwanIntradayRepairItem).filter(
        TaiwanIntradayRepairItem.trade_date == target)
    if "universe_revision" in state:
        query = query.filter(TaiwanIntradayRepairItem.stock_id.in_(members))
    item = TaiwanIntradayRepairItem
    # Aggregate in SQL, including queued lineage. Never hydrate/expire every
    # obligation and then issue one JobRun SELECT per active member.
    groups = query.with_entities(item.status, item.acquisition_lane, func.count(),
        func.count(item.scanned_at), func.count(item.normal_attempted_at),
        func.sum(item.attempt_count)).group_by(item.status, item.acquisition_lane).all()
    counts = {}
    repair_counts = {}
    scanned = normal_submitted = normal_succeeded = normal_failed = repair_retry = 0
    for status, lane, count, scan_count, normal_count, attempts in groups:
        counts[status] = counts.get(status, 0) + count
        scanned += scan_count
        normal_submitted += normal_count
        if lane == "repair":
            repair_counts[status] = repair_counts.get(status, 0) + count
            normal_failed += normal_count
            repair_retry += count_value(attempts)
        elif status == "complete":
            normal_succeeded += normal_count
    pending = counts.get("pending", 0)
    active = counts.get("active", 0)
    unfillable = counts.get("unfillable", 0)
    if "universe_revision" in state:
        state["coverage_scan_complete"] = scanned == len(members)
    closed = bool(state.get("coverage_scan_complete") and pending + active == 0)
    _, budget = _cycle_budget(db, now)
    # Old daily-budget diagnostics are not the active admission policy.
    state.pop("daily_admissions_reserved", None)
    state.pop("budget_execution_date", None)
    queued = query.join(JobRun, JobRun.id == item.last_job_id).filter(
        item.status == "active", JobRun.status == "queued").count()
    complete = counts.get("complete", 0)
    terminal = unfillable + counts.get("not_applicable", 0)
    # Provider diagnostics are historical counters. Sample once per execution
    # window and at closure. Coverage, active and terminal counts are live.
    sampled = state.get("provider_metrics_as_of")
    needs_sample = not sampled or datetime.fromisoformat(sampled) < datetime.fromisoformat(budget["window_start"])
    if (sample_providers and needs_sample) or (closed and not state.get("lifecycle_complete")):
        state.update(_provider_metrics(db, target), provider_metrics_as_of=now.isoformat())
    if complete and not state.get("first_completion_at"):
        state["first_completion_at"] = now.isoformat()
    if closed and not state.get("lifecycle_completed_at"):
        state["lifecycle_completed_at"] = now.isoformat()
    end = datetime.fromisoformat(state["lifecycle_completed_at"]) if closed and state.get("lifecycle_completed_at") else now
    duration = max(0, (end - datetime.fromisoformat(state.get("started_at", now.isoformat()))).total_seconds())
    state.update(trade_date=target.isoformat(), audited_count=scanned,
        scanned_count=scanned, complete_count=complete, pending_count=pending,
        queued_count=queued, active_count=active - queued,
        failed_retryable_count=repair_counts.get("pending", 0) + repair_counts.get("active", 0),
        terminal_count=terminal, remaining_count=pending + active,
        normal_submitted_count=normal_submitted, normal_succeeded_count=normal_succeeded,
        normal_failed_count=normal_failed, repair_retry_count=repair_retry,
        completion_ratio=complete / sum(counts.values()) if counts else 0,
        terminal_ratio=terminal / sum(counts.values()) if counts else 0,
        duration_seconds=duration, throughput_symbols_per_minute=complete * 60 / duration if duration else 0,
        pending_repair_count=repair_counts.get("pending", 0),
        active_repair_count=repair_counts.get("active", 0),
        completed_repair_count=repair_counts.get("complete", 0), unfillable_count=unfillable,
        not_applicable_count=counts.get("not_applicable", 0),
        repair_backlog_empty=repair_counts.get("pending", 0) + repair_counts.get("active", 0) == 0, lifecycle_complete=closed,
        repair_complete=closed and unfillable == 0,
        data_complete=closed and unfillable == 0 and not state.get("market_closure"),
        admission_window_start=budget["window_start"], admission_window_end=budget["window_end"],
        admissions_reserved=budget.get("reserved", 0),
        admission_limit=settings.scheduler_taiwan_intraday_repair_max_symbols_per_window,
        repair_budget_exhausted=(settings.scheduler_taiwan_intraday_repair_max_symbols_per_window is not None
            and budget.get("reserved", 0) >= settings.scheduler_taiwan_intraday_repair_max_symbols_per_window))
    save_checkpoint(db, row, state, now)
    return state


def _audit_session_turn(db, newest, now):
    # Evaluate completion only on a primary-key page. Sparse older obligations
    # must advance even if the first expensive day consumes the entire slice.
    model = TaiwanIntradaySchedulerState
    turn = db.get(model, "tw-coverage-turn")
    cursor = json.loads(turn.state_json) if turn is not None else {}
    after = cursor.get("after_key", AUDIT_PREFIX)
    # The second slot after today's turn can settle a finished page. Never
    # advance the rotation cursor for this shortcut or consume an older-first
    # turn: an active stream of receipts must not starve untouched sessions.
    if not cursor.get("older_first"):
        item = TaiwanIntradayRepairItem
        ready = db.query(item.trade_date).join(JobRun, JobRun.id == item.last_job_id).filter(
            item.trade_date < date.fromisoformat(newest.key[len(AUDIT_PREFIX):]),
            item.status == "active", item.acquisition_lane == "repair",
            or_(item.next_check_at.is_(None), item.next_check_at <= now),
            JobRun.status.notin_(("queued", "running")),
        ).order_by(item.updated_at, item.trade_date).first()
        if ready:
            due = db.get(model, f"{AUDIT_PREFIX}{ready.trade_date}")
            if due is not None:
                if turn is None:
                    turn, _ = checkpoint(db, "tw-coverage-turn")
                save_checkpoint(db, turn, dict(cursor, older_first=True), now)
                return [newest, due]
    # Inspect the frozen JSON only up to the first open session. Parsing the
    # whole page three times on PostgreSQL dominated a short dispatch slice.
    query = db.query(model.key).filter(model.key < newest.key).order_by(model.key)
    page = query.filter(model.key > after).limit(AUDIT_HISTORY_PAGE).all()
    if not page and after != AUDIT_PREFIX:
        # The empty probe examined no JSON. Wrap so small backlogs retain cadence.
        page = query.filter(model.key > AUDIT_PREFIX).limit(AUDIT_HISTORY_PAGE).all()
    selected = [newest]
    if not page and not cursor:
        return selected
    older_key = None
    for (key,) in page:
        candidate = db.get(model, key)
        if candidate is None:
            continue
        state = json.loads(candidate.state_json)
        if (state.get("lifecycle_complete") != 1 or state.get("universe_revision") is None
                or (state.get("unfillable_count") and (
                    date.fromisoformat(key[len(AUDIT_PREFIX):]) in TAIWAN_EMERGENCY_MARKET_CLOSURES
                    or completed_taiwan_intraday_repair_eligibility(key[len(AUDIT_PREFIX):], now=now)["eligible"]))):
            older_key = key
            break
    next_cursor = dict(cursor)
    if older_key is None:
        next_cursor["after_key"] = page[-1].key if len(page) == AUDIT_HISTORY_PAGE else AUDIT_PREFIX
    else:
        older = db.get(model, older_key)
        if cursor.get("older_first"):
            selected = [older, newest]
            next_cursor["after_key"] = older_key
        else:
            selected.append(older)
        next_cursor["older_first"] = selected[0] is newest
    if next_cursor != cursor:
        if turn is None:
            turn, _ = checkpoint(db, "tw-coverage-turn")
        save_checkpoint(db, turn, next_cursor, now)
    return selected


def _reopen_reachable(db, row, state, target, now):
    """Reconsider horizon exits under current dated routes and verified closures."""
    closure = TAIWAN_EMERGENCY_MARKET_CLOSURES.get(target)
    if closure is not None:
        from app.market.intraday_repository import TaiwanIntradayBarRepository

        # A calendar correction may explain a wholly missing session. Never
        # discard or reclassify a recorded positive or still-running obligation.
        item = TaiwanIntradayRepairItem
        session = db.query(item).filter(item.trade_date == target)
        if (session.filter(item.status.in_(("active", "complete"))).first()
                or TaiwanIntradayBarRepository(db).has_stored_session_bars(target)):
            return
        changed = session.filter(
            item.status == "unfillable", item.last_reason == "OUT_OF_REPAIR_HORIZON",
            json_integer(item.coverage_json, "$.current_session_bar_count") == 0,
            func.json_extract(item.coverage_json, "$.reread_trade_date") == str(target),
        ).update({item.status: "not_applicable", item.last_reason: closure.reason_code,
                  item.updated_at: now}, synchronize_session=False)
        if changed:
            state["market_closure"] = dict(at=now.isoformat(), trade_date=str(target), source=closure.source,
                reason_code=closure.reason_code, name=closure.name, reclassified=changed,
                previous_reason="OUT_OF_REPAIR_HORIZON", previous_unfillable_count=state.get("unfillable_count"))
            state.update(unfillable_count=state.get("unfillable_count", changed) - changed, data_complete=False)
            save_checkpoint(db, row, state, now)
        else:
            db.rollback()
        return
    if not completed_taiwan_intraday_repair_eligibility(str(target), now=now)["eligible"]:
        return
    item = TaiwanIntradayRepairItem
    changed = db.execute(update(item).where(item.trade_date == target, item.status == "unfillable",
        item.last_reason.in_(("OUT_OF_REPAIR_HORIZON", "OUT_OF_REPAIR_HORIZON_WITH_READ_FAILURE")),
    ).values(status="pending", acquisition_lane="repair", next_check_at=now,
        last_reason="REOPENED_DATED_ROUTE_AVAILABLE", updated_at=now),
        execution_options={"synchronize_session": False}).rowcount
    if changed:
        state.setdefault("horizon_recoveries", []).append(dict(at=now.isoformat(), reopened=changed,
            previous_closed_at=state.pop("lifecycle_completed_at", None)))
        state.update(lifecycle_complete=False, repair_complete=False, data_complete=False,
                     repair_backlog_empty=False, next_repair_cycle_at=now.isoformat())
        save_checkpoint(db, row, state, now)
    else:
        db.rollback()


def _wake_regular_activity(db, row, state, target, frozen, now):
    """A new venue receipt makes a previously sampled gap worth rereading.

    Wake only the original dated obligations. Successful, running, expired
    and provider-backoff work retain their state and ownership.
    """
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.taiwan_rules import taiwan_daily_price_release_at

    if now < taiwan_daily_price_release_at(target):
        return
    candidates = {s for s, ref in frozen.items()
                  if ref.get("venue") == "TPEX" and ref.get("instrument_type") == "stock"}
    if not candidates:
        return
    item = TaiwanIntradayRepairItem
    waiting = (
        item.trade_date == target, item.acquisition_lane == "repair", item.status == "pending",
        item.last_reason == _WAITING_EVIDENCE, item.next_check_at > now,
    )
    if not db.query(item.stock_id).filter(*waiting).first():
        return
    report = TaiwanOfficialDailyBarRepository(db).tpex_regular_activity(target, as_of=now)
    if not report or state.get("tpex_regular_receipt", {}).get("id") == report[0]:
        return
    covered = sorted(candidates.intersection(report[2]))
    count = db.execute(update(item).where(*waiting, item.stock_id.in_(covered)).values(
        next_check_at=now, updated_at=now), execution_options={"synchronize_session": "fetch"}).rowcount
    state["tpex_regular_receipt"] = {
        "id": report[0], "sha256": report[1], "at": now.isoformat(), "rechecks": count,
    }
    if count:
        state["next_repair_cycle_at"] = now.isoformat()
    save_checkpoint(db, row, state, now)


def audit_completed_sessions(db, *, now, reread, enqueuer, background_slots, budget=None):
    if not _pass_lock.acquire(blocking=False):
        return {"status": "skipped", "reason": "coverage_audit_in_flight"}
    try:
        budget = budget or AuditSlice()
        budget.check()
        latest = latest_completed_taiwan_session_date(now)
        if latest == now.date() and now.time().replace(tzinfo=None) < time(13, 35):
            latest = previous_taiwan_trading_day(latest, include_value=False)
        newest, _ = checkpoint(db, f"{AUDIT_PREFIX}{latest}", initial={"trade_date": latest.isoformat()})
        selected = _audit_session_turn(db, newest, now)
        # A prior session's current-date endpoints can disappear on the next
        # open. Prioritize the first repair pass while those receipts are
        # reachable. Previously attempted days still take their audit turns.
        if (selected[0].key != newest.key and db.query(TaiwanIntradayRepairItem.stock_id).filter(
                TaiwanIntradayRepairItem.trade_date == latest,
                TaiwanIntradayRepairItem.status == "pending",
                TaiwanIntradayRepairItem.acquisition_lane == "repair",
                TaiwanIntradayRepairItem.attempt_count == 0,
                or_(TaiwanIntradayRepairItem.next_check_at.is_(None),
                    TaiwanIntradayRepairItem.next_check_at <= now)).first() is not None):
            selected.reverse()
        summaries = []
        for row in selected:
            budget.check()
            state = json.loads(row.state_json)
            target = date.fromisoformat(row.key[len(AUDIT_PREFIX):])
            _freeze(db, row, state, target, now, budget)
            if state.get("unfillable_count"):
                _reopen_reachable(db, row, state, target, now)
            budget.check()
            # Once this frozen inventory has no remaining obligation, keep
            # the live counts without reloading its venue/event evidence on
            # every historical turn. Reopened rows still use the normal path.
            if state.get("lifecycle_complete") and state.get("universe_revision"):
                item = TaiwanIntradayRepairItem
                open_item = db.query(item.stock_id).filter(item.trade_date == target, or_(
                    item.scanned_at.is_(None), item.status.in_(("pending", "active")))).first()
                if not open_item:
                    summaries.append(_summary(db, row, state, target, now))
                    continue
            # The frozen inventory is immutable. Evaluate newly published
            # whole-session suspension receipts separately, once per date.
            from app.market.tw_corporate_events import taiwan_session_suspensions
            from app.market.tw_universe import effective_venue_departure_evidence
            started = monotonic()
            frozen = {item["stock_id"]: dict(item) for item in state.get("universe", [])}
            venues = {key: value["venue"] for key, value in frozen.items()}
            for symbol, proof in taiwan_session_suspensions(venues, target, available_at=now).items():
                frozen[symbol]["suspension"] = proof
            for symbol, proof in effective_venue_departure_evidence(
                    db, venues, trade_date=target, available_at=now).items():
                frozen[symbol]["departure"] = proof
            _wake_regular_activity(db, row, state, target, frozen, now)
            budget.record("status_evidence", started)
            try:
                _normal_materialization(db, target, now, reread, enqueuer, frozen, budget)
                due = state.get("next_repair_cycle_at")
                if due is None or now >= datetime.fromisoformat(due):
                    _process_backlog(db, target, now, reread, enqueuer, background_slots, frozen, budget)
                    budget.check()
                    state["next_repair_cycle_at"] = (now + timedelta(
                        seconds=settings.scheduler_taiwan_intraday_repair_interval_seconds)).isoformat()
                budget.check()
            except _AuditYield as exc:
                if str(exc) == "slice_budget" and not budget.should_pause():
                    # Publish only durable progress. A busy date can exhaust
                    # every turn. Do not postpone its counts until a quiet day.
                    db.rollback()
                    persisted = json.loads(row.state_json)
                    if not budget.should_pause():
                        persisted["last_audit_slice"] = budget.report(now)
                        _summary(db, row, persisted, target, now, sample_providers=False)
                raise
            state["last_audit_slice"] = budget.report(now)
            summaries.append(_summary(db, row, state, target, now))
        latest_summary = next(item for item in summaries if item["trade_date"] == latest.isoformat())
        return {**latest_summary, "sessions": summaries}
    except _AuditYield as exc:
        # Previous per-item commits remain durable. Never advance the
        # repair-cycle deadline on an unfinished slice.
        db.rollback()
        return {"status": "partial", "reason": str(exc),
                "coverage_scan_complete": False, "lifecycle_complete": False,
                "data_complete": False, "repair_complete": False}
    except OperationalError:
        # The caller may reuse its Session. Only the current unit rolls back;
        # prior committed obligations, admissions and the cycle cursor survive.
        db.rollback()
        raise
    finally:
        _pass_lock.release()
