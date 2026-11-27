"""Single default worker and the real durable JobService; no provider IO."""
import json
import time
from datetime import timedelta
from threading import Event

import pytest
from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.jobs import eod_coverage, resumption, service
from app.jobs import taiwan_historical_input_repair as historical
from r1d_test_support import isolated_job_lifecycle, offline_asyncio  # noqa: F401
from test_job_cooperative_quiescence import database, wait_idle, snapshot, DAY  # noqa: F401


def test_date_scoped_tw_admission_keeps_current_and_historical_obligations(database, monkeypatch):
    monkeypatch.setattr(service, "submit_job_task", lambda *args: None)
    with Session(database) as db:
        def submit(day):
            return eod_coverage.enqueue_eod_coverage_reconcile(db, market="TW", repair=True, expected_trade_date=day)
        older, created = submit(DAY - timedelta(days=1))
        assert created
        current, created = submit(DAY)
        assert created and older.id != current.id and older.target == current.target
        for job, day in [(older, DAY - timedelta(days=1)), (current, DAY)]:
            same, created = submit(day)
            assert not created and same.id == job.id


def test_tw_eod_resumes_committed_historical_checkpoint_after_pause(database, monkeypatch):
    from app.db.models import MarketDatasetCoverageCheckpoint
    from app.jobs.cooperative import current_job_stop
    MarketDatasetCoverageCheckpoint.__table__.create(database, checkfirst=True)
    observed = []
    leases = []

    def reconcile(db, *, job_id, expected_trade_date, **kwargs):
        observed.append((job_id, expected_trade_date, current_job_stop.get().resume_checkpoint))
        if len(observed) > 1:
            return {"market": "TW", "status": "completed", "postcondition_met": True}
        row = MarketDatasetCoverageCheckpoint(dataset_id=eod_coverage.TW_DATASET_ID, market="TW",
            scope_key=eod_coverage.TW_SCOPE_KEY, scope_kind="market", expected_trade_date=expected_trade_date,
            universe_hash="fixture", universe_source="fixture", status="partial", last_job_id=job_id)
        db.add(row)
        db.commit()
        leases.append(service.request_job_pause())
        return {"market": "TW", "status": "partial", "error_count": 0, "continuation_required": True,
                "checkpoint": {key: getattr(row, key) for key in
                               ("id", "dataset_id", "scope_key", "last_job_id", "expected_trade_date")}}

    monkeypatch.setattr(eod_coverage, "reconcile_eod_coverage", reconcile)
    with Session(database) as db:
        job, created = eod_coverage.enqueue_eod_coverage_reconcile(db, market="TW", expected_trade_date=DAY)
        job_id = job.id
        assert created
    wait_idle()
    with Session(database) as db:
        obligations = service.read_paused_job_obligations(db)
        saved = obligations[job_id]["checkpoint"]
        assert saved["safe_point"] == "tw_eod_coverage_committed" and saved["trade_date"] == DAY.isoformat()
        assert db.query(JobRun).count() == 1
    service._paused_tasks.clear()
    service.resume_jobs(leases[0])
    service.resume_job_obligations(obligations)
    wait_idle()
    assert observed == [(job_id, DAY, None), (job_id, DAY, saved)]
    assert snapshot(database, job_id)["result"]["postcondition_met"] is True


def test_historical_eod_cron_recovers_partial_terminal_receipt_by_date(database, monkeypatch):
    from app.db.models import MarketDatasetCoverageCheckpoint
    MarketDatasetCoverageCheckpoint.__table__.create(database, checkfirst=True)
    monkeypatch.setattr(service, "submit_job_task", lambda *args: None)
    with Session(database) as db:
        old, _ = eod_coverage.enqueue_eod_coverage_reconcile(db, market="TW", expected_trade_date=DAY)
        old.status = "success"
        old.result_json = json.dumps({"status": "partial", "continuation_required": True})
        db.add(MarketDatasetCoverageCheckpoint(dataset_id=eod_coverage.TW_DATASET_ID, market="TW",
            scope_kind="market", scope_key=eod_coverage.TW_SCOPE_KEY, expected_trade_date=DAY, universe_hash="sample",
            universe_source="fixture", status="partial", repair_status="partial", last_job_id=old.id))
        db.commit()
        assert eod_coverage.enqueue_pending_tw_eod_continuation(db, current_date=DAY) is None
        continued, created = eod_coverage.enqueue_pending_tw_eod_continuation(db, current_date=DAY + timedelta(days=1))
        assert created and continued.id != old.id
        assert json.loads(continued.request_json)["expected_trade_date"] == DAY.isoformat()
        again, created = eod_coverage.enqueue_pending_tw_eod_continuation(db, current_date=DAY + timedelta(days=1))
        assert not created and again.id == continued.id
        assert json.loads(old.result_json)["continuation_required"] is True


@pytest.fixture(autouse=True)
def current_release_date(monkeypatch):
    from app.market import taiwan_rules
    monkeypatch.setattr(taiwan_rules, "expected_daily_price_date", lambda **kwargs: DAY)


def test_120_historical_repairs_do_not_fill_default_fifo_ahead_of_tw_eod(database, monkeypatch):
    first, release = Event(), Event()
    visited, observed = [], []

    def step(db, job_id):
        visited.append(job_id)
        if len(visited) == 1:
            first.set()
            assert release.wait(15)
        return {"status": "partial", "next_action": "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB"}

    def reconcile(db, **kwargs):
        observed.append(len(visited))
        return {"status": "partial", "market": "TW", "postcondition_met": False,
                "reason": "expected_date_not_observed", "stale_count": 1}

    monkeypatch.setattr(historical, "repair_taiwan_historical_input_job_step", step)
    monkeypatch.setattr(eod_coverage, "reconcile_eod_coverage", reconcile)
    ids = []
    try:
        for index in range(120):
            with Session(database) as db:
                job, created = service.enqueue_job(db, job_type=historical.JOB_TYPE,
                    target=f"{index}:daily:gap", request={"index": index},
                    task=historical.run_taiwan_historical_input_repair_job, dedupe_active=True)
                ids.append(job.id)
                assert created
            if index == 0:
                assert first.wait(5)
        with Session(database) as db:
            paused = db.query(JobRun).filter(JobRun.status == "paused").all()
            paused_count = len(paused)
            for job in paused:
                descriptor = json.loads(job.result_json)[resumption.RESUME_KEY]
                assert descriptor["checkpoint"] == {"safe_point": "not_started"}
            duplicate, created = service.enqueue_job(db, job_type=historical.JOB_TYPE,
                target="119:daily:gap", request={"index": 119},
                task=historical.run_taiwan_historical_input_repair_job, dedupe_active=True)
            assert not created and duplicate.id == ids[-1]
            eod, created = eod_coverage.enqueue_eod_coverage_reconcile(db, market="TW",
                expected_trade_date=DAY, max_symbols=2, max_runtime_seconds=60, sleep_seconds=0)
            assert created
            same, created = eod_coverage.enqueue_eod_coverage_reconcile(db, market="TW",
                expected_trade_date=DAY)
            assert not created and same.id == eod.id
        assert service.observe_job_quiescence()["default_executor_max_workers"] == 1
        pending_count = len(service._pending_tasks)
    finally:
        release.set()
        wait_idle(timeout=30)
    assert observed == [1]
    assert paused_count == 119
    assert pending_count == 2  # One repair plus original EOD Future.
    assert visited == ids  # No cancellation, repeated repair or omitted obligation.
    assert not service._paused_tasks
    assert snapshot(database, eod.id)["status"] == "error"  # Stale stays partial/error.
    assert service._enqueue_failures == 0
    with Session(database) as db:
        assert db.query(JobRun).count() == 121


def test_restart_rearms_tw_eod_before_120_history_obligations_without_losing_state(database, monkeypatch):
    visited = []
    monkeypatch.setattr(historical, "repair_taiwan_historical_input_job_step",
                        lambda db, job_id: visited.append(job_id) or {"status": "partial"})
    monkeypatch.setattr(eod_coverage, "reconcile_eod_coverage",
                        lambda db, **kw: visited.append("EOD") or
                        {"status": "success", "market": "TW", "postcondition_met": True})
    ids = []
    with Session(database) as db:
        for index in range(120):
            job = service.create_job(db, job_type=historical.JOB_TYPE, target=str(index), request={"index": index})
            ids.append(job.id)
            # Simulate an already committed attempt budget on the SAME JobRun.
            job.result_json = json.dumps({"attempts": {"2026-10:daily_backfill": {"count": 2}}})
            db.commit()
            service._persist_job_pause(job.id, historical.run_taiwan_historical_input_repair_job,
                                       (), "default", {"safe_point": "not_started"})
        eod = service.create_job(db, job_type="market_data.eod_coverage_reconcile", target="TW:full_market_stock_universe")
        service._persist_job_pause(eod.id, eod_coverage.run_eod_coverage_reconcile_job,
            ("TW", True, DAY, 2, 60, 0.0, 2, 900, False), "default", {"safe_point": "not_started"})
        db.expire_all()  # Pause dispositions were committed by independent owner Sessions.
        obligations = service.read_paused_job_obligations(db)
        assert service.resume_job_obligations(obligations) == 121
    wait_idle(timeout=30)
    assert visited == ["EOD", *ids]
    assert not service._paused_tasks
    assert service._enqueue_failures == 0
    with Session(database) as db:
        assert db.query(JobRun).count() == 121


def test_deferred_history_continuation_retains_original_result_and_retry_budget(database, monkeypatch):
    first, release = Event(), Event()
    observed = []

    def step(db, job_id):
        observed.append(json.loads(service.get_job(db, job_id).result_json or "{}"))
        if len(observed) == 1:
            first.set()
            assert release.wait(10)
        return {"status": "partial"}

    monkeypatch.setattr(historical, "repair_taiwan_historical_input_job_step", step)
    try:
        with Session(database) as db:
            service.enqueue_job(db, job_type=historical.JOB_TYPE, target="first",
                task=historical.run_taiwan_historical_input_repair_job)
            assert first.wait(5)
            job = service.create_job(db, job_type=historical.JOB_TYPE, target="existing")
            original = {"attempts": {"2026-10:daily_backfill": {"count": 2, "retry_at": "2099-01-01"}}}
            job.status, job.result_json = "success", json.dumps(original)
            db.commit()
            assert service.continue_job(db, job_id=job.id, task=historical.run_taiwan_historical_input_repair_job)
            db.refresh(job)
            assert job.status == "paused"
            assert job.message == "Waiting for default executor capacity; durable continuation pending."
            saved = json.loads(job.result_json)[resumption.RESUME_KEY]
            assert saved["previous_result"] == original
    finally:
        release.set()
        wait_idle(timeout=20)
    assert observed == [{}, original]
    assert not service._paused_tasks


def test_one_history_step_progresses_without_waiting_for_normal_queue_to_empty(database, monkeypatch):
    first, second, release_first, release_second = Event(), Event(), Event(), Event()
    visited = []

    def normal(job_id, ordinal):
        visited.append(f"normal:{ordinal}")
        (first if ordinal == 1 else second).set()
        assert (release_first if ordinal == 1 else release_second).wait(15)

    def step(db, job_id):
        visited.append(job_id)
        return {"status": "partial"}

    monkeypatch.setattr(historical, "repair_taiwan_historical_input_job_step", step)
    try:
        service.submit_job_task(normal, 900001, 1)
        assert first.wait(5)
        with Session(database) as db:
            one, _ = service.enqueue_job(db, job_type=historical.JOB_TYPE, target="one",
                task=historical.run_taiwan_historical_input_repair_job)
            assert one.status == "queued"  # One bounded slot, despite normal work.
            service.submit_job_task(normal, 900002, 2)
            two, _ = service.enqueue_job(db, job_type=historical.JOB_TYPE, target="two",
                task=historical.run_taiwan_historical_input_repair_job)
            db.refresh(two)
            assert two.status == "paused"  # Never fill FIFO with history Futures.
            assert len(service._pending_tasks) == 3
            one_id, two_id = one.id, two.id
        release_first.set()
        assert second.wait(5)
        assert visited == ["normal:1", one_id, "normal:2"]
    finally:
        release_first.set()
        release_second.set()
        wait_idle(timeout=20)
    assert visited == ["normal:1", one_id, "normal:2", two_id]
    assert not service._paused_tasks
    assert service._enqueue_failures == 0


@pytest.mark.parametrize("historical_eod", [False, True])
def test_queued_history_yields_to_later_tw_eod_without_losing_its_job(database, monkeypatch, historical_eod):
    started, release = Event(), Event()
    visited = []

    def normal(job_id):
        started.set()
        assert release.wait(15)

    monkeypatch.setattr(historical, "repair_taiwan_historical_input_job_step",
        lambda db, job_id: visited.append(job_id) or {"status": "partial"})
    monkeypatch.setattr(eod_coverage, "reconcile_eod_coverage",
        lambda db, **kw: visited.append("EOD") or
        {"status": "success", "market": "TW", "postcondition_met": True})
    try:
        service.submit_job_task(normal, 900001)
        assert started.wait(5)
        with Session(database) as db:
            history, _ = service.enqueue_job(db, job_type=historical.JOB_TYPE, target="waiting",
                task=historical.run_taiwan_historical_input_repair_job)
            history_id = history.id
            assert history.status == "queued"
            eod_coverage.enqueue_eod_coverage_reconcile(db, market="TW",
                expected_trade_date=DAY - timedelta(days=1) if historical_eod else DAY,
                max_symbols=2, max_runtime_seconds=60, sleep_seconds=0)
    finally:
        release.set()
        wait_idle(timeout=20)
    assert visited == ([history_id, "EOD"] if historical_eod else ["EOD", history_id])
    assert not service._paused_tasks
    assert service._enqueue_failures == 0


def test_completion_before_deferred_pause_commit_keeps_rearm_wakeup(database, monkeypatch):
    first, release = Event(), Event()
    visited = []

    def step(db, job_id):
        visited.append(job_id)
        if len(visited) == 1:
            first.set()
            assert release.wait(10)
        return {"status": "partial"}

    monkeypatch.setattr(historical, "repair_taiwan_historical_input_job_step", step)
    persist = service._persist_job_pause
    def racing_pause(*args, **kwargs):
        release.set()
        # Execution finishes before the deferred obligation is published.
        deadline = time.monotonic() + 5
        while service._pending_tasks:
            assert time.monotonic() < deadline
            time.sleep(.005)
        persist(*args, **kwargs)
    monkeypatch.setattr(service, "_persist_job_pause", racing_pause)
    try:
        ids = []
        for index in range(2):
            with Session(database) as db:
                job, _ = service.enqueue_job(db, job_type=historical.JOB_TYPE, target=str(index),
                    task=historical.run_taiwan_historical_input_repair_job)
                ids.append(job.id)
            if index == 0:
                assert first.wait(5)
    finally:
        release.set()
        wait_idle(timeout=10)
    assert visited == ids
    assert not service._paused_tasks
