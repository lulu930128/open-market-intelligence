"""Normal completed-session ingestion, residual handoff and lane isolation."""

from r1d_test_support import isolated_job_lifecycle  # noqa: F401
from datetime import datetime, timedelta
from threading import Event, Lock
from types import SimpleNamespace
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import Base, JobRun, StockMaster, TaiwanIntradayRepairItem as Item, TaiwanIntradaySchedulerState as State
from app.jobs import taiwan_intraday_demand as demand
from app.jobs import taiwan_intraday_bar_scheduler as scheduler
from app.jobs import taiwan_intraday_repair as coordinator
from app.market.trading_calendar import TAIWAN_TZ

DAY = datetime(2026, 9, 22, 15, tzinfo=TAIWAN_TZ)
REAL_REREAD = demand._reread


@pytest.fixture
def env(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'normal.db').as_posix()}"
    engine = create_engine(url)
    # SQLite's legacy transaction mode otherwise commits every schema statement.
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN")
        Base.metadata.create_all(connection)
    factory = sessionmaker(engine)
    monkeypatch.setattr(coordinator.settings, "tw_disposition_cache_path", tmp_path / "dispositions.json")
    monkeypatch.setattr(coordinator.settings, "tw_corporate_event_cache_path", tmp_path / "corporate.json")
    ready, submitted = set(), []
    clock = [DAY]
    def reread(db, request, now):
        return dict(reread_ready=request["stock_id"] in ready,
            reread_trade_date=request["trade_date"],
            current_session_bar_count=265 if request["stock_id"] in ready else 144)
    monkeypatch.setattr(scheduler, "_reread", reread)
    monkeypatch.setattr(demand, "_reread", reread)
    monkeypatch.setattr(demand, "_now", lambda: clock[0])
    monkeypatch.setattr(demand.jobs, "SessionLocal", factory)
    monkeypatch.setattr(demand.jobs, "submit_job_task", lambda task, job_id, **kw: submitted.append((job_id, kw)))
    monkeypatch.setattr(coordinator.settings, "scheduler_taiwan_completed_materialization_batch_size", 2)
    def add(symbol, active=True):
        with factory() as db:
            db.add(StockMaster(stock_id=symbol, market="TWSE", instrument_type="stock", is_active=active))
            db.commit()
    def run():
        return scheduler.audit_completed_taiwan_intraday_coverage(now=clock[0], session_factory=factory)
    yield SimpleNamespace(factory=factory, engine=engine, url=url, ready=ready, submitted=submitted,
        clock=clock, reread=reread, add=add, run=run)
    engine.dispose()


def _frozen_pages(db, days, now, symbol):
    identity = {"stock_id": symbol, "venue": "TWSE", "instrument_type": "stock"}
    for day in days:
        db.add(State(key=coordinator.AUDIT_PREFIX + str(day), state_json=json.dumps({
            "universe": [identity], "universe_revision": str(day), "trade_date": str(day)})))
        db.add(Item(trade_date=day, stock_id=symbol, status="pending", acquisition_lane="repair",
                    scanned_at=now, last_reason="REOPENED_DATED_ROUTE_AVAILABLE"))
    db.commit()
    return {symbol: identity}


def exercise_emergency_closure(db):
    day = datetime(2026, 10, 23, tzinfo=TAIWAN_TZ).date()
    now = datetime(2026, 12, 13, tzinfo=TAIWAN_TZ)
    row, state = coordinator.checkpoint(db, coordinator.AUDIT_PREFIX + str(day),
        initial={"universe_revision": "original", "universe": [{"stock_id": "2330"}],
                 "lifecycle_complete": True, "unfillable_count": 1, "trade_date": str(day)})
    item = Item(stock_id="2330", trade_date=day, status="unfillable", last_reason="OUT_OF_REPAIR_HORIZON",
                scanned_at=now, coverage_json=json.dumps({"current_session_bar_count": 1, "reread_trade_date": str(day)}))
    db.add(item)
    db.commit()
    newest, _ = coordinator.checkpoint(db, coordinator.AUDIT_PREFIX + "2026-12-11")
    assert row in coordinator._audit_session_turn(db, newest, now)
    coordinator._reopen_reachable(db, row, state, day, now)
    assert item.status == "unfillable"
    item.coverage_json = json.dumps({"current_session_bar_count": 0, "reread_trade_date": str(day)})
    db.commit()
    coordinator._reopen_reachable(db, row, state, day, now)
    db.refresh(item)
    assert item.status == "not_applicable" and item.last_reason == "TW_TYPHOON_EMERGENCY_CLOSURE"
    assert state["market_closure"]["reclassified"] == 1 and state["universe_revision"] == "original"
    summary = coordinator._summary(db, row, state, day, now)
    assert summary["repair_complete"] and not summary["data_complete"]
    assert summary["not_applicable_count"] == 1 and summary["unfillable_count"] == 0


def test_covered_emergency_closure_is_not_an_unfillable_trading_day(env):
    with env.factory() as db:
        exercise_emergency_closure(db)


def exercise_page_membership(db, now, symbol):
    db.add(StockMaster(stock_id=symbol,market="TWSE",instrument_type="stock",is_active=True))
    days = tuple(datetime(2026, 11, day).date() for day in range(2, 7))
    scope = _frozen_pages(db, days, now, symbol)
    row = db.get(Item, (days[2], symbol))
    def plan():
        return coordinator._history_page(db, row, scope, now)
    assert plan() == days
    db.get(Item, (days[0], symbol)).status = "complete"
    db.get(Item, (days[4], symbol)).status = "active"
    db.commit()
    assert plan() == days[1:4]
    db.get(Item, (days[1], symbol)).next_check_at = now + timedelta(seconds=30)
    db.commit()
    assert plan() == days[2:4]
    stale = db.get(State, coordinator.AUDIT_PREFIX + str(days[3]))
    stale.state_json = stale.state_json.replace("TWSE", "TPEX")
    db.commit()
    assert not plan()


def test_history_page_respects_membership_and_independent_due_dates(env, monkeypatch):
    monkeypatch.setattr(coordinator.settings, "fugle_api_key", "test")
    with env.factory() as db:
        exercise_page_membership(db, datetime(2026, 12, 13, tzinfo=TAIWAN_TZ), "3028")


def test_adjacent_ledger_needs_own_canonical_read_even_when_primary_job_succeeded(env, monkeypatch):
    env.add("3028")
    now = env.clock[0] = datetime(2026, 12, 13, tzinfo=TAIWAN_TZ)
    monkeypatch.setattr(coordinator.settings, "fugle_api_key", "test")
    days = tuple(datetime(2026, 11, day).date() for day in range(2, 5))
    with env.factory() as db:
        frozen = _frozen_pages(db, days, now, "3028")
        reads = []
        def observe(db, request, at):
            reads.append((request["stock_id"], request["trade_date"]))
            return env.reread(db, request, at)
        monkeypatch.setattr(demand, "_reread", observe)
        def run(target):
            coordinator._process_backlog(db, target, now, observe, demand.enqueue_intraday_materialization_demand,
                                         lambda db: 1, frozen, coordinator.AuditSlice())
        run(days[0])
        assert reads == [("3028", days[0].isoformat())]
        job = db.query(JobRun).one()
        request = demand.materialization_request(job)
        assert request["repair_days"] == list(map(str, days))
        assert request["max_external_calls"] == 1 and job.status == "running"
        assert db.query(Item).filter_by(status="active", last_job_id=job.id).count() == 3
        run(days[1])
        assert db.get(Item, (days[1], "3028")).status == "active"
        demand._finish(db, job, {"reread_ready": True}, "CANONICAL_CURRENT_SESSION_READY")
        assert coordinator._latest_job(db, db.get(Item, (days[1], "3028"))).id == job.id
        newest, _ = coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}2026-12-11")
        assert [s.key for s in coordinator._audit_session_turn(db, newest, now)] == [
            newest.key, coordinator.AUDIT_PREFIX + str(days[1])]
        assert [s.key for s in coordinator._audit_session_turn(db, newest, now)] == [
            coordinator.AUDIT_PREFIX + str(days[0]), newest.key]
        run(days[1])
        assert db.get(Item, (days[1], "3028")).status == "pending"
        env.ready.add("3028")
        run(days[2])
        assert db.get(Item, (days[2], "3028")).status == "complete"
        assert db.query(JobRun).count() == 1


def test_repair_gap_cannot_claim_success_or_be_reused_across_targets_or_scans():
    request = dict(stock_id="3028", trade_date=DAY.date().isoformat(), consumer="completed_session_repair")
    gap = dict(reread_ready=False, reread_trade_date=request["trade_date"])
    item = Item(stock_id=request["stock_id"], trade_date=DAY.date(), status="pending", acquisition_lane="repair",
                scanned_at=DAY, last_reason="CANONICAL_COVERAGE_INCOMPLETE", coverage_json=json.dumps(gap))
    assert demand._observed_repair_gap(item, request, DAY) == gap
    for change in (dict(stock_id="3005"), dict(trade_date="2026-09-21"), dict(consumer="front")):
        assert demand._observed_repair_gap(item, dict(request, **change), DAY) is None
    assert demand._observed_repair_gap(item, request, DAY + timedelta(seconds=1)) is None
    item.coverage_json = json.dumps(dict(gap, reread_ready=True))
    assert demand._observed_repair_gap(item, request, DAY) is None


def test_frozen_universe_complete_skip_and_no_membership_drift(env):
    h = env
    for s in ("1101", "2303", "2330", "2454", "2603"):
        h.add(s)
    h.ready.add("1101")
    first = h.run()
    assert first["eligible_count"] == 5 and first["scanned_count"] == 2
    assert first["complete_count"] == 1 and first["normal_submitted_count"] == 1
    h.add("9999")
    with h.factory() as db:
        db.query(StockMaster).filter_by(stock_id="2454").one().is_active = False
        db.commit()
    for _ in range(3):
        result = h.run()
    assert result["universe_revision"] == first["universe_revision"]
    assert result["eligible_count"] == 5 and result["scanned_count"] == 5
    assert result["not_applicable_count"] == 1
    with h.factory() as db:
        assert db.get(Item, (DAY.date(), "9999")) is None
        requests = [demand.materialization_request(j) for j in db.query(JobRun)]
        assert all(r["stock_id"] != "1101" and r["max_attempts"] == 1 for r in requests)
        assert all(r["consumer"] == r["mode"] == "completed_session" for r in requests)


def test_terminal_partial_hands_same_row_to_repair_without_normal_retry(env):
    h = env
    h.add("2303")
    first = h.run()
    assert first["admissions_reserved"] == 0
    with h.factory() as db:
        job = db.query(JobRun).one()
        demand._finish(db, job, h.reread(db, demand.materialization_request(job), DAY), "PARTIAL")
        job_id = job.id
    result = h.run()
    assert result["normal_failed_count"] == result["pending_repair_count"] == 1
    for _ in range(3):
        h.run()
    with h.factory() as db:
        item = db.query(Item).one()
        assert item.acquisition_lane == "repair" and item.last_job_id == job_id
        assert item.normal_attempted_at is not None and item.attempt_count == 0
        assert db.query(JobRun).count() == 1
    assert not result["data_complete"] and not result["lifecycle_complete"]


def test_crash_between_attempt_reservation_and_job_is_conservative(env):
    h = env
    h.add("2303")
    with h.factory() as db:
        row, state = coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{DAY.date()}")
        coordinator._freeze(db, row, state, DAY.date(), DAY)
        item = db.query(Item).one()
        item.normal_attempted_at = DAY
        item.status = "active"
        item.scanned_at = DAY
        db.commit()
    result = h.run()
    assert result["normal_failed_count"] == 1 and not h.submitted
    with h.factory() as db:
        assert db.query(Item).one().acquisition_lane == "repair"


def test_existing_job_reused_across_normal_admission(env):
    h = env
    h.add("2303")
    with h.factory() as db:
        old, _ = demand.enqueue_intraday_materialization_demand(db, stock_id="2303", requested_at=DAY,
            consumer="viewer", max_external_calls=2)
        old_id = old.id
    h.run()
    h.run()
    with h.factory() as db:
        assert db.query(JobRun).count() == 1
        assert db.query(Item).one().last_job_id == old_id
    assert len(h.submitted) == 1


def test_retry_after_is_durable_and_worker_checks_before_io(env, monkeypatch):
    h = env
    h.add("2303"); h.add("2454")
    h.run()
    until = DAY + timedelta(minutes=10)
    with h.factory() as db:
        demand._record_completed_backoff(db, until)
        demand._record_completed_backoff(db, DAY + timedelta(minutes=1))
        assert demand.completed_lane_backoff(db) == until
    monkeypatch.setattr(demand, "refresh_taiwan_intraday_bars",
        lambda *a, **kw: pytest.fail("provider IO during durable backoff"))
    for job_id, _ in h.submitted:
        demand.run_consumer_demand(job_id)
    h.engine.dispose()
    result = h.run()
    assert result["normal_failed_count"] == 2 and result["admissions_reserved"] == 0
    h.clock[0] += timedelta(minutes=6)
    h.run()
    with h.factory() as db:
        assert db.query(JobRun).count() == 2
        for item in db.query(Item):
            assert item.next_check_at >= until.replace(tzinfo=None)


def test_empty_history_retry_after_stays_on_symbol_without_blocking_other_sessions(env, monkeypatch):
    h = env
    h.add("2303")
    h.run()
    monkeypatch.setattr(demand, "refresh_taiwan_intraday_bars", lambda *a, **kw: SimpleNamespace(
        acquisition=SimpleNamespace(external_calls=1, limitations=("FUGLE_HISTORY_NO_DATA", "PROVIDER_RETRY_AFTER_SECONDS:60")),
        persistence=SimpleNamespace(observations_written=0, attempted=False, committed=False)))
    demand.run_consumer_demand(h.submitted[0][0])
    with h.factory() as db:
        assert demand.completed_lane_backoff(db) is None
        data = json.loads(db.query(JobRun).one().result_json)
        assert datetime.fromisoformat(data["retry_not_before_at"]) == DAY + timedelta(seconds=60)


def test_provider_retry_after_propagates_to_lane(env, monkeypatch):
    h = env
    h.add("2303")
    h.run()
    monkeypatch.setattr(demand, "refresh_taiwan_intraday_bars", lambda *a, **kw: SimpleNamespace(
        acquisition=SimpleNamespace(external_calls=1, limitations=("PROVIDER_RETRY_AFTER_SECONDS:600",)),
        persistence=SimpleNamespace(observations_written=0, attempted=False, committed=False)))
    demand.run_consumer_demand(h.submitted[0][0])
    with h.factory() as db:
        assert demand.completed_lane_backoff(db) == DAY + timedelta(minutes=10)
        assert db.query(JobRun).one().status == "error"
        assert json.loads(db.query(JobRun).one().result_json)["attempt_count"] == 1


def test_legacy_unattempted_moves_to_normal_but_tried_recovery_is_preserved(env):
    h = env
    for s in ("2303", "2454"):
        h.add(s)
    with h.factory() as db:
        db.add(Item(trade_date=DAY.date(), stock_id="2303", attempt_count=0,
                    last_reason="CANONICAL_COVERAGE_INCOMPLETE"))
        db.add(Item(trade_date=DAY.date(), stock_id="2454", attempt_count=2,
                    next_check_at=DAY + timedelta(minutes=30)))
        db.commit()
    h.run()
    with h.factory() as db:
        assert db.get(Item, (DAY.date(), "2303")).acquisition_lane == "normal"
        assert db.get(Item, (DAY.date(), "2454")).acquisition_lane == "repair"


def test_spare_normal_lane_can_acquire_prior_completed_session_during_regular_session(env):
    h = env
    h.add("2303")
    h.clock[0] = DAY.replace(hour=10)
    h.run()
    assert h.submitted
    with h.factory() as db:
        assert demand.materialization_request(db.get(JobRun, h.submitted[0][0]))["trade_date"] < DAY.date().isoformat()
        with pytest.raises(ValueError, match="SESSION_NOT_COMPLETED"):
            demand.enqueue_intraday_materialization_demand(db, stock_id="2303", requested_at=h.clock[0],
                consumer="completed_session", trade_date=DAY.date().isoformat())


def test_frozen_venue_cannot_silently_change_target(env):
    h = env
    for symbol in ("1101", "2303", "2454"):
        h.add(symbol)
    before = h.run()
    with h.factory() as db:
        db.query(StockMaster).filter_by(stock_id="2454").one().market = "TPEX"
        db.commit()
    after = h.run()
    assert before["universe_revision"] == after["universe_revision"]
    with h.factory() as db:
        item = db.get(Item, (DAY.date(), "2454"))
        assert item.status == "not_applicable" and item.last_reason == "FROZEN_INSTRUMENT_CHANGED"
        assert item.normal_attempted_at is None


def test_empty_master_does_not_freeze_a_false_complete_universe(env):
    h = env
    first = h.run()
    assert first["universe_unavailable"] and not first["lifecycle_complete"]
    h.add("2303")
    assert h.run()["eligible_count"] == 1


def test_restart_audits_terminal_legacy_repair_rows_and_releases_oldest_session(env):
    h = env
    h.add("2330")
    h.ready.add("2330")
    oldest = DAY.date() - timedelta(days=1)
    with h.factory() as db:
        db.add(Item(trade_date=oldest, stock_id="2330", acquisition_lane="repair",
                    status="complete", attempt_count=1, scanned_at=None))
        coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{oldest}")
    h.engine.dispose()  # A new Session must recover the persisted metadata gap.
    result = h.run()
    old = next(s for s in result["sessions"] if s["trade_date"] == oldest.isoformat())
    assert old["scanned_count"] == 1 and old["lifecycle_complete"]
    assert old["data_complete"] and not h.submitted
    assert len(h.run()["sessions"]) == 1


def test_unscanned_repair_audit_preserves_future_backoff(env):
    h = env
    h.add("2330")
    retry = DAY + timedelta(hours=2)
    with h.factory() as db:
        db.add(Item(trade_date=DAY.date(), stock_id="2330", acquisition_lane="repair",
                    status="pending", attempt_count=2, next_check_at=retry,
                    last_reason="EXISTING_PROVIDER_BACKOFF"))
        db.commit()
    result = h.run()
    with h.factory() as db:
        item = db.get(Item, (DAY.date(), "2330"))
        assert item.scanned_at is not None
        assert item.next_check_at == retry.replace(tzinfo=None)
        assert item.attempt_count == 2 and item.acquisition_lane == "repair"
    assert result["admissions_reserved"] == 0 and not h.submitted


def test_holiday_restart_keeps_september_24_as_completed_session(env):
    h = env
    for symbol in ("2330", "2344"):
        h.add(symbol)
        h.ready.add(symbol)
    h.clock[0] = datetime(2026, 9, 29, 8, 35, tzinfo=TAIWAN_TZ)
    result = h.run()
    assert result["trade_date"] == "2026-09-24"
    assert result["complete_count"] == 2 and result["data_complete"]
    assert not h.submitted
    with h.factory() as db:
        assert db.get(State, "tw-coverage-audit:2026-09-28") is None


def test_september_24_sparse_backlog_terminalizes_after_horizon_across_restart(env, monkeypatch):
    monkeypatch.setattr(coordinator.settings, "fugle_api_key", None)
    h = env
    h.add("1101")
    h.clock[0] = datetime(2026, 10, 30, 8, 35, tzinfo=TAIWAN_TZ)
    old = DAY.date() - timedelta(days=1)
    target = DAY.date() + timedelta(days=2)  # 2026-09-24
    with h.factory() as db:
        # The old terminal row used to pin the historical slot forever.
        db.add(Item(trade_date=old, stock_id="1101", acquisition_lane="repair",
                    status="complete", attempt_count=1))
        coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{old}")
        db.add(Item(trade_date=target, stock_id="1101", acquisition_lane="repair",
                    status="pending", attempt_count=3, scanned_at=DAY,
                    last_reason="CANONICAL_COVERAGE_INCOMPLETE"))
        coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{target}")
        demand._record_completed_backoff(db, h.clock[0] + timedelta(hours=1))
    h.run()
    h.engine.dispose()
    result = h.run()
    completed = next(s for s in result["sessions"] if s["trade_date"] == target.isoformat())
    assert completed["lifecycle_complete"] and not completed["data_complete"]
    assert completed["unfillable_count"] == 1 and completed["remaining_count"] == 0
    assert completed["repair_retry_count"] == 3 and not h.submitted


def test_cache_only_reread_cannot_mutate_or_dispatch_normal_lane(env, monkeypatch):
    from sqlalchemy import event
    h = env
    h.add("2303")
    h.run()
    def reject_write(conn, cursor, statement, parameters, context, many):
        assert not statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER"))
    event.listen(h.engine, "before_cursor_execute", reject_write)
    monkeypatch.setattr(demand.jobs, "submit_job_task", lambda *a, **kw: pytest.fail("read dispatched"))
    monkeypatch.setattr(demand, "refresh_taiwan_intraday_bars", lambda *a, **kw: pytest.fail("read acquired"))
    try:
        with h.factory() as db:
            result = REAL_REREAD(db, {"stock_id": "2303", "trade_date": DAY.date().isoformat()}, DAY)
            assert not result["reread_ready"] and result["current_session_bar_count"] == 0
    finally:
        event.remove(h.engine, "before_cursor_execute", reject_write)


def test_completed_executor_bound_is_independent_of_general_jobs(monkeypatch):
    from threading import BoundedSemaphore
    from app.jobs import service
    release, entered = Event(), Event()
    lock = Lock()
    running = []
    monkeypatch.setattr(service, "_materialization_slots", {
        "market_completed": BoundedSemaphore(3), "market_background": BoundedSemaphore(2)})
    monkeypatch.setattr(service.settings, "job_worker_max_concurrency", 1)
    def task(job_id):
        with lock:
            running.append(job_id)
            if len(running) == 4:
                entered.set()
        assert release.wait(5)
    try:
        for i in range(3):
            service.submit_job_task(task, i, execution_lane="market_completed")
        with pytest.raises(RuntimeError, match="QUEUE_FULL"):
            service.submit_job_task(task, 4, execution_lane="market_completed")
        service.submit_job_task(task, 9)  # General worker remains available.
        assert entered.wait(5)
        assert service._get_executor()._max_workers == 1
        assert service._materialization_executors["market_completed"]._max_workers == 3
    finally:
        release.set()
        service.shutdown_job_executor(wait=True)


def test_large_freeze_batches_commits_and_resumes_fixed_membership(env, monkeypatch):
    from sqlalchemy import event
    h = env
    # This fixture measures work/commit bounds; the separate monotonic fixture
    # proves elapsed-time termination without depending on host speed.
    monkeypatch.setattr(coordinator, "monotonic", lambda: 0.0)
    symbols = [str(10000 + i) for i in range(2048)]
    with h.factory() as db:
        db.add_all(StockMaster(stock_id=s, market="TWSE", instrument_type="stock", is_active=True)
                   for s in symbols)
        db.commit()
    commits, reads = [], []
    event.listen(h.factory, "after_commit", lambda session: commits.append(1))
    original = coordinator._eligible
    def eligible(db, symbol):
        reads.append(symbol)
        return original(db, symbol)
    monkeypatch.setattr(coordinator, "_eligible", eligible)
    result = h.run()
    assert result["reason"] == "freeze_slice" and not result["data_complete"]
    assert len(reads) == coordinator.FREEZE_SLICE_SIZE
    # Initial checkpoint + candidate snapshot + bounded batches, not per member.
    assert len(commits) <= 2 + coordinator.FREEZE_SLICE_SIZE // coordinator.FREEZE_COMMIT_SIZE
    with h.factory() as db:
        state = json.loads(db.get(State, f"{coordinator.AUDIT_PREFIX}{DAY.date()}").state_json)
        assert state["freeze_cursor"] == db.query(Item).count() == len(reads)
        assert "universe_revision" not in state and not db.query(JobRun).count()
    h.add("99999")  # A late member cannot enter the frozen candidate snapshot.
    h.engine.dispose()
    for _ in range(len(symbols) // coordinator.FREEZE_SLICE_SIZE):
        result = h.run()
        if "universe_revision" in result:
            break
    assert result["eligible_count"] == len(symbols)
    assert {i["stock_id"] for i in result["universe"]} == set(symbols)
    assert len(result["universe"]) == len(set(i["stock_id"] for i in result["universe"]))
    assert not result["data_complete"]


def test_freeze_pause_commits_only_finished_batch_and_crash_rolls_back_cursor(env, monkeypatch):
    h = env
    for i in range(40):
        h.add(str(10000 + i))
    pause = Event()
    original = coordinator._eligible
    visits = []
    def eligible(db, symbol):
        visits.append(symbol)
        if len(visits) == 19:
            pause.set()
        return original(db, symbol)
    monkeypatch.setattr(coordinator, "_eligible", eligible)
    result = scheduler.audit_completed_taiwan_intraday_coverage(now=DAY,
        session_factory=h.factory, should_pause=pause.is_set)
    assert result["reason"] == "scheduler_pause" and not h.submitted
    with h.factory() as db:
        state = json.loads(db.get(State, f"{coordinator.AUDIT_PREFIX}{DAY.date()}").state_json)
        assert state["freeze_cursor"] == db.query(Item).count() == 19
        assert "universe_revision" not in state
    pause.clear()
    save = coordinator.save_checkpoint
    def crash(db, row, state, now):
        if state.get("freeze_cursor", 0) > 19:
            raise RuntimeError("disposable crash before commit")
        return save(db, row, state, now)
    monkeypatch.setattr(coordinator, "save_checkpoint", crash)
    with pytest.raises(RuntimeError, match="disposable crash"):
        h.run()
    with h.factory() as db:
        state = json.loads(db.get(State, f"{coordinator.AUDIT_PREFIX}{DAY.date()}").state_json)
        assert state["freeze_cursor"] == db.query(Item).count() == 19
    monkeypatch.setattr(coordinator, "save_checkpoint", save)
    h.engine.dispose()
    assert h.run()["eligible_count"] == 40
    with h.factory() as db:
        assert db.query(Item).count() == 40


def test_shared_time_budget_stops_freeze_before_next_candidate(env, monkeypatch):
    h = env
    for i in range(40):
        h.add(str(10000 + i))
    ticks = [0.0]
    monkeypatch.setattr(coordinator, "monotonic", lambda: ticks[0])
    original = coordinator._eligible
    def slow_read(db, symbol):
        ticks[0] += 1.0
        return original(db, symbol)
    monkeypatch.setattr(coordinator, "_eligible", slow_read)
    result = h.run()
    assert result["reason"] == "slice_budget" and not result["coverage_scan_complete"]
    with h.factory() as db:
        state = json.loads(db.get(State, f"{coordinator.AUDIT_PREFIX}{DAY.date()}").state_json)
        assert state["freeze_cursor"] == db.query(Item).count() == 5
        assert not db.query(JobRun).count()


@pytest.mark.parametrize("pausing", [False, True])
def test_committed_slice_updates_counts_without_sampling_or_crossing_pause(env, monkeypatch, pausing):
    h = env
    for symbol in ("2303", "2330", "2409"):
        h.add(symbol)
    h.ready.add("2303")
    with h.factory() as db:
        row, state = coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{DAY.date()}")
        coordinator._freeze(db, row, state, DAY.date(), DAY)
    ticks = [0.0]
    monkeypatch.setattr(coordinator, "monotonic", lambda: ticks[0])
    original = scheduler._reread
    def slow(db, request, now):
        ticks[0] += coordinator.AUDIT_SLICE_SECONDS + 1
        return original(db, request, now)
    monkeypatch.setattr(scheduler, "_reread", slow)
    monkeypatch.setattr(coordinator, "_provider_metrics", lambda *args: pytest.fail("extra historical scan"))
    result = scheduler.audit_completed_taiwan_intraday_coverage(
        now=DAY, session_factory=h.factory, should_pause=lambda: pausing and ticks[0] > 0)
    assert result["reason"] == ("scheduler_pause" if pausing else "slice_budget")
    with h.factory() as db:
        state = json.loads(db.get(State, f"{coordinator.AUDIT_PREFIX}{DAY.date()}").state_json)
        assert db.query(Item).filter_by(status="complete").count() == 1
        assert state.get("complete_count", 0) == (0 if pausing else 1)
        assert not state.get("lifecycle_complete") and not state.get("provider_metrics_as_of")
        assert not state.get("next_repair_cycle_at")


def test_slow_scan_cannot_starve_previously_scanned_admission(env, monkeypatch):
    h = env
    for symbol in ("2303", "2330", "2409", "3702"):
        h.add(symbol)
    with h.factory() as db:
        row, state = coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{DAY.date()}")
        coordinator._freeze(db, row, state, DAY.date(), DAY)
    ticks = [0.0]
    monkeypatch.setattr(coordinator, "monotonic", lambda: ticks[0])
    original = scheduler._reread
    def slow_read(db, request, now):
        ticks[0] += 3.0
        return original(db, request, now)
    monkeypatch.setattr(scheduler, "_reread", slow_read)
    assert h.run()["reason"] == "slice_budget"
    assert not h.submitted
    # The next slice must use the durable scanned rows before another page.
    h.clock[0] += timedelta(seconds=15)
    h.run()
    assert h.submitted
    with h.factory() as db:
        assert db.query(JobRun).first().target.endswith(":2303:2026-09-22:tw.intraday.1m:1m")
        scanned = db.query(Item).filter(Item.scanned_at.is_not(None)).count()
    # The admission consumed the preceding slice. The next one must advance
    # the scan too, even while scanned pending work and free slots remain.
    h.clock[0] += timedelta(seconds=15)
    h.run()
    with h.factory() as db:
        assert db.query(Item).filter(Item.scanned_at.is_not(None)).count() > scanned


def test_slow_newest_and_oldest_sessions_both_progress_across_restart(env, monkeypatch):
    h = env
    for symbol in ("2303", "2330", "2409", "3702", "2454", "2603"):
        h.add(symbol)
    oldest = DAY.date() - timedelta(days=1)
    with h.factory() as db:
        for target in (oldest, DAY.date()):
            row, state = coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{target}")
            coordinator._freeze(db, row, state, target, DAY)
    ticks = [0.0]
    monkeypatch.setattr(coordinator, "monotonic", lambda: ticks[0])
    def slow_read(db, request, now):
        ticks[0] += 3.0
        return h.reread(db, request, now)
    monkeypatch.setattr(scheduler, "_reread", slow_read)
    for _ in range(4):
        h.run()
        h.clock[0] += timedelta(seconds=15)
        h.engine.dispose()  # no in-memory cursor may be needed to resume
    with h.factory() as db:
        for target in (oldest, DAY.date()):
            members = db.query(Item).filter(Item.trade_date == target)
            assert members.filter(Item.scanned_at.is_not(None)).count() >= 2
            assert members.filter(Item.normal_attempted_at.is_not(None)).count() >= 1
        requests = [demand.materialization_request(job) for job in db.query(JobRun)]
        assert {request["trade_date"] for request in requests} == {oldest.isoformat(), DAY.date().isoformat()}


@pytest.mark.parametrize("blocker", ["slots", "backoff"])
def test_blocked_admission_still_scans_unobserved_members(env, monkeypatch, blocker):
    h = env
    for symbol in ("2303", "2330", "2409"):
        h.add(symbol)
    with h.factory() as db:
        row, state = coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{DAY.date()}")
        coordinator._freeze(db, row, state, DAY.date(), DAY)
        first = db.get(Item, (DAY.date(), "2303"))
        first.scanned_at = DAY - timedelta(seconds=15)
        db.commit()
    if blocker == "slots":
        monkeypatch.setattr(coordinator, "_normal_slots", lambda db: 0)
    else:
        monkeypatch.setattr(coordinator, "completed_lane_backoff", lambda db: DAY + timedelta(minutes=1))
    h.run()
    assert not h.submitted
    with h.factory() as db:
        assert db.query(Item).filter(Item.scanned_at.is_not(None)).count() == 3


def test_summary_query_cost_does_not_grow_per_active_job(env):
    from sqlalchemy import event
    h = env
    with h.factory() as db:
        row, state = coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{DAY.date()}")
        universe = [{"stock_id": str(10000 + i)} for i in range(1000)]
        for member in universe:
            job = JobRun(job_type=demand.JOB_TYPE, target="fixture", status="queued")
            db.add(job)
            db.flush()
            db.add(Item(trade_date=DAY.date(), stock_id=member["stock_id"], status="active",
                        acquisition_lane="repair", scanned_at=DAY, last_job_id=job.id))
        state.update(universe=universe, universe_revision="fixture")
        coordinator.save_checkpoint(db, row, state, DAY)
        statements = []
        def record(conn, cursor, statement, *args):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)
        event.listen(h.engine, "before_cursor_execute", record)
        try:
            coordinator._summary(db, row, {**state, "universe": universe[:1]}, DAY.date(), DAY)
            small_query_count = len(statements)
            statements.clear()
            result = coordinator._summary(db, row, state, DAY.date(), DAY)
        finally:
            event.remove(h.engine, "before_cursor_execute", record)
        assert result["queued_count"] == 1000 and result["active_count"] == 0
        assert not result["lifecycle_complete"] and not result["data_complete"]
        assert len(statements) <= small_query_count, statements


def test_real_audit_returns_before_executor_reports_quiescence(env, monkeypatch):
    import time
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.jobs import scheduler as owner_module
    h = env
    for symbol in ("1101", "2303", "2330"):
        h.add(symbol)
    for field in type(owner_module.settings).model_fields:
        if field.startswith("enable_"):
            monkeypatch.setattr(owner_module.settings, field, False)
    monkeypatch.setattr(owner_module.settings, "enable_scheduler", True)
    with monkeypatch.context() as registration:
        registration.setattr(BackgroundScheduler, "add_job", lambda *a, **kw: None)
        owner = owner_module.start_scheduler()
    entered, release, finished = Event(), Event(), Event()
    result = []
    def reread(db, request, now):
        entered.set()
        assert release.wait(5)
        return h.reread(db, request, now)
    monkeypatch.setattr(scheduler, "_reread", reread)
    def work():
        try:
            result.append(scheduler.audit_completed_taiwan_intraday_coverage(now=DAY,
                session_factory=h.factory, should_pause=owner.restart_pause_requested))
        finally:
            finished.set()
    try:
        owner.add_job(work)
        assert entered.wait(3)
        lease = owner.pause_for_restart()
        assert owner.restart_pause_requested()
        assert not finished.is_set() and not owner.restart_quiescent(lease)
        # Pause cannot erase active IO or executor accounting. A refused pause
        # reopens admission without pretending that this long read has exited.
        owner.resume_after_restart_refusal(lease)
        assert not owner.restart_pause_requested()
        lease = owner.pause_for_restart()
        assert not owner.restart_quiescent(lease)
        release.set()
        assert finished.wait(3)
        deadline = time.monotonic() + 2
        while not owner.restart_quiescent(lease) and time.monotonic() < deadline:
            time.sleep(.01)
        assert owner.restart_quiescent(lease)
        assert result[0]["reason"] == "scheduler_pause" and not h.submitted
        with h.factory() as db:
            assert db.query(Item).filter(Item.scanned_at.is_not(None)).count() == 1
            assert db.query(Item).count() == 3 and db.query(JobRun).count() == 0
        owner.resume_after_restart_refusal(lease)
        assert h.run()["scanned_count"] == 3
    finally:
        release.set()
        owner.shutdown(wait=True)


def test_production_registration_passes_owner_pause_to_audit_before_database_open(monkeypatch):
    pause = Event()
    jobs = {}
    class Owner:
        restart_pause_requested = staticmethod(pause.is_set)
        def add_job(self, function, **kwargs):
            jobs[kwargs["id"]] = (function, kwargs)
    monkeypatch.setattr(scheduler.settings, "enable_taiwan_intraday_bar_scheduler", True)
    assert scheduler.add_taiwan_intraday_bar_jobs(Owner())
    audit, options = jobs["taiwan_intraday_completed_coverage"]
    pause.set()
    def no_database():
        pytest.fail("paused audit must not open a database")
    assert audit(now=DAY, session_factory=no_database, **options["kwargs"]) == {
        "status": "skipped", "reason": "scheduler_pause"}

def test_due_dispatch_yields_between_durable_jobs_without_duplicate_admission(monkeypatch):
    # Scheduler work may resume later; a pause is not a cancellation of a
    # previously committed queue/dispatch command.
    pending = [SimpleNamespace(id=n, status="queued", result_json=None) for n in (1, 2, 3)]
    pause = Event()
    submitted = []

    monkeypatch.setattr(demand, "_due_materialization_jobs",
        lambda db, now: [job for job in pending if job.status == "queued"])

    def fake_dispatch(db, job, now):
        assert now == DAY and job.status == "queued"
        submitted.append(job.id)
        job.status = "running"  # stand-in for an already committed admission
        if job.id == 1:
            pause.set()
        return True

    monkeypatch.setattr(demand, "_dispatch", fake_dispatch)
    monkeypatch.setattr(demand, "materialization_request",
        lambda job: {"consumer": "scheduler", "expires_at": (DAY + timedelta(minutes=5)).isoformat()})

    db = object()
    assert demand.dispatch_due_materializations(db, requested_at=DAY, should_yield=pause.is_set) == 1
    assert submitted == [1]
    assert [job.id for job in pending if job.status == "queued"] == [2, 3]
    assert demand.dispatch_due_materializations(db, requested_at=DAY, should_yield=pause.is_set) == 0

    pause.clear()
    assert demand.dispatch_due_materializations(db, requested_at=DAY, should_yield=pause.is_set) == 2
    assert submitted == [1, 2, 3]


def test_completed_audit_skips_work_after_due_dispatch_requests_pause(monkeypatch):
    pause = Event()
    visited = []

    class Factory:
        def __enter__(self):
            visited.append("session_enter")
            return object()

        def __exit__(self, *_):
            visited.append("session_exit")

    def dispatched(db, *, requested_at, should_yield):
        assert requested_at == DAY and not should_yield()
        pause.set()  # simulate owner cooperative pause after a safe boundary
        visited.append("dispatch")
        assert should_yield()
        return 1

    def audit(*args, **kwargs):
        pytest.fail("audit must not run after the scheduler requests pause")

    monkeypatch.setattr(scheduler, "dispatch_due_materializations", dispatched)
    monkeypatch.setattr(scheduler, "audit_completed_sessions", audit)
    partial = scheduler.audit_completed_taiwan_intraday_coverage(
        now=DAY, session_factory=Factory, should_pause=pause.is_set)
    assert partial == {"status": "partial", "reason": "scheduler_pause",
                       "coverage_scan_complete": False, "lifecycle_complete": False,
                       "data_complete": False, "repair_complete": False}
    assert visited == ["session_enter", "dispatch", "session_exit"]


def test_history_rotation_bounds_json_reads_and_reaches_every_open_day(env):
    from time import perf_counter
    from sqlalchemy import event

    dates = [DAY.date() - timedelta(days=offset) for offset in range(1, 161)]
    open_days = set(dates[::23])
    padding = "x" * 136000
    with env.factory() as db:
        for day in dates:
            db.add(State(key=f"{coordinator.AUDIT_PREFIX}{day}", state_json=json.dumps({
                "universe_revision": "frozen", "lifecycle_complete": day not in open_days,
                "universe": padding})))
        db.commit()
        newest, _ = coordinator.checkpoint(db, f"{coordinator.AUDIT_PREFIX}{DAY.date()}")
        newest_key = newest.key
        start = perf_counter()
        baseline = db.query(State.key).filter(State.key.like(coordinator.AUDIT_PREFIX + "%"),
            State.key < newest_key,
            coordinator.func.json_extract(State.state_json, "$.lifecycle_complete") != 1
        ).order_by(State.key).all()
        old_ms = (perf_counter() - start) * 1000
        assert len(baseline) == len(open_days)

    observed = []
    sql_page = []
    def trace(conn, cursor, sql, params, context, many):
        if "ORDER BY" in sql and "tw_intraday_scheduler_state" in sql and "LIMIT" in sql:
            sql_page.append((sql, params))
    event.listen(env.engine, "before_cursor_execute", trace)
    elapsed = []
    for _ in range(len(dates)):
        with env.factory() as db:
            start = perf_counter()
            selected = coordinator._audit_session_turn(db, db.get(State, newest_key), DAY)
            elapsed.append((perf_counter() - start) * 1000)
            if selected[0].key != newest_key:
                observed.append(selected[0].key)
        if len(set(observed)) == len(open_days):
            break
    assert set(observed) == {coordinator.AUDIT_PREFIX + str(day) for day in open_days}
    assert all("LIMIT" in sql and params[-2] == coordinator.AUDIT_HISTORY_PAGE for sql, params in sql_page)
    with env.engine.connect() as conn:
        sql, params = sql_page[-1]
        plan = str(conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all())
    assert "SEARCH" in plan and "key>" in plan
    print("history scan ms", old_ms, "bounded turn ms", sorted(elapsed)[len(elapsed)//2],
          "invocations", len(elapsed), "plan", plan)

def test_busy_audit_restores_session_and_reuses_durable_checkpoint(env):
    from sqlalchemy.exc import OperationalError

    env.add("2330")
    key = coordinator.AUDIT_PREFIX + DAY.date().isoformat()
    with env.factory() as db:
        original, _ = coordinator.checkpoint(db, key)
        revision = original.revision
        with env.engine.connect() as blocker:
            blocker.exec_driver_sql("BEGIN IMMEDIATE")
            db.connection().exec_driver_sql("PRAGMA busy_timeout=0")
            with pytest.raises(OperationalError, match="database is locked"):
                coordinator.audit_completed_sessions(db, now=DAY, reread=env.reread,
                    enqueuer=demand.enqueue_intraday_materialization_demand, background_slots=lambda db: 2)
            assert not db.in_transaction()
            blocker.rollback()
        assert db.get(State, key).revision == revision
        assert not db.query(JobRun).count() and not db.query(Item).count()
        outcome = coordinator.audit_completed_sessions(db, now=DAY, reread=env.reread,
            enqueuer=demand.enqueue_intraday_materialization_demand, background_slots=lambda db: 2)
        assert not outcome["data_complete"] and db.query(JobRun).count() == 1
