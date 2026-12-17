"""Tracked jobs must not hand off an autobegun transaction to provider work."""
from datetime import date

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.db.models import JobRun
from app.jobs import backfill_tasks, service
from app.market import tw_futures


def test_daily_futures_worker_starts_clean_and_reports_real_outcome(monkeypatch):
    engine = create_engine("sqlite://")
    JobRun.__table__.create(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(service, "SessionLocal", factory)
    day = date(2026, 12, 16)
    with factory() as db:
        db.add(JobRun(id=1, job_type="scheduler.taiwan_futures_daily_refresh", progress_total=1))
        db.commit()
    calls = []

    def refresh(db, **kwargs):
        calls.append((db.in_transaction(), kwargs["symbols"]))
        if db.in_transaction():
            raise RuntimeError("TAIFEX_DAILY_REQUIRES_CLEAN_SESSION")
        return []

    monkeypatch.setattr(tw_futures, "refresh_taiwan_futures_daily_bars", refresh)
    monkeypatch.setattr(tw_futures, "taiwan_futures_daily_dates", lambda *_: [day])
    monkeypatch.setattr(tw_futures, "taiwan_futures_daily_coverage", lambda *a, **kw:
                        dict(postcondition_met=False, covered_count=0, expected_count=1))
    backfill_tasks.run_taiwan_futures_daily_job(1, day, ["MXF"])
    assert calls == [(False, ["MXF"])]
    with factory() as db:
        row = db.get(JobRun, 1)
        assert row.status == "success" and not row.error_message
        assert service.serialize_job(row)["public_status"] != "completed"


def test_job_transition_does_not_hold_read_transaction_between_progress_updates(monkeypatch):
    engine = create_engine("sqlite://")
    JobRun.__table__.create(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(service, "SessionLocal", factory)
    with factory() as db:
        db.add_all([JobRun(id=n, job_type="fixture", progress_total=2) for n in (1, 2)])
        db.commit()
        assert not inspect(service.start_job(db, 2)).expired
        assert not inspect(service.update_progress(db, 2, 1, 2)).expired
    observations = []

    def worker(db, progress):
        observations.append(db.in_transaction())
        progress(1, 2, "halfway")
        observations.append(db.in_transaction())
        raise ValueError("fixture failure")

    service.run_tracked_job(1, worker, expected_job_type="fixture")
    assert observations == [False, False]
    with factory() as db:
        row = db.get(JobRun, 1)
        assert row.status == "error" and row.error_message == "fixture failure"
        assert row.progress_current == 1
