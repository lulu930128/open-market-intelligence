"""Real isolated Journal/JobRun; no workers, providers or production writes."""
from datetime import timedelta
import json
from unittest.mock import Mock

from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.jobs import tw_program_nomination as program
from app.research import trade_journal as journal
from app.research.trade_proposal import ObservationStrategy
from test_research_trade_journal import engine, evidence, DECISION
from test_screening_quality import setup_fixture


def observation(db, identity, *, day=0, sign=1, event="event", settings="config"):
    frozen = evidence().model_copy(update={"as_of_trade_date": DECISION.date() + timedelta(days=day),
        "cutoff": DECISION + timedelta(days=day)})
    signal = setup_fixture()[1].model_copy(update={"basis_date": frozen.as_of_trade_date,
        "anchor_start": DECISION.date(), "anchor_end": DECISION.date(),
        "event_id": event, "settings_revision": settings, "direction": sign, "research_category": "LEFT_LONG" if sign == 1 else "LEFT_SHORT"})
    frozen = frozen.model_copy(update={"items": (frozen.items[0].model_copy(update={"snapshot_json": json.dumps({"observation": {"settings": {"screening": {"version": 4}}}})}),)})
    return journal.create_observation(db, symbol="2330", evidence=frozen, creation_id=identity,
        now=DECISION + timedelta(days=day), strategy=ObservationStrategy(version="tw.research.observation.v2",
            direction=sign, screening=signal, thesis="fixture"))


def test_event_projection_folds_before_direction_filter_and_pagination(engine):
    with Session(engine) as db:
        observation(db, "old", sign=1)
        observation(db, "new", day=1, sign=-1)
        observation(db, "other-event", event="different")
        observation(db, "other-config", settings="different")
        db.commit()
        now = DECISION + timedelta(days=2)
        heads = journal.list_proposal_heads(db, as_of=now, limit=20, offset=0, latest_events=True)
        assert {v.creation_id for v in heads} == {"new", "other-event", "other-config"}
        long = journal.list_proposal_heads(db, as_of=now, limit=1, offset=0, latest_events=True, direction="long")
        assert len(long) == 1 and long[0].creation_id != "old"
        assert len(journal.list_proposal_heads(db, as_of=now, limit=20, offset=0)) == 4
        assert len(journal.list_versions(db, creation_id="old", as_of=now)) == 1
        # A deleted latest observation cannot resurrect an old trigger.
        journal.delete_proposal(db, creation_id="new", expected_revision_id=heads[0].revision_id, now=now)
        db.commit()
        assert {v.creation_id for v in journal.list_proposal_heads(db, as_of=now, limit=20, offset=0,
            latest_events=True)} == {"other-event", "other-config"}


def test_recovery_requires_changed_dependency_and_stops_after_three_attempts(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    token = {"value": "one"}
    monkeypatch.setattr(program, "_recovery_readiness", lambda *a: token["value"])
    def enqueue(db, **kwargs):
        row = JobRun(job_type=kwargs["job_type"], target=kwargs["target"], status="queued",
            request_json=json.dumps(kwargs["request"]), created_at=DECISION)
        db.add(row); db.commit()
        return row, True
    dispatch = Mock(side_effect=enqueue)
    monkeypatch.setattr(program.jobs, "enqueue_job", dispatch)
    with Session(engine) as db:
        source = observation(db, "source")
        db.commit()
        first = program.enqueue_analysis(db, source.creation_id, source.revision_id)
        assert program.read_analysis(db, source.creation_id)["id"] == first["id"]
        assert dispatch.call_count == 1
        for attempt in range(1, 4):
            row = db.query(JobRun).order_by(JobRun.id.desc()).first()
            row.status = "success"
            row.result_json = json.dumps({"status": "data_blocked", "readiness_token": token["value"]})
            db.commit()
            assert program.enqueue_analysis(db, source.creation_id, source.revision_id)["id"] == row.id
            token["value"] = str(attempt)
            result = program.resume_ready_analyses(db, basis=DECISION.date())
            assert result["inspected"] <= 10
            assert dispatch.call_count == min(attempt + 1, 3)
        assert db.query(JobRun).count() == 3


def test_substantive_rejection_never_retries_even_if_dependency_changes(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    dispatch = Mock(side_effect=AssertionError("No retry of a substantive no-setup result"))
    monkeypatch.setattr(program.jobs, "enqueue_job", dispatch)
    with Session(engine) as db:
        source = observation(db, "source")
        db.add(JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="success",
            request_json='{}', result_json='{"status":"watching"}'))
        db.commit()
        assert program.enqueue_analysis(db, source.creation_id, source.revision_id)["result"]["status"] == "watching"
        dispatch.assert_not_called()


def test_quality_40_window_has_20_and_40_causal_observations_without_forced_exit(engine, monkeypatch):
    from test_research_trade_journal import create, bar
    from test_screening_quality import managed_version
    from app.research.paper_outcome import calculate_paper_outcomes
    from app.research.trade_proposal import MidSwingWindow
    plan = managed_version().strategy
    signal = plan.screening.model_copy(update={"basis_date": DECISION.date(),
        "anchor_start": DECISION.date() - timedelta(days=5), "anchor_end": DECISION.date() - timedelta(days=3)})
    plan = plan.model_copy(update={"screening": signal, "qualification_refs": ("fixture:daily:2330",)})
    from app.research.screening_contract import MultiStrategySettings
    frozen = evidence()
    frozen = frozen.model_copy(update={"items": (frozen.items[0].model_copy(update={"snapshot_json": json.dumps({
        "screening_settings": MultiStrategySettings(quality={}).model_dump(mode="json")})}),)})
    with Session(engine) as db:
        version = create(db, evidence=frozen, strategy=plan, horizon_sessions=40,
            mid_swing=MidSwingWindow(holding_sessions=40, entry_validity_sessions=5))
        db.commit()
    bars = [bar(day) for day in version.planned_trade_dates]
    result = calculate_paper_outcomes(version=version, decision_at=DECISION,
        outcome_as_of=DECISION + timedelta(days=90), bars=bars)
    assert [v["horizon_sessions"] for v in result["outcomes"]] == [20, 40]
    assert all(v["paper"]["state"] == "open_at_observation_limit" for v in result["outcomes"])
    first = calculate_paper_outcomes(version=version, decision_at=DECISION,
        outcome_as_of=DECISION + timedelta(days=90), bars=bars[:20], horizon_sessions=20)
    assert first["outcomes"][0] == result["outcomes"][0]
    from app.research import trade_journal_http_service as http
    from app.research.trade_journal_http_schemas import PaperEvaluationRequest
    monkeypatch.setattr(http, "utc_now", lambda: DECISION + timedelta(days=90))
    bars[0] = bar(version.planned_trade_dates[0], open_price=104, low_price=103, high_price=106, close_price=105)
    with Session(engine) as db:
        response = http.evaluate(db, version.creation_id, PaperEvaluationRequest(decision_at=DECISION,
            outcome_as_of=DECISION + timedelta(days=90), bars=tuple(bars), horizon_sessions=20))
    assert response.status == "insufficient_evidence"
    assert "SCREENING_CURRENT_QUALITY_OUTSIDE_BOUNDS" in response.insufficient_evidence
