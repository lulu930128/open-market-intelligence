"""A verified sibling keeps its original non-plan receipt and gets the fixed job's priority."""

import json
from datetime import timedelta, timezone

import pytest
from sqlalchemy.orm import sessionmaker

from app.db.models import FixedResearchResult, FixedResearchSession, JobRun
from app.jobs import resumption, tw_fixed_research as fixed, tw_program_nomination as program
from app.research import observation_screening as obs, stock_nomination, trade_journal
from app.research.screening_contract import DIRECTION_POLICY
from app.research.trade_proposal import canonical_json
from test_fixed_research_selection_advisory import _seed_short
from test_research_trade_journal import engine
from test_tw_swing_screening import CUTOFF, REQUESTED_AT


def test_restart_between_siblings_keeps_accepted_receipts(monkeypatch):
    from sqlalchemy.orm import Session
    from app.jobs.cooperative import JobPaused, JobStopToken, current_job_stop

    refs = [{"creation_id": name, "revision_id": name + "-v1"} for name in ("a", "b")]
    state = {"successor_refs": refs, "analysis_jobs": [], "blocked": {}, "missing": []}
    result = {"input_repair": {"requested_at": REQUESTED_AT}}
    args = ({"creation_id": "parent", "evidence_hash": "immutable"},)
    token = JobStopToken(task_identity=(program.__name__, "run_analysis"), job_id=10, task_args=args)
    calls = []

    def submit(db, creation, revision):
        calls.append(creation)
        if len(calls) == 2:
            token.requested.set()
            raise program.jobs.JobAdmissionClosed("fixture")
        return {"id": 10 + len(calls)}

    db = Session()
    db.begin()
    monkeypatch.setattr(program, "enqueue_analysis", submit)
    handle = current_job_stop.set(token)
    try:
        with pytest.raises(JobPaused) as paused:
            program._handoff_successors(db, result, state)
        assert not db.in_transaction()
        saved = json.loads(json.dumps(paused.value.checkpoint))
        descriptor = dict(resumption.describe(program.run_analysis, args, "research"),
                          checkpoint=saved, previous_result=None, previous_status="running")
        resumption.validate(descriptor)
        token.requested.clear()
        resumed = program._handoff_successors(db, result, saved["state"])
        assert resumed["analysis_jobs"] == [11, 13]
        assert calls == ["a", "b", "b"]
    finally:
        current_job_stop.reset(handle)
        db.close()


@pytest.mark.parametrize("state", ["waiting", "blocked", "lost_ack", "unrelated_mode"])
def test_fixed_cycle_resumes_exact_program_receipt_and_exposes_leaf(engine, monkeypatch, tmp_path, state):
    from app.db.models import AppSetting
    from app.research import fixed_roster
    from app.research.screening_contract import SHORT_PRICE_ADVISORY
    from app.settings.store import save_setting_payload

    parent, policy = _seed_short(engine, monkeypatch, "fixed_postclose")
    for model in (FixedResearchSession, JobRun, AppSetting):
        model.__table__.create(engine)
    sessions = sessionmaker(engine)
    monkeypatch.setattr(program.jobs, "SessionLocal", sessions)
    submitted = []
    monkeypatch.setattr(
        program.jobs, "_submit_requested_task", lambda fn, jid, args, _: submitted.append((fn, jid, args))
    )
    original = json.loads(parent.evidence.items[0].snapshot_json)["observation"]
    parent_binding = {"creation_id": parent.creation_id, "evidence_hash": parent.evidence_hash}
    successor_snapshot = {
        **original,
        "map_read_mode": "current_basis",
        "dependency_fingerprint": "old-map",
        "research_evaluation_context": {
            "mode": "current_basis" if state == "unrelated_mode" else "historical_reconstruction",
            "supersedes_observation": parent_binding,
        },
    }
    evidence = parent.evidence.model_copy(
        update={
            "items": (
                parent.evidence.items[0].model_copy(
                    update={"snapshot_json": canonical_json({"observation": successor_snapshot})}
                ),
            )
        }
    )
    day, symbol = CUTOFF, parent.symbol
    roster = fixed_roster.Roster(stocks=(fixed_roster.FixedStock(stock_id=symbol),))
    with sessions() as db:
        save_setting_payload(
            db, fixed_roster.KEY, {"changes": [{"day": str(day), "roster": roster.model_dump(mode="json")}]}
        )
    with sessions.begin() as db:
        child = trade_journal.create_observation(
            db,
            symbol=symbol,
            creation_id="cycle-child",
            evidence=evidence,
            now=REQUESTED_AT,
            strategy=parent.strategy,
        )

        def ref(source):
            return {"creation_id": source.creation_id, "revision_id": source.revision_id}

        for jid, source, next_id, successor in [(101, parent, 102, child), (102, child, 101, parent)]:
            db.add(
                JobRun(
                    id=jid,
                    job_type=program.JOB_TYPE,
                    target=source.creation_id,
                    status="success",
                    request_json=canonical_json({**ref(source), "evidence_hash": source.evidence_hash}),
                    result_json=canonical_json(
                        {"status": "superseded", "successor_refs": [ref(successor)], "analysis_jobs": [next_id]}
                    ),
                )
            )
        fixed._ensure_day(db, day, roster, policy, REQUESTED_AT)
        db.flush()
        row = db.get(FixedResearchResult, (day, symbol))
        row.status = "WAIT_ANALYSIS" if state == "waiting" else "DATA_BLOCKED"
        reasons = [] if state == "waiting" else ["PROGRAM_ANALYSIS_BLOCKED", "SCREENING_SUCCESSOR_CYCLE"]
        row.summary_json = canonical_json(
            {
                "fixed_plan_bindings": {
                    parent.creation_id: parent.evidence_hash,
                    child.creation_id: child.evidence_hash,
                },
                "reason_codes": reasons,
                "input_token": "unchanged",
                "repair_contract": fixed.REPAIR_CONTRACT,
            }
        )
        row.result_json = canonical_json(
            {
                "status": row.status,
                "reason_codes": reasons,
                "observations": [
                    {
                        **ref(parent),
                        "evidence_hash": parent.evidence_hash,
                        "plan_ready": True,
                        "plan_status": "AWAITING_ANALYSIS",
                        "job_id": 101,
                        "research_warnings": [SHORT_PRICE_ADVISORY],
                    }
                ],
            }
        )
        db.add(
            JobRun(
                id=103,
                job_type=fixed.JOB_TYPE,
                status="success",
                target=f"{day}:{symbol}",
                request_json=canonical_json({"basis": str(day), "symbol": symbol, "scheduled": True}),
                result_json="{}",
            )
        )
    monkeypatch.setattr(fixed, "_dispatch_monthly_reports", lambda *a: 0)
    monkeypatch.setattr(fixed, "_resume_finished", lambda *a, **kw: 0)

    def dispatch():
        return fixed.dispatch_day(
            factory=sessions,
            basis=day,
            now=REQUESTED_AT,
            directory=tmp_path,
            scheduled=True,
            write_checkpoint=lambda path, value: path.write_text(canonical_json(value)),
            source_versions=lambda basis, ids, **kw: dict.fromkeys(ids, "unchanged"),
        )

    naive = REQUESTED_AT.astimezone(timezone.utc).replace(tzinfo=None)
    if state == "lost_ack":
        with sessions() as db:
            assert program.recover_superseded_analysis(db, parent.creation_id, 101)["id"] > 103
    if state == "waiting":
        assert fixed._settle_analysis(sessions, (day, symbol), naive)["status"] == "WAIT_ANALYSIS"
    else:
        assert dispatch()["dispatched"] == int(state != "unrelated_mode")
    if state == "unrelated_mode":
        assert dispatch()["dispatched"] == 0 and not submitted
        with sessions() as db:
            row = db.get(FixedResearchResult, (day, symbol))
            assert row.status == "DATA_BLOCKED" and json.loads(row.summary_json)["cycle_probe"]
        return
    if state != "waiting":
        fixed_tasks = [(fn, jid) for fn, jid, args in submitted if fn == fixed.run_research]
        assert fixed_tasks == [(fixed.run_research, 103)]
    jobs = [(fn, jid, args) for fn, jid, args in submitted if fn == program.run_analysis]
    assert len(jobs) == 1
    fn, jid, args = jobs[0]
    fn(jid, *args)
    assert fixed._settle_analysis(sessions, (day, symbol), naive)["status"] == "SETUP"
    with sessions() as db:
        row = db.get(FixedResearchResult, (day, symbol))
        report = json.loads(row.result_json)
        (leaf,) = report["program_leaf_outcomes"]
        assert leaf["creation_id"] == parent.creation_id and leaf["id"] == jid
        assert leaf["status"] == "nominated" and leaf["proposal_refs"]
        assert leaf["research_warnings"] == report["research_warnings"] == [SHORT_PRICE_ADVISORY]
        assert "SCREENING_SUCCESSOR_CYCLE" not in report["reason_codes"]
        assert report["observations"][0]["job_id"] == jid
        assert json.loads(db.get(JobRun, 101).result_json)["status"] == "superseded"


@pytest.mark.parametrize(
    "mismatch",
    [None, "folder_move", "receipt_job", "child_revision", "child_evidence", "wrong_stock", "wrong_basis",
     "restart_before_save", "restart_after_save"],
)
def test_nonplan_successor_waits_for_its_real_worker_without_plan_scope(engine, monkeypatch, mismatch):
    source, policy = _seed_short(engine, monkeypatch, "general")
    sessions = sessionmaker(engine)
    JobRun.__table__.create(engine)
    FixedResearchSession.__table__.create(engine)
    service = program.jobs
    monkeypatch.setattr(service, "SessionLocal", sessions)
    monkeypatch.setattr(obs, "utc_now", lambda: REQUESTED_AT)
    monkeypatch.setattr(obs, "read_settings", lambda db: policy)
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *a: None)
    monkeypatch.setattr(program, "_recovery_readiness", lambda *a: "same")
    signal = source.strategy.screening.model_copy(
        update={"plan_ready": False, "state": "watching", "reason_codes": ("WATCHING",)}
    )
    latest = {
        **json.loads(source.evidence.items[0].snapshot_json)["observation"],
        "policy": DIRECTION_POLICY,
        "decision_usable": True,
        "dependency_fingerprint": "changed",
        "signals": [signal.model_dump(mode="json")],
    }
    monkeypatch.setattr(
        obs, "_evaluate_screening", lambda *a, **kw: dict(latest, map_read_mode=kw["research_mode"])
    )
    submitted = []
    monkeypatch.setattr(
        service, "_submit_requested_task", lambda fn, jid, args, _: submitted.append((fn, jid, args))
    )
    key = CUTOFF, "8046"
    with sessions.begin() as db:
        db.add(
            FixedResearchSession(
                basis=CUTOFF,
                policy_revision=policy.revision,
                policy_json=policy.model_dump_json(),
                roster_revision="fixture",
                enabled_json='["8046"]',
            )
        )
        db.flush()
        ref = {
            "creation_id": source.creation_id,
            "revision_id": source.revision_id,
            "evidence_hash": source.evidence_hash,
            "plan_ready": True,
            "plan_status": "AWAITING_ANALYSIS",
        }
        db.add(
            FixedResearchResult(
                basis=CUTOFF,
                stock_id="8046",
                position=0,
                status="WAIT_ANALYSIS",
                summary_json=canonical_json(
                    {"fixed_plan_bindings": {source.creation_id: source.evidence_hash}}
                ),
                result_json=canonical_json({"reason_codes": [], "observations": [ref]}),
            )
        )
    fixed._handoff_analysis(sessions, key)
    parent_worker, parent_id, parent_args = submitted.pop()
    if mismatch in ("restart_before_save", "restart_after_save"):
        from app.jobs.cooperative import JobPaused, JobStopToken, current_job_stop

        monkeypatch.setattr(service, "_paused_tasks", {})
        stop = JobStopToken(task_identity=(parent_worker.__module__, parent_worker.__name__),
                            job_id=parent_id, task_args=parent_args)
        def closed(*args, **kwargs):
            stop.requested.set()
            raise service.JobAdmissionClosed("fixture")

        handle = current_job_stop.set(stop)
        try:
            if mismatch == "restart_before_save":
                stop.requested.set()
            with monkeypatch.context() as local:
                local.setattr(program, "enqueue_analysis", closed)
                with pytest.raises(JobPaused) as paused_job:
                    parent_worker(parent_id, *parent_args)
            checkpoint = paused_job.value.checkpoint
            assert (checkpoint["state"] is None) == (mismatch == "restart_before_save")
            assert not submitted
            service._persist_job_pause(parent_id, parent_worker, parent_args, "research", checkpoint)
            descriptor = service._paused_tasks.pop(parent_id)
            with pytest.raises(ValueError, match="CHECKPOINT_UNSUPPORTED"):
                resumption.validate({**descriptor, "checkpoint": {**checkpoint, "binding": "different"}})
            stop.requested.clear()
            stop.resume_checkpoint = service._restore_paused_job(parent_id, parent_worker, parent_args, "research")
            if mismatch == "restart_after_save":
                monkeypatch.setattr(obs, "save_observation", lambda *a, **kw: pytest.fail("duplicate publication"))
            parent_worker(parent_id, *parent_args)
            assert len(submitted) == 1
        finally:
            current_job_stop.reset(handle)
        mismatch = None
    else:
        parent_worker(parent_id, *parent_args)
    child_worker, child_job, child_args = submitted.pop()
    (binding,) = child_args
    child = binding["creation_id"]
    with sessions.begin() as db:
        parent = db.get(JobRun, parent_id)
        receipt = json.loads(parent.result_json)
        assert receipt["status"] == "superseded" and receipt["analysis_jobs"] == [child_job]
        assert receipt["successor_refs"] == [{key: binding[key] for key in ("creation_id", "revision_id")}]
        row = db.get(JobRun, child_job)
        row.status = "paused"
        if mismatch == "receipt_job":
            parent.result_json = canonical_json({**receipt, "analysis_jobs": [parent_id]})
        elif mismatch == "child_revision":
            parent.result_json = canonical_json(
                {**receipt, "successor_refs": [{"creation_id": child, "revision_id": source.revision_id}]}
            )
        elif mismatch == "child_evidence":
            row.request_json = canonical_json({**binding, "evidence_hash": "different"})
        elif mismatch == "folder_move":
            moved = trade_journal.move_proposal(
                db,
                creation_id=child,
                expected_revision_id=binding["revision_id"],
                origin="AI_NOMINATION",
                now=REQUESTED_AT,
            )
            parent.result_json = canonical_json(
                {**receipt, "successor_refs": [{"creation_id": child, "revision_id": moved.revision_id}]}
            )
        elif mismatch in ("wrong_stock", "wrong_basis"):
            day = CUTOFF - timedelta(days=1) if mismatch == "wrong_basis" else CUTOFF
            other = trade_journal.create_observation(
                db,
                creation_id="wrong-scope",
                symbol="2330" if mismatch == "wrong_stock" else "8046",
                evidence=source.evidence.model_copy(update={"as_of_trade_date": day}),
                strategy=source.strategy.model_copy(
                    update={
                        "screening": signal.model_copy(
                            update={"basis_date": day, "anchor_start": day, "anchor_end": day}
                        )
                    }
                ),
                now=REQUESTED_AT,
            )
            parent.result_json = canonical_json(
                {
                    **receipt,
                    "successor_refs": [{"creation_id": other.creation_id, "revision_id": other.revision_id}],
                }
            )
            row.target = other.creation_id
            binding = {
                "creation_id": other.creation_id,
                "revision_id": other.revision_id,
                "evidence_hash": other.evidence_hash,
            }
            row.request_json = canonical_json(binding)
            child_args = (binding,)
    descriptor = {
        **resumption.describe(child_worker, child_args, "research"),
        "previous_status": "queued",
        "previous_result": None,
        "checkpoint": {"safe_point": "not_started"},
    }
    unrelated = {
        **resumption.describe(
            child_worker, ({"creation_id": "unrelated", "evidence_hash": "other"},), "research"
        ),
        "previous_status": "queued",
        "previous_result": None,
        "checkpoint": {"safe_point": "not_started"},
    }
    paused = {99: unrelated, child_job: descriptor}
    monkeypatch.setattr(service, "_paused_tasks", paused)
    due = REQUESTED_AT.astimezone(timezone.utc).replace(tzinfo=None)
    settled = fixed._settle_analysis(sessions, key, due)
    with sessions() as db:
        assert not stock_nomination.fixed_plan_attached(
            db, basis=CUTOFF, stock_id="8046", creation_id=child, evidence_hash=binding["evidence_hash"]
        )
        if mismatch not in (None, "folder_move"):
            assert not descriptor.get("fixed_analysis_priority")
            assert settled["status"] == "DATA_BLOCKED"
            assert (
                "FIXED_SUCCESSOR_JOB_BINDING_UNVERIFIED"
                in json.loads(db.get(FixedResearchResult, key).result_json)["reason_codes"]
            )
            return
    assert settled["status"] == "WAIT_ANALYSIS" and descriptor["fixed_analysis_priority"]
    order = []

    def submit(task, job_id, *args, **kw):
        # Mirror the real research lane's handoff. A synchronous fake that
        # leaves the accepted descriptor queued replays it indefinitely.
        assert kw["_resuming"] and kw["execution_lane"] == "research"
        accepted = paused[job_id]
        order.append(job_id)
        if job_id == child_job:
            task(job_id, *args)
        if paused.get(job_id) is accepted:
            paused.pop(job_id)

    monkeypatch.setattr(service, "submit_job_task", submit)
    service._resume_ready_tasks()
    assert order == [child_job, 99]
    assert fixed._settle_analysis(sessions, key, due)["status"] == "NO_SETUP"
    with sessions() as db:
        result = program.analysis_outcome(db, child)
        assert (
            result["id"] == child_job and result["job_status"] == "success" and result["status"] == "watching"
        )
        assert result["reason_codes"] == ["WATCHING"] and not result["proposal_refs"]
        report = json.loads(db.get(FixedResearchResult, key).result_json)
        (leaf,) = report["program_leaf_outcomes"]
        assert (leaf["creation_id"], leaf["id"], leaf["status"]) == (child, child_job, "watching")
        assert leaf["reason_codes"] == ["WATCHING"] and not leaf["proposal_refs"]
