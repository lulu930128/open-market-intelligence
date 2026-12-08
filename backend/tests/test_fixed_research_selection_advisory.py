"""Fixed research retains cash-market qualification while publishing research geometry."""
import json
from datetime import timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.db.models import FixedResearchResult
from app.jobs import tw_program_nomination as program
from app.market import price_map_snapshot_repository as maps
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.tw_trade_eligibility import EligibilityEvidence
from app.research import fixed_postclose, observation_screening as obs, stock_nomination, trade_journal
from app.research.screening_contract import DIRECTION_POLICY, ScreeningSignal, SHORT_PRICE_ADVISORY
from app.research.trade_proposal import EvidenceItem, ObservationStrategy, ProposalEvidence, canonical_json
from test_research_trade_journal import engine
from test_fixed_postclose import factory
from test_tw_swing_screening import CUTOFF, REQUESTED_AT, _evidence


def _seed_short(engine, monkeypatch, scope, missing_target=False, *, retest=False):
    FixedResearchResult.__table__.create(engine)
    policy = obs.TaiwanObservationSettings()
    close = 198 if retest else 240
    item = _evidence("8046", falling=True, last_close=close)
    zones = [{"zone_id": name, "side": "downside", "geometry_status": "ready", "timeframes": ["daily"],
              "lower_bound": low, "upper_bound": low + 1, "scanner_eligible": True, "evidence_ids": [name]}
             for name, low in [("first", close-10), ("second", close-20)]]
    if missing_target:
        zones.pop()
    item.price_map.payload.update(zones=zones, levels=[{"evidence_id": z["zone_id"], "timeframe": "daily",
        "evidence_state": "derived", "source_type": "support_resistance"} for z in zones])
    signal = ScreeningSignal(policy=DIRECTION_POLICY, family="volume", direction=-1, event_id="vol",
        state="triggered", plan_ready=True, label="volume", settings_revision=policy.screening.revision,
        basis_date=CUTOFF, anchor_start=CUTOFF, anchor_end=CUTOFF, rank_value=1,
        metrics={"atr": 2, "high": close+2, "low": close-2, "breakout_level": 201 if retest else close,
                 "entry_mode": "retest" if retest else "continuation"},
        reason_codes=(), counter_evidence=())
    frozen = {"settings": policy.model_dump(mode="json"), "settings_revision": policy.revision,
        "input_revision": 1, "external_revision": "revision", "dependency_fingerprint": "original",
        "technical_parameter_revision": get_technical_analysis_parameters().revision,
        "research_evaluation_context": {"selection_scope": scope, "mode": "current_basis"}}
    evidence = ProposalEvidence(as_of_trade_date=CUTOFF, cutoff=REQUESTED_AT, price_basis="completed_reference_adjusted",
        items=(EvidenceItem(source_ref="research.stock_nomination.v1", source_available_at=REQUESTED_AT,
            received_at=REQUESTED_AT, data_revision="observation", snapshot_json=canonical_json({"observation":frozen})),))
    monkeypatch.setattr(program, "utc_now", lambda: REQUESTED_AT)
    monkeypatch.setattr(stock_nomination, "utc_now", lambda: REQUESTED_AT)
    monkeypatch.setattr(program, "produce_taiwan_price_map_snapshots", lambda **kw: {})
    monkeypatch.setattr(obs, "_evaluate_screening", lambda *a, **kw: {**frozen, "decision_usable": True})
    monkeypatch.setattr(maps, "read_input_revisions", lambda db, ids: {"8046": 1})
    monkeypatch.setattr(maps, "read_price_map_external_revision", lambda: "revision")
    monkeypatch.setattr(stock_nomination, "read_tw_swing_evidence", lambda *a, **kw: (item,))
    monkeypatch.setattr(stock_nomination, "read_tw_trade_eligibility_evidence", lambda *a, **kw: EligibilityEvidence(stock_id="8046", market="TWSE"))
    with Session(engine) as db:
        source = trade_journal.create_observation(db, symbol="8046", evidence=evidence, now=REQUESTED_AT,
            creation_id="observation", strategy=ObservationStrategy(version="tw.research.observation.v2",
                direction=-1, screening=signal, thesis="volume"))
        db.commit()
        return source, policy


@pytest.mark.parametrize("scope,missing_target", [("fixed_postclose", False), ("general", False), ("fixed_postclose", True)])
def test_high_priced_short_from_frozen_program_to_journal(engine, monkeypatch, scope, missing_target):
    source, _ = _seed_short(engine, monkeypatch, scope, missing_target)
    with Session(engine) as db:
        result = program.analyze(db, {"creation_id": "observation", "evidence_hash": source.evidence_hash})
        if scope == "general" or missing_target:
            assert result["status"] == "watching" and result["proposal_refs"] == []
            expected = "SHORT_PRICE_CAP" if scope == "general" else "SCREENING_TWO_STRUCTURAL_TARGETS_MISSING"
            assert expected in result["reason_codes"]
            return
        assert result["status"] == "nominated", result["reason_codes"]
        assert result["research_warnings"] == [SHORT_PRICE_ADVISORY]
        ref, = result["proposal_refs"]
        version, = trade_journal.list_versions(db, creation_id=ref["creation_id"], as_of=REQUESTED_AT)
        snapshot = json.loads(version.evidence.items[0].snapshot_json)
        assert version.strategy.direction == -1 and len(version.strategy.targets) == 2
        assert snapshot["research_warnings"] == [SHORT_PRICE_ADVISORY]
        assert snapshot["eligibility"]["research_eligible"] is False
        assert snapshot["eligibility"]["broker_execution_eligible"] is False
        assert "SHORT_REFERENCE_PRICE_CAP" in [r["code"] for r in snapshot["eligibility"]["ineligibility_reason"]]
        assert not result["execution_ready"]


@pytest.mark.parametrize("attachment,missing_target", [
    ("finished", False), ("running", False), ("legacy", False), ("finished", True)])
def test_fixed_persistence_admits_general_first_observation_once(engine, monkeypatch, attachment, missing_target):
    from sqlalchemy.orm import sessionmaker
    from app.db.models import FixedResearchSession, JobRun
    from app.jobs import tw_fixed_research as fixed

    source, policy = _seed_short(engine, monkeypatch, "general", missing_target)
    sessions = sessionmaker(engine)
    for model in (FixedResearchSession, JobRun):
        model.__table__.create(engine)
    key = (CUTOFF, "8046")
    ref = {"creation_id": source.creation_id, "revision_id": source.revision_id, "evidence_hash": source.evidence_hash,
           "plan_ready": True, "plan_status": "AWAITING_ANALYSIS", "reason_codes": ["SHORT_PRICE_CAP"]}
    with sessions.begin() as db:
        db.add(FixedResearchSession(basis=CUTOFF, policy_revision=policy.revision, policy_json=policy.model_dump_json(),
                                   roster_revision="fixture", enabled_json='["8046"]'))
        db.flush()
        db.add(FixedResearchResult(basis=CUTOFF, stock_id="8046", position=0, status="PENDING"))
    submitted = []
    monkeypatch.setattr(program.jobs, "SessionLocal", sessions)
    monkeypatch.setattr(program.jobs, "_submit_requested_task", lambda fn, jid, args, _: submitted.append((fn,jid,args)))
    monkeypatch.setattr(program, "_recovery_readiness", lambda *a: "unchanged")
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *a: None)
    monkeypatch.setattr(fixed, "latest_completed_taiwan_session_date", lambda now: CUTOFF)
    monkeypatch.setattr(obs, "read_settings", lambda db: policy)
    monkeypatch.setattr(fixed_postclose, "evaluate", lambda *a, **kw: {"status":"OBSERVED", "reason_codes": [],
                       "cutoff":REQUESTED_AT.isoformat(), "observations":[dict(ref)]})
    def evaluate_fixed():
        receipt = fixed.evaluate_obligation(factory=sessions, key=key, scheduled=True, force=False, clock=lambda: REQUESTED_AT,
                                            source_versions=lambda day, ids: {"8046":"same"})
        assert receipt["status"] == "WAIT_ANALYSIS", receipt
    def run_next():
        fn, jid, args = submitted.pop(0)
        fn(jid, *args)
        return jid

    with sessions() as db:
        first = program.enqueue_analysis(db, source.creation_id, source.revision_id)["id"]
    if attachment == "running":
        # The general worker already computed its limits when fixed research joined the running job.
        analyze = program.analyze
        def finish_general(db, binding):
            result = analyze(db, binding)
            assert result["status"] == "watching"
            with monkeypatch.context() as restore:
                restore.setattr(program, "analyze", analyze)
                evaluate_fixed()
            return result
        monkeypatch.setattr(program, "analyze", finish_general)
    assert run_next() == first
    with sessions() as db:
        prior = program.analysis_outcome(db, source.creation_id)
        assert prior["job_status"] == "success" and prior["reason_codes"] == ["SHORT_PRICE_CAP"], prior
        if attachment != "running":
            assert program.enqueue_analysis(db, source.creation_id, source.revision_id)["id"] == first
    naive = REQUESTED_AT.astimezone(timezone.utc).replace(tzinfo=None)
    if attachment == "running":
        monkeypatch.setattr(program, "analyze", analyze)
        assert not submitted
        assert fixed._settle_analysis(sessions, key, naive)["status"] == "WAIT_ANALYSIS"
    elif attachment == "legacy":
        # The prior release marked the shared soft-only result NO_SETUP, without an evidence hash in its references.
        prior_summary = json.dumps({"institutional_context":{"status":"qualified"}, "legacy_plan_review":False,
            "quarter_receipt_checked":True, "reason_codes":["NO_QUALIFIED_TRADE_SETUP","SHORT_PRICE_CAP"]})
        original = dict(ref, job_id=first)
        original.pop("evidence_hash")
        with sessions.begin() as db:
            row = db.get(FixedResearchResult, key)
            row.status, row.summary_json = "NO_SETUP", prior_summary
            row.result_json = canonical_json({"status":"NO_SETUP", "reason_codes":[], "observations":[original]})
        monkeypatch.setattr(fixed, "_context_currently_enabled", lambda *a: True)
        monkeypatch.setattr(fixed, "dispatch_one", lambda *a, **kw: fixed._settle_analysis(sessions,key,naive))
        assert fixed._resume_finished_row(sessions, (*key,"NO_SETUP",prior_summary), REQUESTED_AT,None,True)
    else:
        evaluate_fixed()
    assert len(submitted) == 1
    with sessions() as db:
        row = db.get(FixedResearchResult, key)
        assert json.loads(row.summary_json)["fixed_plan_bindings"] == {source.creation_id:source.evidence_hash}
        job = db.get(JobRun, submitted[0][1])
        assert job.target == source.creation_id and json.loads(job.request_json)["fixed_selection_reassessment"] == source.evidence_hash
        assert not stock_nomination.fixed_plan_attached(db, basis=CUTOFF, stock_id="2330",
                                                       creation_id=source.creation_id, evidence_hash=source.evidence_hash)
        assert not stock_nomination.fixed_plan_attached(db, basis=CUTOFF, stock_id="8046",
                                                       creation_id=source.creation_id, evidence_hash="other")
    second = run_next()
    assert fixed._settle_analysis(sessions, key, naive)["status"] == ("NO_SETUP" if missing_target else "SETUP")
    with sessions() as db:
        result = program.analysis_outcome(db, source.creation_id)
        if missing_target:
            assert result["status"] == "watching" and "SCREENING_TWO_STRUCTURAL_TARGETS_MISSING" in result["reason_codes"]
            assert not result["proposal_refs"]
        else:
            assert result["status"] == "nominated" and result["research_warnings"] == [SHORT_PRICE_ADVISORY]
            assert len(result["proposal_refs"]) == 1
        assert program.enqueue_analysis(db, source.creation_id, source.revision_id)["id"] == second
        assert db.query(JobRun).count() == 2 and not submitted


def test_current_comparable_quarter_keeps_real_receipt_without_inventing_release(factory):
    from app.db.models import FinancialMetricQuarterly, MonthlyRevenue, RawFetchResult
    with factory.begin() as db:
        for quarter, received in [(1, REQUESTED_AT-timedelta(days=90)), (2, REQUESTED_AT-timedelta(days=5)),
                                  (3, REQUESTED_AT+timedelta(days=1))]:
            db.add(RawFetchResult(id=quarter, source_id=1, fetched_at=received.astimezone(timezone.utc)))
            db.flush()
            db.add(FinancialMetricQuarterly(source_id=1, raw_result_id=quarter, stock_id="8046",
                period=f"2026Q{quarter}", fiscal_year=2026, quarter=quarter, eps=0, roe=0, roa=0))
        db.add(MonthlyRevenue(source_id=1, raw_result_id=2, stock_id="8046", report_date=CUTOFF,
            period=CUTOFF.replace(day=1), monthly_revenue=1200, year_over_year_pct=3))
    with factory() as db:
        result = fixed_postclose._fundamentals(db, "8046", CUTOFF, REQUESTED_AT)
        assert result["monthly_revenue"]["status"] == "available"
        quarter = result["quarterly_financials"]
        quality = quarter["quality"]
        assert "monthly_revenue_missing" not in quality["issues"] and quality["issues"]
        assert "continuity" not in quality and "revenue_continuity" not in quality
        assert quality["freshness"] == "unknown" and quality["decision_usable"] is False
        assert quarter["mode"] == "current_comparable" and quarter["raw_result_id"] == 2
        assert quarter["received_at"] == REQUESTED_AT-timedelta(days=5)
        assert quarter["released_at"] is None and quarter["decision_usable"] is False
        assert quarter["eps"] == 0 and "PUBLICATION_DATE_UNKNOWN" in quarter["reason_codes"]
        assert quarter["status"] == "available_with_legacy_semantics"
        assert quarter["months_covered"] == 6 and quarter["period_scope"] and quarter["eps_semantics"]
        assert quarter["normalized_status"] == quarter["valuation_status"] == "blocked"


def test_bound_parent_reuses_general_successor_then_settles_its_upgraded_job(engine, monkeypatch):
    from sqlalchemy.orm import sessionmaker
    from app.db.models import JobRun, FixedResearchSession
    from app.jobs import tw_fixed_research as fixed
    source, policy = _seed_short(engine, monkeypatch, "general")
    sessions = sessionmaker(engine)
    JobRun.__table__.create(engine)
    FixedResearchSession.__table__.create(engine)
    monkeypatch.setattr(obs, "utc_now", lambda: REQUESTED_AT)
    monkeypatch.setattr(obs, "read_settings", lambda db: policy)
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *a: None)
    monkeypatch.setattr(program, "_recovery_readiness", lambda *a: "same")
    submitted = []
    monkeypatch.setattr(program.jobs, "SessionLocal", sessions)
    monkeypatch.setattr(program.jobs, "_submit_requested_task", lambda fn,jid,args,_: submitted.append((fn,jid,args)))
    latest = {**json.loads(source.evidence.items[0].snapshot_json)["observation"], "decision_usable":True,
              "policy":DIRECTION_POLICY, "dependency_fingerprint":"new", "signals":[source.strategy.screening.model_dump(mode="json")]}
    evaluated_modes = []
    def evaluate(*args, **kw):
        evaluated_modes.append((kw.get("inputs_only", False), kw["research_mode"]))
        return dict(latest, map_read_mode=kw["research_mode"])
    monkeypatch.setattr(obs, "_evaluate_screening", evaluate)
    with sessions() as db:
        saved = obs.save_observation(db, stock_id="8046", basis=CUTOFF, cutoff=REQUESTED_AT, assessment=latest)
        child = saved["candidates"][0]["proposal"]["proposal"]
        child_job = program.enqueue_analysis(db, child["creation_id"], child["revision_id"])["id"]
    fn, jid, args = submitted.pop()
    fn(jid,*args)
    key = (CUTOFF,"8046")
    ref = {"creation_id":source.creation_id, "revision_id":source.revision_id, "evidence_hash":source.evidence_hash,
           "plan_ready":True, "plan_status":"AWAITING_ANALYSIS"}
    with sessions.begin() as db:
        assert program.analysis_outcome(db,child["creation_id"])["reason_codes"] == ["SHORT_PRICE_CAP"]
        db.add(FixedResearchSession(basis=CUTOFF, policy_revision=policy.revision, policy_json=policy.model_dump_json(),
                                   roster_revision="fixture", enabled_json='["8046"]'))
        db.flush()
        db.add(FixedResearchResult(basis=CUTOFF,stock_id="8046",position=0,status="WAIT_ANALYSIS",
            summary_json=canonical_json({"fixed_plan_bindings":{source.creation_id:source.evidence_hash}}),
            result_json=canonical_json({"reason_codes":[], "observations":[ref]})))
    fixed._handoff_analysis(sessions,key)
    parent_worker, parent_job, args = submitted.pop()
    parent_worker(parent_job,*args)
    assert (False, "historical_reconstruction") in evaluated_modes
    assert (False, "current_basis") not in evaluated_modes
    with sessions() as db:
        parent = program.analysis_outcome(db, source.creation_id)
        assert parent["status"] == "superseded", parent
        assert parent["successor_refs"] == [{k:child[k] for k in ("creation_id","revision_id")}]
        assert stock_nomination.fixed_plan_attached(db,basis=CUTOFF,stock_id="8046",
            creation_id=child["creation_id"],evidence_hash=child["evidence_hash"])
        versions = trade_journal.list_versions(db,creation_id=child["creation_id"],as_of=REQUESTED_AT)
        assert len(versions) == 1
        assert json.loads(versions[0].evidence.items[0].snapshot_json)["observation"]["research_evaluation_context"]["selection_scope"] == "general"
    child_worker, upgraded_job, args = submitted.pop()
    assert upgraded_job != child_job
    child_worker(upgraded_job,*args)
    assert fixed._settle_analysis(sessions,key,REQUESTED_AT.astimezone(timezone.utc).replace(tzinfo=None))["status"] == "SETUP"
    with sessions() as db:
        assert program.enqueue_analysis(db,child["creation_id"],child["revision_id"])["id"] == upgraded_job
        assert db.query(JobRun).count() == 3 and submitted == []


def test_historical_dedup_retains_warning_for_entry_above_cap_with_close_below(engine, monkeypatch):
    source, _ = _seed_short(engine, monkeypatch, "fixed_postclose", retest=True)
    replay_at = REQUESTED_AT + timedelta(days=40)
    item, = stock_nomination.read_tw_swing_evidence(None)
    historical_map = item.price_map.model_copy(update={"published_at":None, "knowledge_cutoff":REQUESTED_AT,
                                                      "computed_at":replay_at})
    monkeypatch.setattr(program,"_research_cutoff",lambda *a,**kw:(REQUESTED_AT,"historical_reconstruction"))
    monkeypatch.setattr(program,"reconstruct_tw_price_map",lambda *a,**kw:historical_map)
    monkeypatch.setattr(program,"utc_now",lambda:replay_at)
    monkeypatch.setattr(stock_nomination,"utc_now",lambda:replay_at)
    binding = {"creation_id":source.creation_id,"evidence_hash":source.evidence_hash}
    with Session(engine) as db:
        first = program.analyze(db,binding)
        assert first["status"] == "historical_research", first["reason_codes"]
        assert first["research_warnings"] == [SHORT_PRICE_ADVISORY]
        ref, = first["historical_refs"]
        version, = trade_journal.list_versions(db,creation_id=ref["creation_id"],as_of=replay_at)
        frozen = json.loads(version.evidence.items[0].snapshot_json)
        assert float(item.bars.bars[-1].close_price) == 198 and frozen["screening_setup"]["prices"][0] == 201
        db.rollback()
        again = program.analyze(db,binding)
        assert again["historical_refs"] == [ref] and again["research_warnings"] == first["research_warnings"]


@pytest.mark.parametrize("current_matches", [True, False])
def test_persisted_mode_cycle_recovers_original_program_and_preserves_journal(engine, monkeypatch, current_matches):
    from sqlalchemy.orm import sessionmaker
    from app.db.models import JobRun

    parent, policy = _seed_short(engine, monkeypatch, "fixed_postclose")
    JobRun.__table__.create(engine)
    sessions = sessionmaker(engine)
    submitted = []
    monkeypatch.setattr(program.jobs, "SessionLocal", sessions)
    monkeypatch.setattr(program.jobs, "_submit_requested_task", lambda fn, jid, args, _: submitted.append((fn, jid, args)))
    parent_binding = {"creation_id": parent.creation_id, "evidence_hash": parent.evidence_hash}
    original = json.loads(parent.evidence.items[0].snapshot_json)["observation"]
    wrong = {**original, "map_read_mode":"current_basis", "dependency_fingerprint":"stale-publication",
        "research_evaluation_context":{"mode":"historical_reconstruction", "supersedes_observation":parent_binding}}
    evidence = parent.evidence.model_copy(update={"items":(parent.evidence.items[0].model_copy(update={
        "snapshot_json":canonical_json({"observation":wrong})}),)})
    with sessions.begin() as db:
        child = trade_journal.create_observation(db, symbol=parent.symbol, evidence=evidence, now=REQUESTED_AT,
            creation_id="legacy-successor", strategy=parent.strategy)
        def ref(source):
            return {"creation_id":source.creation_id, "revision_id":source.revision_id}
        for jid, source, next_id, successor in [(101,parent,102,child),(102,child,101,parent)]:
            db.add(JobRun(id=jid, job_type=program.JOB_TYPE, target=source.creation_id, status="success",
                request_json=canonical_json({**ref(source), "evidence_hash":source.evidence_hash}),
                result_json=canonical_json({"status":"superseded", "successor_refs":[ref(successor)], "analysis_jobs":[next_id]})))
    with sessions() as db:
        assert program.recover_superseded_analysis(db, child.creation_id, 102) is None
        resumed = program.recover_superseded_analysis(db, parent.creation_id, 101)
        assert resumed["id"] > 102
        assert program.recover_superseded_analysis(db, parent.creation_id, 101) is None
    fn, jid, args = submitted.pop()
    if not current_matches:
        item, = stock_nomination.read_tw_swing_evidence(None)
        historical_map = item.price_map.model_copy(update={"published_at":None, "knowledge_cutoff":REQUESTED_AT,
                                                          "computed_at":REQUESTED_AT})
        monkeypatch.setattr(program, "reconstruct_tw_price_map", lambda *a: historical_map)
        def evaluate(*args, research_mode, **kwargs):
            fingerprint = original["dependency_fingerprint"] if research_mode == "historical_reconstruction" else "changed"
            return {**original, "dependency_fingerprint":fingerprint, "decision_usable":True}
        monkeypatch.setattr(obs, "_evaluate_screening", evaluate)
    fn(jid, *args)
    with sessions() as db:
        receipt = program.analysis_outcome(db, parent.creation_id)
        assert receipt["status"] == "nominated" and receipt["research_warnings"] == [SHORT_PRICE_ADVISORY]
        assert len(receipt["proposal_refs"]) == 1 and submitted == []
        assert json.loads(db.get(JobRun, jid).request_json)["recovery_of_job_id"] == 101
        for source, old_id in [(parent,101),(child,102)]:
            assert json.loads(db.get(JobRun, old_id).result_json)["status"] == "superseded"
            head, = trade_journal.list_versions(db, creation_id=source.creation_id, as_of=REQUESTED_AT)
            assert head.revision_id == source.revision_id and head.evidence_hash == source.evidence_hash
