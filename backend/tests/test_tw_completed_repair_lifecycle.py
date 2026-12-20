from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import Base, JobRun, StockMaster, TaiwanIntradayRepairItem as Item, TaiwanIntradaySchedulerState as State
from app.jobs import taiwan_intraday_bar_scheduler as scheduler
from app.jobs import taiwan_intraday_repair as repair
from app.jobs import taiwan_intraday_demand as demand
from app.jobs.service import MARKET_BACKGROUND_MAX_IN_FLIGHT, mark_interrupted_jobs
from app.market.trading_calendar import TAIWAN_TZ

DAY = datetime(2026, 9, 21, 15, tzinfo=TAIWAN_TZ)


def check_repair_metrics(db):
    day = DAY.date().replace(year=2028, month=5, day=23)
    target = f"{demand.PREFIX}TW:TWSE:4623:{day}:tw.intraday.1m:1m"
    now = datetime(2028, 5, 23, 8, tzinfo=timezone.utc)
    request = json.dumps({"consumer": "completed_session_repair", "trade_date": str(day)})
    normal = request.replace("completed_session_repair", "completed_session")
    large = json.dumps(dict(provider_failure_count=2, provider_backoff_count=3, attempt_count=4,
                            details=["測試" * 4096]))
    for rq, value in [(request, large), (normal, '{"provider_failure_count":1,"attempt_count":1}'),
                      (request, '{}'), (request, ''), (request, None), (request, '{bad'),
                      (request, '{"provider_failure_count":false,"attempt_count":true}'),
                      (request, '{"provider_failure_count":"8","provider_backoff_count":-1,"attempt_count":2.5}'),
                      (request, '{"provider_failure_count":null}'),
                      (request.replace("completed_session_repair", "current"), large),
                      ('invalid', large), (request.replace(str(day), "2028-05-22"), large)]:
        db.add(JobRun(job_type=demand.JOB_TYPE, target=target, request_json=rq, result_json=value,
                      status="success", created_at=now))
    db.flush()
    got = repair._provider_metrics(db, day)
    assert got == dict(provider_failure_count=3, provider_backoff_count=3, provider_retry_count=3,
                       provider_metrics_unknown_jobs=7)
    assert all(type(v) is int for v in got.values())
    assert not any(repair._provider_metrics(db, day - timedelta(days=1)).values())


def test_provider_metrics_exclude_wrong_scope_and_untyped_counters():
    engine = create_engine("sqlite:///:memory:")
    try:
        JobRun.__table__.create(engine)
        with sessionmaker(engine)() as db:
            check_repair_metrics(db)
    finally:
        engine.dispose()


@pytest.fixture
def harness(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    ready = set()
    calls = []
    reads = []
    def reread(db, request, now):
        key = (request["trade_date"], request["stock_id"])
        reads.append((key, now))
        return {"reread_trade_date": key[0], "reread_ready": key in ready,
                "current_session_bar_count": 265 if key in ready else 0}
    def enqueue(db, **kw):
        calls.append(kw)
        request = dict(contract_version=demand.VERSION, market="TW", venue="TWSE",
            stock_id=kw["stock_id"], trade_date=kw["trade_date"], dataset="tw.intraday.1m",
            operation="tw.refresh_intraday_bars", interval="1m", consumer=kw["consumer"],
            mode="completed_session_repair", realtime_policy="prefer_live", max_attempts=3,
            max_external_calls=2, expires_at=(kw["requested_at"] + timedelta(seconds=120)).isoformat())
        job = JobRun(job_type=demand.JOB_TYPE, target=demand._target(request), status="queued",
            request_json=json.dumps(request), created_at=kw["requested_at"])
        db.add(job)
        db.commit()
        return job, True
    def add(symbol, kind="stock", active=True, market="TWSE"):
        with factory() as db:
            db.add(StockMaster(stock_id=symbol, market=market, instrument_type=kind, is_active=active))
            db.commit()
    def run(now=DAY, enqueuer=enqueue):
        # Recovery fixtures explicitly hand off residual obligations. Production
        # discovery belongs to normal ingestion, covered by the convergence test.
        with factory() as db:
            target = repair.latest_completed_taiwan_session_date(now)
            for (symbol,) in db.query(StockMaster.stock_id).all():
                if repair._eligible(db, symbol) and db.get(Item, (target, symbol)) is None:
                    db.add(Item(trade_date=target, stock_id=symbol, acquisition_lane="repair",
                        last_reason="EXPLICIT_REPAIR_OBLIGATION", scanned_at=now))
            db.commit()
        return scheduler.audit_completed_taiwan_intraday_coverage(now=now, session_factory=factory, enqueuer=enqueuer)
    monkeypatch.setattr(scheduler, "_reread", reread)
    monkeypatch.setattr(scheduler, "dispatch_due_materializations", lambda *a, **kw: 0)
    monkeypatch.setattr(scheduler.settings, "job_worker_max_concurrency", 3)
    monkeypatch.setattr(scheduler.settings, "scheduler_taiwan_intraday_repair_max_symbols_per_window", 2)
    yield SimpleNamespace(factory=factory, ready=ready, calls=calls, reads=reads, add=add, run=run, enqueue=enqueue)
    engine.dispose()


@pytest.mark.parametrize("reason", ["OFFICIAL_SUSPENSION", "OFFICIAL_VENUE_DELISTING"])
def test_authoritative_status_requires_zero_actual_bars_and_correct_scope(harness, monkeypatch, reason):
    from app.market import tw_corporate_events, tw_universe
    h = harness
    for symbol in ("2330", "2431"):
        h.add(symbol)
    h.ready.add((DAY.date().isoformat(), "2330"))
    def evidence(venues):
        return {code: {"reason": reason, "receipt_id": "proof-" + code} for code in venues}
    if reason == "OFFICIAL_SUSPENSION":
        monkeypatch.setattr(tw_corporate_events, "taiwan_session_suspensions",
                            lambda venues, target, available_at: evidence(venues))
    else:
        monkeypatch.setattr(tw_universe, "effective_venue_departure_evidence",
                            lambda db, venues, **kwargs: evidence(venues))
    result = h.run()
    assert not h.calls and result["not_applicable_count"] == 1
    with h.factory() as db:
        suspended = db.get(Item, (DAY.date(), "2431"))
        assert suspended.status == "not_applicable" and suspended.last_reason == reason
        assert json.loads(suspended.coverage_json)["instrument_status_evidence"]["receipt_id"] == "proof-2431"
        assert db.get(Item, (DAY.date(), "2330")).status == "complete"


def test_reopen_only_reachable_horizon_exits_once(harness, monkeypatch):
    with harness.factory() as db:
        target = DAY.date()
        row, state = repair.checkpoint(db, repair.AUDIT_PREFIX + str(target), initial={
            "lifecycle_completed_at": DAY.isoformat(), "lifecycle_complete": True, "unfillable_count": 2})
        for code, status, reason in (("2330", "complete", "CANONICAL_COVERAGE_READY"),
                                      ("2431", "unfillable", "OUT_OF_REPAIR_HORIZON"),
                                      ("3028", "unfillable", "DIFFERENT_TERMINAL_REASON")):
            db.add(Item(trade_date=target, stock_id=code, status=status, last_reason=reason, attempt_count=3))
        db.commit()
        monkeypatch.setattr(repair, "completed_taiwan_intraday_repair_eligibility", lambda *a, **k: {"eligible": True})
        for _ in range(2):
            repair._reopen_reachable(db, row, state, target, DAY)
        assert [db.get(Item, (target, code)).status for code in ("2330", "2431", "3028")] == [
            "complete", "pending", "unfillable"]
        assert db.get(Item, (target, "2431")).attempt_count == 3
        assert not state["lifecycle_complete"] and len(state["horizon_recoveries"]) == 1
        assert state["horizon_recoveries"][0]["previous_closed_at"] == DAY.isoformat()


@pytest.fixture(params=[2, 3], ids=["two-slots", "three-slots"])
def repair_slots(request, monkeypatch):
    # A SQLite fixture may run on a host configured for the PG worker pool.
    # Keep both limits explicit and independent of the running installation.
    capacity = request.param
    monkeypatch.setattr(scheduler, "MARKET_BACKGROUND_MAX_IN_FLIGHT", capacity)
    monkeypatch.setattr(scheduler, "available_background_slots", lambda: capacity)
    return capacity


def test_scan_preserves_all_obligations_after_quota_and_reopening(harness, repair_slots):
    h = harness
    for i in range(70):
        h.add(str(2000 + i))
    for _ in range(3):
        result = h.run()
    assert result["coverage_scan_complete"]
    assert result["pending_repair_count"] == 68 and result["active_repair_count"] == 2
    assert not result["repair_complete"] and len(h.calls) == 2
    # A new quota window cannot exceed the still occupied background capacity.
    next_window = h.run(DAY + timedelta(minutes=10))
    assert len(h.calls) == len({call["stock_id"] for call in h.calls}) == repair_slots
    assert next_window["active_repair_count"] == repair_slots
    assert next_window["pending_repair_count"] == 70 - repair_slots
    with h.factory() as db:
        assert db.query(Item).count() == 70
        assert db.query(JobRun).count() == repair_slots  # No checkpoint jobs.


def test_next_day_preopen_retries_interrupted_exact_date(harness):
    h = harness
    h.add("2344")
    h.run()
    with h.factory() as db:
        assert mark_interrupted_jobs(db) == 1
    result = h.run(datetime(2026, 9, 22, 9, tzinfo=TAIWAN_TZ))
    assert len(h.calls) == 1 and result["pending_repair_count"] == 1
    assert result["active_repair_count"] == 0
    result = h.run(datetime(2026, 9, 22, 9, 5, tzinfo=TAIWAN_TZ))
    assert h.calls[-1]["trade_date"] == "2026-09-21"
    assert len(h.calls) == 2 and result["active_repair_count"] == 1
    assert result["admission_window_start"].startswith("2026-09-22")


def test_restart_with_canonical_evidence_does_not_fetch(harness):
    h = harness
    h.add("2344")
    h.run()
    with h.factory() as db:
        mark_interrupted_jobs(db)
    h.ready.add(("2026-09-21", "2344"))
    result = h.run(DAY + timedelta(minutes=10))
    assert result["repair_complete"] and result["completed_repair_count"] == 1
    assert len(h.calls) == 1


def _empty_receipts(h, count, *, change=None):
    h.add("2344")
    now = DAY.replace(day=22, hour=8)
    coverage = dict(reread_trade_date=str(DAY.date()), current_session_bar_count=0,
                    reread_ready=False, coverage_status="missing", target_expected_bucket_count=265,
                    target_covered_bucket_count=0, snapshot_revision="still-empty")
    with h.factory() as db:
        for i in range(count):
            at = now - timedelta(minutes=5 * (count - i))
            job, _ = h.enqueue(db, requested_at=at, stock_id="2344", trade_date=str(DAY.date()),
                               consumer="completed_session_repair")
            job.ended_at = at.astimezone(timezone.utc)
            job.status = "error"
            result = dict(coverage, external_call_count=1, provider_failure_count=0,
                          bars_written_count=0, last_raw_result_ids=[i + 1],
                          last_acquisition_limitations=["PROVIDER_RETURNED_NO_BARS"],
                          reason_code="COMPLETED_SESSION_COVERAGE_INCOMPLETE")
            if change and i == count - 2:
                change(job, result)
            job.result_json = json.dumps(result)
            db.commit()
        db.add(Item(trade_date=DAY.date(), stock_id="2344", scanned_at=at, last_job_id=job.id,
                    acquisition_lane="repair", attempt_count=99))
        db.commit()
    h.calls.clear()
    return now, coverage


@pytest.mark.parametrize("count,minutes", [(2, 15), (3, 30), (4, 60), (5, 60)])
def test_consecutive_empty_receipts_defer_only_provider_until_fixed_deadline(harness, monkeypatch, count, minutes):
    h = harness
    now, coverage = _empty_receipts(h, count)
    monkeypatch.setattr(scheduler, "_reread", lambda *_: coverage)
    assert h.run(now)["pending_repair_count"] == 1
    assert not h.calls
    with h.factory() as db:
        item = db.get(Item, (DAY.date(), "2344"))
        assert item.attempt_count == 99 and item.last_reason == "WAITING_AFTER_REPEATED_EMPTY_RECEIPTS"
        assert item.next_check_at == (now + timedelta(minutes=5)).replace(tzinfo=None)
    deadline = now + timedelta(minutes=minutes - 5)
    h.run(deadline - timedelta(minutes=5))
    assert not h.calls
    h.run(deadline)
    assert len(h.calls) == 1


@pytest.mark.parametrize("change", [
    lambda job, result: result.update(last_raw_result_ids=[]),
    lambda job, result: result.update(last_raw_result_ids=[2]),
    lambda job, result: result.update(last_raw_result_ids=[False]),
    lambda job, result: result.update(provider_failure_count=1),
    lambda job, result: result.update(snapshot_revision="different"),
    lambda job, result: result.update(target_covered_bucket_count=1),
    lambda job, result: result.update(current_session_bar_count=False),
    lambda job, result: result.update(reread_trade_date="2026-09-18"),
    lambda job, result: setattr(job, "status", "success"),
    lambda job, result: setattr(job, "request_json", job.request_json.replace("completed_session_repair", "operator", 1)),
])
def test_attempt_count_and_unrelated_receipts_do_not_throttle(harness, monkeypatch, change):
    h = harness
    now, coverage = _empty_receipts(h, 2, change=change)
    monkeypatch.setattr(scheduler, "_reread", lambda *_: coverage)
    h.run(now)
    assert len(h.calls) == 1


def test_empty_receipts_never_delay_canonical_completion(harness, monkeypatch):
    h = harness
    now, coverage = _empty_receipts(h, 4)
    monkeypatch.setattr(scheduler, "_reread", lambda *_: coverage)
    h.run(now)
    coverage.update(reread_ready=True, current_session_bar_count=265, coverage_status="ready")
    assert h.run(now + timedelta(minutes=5))["completed_repair_count"] == 1
    assert not h.calls


@pytest.mark.parametrize("same_day", [True, False])
def test_empty_receipts_require_prior_day_and_unchanged_reread(harness, same_day):
    h = harness
    now, coverage = _empty_receipts(h, 2)
    with h.factory() as db:
        item = db.get(Item, (DAY.date(), "2344"))
        job = db.get(JobRun, item.last_job_id)
        if same_day:
            now = DAY.replace(hour=23, minute=59)
            for row in db.query(JobRun):
                row.ended_at = (now - timedelta(minutes=5)).astimezone(timezone.utc)
        else:
            coverage["snapshot_revision"] = "local-data-changed"
        item.coverage_json = json.dumps(coverage)
        assert not repair._empty_repair_backoff(db, item, job, now)


@pytest.mark.parametrize("age,minutes,previous,hold", [
    (7, 61, (1, 2, 3, 4), False),                 # unaffected recent week
    (8, 239, (1, 3, 5, 7), True),
    (8, 240, (1, 3, 5, 7), False),                # fixed deadline, no sliding
    (9, 61, (1, 2, 3), False),                    # only four receipts
    (9, 61, (1, 3, 5, 12), False),                # break longer than six hours
    (9, 239, (6, 12, 18, 24), False),             # first receipt older than a day
    (9, 100, (1, 3, 2, 4), False),                # out-of-order episode
    (9, 10, (5.95,), False),                      # prior tier still checks six hours
])
def test_old_empty_history_requires_five_receipts_and_releases_on_time(harness, age, minutes, previous, hold):
    _, coverage = _empty_receipts(harness, 1 + len(previous))
    now = DAY + timedelta(days=age)
    with harness.factory() as db:
        item = db.get(Item, (DAY.date(), "2344"))
        item.coverage_json = json.dumps(coverage)
        jobs = db.query(JobRun).order_by(JobRun.id.desc()).all()
        for row, offset in zip(jobs, (0, *previous)):
            row.ended_at = (now - timedelta(minutes=minutes, hours=offset)).astimezone(timezone.utc)
        assert repair._empty_repair_backoff(db, item, jobs[0], now) is hold
        coverage.update(reread_ready=True, coverage_status="ready", current_session_bar_count=265)
        item.coverage_json = json.dumps(coverage)
        assert not repair._empty_repair_backoff(db, item, jobs[0], now)


@pytest.mark.parametrize("change", [
    lambda job, data: data.update(provider_failure_count=1),
    lambda job, data: data.update(last_raw_result_ids=[5]),
    lambda job, data: data.update(coverage_status="partial"),
    lambda job, data: data.update(bars_written_count=1),
    lambda job, data: data.update(snapshot_revision="new"),
    lambda job, data: setattr(job, "status", "success"),
    lambda job, data: setattr(job, "request_json", job.request_json.replace("completed_session_repair", "current")),
])
def test_old_empty_history_does_not_defer_changed_or_unverified_receipts(harness, change):
    _, coverage = _empty_receipts(harness, 5, change=change)
    now = DAY + timedelta(days=10)
    with harness.factory() as db:
        item = db.get(Item, (DAY.date(), "2344"))
        item.coverage_json = json.dumps(coverage)
        jobs = db.query(JobRun).order_by(JobRun.id.desc()).all()
        for i, row in enumerate(jobs):
            row.ended_at = (now - timedelta(hours=i + 1)).astimezone(timezone.utc)
        assert not repair._empty_repair_backoff(db, item, jobs[0], now)


def test_same_window_restart_uses_remaining_budget(harness):
    h = harness
    h.add("2344")
    h.run()
    with h.factory() as db:
        mark_interrupted_jobs(db)
    # Reconcile active -> pending before readmission. Simulate an early
    # recheck within the same window; reopening never mints reservations.
    for minute in range(1, 5):
        with h.factory() as db:
            db.query(Item).one().next_check_at = DAY
            db.commit()
        result = h.run(DAY + timedelta(minutes=minute))
        if minute == 1:
            assert len(h.calls) == 1 and result["pending_repair_count"] == 1
        else:
            assert len(h.calls) == 2 and result["admissions_reserved"] == 2
        if minute == 2:
            with h.factory() as db:
                assert mark_interrupted_jobs(db) == 1
    assert result["repair_budget_exhausted"] and result["pending_repair_count"] == 1


def test_persistently_partial_active_items_do_not_starve_unattempted_universe(harness, monkeypatch):
    h = harness
    monkeypatch.setattr(repair.settings, "job_worker_max_concurrency", 2)
    symbols = {str(2000 + i) for i in range(70)}
    for symbol in sorted(symbols):
        h.add(symbol)
    for cycle in range(75):
        result = h.run(DAY + timedelta(minutes=cycle * 6))
        assert result["active_repair_count"] <= MARKET_BACKGROUND_MAX_IN_FLIGHT
        assert result["admissions_reserved"] <= MARKET_BACKGROUND_MAX_IN_FLIGHT
        with h.factory() as db:
            for job in db.query(JobRun).filter(JobRun.status.in_(("queued", "running"))):
                # Acquisition remains partial across every asynchronous episode.
                job.status = "error"
            db.commit()
    assert {call["stock_id"] for call in h.calls} == symbols
    assert len({call["stock_id"] for call in h.calls[:70]}) == 70
    assert result["coverage_scan_complete"] and not result["repair_complete"]
    assert result["completed_repair_count"] == 0


def test_horizon_closes_lifecycle_but_not_coverage(harness, monkeypatch):
    monkeypatch.setattr(repair.settings, "fugle_api_key", None)
    h = harness
    h.add("2344")
    h.run()
    with h.factory() as db:
        mark_interrupted_jobs(db)
    result = h.run(datetime(2026, 10, 28, 9, tzinfo=TAIWAN_TZ))
    result = next(s for s in result["sessions"] if s["trade_date"] == "2026-09-21")
    assert result["trade_date"] == "2026-09-21"
    assert result["unfillable_count"] == 1
    assert result["lifecycle_complete"] and not result["repair_complete"]
    assert sum(c["trade_date"] == "2026-09-21" for c in h.calls) == 1


def test_canonical_eligibility_includes_uppercase_and_aliases(harness):
    h = harness
    h.add("0050", "ETF")
    h.add("0056", "exchange_traded_fund", market="TPEX")
    h.add("2330", " equity ")
    h.add("1111", "unknown")
    h.add("2222", "warrant")
    h.add("3333", "stock", active=False)
    h.add("4444", "index")
    h.add("5555", "stock", market="US")
    h.run()
    with h.factory() as db:
        assert {i.stock_id for i in db.query(Item)} == {"0050", "0056", "2330"}


@pytest.mark.parametrize("status", ["error", "success", "queued"])
def test_terminal_or_active_admissions_cannot_exceed_quota(harness, status):
    h = harness
    for i in range(40):
        h.add(str(2000+i))
    seen = []
    def enqueue(db, **kw):
        seen.append(kw)
        return SimpleNamespace(id=len(seen), status=status), True
    result = h.run(enqueuer=enqueue)
    assert len(seen) == 2 and result["admissions_reserved"] == 2
    assert not result["repair_complete"]


def test_two_target_dates_share_execution_day_quota(harness):
    h = harness
    for i in range(4):
        h.add(str(2000+i))
    h.run()
    with h.factory() as db:
        mark_interrupted_jobs(db)
    result = h.run(datetime(2026, 9, 22, 15, tzinfo=TAIWAN_TZ))
    assert len(h.calls) == 4
    assert {s["trade_date"] for s in result["sessions"]} == {"2026-09-21", "2026-09-22"}
    assert all(s["admissions_reserved"] == 2 for s in result["sessions"])


def test_admission_crash_preserves_reservation_and_pending(harness):
    h = harness
    h.add("2344")
    def crash(db, **kw):
        raise RuntimeError("submit failure")
    result = h.run(enqueuer=crash)
    assert result["pending_repair_count"] == 1
    assert result["admissions_reserved"] == 1
    result = h.run(DAY + timedelta(minutes=10))
    assert result["active_repair_count"] == 1 and result["admissions_reserved"] == 1


def test_active_job_recovers_when_backlog_lost_job_link(harness):
    h = harness
    h.add("2344")
    h.run()
    with h.factory() as db:
        item = db.query(Item).one()
        item.last_job_id = None
        item.status = "pending"
        db.commit()
    h.run(DAY + timedelta(minutes=10))
    assert len(h.calls) == 1
    with h.factory() as db:
        assert db.query(Item).one().last_job_id is not None


def test_exact_date_mismatch_never_completes(harness, monkeypatch):
    h = harness
    h.add("2344")
    monkeypatch.setattr(scheduler, "_reread", lambda *a: {
        "reread_ready": True, "reread_trade_date": "2026-09-18", "current_session_bar_count": 265})
    assert not h.run()["repair_complete"]


def test_checkpoint_and_single_demand_cannot_generic_retry(harness):
    from app.routers.jobs import _retry_config
    from app.ai.refresh_status import read_refresh_status, AiRefreshJobNotFoundError
    h = harness
    h.add("2344")
    h.run()
    with h.factory() as db:
        job = db.query(JobRun).one()
        with pytest.raises(ValueError, match="exact-date"):
            _retry_config(job)
        legacy = JobRun(job_type=demand.JOB_TYPE, target="tw-coverage-audit:2026-09-21", status="success")
        db.add(legacy); db.commit()
        with pytest.raises(ValueError, match="exact-date"):
            _retry_config(legacy)
        with pytest.raises(AiRefreshJobNotFoundError):
            read_refresh_status(db=db, job_id=legacy.id)


def test_migration_imports_legacy_dates_and_removes_job_role(harness):
    h = harness
    with h.factory() as db:
        db.add(JobRun(job_type=demand.JOB_TYPE, target="tw-coverage-audit:2026-09-21",
            status="success", result_json=json.dumps({"audit_complete": True, "missing": 70, "cursor": "9999"})))
        db.commit()
        path = Path(__file__).parents[1] / "alembic/versions/20260922_0089_tw_intraday_repair_backlog.py"
        spec = importlib.util.spec_from_file_location("repair_migration", path)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        connection = db.connection()
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
            module.upgrade()
        db.commit()
        state = json.loads(db.get(State, "tw-coverage-audit:2026-09-21").state_json)
        assert state["scan_cursor"] == "" and not state["coverage_scan_complete"]
        assert db.query(JobRun).one().job_type == "tw.intraday.scheduler_checkpoint"


def test_backlog_replenishes_within_same_execution_day(harness):
    h = harness
    for i in range(4):
        h.add(str(2000+i))
    def finish(db, **kw):
        job, created = h.enqueue(db, **kw)
        h.ready.add((kw["trade_date"], kw["stock_id"]))
        job.status = "success"
        db.commit()
        return job, created
    first = h.run(enqueuer=finish)
    assert first["completed_repair_count"] == first["pending_repair_count"] == 2
    assert not first["repair_complete"]
    next_cycle = h.run(DAY + timedelta(minutes=5), enqueuer=finish)
    assert next_cycle["repair_complete"] and next_cycle["completed_repair_count"] == 4
    assert len(h.calls) == 4


def test_expired_date_with_read_failure_does_not_retry_forever(harness, monkeypatch):
    monkeypatch.setattr(repair.settings, "fugle_api_key", None)
    h = harness
    h.add("2344")
    h.run()
    with h.factory() as db:
        mark_interrupted_jobs(db)
    def broken(*args):
        raise ValueError("policy unavailable")
    monkeypatch.setattr(scheduler, "_reread", broken)
    result = h.run(datetime(2026, 10, 28, 9, tzinfo=TAIWAN_TZ))
    result = next(s for s in result["sessions"] if s["trade_date"] == "2026-09-21")
    assert result["unfillable_count"] == 1 and result["lifecycle_complete"]
    assert not result["repair_complete"]


def test_migration_creates_missing_tables_and_roundtrips(harness):
    h = harness
    with h.factory() as db:
        path = Path(__file__).parents[1] / "alembic/versions/20260922_0089_tw_intraday_repair_backlog.py"
        spec = importlib.util.spec_from_file_location("repair_migration_fresh", path)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        connection = db.connection()
        Item.__table__.drop(connection)
        State.__table__.drop(connection)
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
            module.downgrade()
            module.upgrade()
            path90 = Path(__file__).parents[1] / "alembic/versions/20260922_0090_tw_completed_materialization.py"
            spec90 = importlib.util.spec_from_file_location("completed_migration", path90)
            module90 = importlib.util.module_from_spec(spec90); spec90.loader.exec_module(module90)
            module90.upgrade()
            module90.upgrade()
        db.commit()
        assert db.query(Item).count() == db.query(State).count() == 0


def test_budget_reservation_is_atomic_across_sessions(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    engine = create_engine(f"sqlite:///{(tmp_path / 'budget.db').as_posix()}",
                           connect_args={"timeout": 15})
    State.__table__.create(engine)
    JobRun.__table__.create(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(repair.settings, "scheduler_taiwan_intraday_repair_max_symbols_per_window", 2)
    with factory() as db:
        repair._cycle_budget(db, DAY)
    def reserve(_):
        with factory() as db:
            return repair._reserve(db, DAY)
    with ThreadPoolExecutor(max_workers=4) as workers:
        assert sum(workers.map(reserve, range(8))) == 2
    with factory() as db:
        assert repair._cycle_budget(db, DAY)[1]["reserved"] == 2
    engine.dispose()


def test_budget_seeds_old_episodes_by_execution_day(harness):
    h = harness
    h.add("2344")
    with h.factory() as db:
        h.enqueue(db, stock_id="2344", trade_date="2026-09-18", requested_at=DAY,
                  consumer="completed_session_repair")
        job = db.query(JobRun).one()
        job.created_at = DAY.astimezone(repair.timezone.utc)
        db.commit()
        mark_interrupted_jobs(db)
    result = h.run()
    assert result["admissions_reserved"] == 2
    assert result["repair_budget_exhausted"]


def test_canonical_reads_do_not_hold_sqlite_writer_lock(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'writer.db').as_posix()}",
                           connect_args={"timeout": 0.1})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory() as db:
        db.add(StockMaster(stock_id="2344", market="TWSE", instrument_type="stock", is_active=True))
        db.commit()
    observed = []
    def reread(db, request, now):
        # A separate market writer must succeed both for a newly attached item
        # during scan and an existing item during backlog reevaluation.
        with engine.begin() as other:
            other.execute(State.__table__.insert().values(key=f"writer:{len(observed)}",
                state_json="{}", revision=0, updated_at=now))
        observed.append(request)
        return {"reread_ready": False, "reread_trade_date": request["trade_date"],
                "current_session_bar_count": 0}
    monkeypatch.setattr(scheduler, "_reread", reread)
    monkeypatch.setattr(scheduler, "dispatch_due_materializations", lambda *a, **kw: 0)
    monkeypatch.setattr(scheduler.settings, "scheduler_taiwan_intraday_repair_max_symbols_per_window", 0)
    scheduler.audit_completed_taiwan_intraday_coverage(now=DAY, session_factory=factory,
        enqueuer=lambda *a, **kw: (None, False))
    assert len(observed) == 2
    engine.dispose()


def test_active_results_are_reconciled_before_unattempted_backlog(harness, repair_slots):
    h = harness
    for i in range(70):
        h.add(str(2000+i))
    h.run()
    assert len(h.calls) == 2
    for call in h.calls:
        h.ready.add((call["trade_date"], call["stock_id"]))
    result = h.run(DAY + timedelta(minutes=10))
    assert result["completed_repair_count"] == 2
    # The two queued episodes still own their slots until dispatch settles
    # them. Only an additional slot may go to a previously unseen symbol.
    assert result["active_repair_count"] == repair_slots - 2
    assert result["pending_repair_count"] == 70 - repair_slots
    assert len(h.calls) == len({call["stock_id"] for call in h.calls}) == repair_slots


def test_live_episode_is_not_terminalized_at_horizon_boundary(harness, monkeypatch):
    h = harness
    h.add("2344")
    h.run()
    with h.factory() as db:
        job = db.query(JobRun).one()
        job.status = "running"
        db.commit()
    monkeypatch.setattr(repair, "completed_taiwan_intraday_repair_eligibility", lambda *a, **kw: {"eligible": False})
    result = h.run(DAY + timedelta(minutes=10))
    assert result["active_repair_count"] == 1 and not result["lifecycle_complete"]


def test_full_universe_converges_in_bounded_windows_through_owner_and_disk_restart(tmp_path, monkeypatch):
    """Real backlog/checkpoints/admission; deterministic canonical IO and worker completion."""
    url = f"sqlite:///{(tmp_path / 'resume.db').as_posix()}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    symbols = [str(2000 + i) for i in range(70)]
    with factory() as db:
        db.add_all(StockMaster(stock_id=s, market="TWSE", instrument_type="stock", is_active=True) for s in symbols)
        db.commit()
    ready = {symbols[0]}  # Already complete evidence must never be acquired again.
    submitted = []
    clock = [DAY]
    def reread(db, request, now):
        complete = request["stock_id"] in ready
        return dict(reread_ready=complete, reread_trade_date=request["trade_date"],
                    current_session_bar_count=265 if complete else 144)
    monkeypatch.setattr(scheduler, "_reread", reread)
    monkeypatch.setattr(demand, "_reread", reread)
    monkeypatch.setattr(demand, "_now", lambda: clock[0])
    monkeypatch.setattr(demand.jobs, "submit_job_task", lambda task, job_id, **kw: submitted.append(job_id))
    monkeypatch.setattr(demand.jobs, "SessionLocal", factory)
    monkeypatch.setattr(repair.settings, "scheduler_taiwan_intraday_repair_max_symbols_per_window", 3)
    monkeypatch.setattr(repair.settings, "job_worker_max_concurrency", 3)
    attempts = {}
    cursors = []
    retry_after = DAY + timedelta(minutes=12)
    try:
        for tick in range(180):
            clock[0] = DAY + timedelta(minutes=tick)
            result = scheduler.audit_completed_taiwan_intraday_coverage(now=clock[0], session_factory=factory)
            cursors.append(result["scanned_count"])
            assert result["admissions_reserved"] <= 3
            with factory() as db:
                active = db.query(JobRun).filter(JobRun.status.in_(("queued", "running"))).all()
                assert len(active) <= 5  # completed lane 3 + residual lane <= 2
                assert len({job.target for job in active}) == len(active)
                for job_id in submitted:
                    job = db.get(JobRun, job_id)
                    request = demand.materialization_request(job)
                    symbol = request["stock_id"]
                    assert symbol != symbols[0]
                    attempts[symbol] = attempts.get(symbol, 0) + 1
                    if symbol == symbols[1] and attempts[symbol] == 1:
                        demand._finish(db, job, dict(reread_ready=False, current_session_bar_count=144,
                            retry_not_before_at=retry_after.isoformat()), "PROVIDER_BACKOFF")
                    else:
                        if symbol == symbols[1]:
                            assert clock[0] >= retry_after
                        ready.add(symbol)
                        demand._finish(db, job, reread(db, request, clock[0]), "CANONICAL_COVERAGE_READY")
                submitted.clear()
            if tick == 1:
                # Lose all SQLAlchemy runtime state, then resume the same durable owner.
                engine.dispose()
                engine = create_engine(url)
                factory = sessionmaker(engine)
                monkeypatch.setattr(demand.jobs, "SessionLocal", factory)
                with factory() as db:
                    state = json.loads(db.get(State, "tw-coverage-audit:2026-09-21").state_json)
                    assert state["scanned_count"] == 32
                    assert db.query(Item).count() == 70  # membership frozen atomically
            if result["repair_complete"]:
                break
        assert result["repair_complete"], result
        assert result["coverage_scan_complete"] and result["complete_count"] == len(symbols)
        assert result["pending_repair_count"] == result["active_repair_count"] == 0
        assert cursors[0] < cursors[1] < cursors[2]
        assert attempts[symbols[1]] == 2
        assert all(count == 1 for symbol, count in attempts.items() if symbol != symbols[1])
        assert clock[0].date() == DAY.date()  # No daily quota reset needed.
    finally:
        engine.dispose()
