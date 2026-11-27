from datetime import date
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import Base, JobRun, StockMaster
from app.jobs import backfill_tasks, service
from app.jobs.resumption import RESUME_KEY, validate


@pytest.mark.parametrize("venue,old_status", [("TPEX", "queued"), ("TWSE", "running")])
def test_crash_replans_only_missing_quantity_on_original_job(tmp_path, monkeypatch, venue, old_status):
    engine = create_engine(f"sqlite:///{tmp_path/'recovery.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(service, "SessionLocal", factory)
    request = dict(stock_id="3105", start_date="2024-01-01", end_date="2024-03-31",
                   missing_only=True, skip_existing_months=False, sleep_seconds=0.8)
    job_type = f"market.{venue.lower()}_daily_price_backfill"
    with factory.begin() as db:
        db.add(StockMaster(stock_id="3105", market=venue, instrument_type="stock", is_active=True))
        job = JobRun(job_type=job_type, target="3105", status=old_status, request_json=json.dumps(request))
        unrelated = JobRun(job_type=job_type, target="3105", status="running",
                           request_json=json.dumps({**request, "missing_only": False}))
        db.add_all([job, unrelated])
        db.flush()
        job_id, other_id = job.id, unrelated.id
    with factory() as db:
        assert service.mark_interrupted_jobs(db) == 1
        assert db.get(JobRun, other_id).status == "error"
        descriptor = service.read_paused_job_obligations(db)[job_id]
        task, args = validate(descriptor)
        assert task is getattr(backfill_tasks, f"run_{venue.lower()}_daily_price_job")
        assert args == ("3105", date(2024, 1, 1), date(2024, 3, 31), None, 0.8, False, True)
        assert descriptor["checkpoint"]["job_id"] == job_id
    assert service._restore_paused_job(job_id, task, args, "default") == descriptor["checkpoint"]
    with factory() as db:
        assert json.loads(db.get(JobRun, job_id).result_json)[RESUME_KEY] == descriptor
        assert service.mark_interrupted_jobs(db) == 0
        assert service.read_paused_job_obligations(db) == {job_id: descriptor}
        assert db.query(JobRun).count() == 2
    engine.dispose()
