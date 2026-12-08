"""Offline performance contracts preserve readiness and original job ownership."""
from datetime import timedelta
from unittest.mock import Mock
from threading import Event, Thread

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.jobs import taiwan_historical_input_repair as repair
from app.jobs import tw_technical_input_readiness as readiness
from app.market import exchange_calendar_cache as calendar
from test_tw_price_map_screening import sessions, NOW, BASIS  # noqa: F401
from test_tw_mid_swing_phase3 import make_job
from test_taiwan_historical_input_repair import quality
from test_taiwan_mid_swing_scheduler import harness, valid_result  # noqa: F401


def test_zero_io_budget_never_reserves_writer(sessions, monkeypatch):
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", lambda *a, **kw: {
        **quality(), "repair_scope": "mid_swing"})
    reserve = Mock(side_effect=AssertionError("no admission budget must remain read-only"))
    monkeypatch.setattr(repair.jobs, "job_target_transaction", reserve)
    with sessions() as db:
        result = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, repair_scope="mid_swing", allow_submit=False)
        assert result["status"] == "budget_deferred" and not result["submitted"]
        assert result["pending"]
        reserve.assert_not_called()


def test_target_admission_yields_on_enqueue_lock_contention():
    jobs = repair.jobs
    held, release = Event(), Event()
    def hold():
        with jobs._enqueue_lock:
            held.set()
            assert release.wait(5)
    thread = Thread(target=hold)
    thread.start()
    try:
        assert held.wait(3)
        db = Mock()
        db.new = db.dirty = db.deleted = set()
        with pytest.raises(jobs.JobExecutionCapacityFull, match="JOB_TARGET_ADMISSION_BUSY"):
            with jobs.job_target_transaction(db, max_wait_seconds=0.01):
                pytest.fail("contended admission must not reach mutation")
        db.connection.assert_not_called()
    finally:
        release.set()
        thread.join(5)


def test_target_admission_yields_on_sqlite_writer_and_restores_timeout(tmp_path):
    engine = create_engine("sqlite:///" + (tmp_path / "locked.db").as_posix())
    @event.listens_for(engine, "connect")
    def timeout(conn, _):
        conn.execute("PRAGMA busy_timeout=1234")
    try:
        with engine.connect() as writer:
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            with Session(engine) as db:
                with pytest.raises(repair.jobs.JobExecutionCapacityFull, match="JOB_TARGET_ADMISSION_BUSY"):
                    with repair.jobs.job_target_transaction(db, max_wait_seconds=0.01):
                        pytest.fail("locked database must not reach mutation")
                assert db.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 1234
            writer.rollback()
        with Session(engine) as db:
            with repair.jobs.job_target_transaction(db, max_wait_seconds=0.1):
                assert db.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 1234
    finally:
        engine.dispose()


def test_mid_admission_busy_preserves_budget_and_retries_same_owner(sessions, monkeypatch):
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", lambda *a, **kw: {
        **quality(), "repair_scope": "mid_swing"})
    jobs = repair.jobs
    target = jobs.job_target_transaction
    monkeypatch.setattr(jobs, "job_target_transaction", Mock(side_effect=jobs.JobExecutionCapacityFull("JOB_TARGET_ADMISSION_BUSY")))
    budget = {"remaining_calls": 2, "deadline": float("inf")}
    submit = Mock()
    monkeypatch.setattr(jobs, "submit_job_task", submit)
    with sessions() as db:
        result = repair.prepare_taiwan_mid_swing_history(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, budget=budget, persist=lambda: None)
        assert result["status"] == "capacity_deferred" and result["pending"]
        assert not result["submitted"] and budget["remaining_calls"] == 2
        submit.assert_not_called()
        monkeypatch.setattr(jobs, "job_target_transaction", target)
        resumed = repair.prepare_taiwan_mid_swing_history(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, budget=budget, persist=lambda: None)
        assert resumed["submitted"] and budget["remaining_calls"] == 1
        assert submit.call_count == 1


@pytest.mark.parametrize("status", ["queued", "running", "paused"])
def test_pending_mid_job_yields_without_recomputing_then_revalidates(sessions, monkeypatch, status):
    read = Mock(side_effect=AssertionError("pending owner must not rebuild canonical history"))
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", read)
    submit = Mock(side_effect=AssertionError("must not submit duplicate repair"))
    monkeypatch.setattr(repair.jobs, "submit_job_task", submit)
    budget = {"remaining_calls": 2, "deadline": float("inf")}
    persist = Mock()
    with sessions() as db:
        job = make_job(db, "2330", status=status)
        result = repair.prepare_taiwan_mid_swing_history(db, stock_id="2330", basis=BASIS,
            input_revision=10, now=NOW, budget=budget, persist=persist)
        assert result["status"] == "active" and result["pending"]
        assert result["job_id"] == result["latest_job"]["job_id"] == job.id
        assert result["canonical_read_observed"] is False
        assert result["latest_job"]["job_status"] == status
        assert budget["remaining_calls"] == 2
        persist.assert_not_called()
        read.assert_not_called()
        job.status = "success"
        db.commit()
        read.side_effect = None
        read.return_value = {**quality([]), "repair_scope": "mid_swing"}
        result = repair.prepare_taiwan_mid_swing_history(db, stock_id="2330", basis=BASIS,
            input_revision=11, now=NOW + timedelta(minutes=5), budget=budget, persist=persist)
        assert result["status"] == "ready" and not result["pending"]
        assert result["canonical_read_observed"] is True
        read.assert_called_once()
        submit.assert_not_called()


def test_other_stock_active_job_does_not_block_ready_research(sessions, monkeypatch):
    read = Mock(return_value={**quality([]), "repair_scope": "mid_swing"})
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", read)
    with sessions() as db:
        make_job(db, "23301", status="queued")
        result = repair.prepare_taiwan_mid_swing_history(db, stock_id="2330", basis=BASIS,
            input_revision=10, now=NOW, budget={"remaining_calls": 0, "deadline": float("inf")}, persist=lambda: None)
        assert result["status"] == "ready"
        read.assert_called_once()


def test_history_requirement_pins_calendar_per_call_without_stale_reuse(monkeypatch):
    read = Mock(return_value=calendar._empty_cache())
    monkeypatch.setattr(calendar, "read_exchange_calendar_cache", read)
    first = readiness.mid_swing_history_requirement(BASIS)
    assert read.call_count == 1
    assert first.get("from_date") is not None
    second = readiness.mid_swing_history_requirement(BASIS)
    assert second == first
    assert read.call_count == 2  # Next operation must observe any external update.


def test_tick_records_stage_work_and_preserves_valid_no_setup(harness):
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    result = harness.run()
    assert result["progress"]["valid_completed"] == 1
    performance = result["performance"]
    assert performance["stages"]["technical_score"]["calls"] == 1
    assert "history_prepare" not in performance["stages"]  # This complete daily score needs no acquisition.
    assert performance["stages"]["research"]["calls"] == 1
    assert all(row["elapsed_seconds"] >= 0 for row in performance["stages"].values())
    assert performance["external_steps_submitted"] == 0
    assert harness.read()["last_result"]["performance"] == performance
