"""A public monthly report gap is scheduled without changing the strategy result."""
from datetime import timedelta
import json

from app.db.models import FixedResearchResult, JobRun
from app.jobs import taiwan_historical_input_repair as repair, tw_fixed_research as fixed
from app.research import fixed_roster, observation_screening
from test_fixed_postclose import factory, NOW


def test_fresh_fixed_member_monthly_gap_ready_retry_and_restart(factory, monkeypatch):
    day = NOW.date()
    stock = "2330"
    with factory() as db:
        fixed_roster.save_roster(db, fixed_roster.RosterUpdate(stocks=(fixed_roster.FixedStock(stock_id=stock),),
            expected_revision=fixed_roster.Roster().revision), now=NOW)
        roster = fixed_roster.roster_on(fixed_roster.read_timeline(db))
        fixed._ensure_day(db, day, roster, observation_screening.read_settings(db), NOW)
        db.flush()
        row = db.get(FixedResearchResult, (day, stock))
        row.status, row.summary_json, row.result_json = "OBSERVED", "{}", '{"status":"OBSERVED"}'
        db.commit()
    calls = []
    def direct(factory, key, *, now, scheduled, monthly_report):
        calls.append(key)
        fixed._prepare_monthly_report(factory, key, now)
        return True
    monkeypatch.setattr(fixed, "dispatch_one", direct)
    with factory.begin() as db:
        job = JobRun(job_type=repair.JOB_TYPE, target=stock + ":daily:monthly", status="running")
        db.add(job); db.flush(); job_id = job.id
    due = NOW+timedelta(minutes=10)
    answers = iter([{"status": "active", "job_id": job_id, "pending": True},
        {"status": "cooldown_or_exhausted", "job_id": job_id, "pending": True, "next_retry_at":due.isoformat()},
        {"status": "ready", "pending": False, "readiness":{"requirement_identity":"monthly", "dependency_fingerprint":"verified"}}])
    monkeypatch.setattr(repair, "prepare_taiwan_fixed_monthly_report_history", lambda *a, **kw: next(answers))
    assert fixed._dispatch_monthly_reports(factory, day, NOW, True) == 1
    assert fixed._dispatch_monthly_reports(factory, day, NOW, True) == 0
    with factory.begin() as db:
        db.get(JobRun, job_id).status = "success"
    assert fixed._dispatch_monthly_reports(factory, day, NOW, True) == 1
    assert fixed._dispatch_monthly_reports(factory, day, NOW, True) == 0
    assert fixed._dispatch_monthly_reports(factory, day, due, True) == 1
    assert fixed._dispatch_monthly_reports(factory, day, due, True) == 0
    with factory() as db:
        row = db.get(FixedResearchResult, (day, stock))
        assert row.status == "OBSERVED" and json.loads(row.result_json) == {"status":"OBSERVED"}
        receipt = json.loads(row.summary_json)["monthly_report_repair"]
        assert receipt["status"] == "ready" and receipt["dependency_fingerprint"] == "verified"
