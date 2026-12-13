"""Observation qualification, no fabricated trade plan, and explicit legacy retirement."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.jobs import taiwan_historical_input_repair as repair
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.tw_swing_prefilter import observation_preparation_candidate
from app.market.tw_swing_screening import SwingReason
from app.us_market import observation_scoring as scoring
from app.research import observation_screening as observation, trade_journal, trade_journal_http_service as http
from app.research.trade_proposal import ObservationStrategy, ProposalVersion
from app.research.trade_journal_http_schemas import ProposalPromote, PaperEvaluationRequest, ProposalStage
from app.research import research_order_service
from test_research_trade_journal import engine, evidence, DECISION
from test_taiwan_historical_input_repair import sessions, NOW


def point(**changes):
    values = {"close": 110, "ma": {"ma5": 108, "ma20": 100, "ma60": 90},
        "macd": {"histogram": 1}, "rsi": {"rsi14": 60},
        "adx": {"adx14": 30, "plus_di14": 25, "minus_di14": 10}, "mfi": {"mfi14": 65}}
    values.update(changes)
    return values


def evaluate(p=None, policy=None, quality=None):
    return scoring.evaluate_scores({"daily": p or point(), "weekly": p or point()},
        parameters=get_technical_analysis_parameters(persisted_settings={}),
        policy=policy or scoring.USObservationSettings(), quality=quality or {"daily": True, "weekly": True})


def test_qualified_score_needs_no_entry_stop_targets():
    result = evaluate()
    assert result["qualified_directions"] == ["long"] and result["signed_score"] == 100
    assert not {"entry", "stop", "targets", "shares"} & result.keys()


@pytest.mark.parametrize("value", [None, float("nan"), float("inf")])
def test_missing_enabled_factor_never_becomes_zero_or_pass(value):
    result = evaluate(point(macd={"histogram": value}))
    assert not result["decision_usable"] and result["signed_score"] is None
    assert result["qualified_directions"] == []


def test_disabled_factor_can_be_missing_and_settings_revision_changes():
    policy = scoring.USObservationSettings(factors=scoring.FactorWeights(momentum=0))
    assert evaluate(point(macd={}), policy)["qualified_directions"] == ["long"]
    assert policy.revision != scoring.USObservationSettings().revision


def test_quality_gate_survives_high_score():
    assert not evaluate(quality={"daily": True, "weekly": False})["decision_usable"]
    with pytest.raises(ValidationError):
        scoring.USObservationSettings(factors={key: 0 for key in scoring.FactorWeights.model_fields})


@pytest.mark.parametrize("reason", [SwingReason.DAILY_HISTORY_GAP, SwingReason.SNAPSHOT_NOT_COMPUTED])
def test_liquidity_exclusion_precedes_history_and_snapshot_repair(reason):
    row = SimpleNamespace(status="excluded", allowed_directions=("long",), reference_close=10,
        turnover_twd=4999999, receipt_cutoff_verified=True, reason_codes=(reason, SwingReason.LIQUIDITY_BELOW_MINIMUM))
    assert not observation_preparation_candidate(row)
    row.status, row.turnover_twd = "limited", 5000000
    row.reason_codes = (reason,)
    assert observation_preparation_candidate(row)


def create_observation(db):
    from test_multi_strategy_screening import frozen_signal
    return trade_journal.create_observation(db, symbol="2330", evidence=evidence(),
        strategy=ObservationStrategy(direction=1, thesis="Qualified observation", screening=frozen_signal("reversal", 1)), creation_id="observation-test", now=DECISION)


def test_journal_roundtrip_observation_and_no_execution(engine):
    with Session(engine) as db:
        version = create_observation(db)
        db.commit()
        stored = trade_journal.list_versions(db, creation_id=version.creation_id, as_of=DECISION)[0]
        assert stored.contract_version == "research.observation.v1"
        assert stored.initial_risk_amount is None and stored.planned_trade_dates == ()
        read = http._proposal_read(stored, DECISION)
        assert not read.promotion_supported and read.setup_evaluation is None
        assert read.eligibility["trade_structure_status"] == "pending_confirmation"
        db.rollback()
        result = http.promote(db, stored.creation_id, ProposalPromote(expected_revision_id=stored.revision_id, owner_id="fixture"))
        assert result["reason_codes"] == ["OBSERVATION_REQUIRES_SEPARATE_TRADE_PLAN"]
        db.rollback()
        with pytest.raises(http.JournalHttpError, match="observation"):
            http.evaluate(db, stored.creation_id, PaperEvaluationRequest(decision_at=DECISION, outcome_as_of=DECISION))
        db.rollback()
        with pytest.raises(http.JournalHttpError, match="observation"):
            research_order_service.stage(db, stored.creation_id,
                ProposalStage(expected_revision_id=stored.revision_id, client_intent_id="observation-stage"))


def test_observation_cannot_smuggle_a_risk_or_trade_calendar(engine):
    with Session(engine) as db:
        version = create_observation(db)
        for changes in ({"initial_risk_amount": 100}, {"planned_trade_dates": [DECISION.date()]},
                        {"contract_version": "research.trade_proposal.v1"}):
            with pytest.raises(ValidationError):
                ProposalVersion.model_validate({**version.model_dump(), **changes})


def test_retirement_is_exact_idempotent_and_keeps_receipts(sessions):
    original = {"status": "partial", "next_action": "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB",
        "attempts": {"2026-08:daily_backfill": {"count": 1, "receipt": {"raw_result_id": 42}}}}
    with sessions() as db:
        old = JobRun(job_type=repair.JOB_TYPE, target="2330:daily:old", status="success",
            request_json=json.dumps({"dispatch_operation_budget": 2}), result_json=json.dumps(original))
        new = JobRun(job_type=repair.JOB_TYPE, target="2317:daily:new", status="success",
            request_json=json.dumps({"dispatch_operation_budget": 64}), result_json=json.dumps(original))
        db.add_all([old, new]); db.commit()
        assert repair.retire_legacy_history_jobs(db, job_ids=[old.id], now=NOW)["retired_count"] == 1
        assert repair.retire_legacy_history_jobs(db, job_ids=[old.id], now=NOW)["retired_count"] == 0
        db.refresh(old); db.refresh(new)
        retired = json.loads(old.result_json)
        assert retired["attempts"] == original["attempts"]
        assert repair._next_step({"dates": {}}, retired, NOW) is None
        assert json.loads(new.result_json) == original
        with pytest.raises(ValueError, match="LEGACY_TERMINAL"):
            repair.retire_legacy_history_jobs(db, job_ids=[new.id], now=NOW)


def test_retirement_refuses_active_work_atomically(sessions):
    with sessions() as db:
        rows = [JobRun(job_type=repair.JOB_TYPE, target=str(i), status=status,
            request_json='{"dispatch_operation_budget": 1}', result_json='{}')
            for i, status in enumerate(("success", "running"))]
        db.add_all(rows); db.commit()
        with pytest.raises(ValueError, match="LEGACY_TERMINAL"):
            repair.retire_legacy_history_jobs(db, job_ids=[r.id for r in rows], now=NOW)
        assert all(r.result_json == '{}' for r in rows)


def test_retired_job_cannot_deny_or_resume_new_admission_but_attempts_remain(sessions, monkeypatch):
    day = "2026-08-20"
    claim = {"count": 1, "retry_at": NOW.isoformat(), "status": "attempted"}
    original = {"status": "partial", "attempts": {"2026-08:daily_backfill": {
        "count": 1, "date_attempts": {day: claim}}}}
    enqueued = Mock(return_value=(SimpleNamespace(id=9001), True))
    continued = Mock(side_effect=AssertionError("Retired job cannot resume"))
    monkeypatch.setattr(repair.jobs, "enqueue_job", enqueued)
    monkeypatch.setattr(repair.jobs, "continue_job", continued)
    with sessions() as db:
        old = JobRun(job_type=repair.JOB_TYPE, target="2330:daily:old", status="success",
            request_json=json.dumps({"dispatch_operation_budget": 1, "dates": {day: ["daily_backfill"]}}),
            result_json=json.dumps(original))
        db.add(old); db.commit()
        repair.retire_legacy_history_jobs(db, job_ids=[old.id], now=NOW)
        monkeypatch.setattr(repair, "_read_plan", lambda db, request: (
            {"requirement_identity": "replacement"}, {"dates": {day: ["daily_backfill"]}, "decision_usable": False}))
        result = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=NOW.date(),
            input_revision=1, now=NOW, operation_budget=1, repair_scope="mid_swing")
        assert result["status"] == "queued" and result["job_id"] == 9001
        request = enqueued.call_args.kwargs["request"]
        assert request["requirement_identity"] == "replacement"
        assert not request.get("inherited_attempts")
        db.refresh(old)
        assert json.loads(old.result_json)["attempts"] == original["attempts"]
        continued.assert_not_called()


def test_settings_roundtrip_changes_weights_without_losing_disabled_factors(engine):
    from app.db.models import AppSetting
    AppSetting.__table__.create(engine)
    with Session(engine) as db:
        defaults = observation.read_settings(db, market="US")
        changed = scoring.USObservationSettings(minimum_score=65, factors={"trend": 4, "momentum": 0})
        response = observation.update_settings(db, changed, market="US")
        assert response["revision"] != defaults.revision
        assert observation.read_settings(db, market="US").model_dump() == changed.model_dump()
        assert observation.read_settings(db, market="US").factors.momentum == 0
        assert db.query(AppSetting).count() == 1
