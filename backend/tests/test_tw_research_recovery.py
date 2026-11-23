"""Research-only recovery: isolated Journal transactions and durable ticks.

Fixtures use the current supported screening contract. They do not attest
replay compatibility of the production November 17 legacy frozen settings.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
import sqlite3
from threading import Barrier, Event
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.jobs import scheduler, tw_program_nomination as program
from app.research import observation_screening as observation, trade_journal as journal
from test_research_trade_journal import engine, DECISION
from test_multi_strategy_screening import frozen_signal
from test_screening_quality_lifecycle import observation as seed_observation
from test_taiwan_mid_swing_scheduler import harness, valid_result
from test_mid_swing import inputs, install_nomination, nomination_body


def assessment(monkeypatch, symbol="2330"):
    from app.market import price_map_snapshot_repository as snapshots
    policy = observation.TaiwanObservationSettings()
    monkeypatch.setattr(observation, "utc_now", lambda: DECISION)
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *a: {symbol: 7})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    return {"policy": "tw.screening.research_directions.v3", "decision_usable": True,
        "settings_revision": policy.revision, "technical_parameter_revision": "parameters",
        "technical_revisions": {"daily": "bars-1"}, "input_revision": 7, "external_revision": "ext",
        "settings": policy.model_dump(mode="json"), "qualified_directions": ["neutral"],
        "signals": [frozen_signal(f).model_dump(mode="json") for f in ("volume", "range")]}


def test_journal_busy_wait_then_two_concurrent_observations_are_atomic_and_deduped(engine, monkeypatch):
    value = assessment(monkeypatch)
    entering = Event()
    @event.listens_for(engine, "before_cursor_execute")
    def entered(conn, cursor, sql, *args):
        if sql == "BEGIN IMMEDIATE":
            entering.set()
    with engine.connect() as blocker:
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        entering.clear()
        def save():
            with Session(engine) as db:
                # A prior reader must not be upgraded to the writer transaction.
                db.execute(select(journal.proposal_versions.c.creation_id)).all()
                return observation.save_observation(db, stock_id="2330", basis=DECISION.date(),
                    cutoff=DECISION, assessment=value)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(save)
            assert entering.wait(3)
            second = pool.submit(save)
            blocker.commit()
            results = [first.result(timeout=10), second.result(timeout=10)]
    assert sorted(r["created"] for r in results) == [0, 2]
    assert sorted(r["deduplicated"] for r in results) == [0, 2]
    with Session(engine) as db:
        assert len(db.execute(select(journal.proposal_versions)).all()) == 2


def test_failed_second_append_rolls_back_whole_observation_then_same_frozen_retry(engine, monkeypatch):
    from sqlalchemy.exc import OperationalError
    value = assessment(monkeypatch)
    insert = journal._insert
    count = [0]
    def collide(db, version):
        count[0] += 1
        if count[0] == 2:
            raise OperationalError("INSERT", {}, sqlite3.OperationalError("database is locked"))
        return insert(db, version)
    monkeypatch.setattr(journal, "_insert", collide)
    with Session(engine) as db:
        with pytest.raises(OperationalError):
            observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=value)
        assert not db.in_transaction()
        assert db.execute(select(journal.proposal_versions)).all() == []
    monkeypatch.setattr(journal, "_insert", insert)
    with Session(engine) as db:
        result = observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=value)
    assert result["created"] == 2


def test_legacy_lock_recovers_unchanged_supported_frozen_token_after_new_session(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    monkeypatch.setattr(program, "_recovery_readiness", lambda *a: "same-token")
    with Session(engine) as db:
        source = seed_observation(db, "frozen-2640")
        frozen_hash = source.evidence_hash
        failed = JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="error", created_at=DECISION,
            request_json=json.dumps({"creation_id": source.creation_id, "evidence_hash": frozen_hash,
                                     "readiness_token": "same-token"}),
            error_message="(sqlite3.OperationalError) database is locked\n[SQL: INSERT INTO research_trade_proposal_version]")
        db.add(failed); db.commit(); original_id = failed.id
    def enqueue(db, **kwargs):
        row = JobRun(job_type=kwargs["job_type"], target=kwargs["target"], status="queued",
            created_at=DECISION, request_json=json.dumps(kwargs["request"]))
        db.add(row); db.commit()
        return row, True
    dispatch = Mock(side_effect=enqueue)
    monkeypatch.setattr(program.jobs, "enqueue_job", dispatch)
    with Session(engine) as db:
        recovered = program.resume_ready_analyses(db, basis=DECISION.date())
        assert len(recovered["job_ids"]) == 1
        payload = json.loads(db.get(JobRun, recovered["job_ids"][0]).request_json)
        assert payload["evidence_hash"] == frozen_hash and payload["recovery_of_job_id"] == original_id
        program.resume_ready_analyses(db, basis=DECISION.date())
        assert dispatch.call_count == 1  # queued work is not duplicated
        assert len(journal.list_versions(db, creation_id="frozen-2640", as_of=DECISION)) == 1


def test_large_cold_universe_finishes_after_restart_without_sample_completion(harness, monkeypatch):
    import time
    harness.symbols = [str(1000 + i) for i in range(1998)]
    elapsed = [0.]
    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])
    counts = {}
    def evaluate(*a, **kw):
        elapsed[0] += 2.1  # Force multiple slices; a fully computed tail is kept.
        counts[kw["stock_id"]] = counts.get(kw["stock_id"], 0) + 1
        return harness.score.return_value
    harness.score.side_effect = evaluate
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    for tick in range(100):
        elapsed[0] = 0
        result = harness.run()
        saved = harness.read()  # Every invocation reconstructs from the disk checkpoint.
        if saved["status"] == "completed":
            break
        assert result["sample_only"] and not result["progress"]["research_work_complete"]
        harness.now += timedelta(minutes=5)
    assert saved["status"] == "completed", saved["progress"]
    assert saved["progress"]["eligible_detail_remaining"] == 0
    assert saved["progress"]["valid_completed_current"] == 1998
    assert saved["progress"]["valid_no_setup_current"] == 1998
    assert not result["sample_only"] and result["progress"]["research_work_complete"]
    assert set(counts) == set(harness.symbols) and max(counts.values()) == 1
    assert len(saved["universe_stock_ids"]) == 1998


def test_4966_lock_does_not_become_terminal_after_two_failed_slices(harness):
    from sqlalchemy.exc import OperationalError
    harness.discover.side_effect = [OperationalError("INSERT", {}, sqlite3.OperationalError("database is locked"))
        for _ in range(3)] + [valid_result("2330", no_setup=True)]
    for _ in range(4):
        result = harness.run()
        harness.now += timedelta(minutes=5)
    item = harness.read()["deferred"]["2330"]
    assert item["write_failures"] == 3 and item["research_evaluated"]
    assert item["detail_outcome"] == "valid_no_setup" and result["progress"]["research_work_complete"]


def test_completed_checkpoint_bounds_payload_but_keeps_failed_full_assessment(harness):
    from sqlalchemy.exc import OperationalError
    from app.research.trade_proposal import content_hash
    value = {**harness.score.return_value, "input_quality": {"daily": {
        "status": "complete", "day_states": [{"receipt": "x" * 2000} for _ in range(650)],
        "day_state_blockers": [], "reason_codes": ["CAUSALITY_VERIFIED"]}}}
    harness.score.return_value = value
    harness.discover.side_effect = [OperationalError("INSERT", {}, sqlite3.OperationalError("database is locked")),
        valid_result("2330", no_setup=True)]
    harness.run()
    failed = harness.read()["deferred"]["2330"]["observation_assessment"]
    assert failed == value and "checkpoint_projection" not in failed
    harness.now += timedelta(minutes=5)
    harness.run()
    completed = harness.read()["deferred"]["2330"]["observation_assessment"]
    assert completed["full_assessment_hash"] == content_hash(value)
    assert completed["input_quality"]["daily"]["day_states_count"] == 650
    assert completed["input_quality"]["daily"]["reason_codes"] == ["CAUSALITY_VERIFIED"]
    assert "day_states" not in completed["input_quality"]["daily"]
    assert len(json.dumps(harness.read())) < 40_000
    assert len(value["input_quality"]["daily"]["day_states"]) == 650  # Journal input untouched.


def test_identity_index_preserves_payloads_and_is_used_before_head_selection(engine):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path = Path(__file__).parents[1] / "alembic/versions/20261117_0104_research_journal_identity_index.py"
    spec = importlib.util.spec_from_file_location("identity_index", path)
    migration = importlib.util.module_from_spec(spec); spec.loader.exec_module(migration)
    with Session(engine) as db:
        version = seed_observation(db, "history"); db.commit()
        before = db.execute(select(journal.proposal_versions)).all(); db.rollback()
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
    queries = []
    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, sql, parameters, context, many):
        if sql.startswith("SELECT"):
            queries.append((sql, parameters))
    with Session(engine) as db:
        assert journal.list_proposal_heads(db, as_of=DECISION, limit=5, offset=0, market="TW", symbol="2330")[0] == version
        sql, parameters = queries[-1]
        plan = db.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters).all()
        assert any("ix_research_proposal_market_symbol_head" in str(row) and "SEARCH" in str(row) for row in plan)
        assert db.execute(select(journal.proposal_versions)).all() == before


def test_nomination_concurrent_writers_and_ai_head_never_replaced(engine, inputs, monkeypatch):
    from app.research import stock_nomination as nomination
    install_nomination(monkeypatch, inputs)
    request = nomination.StockNomination.model_validate(nomination_body())
    rendezvous = Barrier(2)
    read = nomination.read_tw_swing_evidence
    def synchronized(db, request):
        result = read(db, request)
        rendezvous.wait(timeout=5)
        return result
    monkeypatch.setattr(nomination, "read_tw_swing_evidence", synchronized)
    def create():
        with Session(engine) as db:
            return nomination.create_nominations(db, request, automatic=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    first = [row for row in results[0]["scenarios"] if row["proposal"]]
    second = [row for row in results[1]["scenarios"] if row["proposal"]]
    assert {r["proposal"]["proposal"]["creation_id"] for r in first} == {
        r["proposal"]["proposal"]["creation_id"] for r in second}
    assert len(first) == len(second) == 2
    monkeypatch.setattr(nomination, "read_tw_swing_evidence", read)
    identity = first[0]["proposal"]["proposal"]["creation_id"]
    with Session(engine) as db:
        original = journal.list_versions(db, creation_id=identity, as_of=request.requested_at)[-1]
        journal.move_proposal(db, creation_id=identity, expected_revision_id=original.revision_id,
            origin="AI_NOMINATION", now=request.requested_at)
        db.commit()
        frozen = journal.list_versions(db, creation_id=identity, as_of=request.requested_at)
        db.rollback()
        result = nomination.create_nominations(db, request, automatic=True)
        after = journal.list_versions(db, creation_id=identity, as_of=request.requested_at)
        assert after == frozen and len(after) == 2
        assert after[-1].workflow_origin == "AI_NOMINATION"
        reused = next(r for r in result["scenarios"] if (r.get("proposal") or {}).get("proposal", {}).get("creation_id") == identity)
        assert reused["deduplicated"] and reused["proposal"]["proposal"]["revision"] == 2
