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
    return observation.evaluate_scores({"daily": p or point(), "weekly": p or point()},
        parameters=get_technical_analysis_parameters(persisted_settings={}),
        policy=policy or observation.ObservationSettings(), quality=quality or {"daily": True, "weekly": True})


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
    policy = observation.ObservationSettings(factors=observation.FactorWeights(momentum=0))
    assert evaluate(point(macd={}), policy)["qualified_directions"] == ["long"]
    assert policy.revision != observation.ObservationSettings().revision


def test_quality_gate_survives_high_score():
    assert not evaluate(quality={"daily": True, "weekly": False})["decision_usable"]
    with pytest.raises(ValidationError):
        observation.ObservationSettings(factors={key: 0 for key in observation.FactorWeights.model_fields})


@pytest.mark.parametrize("reason", [SwingReason.DAILY_HISTORY_GAP, SwingReason.SNAPSHOT_NOT_COMPUTED])
def test_liquidity_exclusion_precedes_history_and_snapshot_repair(reason):
    row = SimpleNamespace(status="excluded", allowed_directions=("long",), reference_close=10,
        turnover_twd=4999999, receipt_cutoff_verified=True, reason_codes=(reason, SwingReason.LIQUIDITY_BELOW_MINIMUM))
    assert not observation_preparation_candidate(row)
    row.status, row.turnover_twd = "limited", 5000000
    row.reason_codes = (reason,)
    assert observation_preparation_candidate(row)


def create_observation(db):
    return trade_journal.create_observation(db, symbol="2330", evidence=evidence(),
        strategy=ObservationStrategy(direction=1, thesis="Qualified observation"), creation_id="observation-test", now=DECISION)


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


def test_observation_roundtrip_without_any_price_map_table(engine, monkeypatch):
    from app.market import price_map_snapshot_repository as snapshots
    from app.research.paper_outcome import calculate_paper_outcomes
    monkeypatch.setattr(observation, "utc_now", lambda: DECISION)
    policy = observation.ObservationSettings()
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *a: {"2330": 7})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    monkeypatch.setattr(snapshots, "read_price_map_snapshots", Mock(side_effect=AssertionError("No Price Map dependency")))
    score = {**evaluate(), "input_revision": 7, "external_revision": "ext", "technical_parameter_revision": "parameters",
             "stock_name": "台積電"}
    with Session(engine) as db:
        saved = observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=score)
        assert saved["created"] == 1 and saved["data_blocked"] == 0
        version = ProposalVersion.model_validate(saved["candidates"][0]["proposal"]["proposal"])
        assert http._proposal_summary(version, DECISION).stock_name == "台積電"
        snapshot = json.loads(version.evidence.items[0].snapshot_json)
        assert "price_map" not in snapshot and "price_maps" not in snapshot
        assert snapshot["observation"]["signed_score"] == 100
        assert observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION,
                                            assessment=score)["deduplicated"] == 1
        with pytest.raises(ValueError, match="OBSERVATION_HAS_NO_PAPER_TRADE"):
            calculate_paper_outcomes(version=version, decision_at=DECISION, outcome_as_of=DECISION, bars=[])
        with pytest.raises(ValueError, match="OBSERVATION_INPUT_REVISION_CHANGED"):
            observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION,
                                         assessment={**score, "input_revision": 6})


def test_program_analysis_deduplicates_finished_work_and_read_does_not_enqueue(engine, monkeypatch):
    from app.jobs import tw_program_nomination as program
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    dispatch = Mock(side_effect=AssertionError("A read or completed receipt cannot enqueue"))
    monkeypatch.setattr(program.jobs, "enqueue_job", dispatch)
    with Session(engine) as db:
        version = create_observation(db)
        db.commit()
        assert program.read_analysis(db, version.creation_id) is None
        row = JobRun(job_type=program.JOB_TYPE, target=version.creation_id, status="success",
                     request_json='{}', result_json='{"status":"no_setup"}')
        db.add(row); db.commit()
        first = program.enqueue_analysis(db, version.creation_id, version.revision_id)
        assert first["id"] == row.id and first["result"]["status"] == "no_setup"
        assert program.read_analysis(db, version.creation_id)["id"] == row.id
    dispatch.assert_not_called()


@pytest.mark.parametrize("map_ready", [False, True])
def test_program_analysis_reuses_real_structure_owner_and_preserves_observation(engine, monkeypatch, map_ready):
    from app.jobs import tw_program_nomination as program
    from app.research import stock_nomination
    from test_mid_swing import install_nomination
    from test_tw_swing_screening import _evidence, REQUESTED_AT
    install_nomination(monkeypatch, {"2330": _evidence("2330")})
    monkeypatch.setattr(program, "utc_now", lambda: REQUESTED_AT)
    monkeypatch.setattr(program.observation_screening, "evaluate_observation", lambda *a, **kw: evaluate())
    production = Mock(return_value={"published": 2 if map_ready else 0, "pending_timeframes": [] if map_ready else ["weekly"]})
    monkeypatch.setattr(program, "produce_taiwan_price_map_snapshots", production)
    with Session(engine) as db:
        version = create_observation(db); db.commit()
        result = program.analyze(db, {"creation_id": version.creation_id, "evidence_hash": version.evidence_hash})
        assert production.call_args.kwargs["allow_historical_repair"] is False
        assert production.call_args.kwargs["stock_ids"] == ("2330",)
        if not map_ready:
            assert result["status"] == "data_blocked" and not result["proposal_refs"]
        else:
            assert result["status"] == "nominated", result
            created = trade_journal.list_versions(db, creation_id=result["proposal_refs"][0]["creation_id"], as_of=REQUESTED_AT)[-1]
            assert created.workflow_origin == "PROGRAM_NOMINATION" and created.mid_swing is not None
            assert len(created.strategy.targets) == 2 and created.strategy.stop_price > 0
            assert not http._proposal_read(created, REQUESTED_AT).promotion_supported
            db.rollback()
            again = program.analyze(db, {"creation_id": version.creation_id, "evidence_hash": version.evidence_hash})
            assert again["proposal_refs"] == result["proposal_refs"]
        original = trade_journal.list_versions(db, creation_id=version.creation_id, as_of=REQUESTED_AT)[-1]
        assert original == version and original.workflow_origin == "OMI_SCREEN"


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
        result = repair._admit_locked(db, stock_id="2330", basis=NOW.date(), input_revision=1, now=NOW,
            plan={"dates": {day: ["daily_backfill"]}}, gap_id="replacement", prefix="2330:daily:",
            operation_budget=64, repair_scope="mid_swing")
        assert result["status"] == "queued" and result["job_id"] == 9001
        inherited = enqueued.call_args.kwargs["request"]["inherited_attempts"]
        assert inherited["2026-08:daily_backfill"]["date_attempts"][day]["count"] == 1
        continued.assert_not_called()


def test_settings_roundtrip_changes_weights_without_losing_disabled_factors(engine):
    from app.db.models import AppSetting
    AppSetting.__table__.create(engine)
    with Session(engine) as db:
        defaults = observation.read_settings(db)
        changed = observation.ObservationSettings(minimum_score=65, factors={"trend": 4, "momentum": 0})
        response = observation.update_settings(db, changed)
        assert response["revision"] != defaults.revision
        assert observation.read_settings(db).model_dump(exclude={"screening"}) == changed.model_dump()
        assert observation.read_settings(db).screening == defaults.screening
        assert observation.read_settings(db).factors.momentum == 0
        assert db.query(AppSetting).count() == 1
