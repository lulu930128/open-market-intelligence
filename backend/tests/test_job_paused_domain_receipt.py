"""Read-only projection of a held JobRun's durable paused domain receipt."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from app.db.models import JobRun
from app.jobs import service, resumption, scheduler, taiwan_historical_input_repair as repair
from test_tw_price_map_screening import sessions

NOW = datetime(2026, 11, 10, 10, tzinfo=timezone.utc)


def paused(db, previous):
    job = JobRun(job_type=repair.JOB_TYPE, target="1213:daily:fixture", status="paused",
        request_json=json.dumps({"stock_id": "1213", "basis": "2026-11-10", "repair_scope": "mid_swing"}))
    db.add(job)
    db.flush()
    descriptor = resumption.describe(repair.run_taiwan_historical_input_repair_job, (), "default")
    descriptor.update(previous_status="queued", previous_result=previous,
                      checkpoint={"safe_point": "not_started", "job_id": job.id})
    job.result_json = json.dumps({"status": "partial", "reason": "default_capacity", resumption.RESUME_KEY: descriptor})
    db.commit()
    return job


def domain():
    return {"status": "partial", "next_action": "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB",
        "remaining": {"dates": {(date(2025, 8, 11) + timedelta(days=index)).isoformat(): ["daily_backfill"] for index in range(211)},
            "blocked": [{"trade_date": str(date(2026, 7, 16) + timedelta(days=index)),
                         "reasons": ["ALTERNATE_OFFICIAL_PRICE_REQUIRED"]} for index in range(4)]},
        "after": {"available_bar_count": 88, "weekly_completed_bar_count": 22, "weekly_required_bars": 60},
        "before_revision": 12496, "after_revision": 12496,
        "attempts": {"2026-06:instrument_event_refresh": {"count": 1, "dates": ["2026-06-01"],
            "status": "attempted", "retry_at": "2026-11-10T13:47:15+00:00",
            "receipt": {"status": "unresolved", "reason": "OFFICIAL_INSTRUMENT_HISTORY_NOT_IN_RESPONSE",
                        "months": [{"raw_result_id": 992894, "inserted_count": 0, "http_status_code": 200}]}}}}


def test_paused_211_dates_and_receipt_survive_summary_without_mutation(sessions, monkeypatch):
    for name in ("submit_job_task", "_restore_paused_job", "resume_job_obligations"):
        monkeypatch.setattr(service, name, Mock(side_effect=AssertionError("read adapter cannot execute lifecycle commands")))
    with sessions() as db:
        original = domain()
        job = paused(db, original)
        before = (job.status, job.result_json, job.updated_at)
        writes = []
        def audit(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
                writes.append(statement)
        event.listen(db.bind, "before_cursor_execute", audit)
        try:
            summary = repair.summarize_historical_input_job(job, now=NOW)
            assert summary["remaining_date_count"] == 211
            assert summary["blocked_count"] == 4 and summary["after"]["weekly_completed_bar_count"] == 22
            assert summary["job_status"] == "paused" and summary["continuation_status"] == "active"
            assert summary["pause_reason"] == "default_capacity"
            assert summary["receipt_source"] == "paused.previous_result"
            assert summary["domain_observation_status"] == "observed"
            assert summary["recent_operations"][0]["receipt"]["months"][0]["raw_result_id"] == 992894
            assert (job.status, job.result_json, job.updated_at) == before
            assert not db.dirty and not writes
            projection = service.read_job_domain_receipt(job)
            assert projection["domain_result"] == original
            projection["domain_result"]["remaining"]["dates"].clear()
            assert json.loads(job.result_json)[resumption.RESUME_KEY]["previous_result"] == original
        finally:
            event.remove(db.bind, "before_cursor_execute", audit)


@pytest.mark.parametrize("failure", ["missing_descriptor", "invalid_lane", "wrong_job", "no_previous", "empty_previous", "non_mapping_previous", "status_only_previous"])
def test_unknown_paused_domain_is_null_never_zero_or_ready(sessions, failure):
    with sessions() as db:
        job = paused(db, domain())
        value = json.loads(job.result_json)
        descriptor = value[resumption.RESUME_KEY]
        if failure == "missing_descriptor":
            value.pop(resumption.RESUME_KEY)
        elif failure == "invalid_lane":
            descriptor["lane"] = "invalid"
        elif failure == "wrong_job":
            descriptor["checkpoint"]["job_id"] = job.id + 1
        elif failure == "no_previous":
            descriptor["previous_result"] = None
        elif failure == "empty_previous":
            descriptor["previous_result"] = {}
        elif failure == "non_mapping_previous":
            descriptor["previous_result"] = ["not-domain"]
        else:
            descriptor["previous_result"] = {"status": "partial"}
        job.result_json = json.dumps(value)
        db.commit()
        before = deepcopy(job.result_json)
        result = repair.summarize_historical_input_job(job, now=NOW)
        assert result["job_status"] == "paused" and result["continuation_status"] == "active"
        assert result["domain_observation_status"] == "unknown" and result["receipt_error"]
        for name in ("remaining_date_count", "blocked_count", "blocked_reason_counts", "after", "recent_operations",
                     "attempt_outcomes", "owner_outcomes", "operation_error_count", "unresolved_operation_count"):
            assert result[name] is None, name
        assert result["repair_status"] is None and job.result_json == before and not db.dirty
        state = {"strategy_profile": "mid_swing", "universe_stock_ids": ["1213"], "cursor": 1,
            "checked_symbols": ["1213"], "deferred": {"1213": {"reason": "MID_SWING_HISTORY_REPAIR_PENDING",
                "research_attempts": 0, "operation_pending": True, "repair": {"latest_job": result}}}}
        scheduler._project_taiwan_swing_progress(state, NOW)
        assert state["progress"]["repair_observation_missing"] == 1
        assert state["progress"]["repair_repaired"] == state["progress"]["valid_completed"] == 0
