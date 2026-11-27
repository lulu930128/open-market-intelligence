"""US date owners retain their original job identity while TW work is queued."""
from datetime import datetime, timezone
import json
from threading import Event
from unittest.mock import Mock

from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.jobs import eod_coverage, scheduler, service
from r1d_test_support import isolated_job_lifecycle, offline_asyncio  # noqa: F401
from test_job_cooperative_quiescence import database, make_job, snapshot, wait_idle  # noqa: F401


def test_existing_us_eod_claim_uses_market_background_while_tw_is_waiting(database, monkeypatch):
    ran = Event()
    args = ("US", True, None, 250, 600, 1.0, 5, 1800, True)
    job_id = make_job(database)
    service._persist_job_pause(job_id, eod_coverage.run_eod_coverage_reconcile_job, args,
                               "default", {"safe_point": "not_started"})
    monkeypatch.setattr(service, "_tw_eod_waiting", lambda: True)
    monkeypatch.setattr(service, "run_tracked_job", lambda jid, worker: ran.set())
    service._resume_ready_tasks()
    assert ran.wait(5)
    wait_idle()
    assert "market_background" in service._materialization_executors
    assert service._task_execution_lane(eod_coverage.run_eod_coverage_reconcile_job,
                                        task_args=("TW", *args[1:])) == "default"
    assert service.RESUME_KEY not in (snapshot(database, job_id)["result"] or {})


def test_priority_scheduler_waits_for_same_date_paused_suffix(database, monkeypatch):
    with Session(database) as db:
        db.add(JobRun(job_type=scheduler.US_PRIORITY_OHLC_RECONCILE_JOB_TYPE, target="priority-research",
                      status="paused", request_json=json.dumps({"expected_trade_date": "2026-11-24",
                          "cursor_symbol": "UAL", "continuation_remaining_count": 248})))
        db.commit()
    monkeypatch.setattr(scheduler, "SessionLocal", lambda: Session(database))
    enqueue = Mock()
    monkeypatch.setattr(service, "enqueue_job", enqueue)
    scheduler.enqueue_us_priority_ohlc_reconcile(now=datetime(2026, 11, 25, 14, tzinfo=timezone.utc))
    enqueue.assert_not_called()
    with Session(database) as db:
        assert db.query(JobRun).count() == 1
