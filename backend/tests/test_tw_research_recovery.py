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


def assert_nomination_recovery_json_contract(db):
    basis = DECISION.date()
    prefix = "typed-recovery-case-"
    statuses = [
        ("success", "broken", "{bad"),
        ("success", "blocked", r'{"status":"data\u005fblocked"}'),
        ("error", "superseded", None),
        ("success", "superseded", '{"status": "nominated"}'),
        ("success", "nested", '{"meta":{"status":"data_blocked"}}'),
        ("success", "watch", json.dumps({"status": "watching", "price_research": {"status": "data_unknown"},
                                        "screening": {"basis_date": str(basis)}})),
        ("success", "not_string", '{"status": ["data_blocked"]}'),
        ("error", "failed", None),
    ]
    jobs = [JobRun(job_type=program.JOB_TYPE, target=prefix + key, status=status,
                   request_json="{}", result_json=result) for status, key, result in statuses]
    db.add_all(jobs)
    db.flush()
    def ids(day, cursor, limit):
        return [j.id for j in program._recovery_jobs(db, basis=day, after_id=cursor, limit=limit)]
    assert ids(basis, jobs[0].id - 1, 3) == [jobs[i].id for i in (1, 5, 7)]
    assert ids(basis, jobs[1].id, 1) == [jobs[5].id]
    assert ids(basis - timedelta(days=1), jobs[1].id, 1) == [jobs[7].id]

    # A strategy-only backlog must not consume the next recovery page.
    def watch(state, reasons, **extra):
        return json.dumps({"status": "watching", "screening": {"state": state, "basis_date": str(basis)},
                           "price_research": {"status": "data_unknown", "reason_codes": reasons}, **extra})

    strategy = "CONSOLIDATION_DIRECTION_UNCONFIRMED"
    payloads = [
        watch("watching", [strategy]),
        watch("invalidated", ["SNAPSHOT_REVISION_STALE"]),
        watch("expired", []),
        watch("triggered", [strategy, "LEFT_TRUE_STRUCTURE_ZONE_MISSING"]),
        watch("watching", ["PRICE_MAP_NOT_READY"], map_review=None),
        watch("watching", [strategy, "PRICE_MAP_NOT_READY"]),
        watch("watching", ["FUTURE_INPUT_GAP"]),
        watch("watching", []),
        watch("expired", [strategy], status="data_blocked"),
    ]
    page = [JobRun(job_type=program.JOB_TYPE, target=prefix + f"map-{i}", status="success",
                   request_json="{}", result_json=value) for i, value in enumerate(payloads)]
    db.add_all(page)
    db.flush()
    assert ids(basis, jobs[-1].id, 1) == [page[5].id]
    assert ids(basis, jobs[-1].id, len(page)) == [j.id for j in page[5:]]
    assert ids(basis - timedelta(days=1), jobs[-1].id, len(page)) == [page[-1].id]


def test_nomination_recovery_json_contract(engine):
    JobRun.__table__.create(engine)
    with Session(engine) as db:
        assert_nomination_recovery_json_contract(db)


def test_malformed_failure_never_consumes_next_recovery(engine, monkeypatch, caplog):
    JobRun.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([JobRun(job_type=program.JOB_TYPE, target=key, status="error",
                           request_json="{}", result_json=raw) for key, raw in (("bad", "{"), ("next", None))])
        db.commit()
        head = Mock(return_value=None)
        monkeypatch.setattr(journal, "read_journal_head", head)
        program.resume_ready_analyses(db, basis=DECISION.date())
        assert "Invalid recovery JSON" in caplog.text
        assert head.call_count == 1 and head.call_args.kwargs["creation_id"] == "next"


def test_recovery_page_yields_before_next_row_and_resumes_without_losing_cursor(engine, monkeypatch):
    JobRun.__table__.create(engine)
    with Session(engine) as db:
        rows = [JobRun(job_type=program.JOB_TYPE, target=str(i), status="success", request_json="{}",
                       result_json='{"status":"data_blocked"}') for i in range(3)]
        db.add_all(rows)
        db.commit()
        ids = [r.id for r in rows]
        calls = []
        monkeypatch.setattr(journal, "read_journal_head", lambda db, *, creation_id, **kw: calls.append(creation_id))
        assert program.resume_ready_analyses(db, basis=DECISION.date(), should_yield=lambda n: n == 0) == {
            "after_id": 0, "inspected": 0, "job_ids": [], "yielded": True}
        assert not calls
        first = program.resume_ready_analyses(db, basis=DECISION.date(), should_yield=lambda n: n == 1)
        assert first == {"after_id": ids[0], "inspected": 1, "job_ids": [], "yielded": True}
        last = program.resume_ready_analyses(db, basis=DECISION.date(), after_id=first["after_id"])
        assert last == {"after_id": ids[2], "inspected": 2, "job_ids": [], "yielded": False}
        empty = program.resume_ready_analyses(db, basis=DECISION.date(), after_id=last["after_id"], should_yield=lambda n: True)
        assert empty == {"after_id": 0, "inspected": 0, "job_ids": [], "yielded": False}
        assert calls == ["0", "1", "2"]


def test_recovery_skips_bounded_empty_ranges_and_never_skips_unvisited_jobs(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "_RECOVERY_SCAN_LIMIT", 3)
    calls = []
    monkeypatch.setattr(journal, "read_journal_head", lambda db, *, creation_id, **kw: calls.append(creation_id))
    with Session(engine) as db:
        rows = [JobRun(job_type=program.JOB_TYPE, target=str(i), status="success", request_json="{}",
                       result_json=json.dumps({"status": "data_blocked" if i in (3, 4, 6) else "nominated"}))
                for i in range(7)]
        db.add_all(rows)
        db.commit()
        ids = [r.id for r in rows]
        def take(after_id, **kwargs):
            return program.resume_ready_analyses(db, basis=DECISION.date(), after_id=after_id, **kwargs)

        assert take(0) == {"after_id": ids[2], "inspected": 0, "job_ids": [], "yielded": True}
        assert take(ids[2], should_yield=lambda _: True)["after_id"] == ids[2]
        assert take(ids[2], limit=1)["after_id"] == ids[3]
        assert take(ids[3], should_yield=lambda n: n == 1)["after_id"] == ids[4]
        assert take(ids[4])["after_id"] == ids[6]
        assert take(ids[6])["after_id"] == 0
        assert calls == ["3", "4", "6"]


def test_recovery_reuses_only_stable_measured_hint_and_never_overwrites_another_result(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    context = {"hint": "first", "during": None}
    probes = []
    def measure(db, source):
        probes.append(source.revision_id)
        if context["during"]:
            context["hint"], context["during"] = context["during"], None
            with Session(engine) as writer:
                row = writer.query(JobRun).filter_by(target=source.creation_id).one()
                receipt = json.loads(row.result_json)
                row.result_json = json.dumps({**receipt, "concurrent_owner": 2})
                writer.commit()
        return "same-meaning"
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *args: context["hint"])
    monkeypatch.setattr(program, "_recovery_readiness", measure)
    monkeypatch.setattr(program.jobs, "enqueue_job", Mock(side_effect=AssertionError("same meaning")))
    with Session(engine) as db:
        source = seed_observation(db, "stable-memo")
        job = JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="success",
                     request_json='{"readiness_token":"same-meaning"}', result_json='{"status":"data_blocked","old":1}')
        db.add(job)
        db.commit()
        old_id = job.id
        assert program.enqueue_analysis(db, source.creation_id, source.revision_id)["id"] == old_id
    # The protection survives a new session/owner invocation, and exact changes
    # of inputs return to the original evaluator before advancing its receipt.
    with Session(engine) as db:
        assert program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"] == []
        row = db.get(JobRun, old_id)
        assert len(probes) == 1 and json.loads(row.result_json)["old"] == 1
        context.update(hint="second", during="changed-during-measure")
        assert program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"] == []
        assert json.loads(row.result_json)["recovery_probe"]["hint"] == "first"
        program.resume_ready_analyses(db, basis=DECISION.date())
        assert json.loads(row.result_json)["recovery_probe"]["hint"] == "changed-during-measure"
        assert json.loads(row.result_json)["concurrent_owner"] == 2
        context["hint"] = None
        for _ in range(2):
            program.resume_ready_analyses(db, basis=DECISION.date())
        assert len(probes) == 5


def test_cold_changed_and_warm_program_recovery_materialize_only_needed_head(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    stage = {"hint": "first"}
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *args: stage["hint"])
    measure = Mock(return_value="same")
    monkeypatch.setattr(program, "_recovery_readiness", measure)
    enqueue = Mock(side_effect=AssertionError("stable research must not enqueue"))
    monkeypatch.setattr(program.jobs, "enqueue_job", enqueue)
    decode = Mock(wraps=journal._decode)
    monkeypatch.setattr(journal, "_decode", decode)
    with Session(engine) as db:
        source = seed_observation(db, "compact-recovery")
        row = JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="success",
            request_json='{"readiness_token":"same"}', result_json='{"status":"data_blocked"}')
        db.add(row)
        db.commit()
    for hint, expected_full_reads in [("first", 1), ("first", 0), ("new", 1), ("new", 0)]:
        stage["hint"] = hint
        decode.reset_mock()
        with Session(engine) as db:
            assert program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"] == []
        assert decode.call_count == expected_full_reads
    assert measure.call_count == 2
    enqueue.assert_not_called()
    decode.reset_mock()
    worker = Mock(return_value={"status": "watching"})
    monkeypatch.setattr(program, "_analyze_screening", worker)
    with Session(engine) as db:
        program.analyze(db, {"creation_id": source.creation_id, "evidence_hash": source.evidence_hash})
    assert decode.call_count == 1 and worker.call_args.args[1].evidence == source.evidence


def test_exact_head_preserves_history_and_never_reopens_tombstone(engine, monkeypatch):
    from app.research.journal_projection import retirements
    JobRun.__table__.create(engine)
    later = DECISION + timedelta(days=2)
    monkeypatch.setattr(program, "utc_now", lambda: later)
    monkeypatch.setattr(program, "_recovery_readiness", Mock(return_value="same"))
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *args: "known")
    with Session(engine) as db:
        source = seed_observation(db, "exact-old")
        deleted = seed_observation(db, "exact-deleted")
        for item in (source, deleted):
            db.add(JobRun(job_type=program.JOB_TYPE, target=item.creation_id, status="success",
                request_json='{"readiness_token":"same"}', result_json='{"status":"data_blocked"}'))
        db.execute(retirements.insert().values(revision_id=source.revision_id, retired_at=DECISION.isoformat(),
            expires_at=later.isoformat(), policy="fixture"))
        marker = journal.delete_proposal(db, creation_id=deleted.creation_id, expected_revision_id=deleted.revision_id,
            now=later)
        db.commit()
        assert journal.read_journal_head(db, creation_id=deleted.creation_id, as_of=DECISION).revision_id == deleted.revision_id
        assert journal.read_journal_head(db, creation_id=deleted.creation_id, as_of=later).revision_id == marker.revision_id
        assert program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"] == []
        assert [call.args[1].revision_id for call in program._recovery_readiness.call_args_list] == [source.revision_id]


def test_concurrent_newer_job_prevents_attaching_old_measured_receipt(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *args: "known")
    monkeypatch.setattr(program.jobs, "enqueue_job", Mock(side_effect=AssertionError("raced a newer job")))
    def measure(db, source):
        with Session(engine) as writer:
            writer.add(JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="queued",
                request_json="{}", result_json='{"another":true}'))
            writer.commit()
        return "changed"
    monkeypatch.setattr(program, "_recovery_readiness", measure)
    with Session(engine) as db:
        source = seed_observation(db, "new-job-during-probe")
        db.add(JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="success",
            request_json="{}", result_json='{"status":"data_blocked"}'))
        db.commit()
        result = program.enqueue_analysis(db, source.creation_id, source.revision_id)
        assert result["status"] == "queued"
        assert [json.loads(row.result_json) for row in db.query(JobRun).order_by(JobRun.id)] == [
            {"status": "data_blocked"}, {"another": True}]


def test_unsupported_frozen_settings_stay_readable_and_verified_once_per_contract(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    monkeypatch.setattr(program, "current_screening_observation", Mock(wraps=program.current_screening_observation))
    monkeypatch.setattr(program, "_recovery_readiness", Mock(side_effect=AssertionError("retired observation")))
    decode = Mock(wraps=journal._decode)
    monkeypatch.setattr(journal, "_decode", decode)
    with Session(engine) as db:
        example = seed_observation(db, "direction-policy")
        item = example.evidence.items[0].model_copy(update={"snapshot_json": '{"observation":{"settings":{"screening":{"version":3}}}}'})
        source = journal.create_observation(db, creation_id="unsupported", now=DECISION, symbol=example.symbol,
            evidence=example.evidence.model_copy(update={"items": (item,)}), strategy=example.strategy)
        db.add(JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="success", request_json="{}",
            result_json='{"status":"data_blocked","retained":true}'))
        db.commit()
        for count in (1, 1):
            assert program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"] == []
            assert decode.call_count == count
        monkeypatch.setattr(program, "FROZEN_SUPPORT_CONTRACT", "successor-reader")
        program.resume_ready_analyses(db, basis=DECISION.date())
        assert decode.call_count == 2 and program.current_screening_observation.call_count == 2
        assert json.loads(db.query(JobRun).one().result_json)["retained"]
        assert journal.list_versions(db, creation_id=source.creation_id, as_of=DECISION) == (source,)


def test_pg_read_error_recovers_only_matching_observation_once(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *args: "stable")
    monkeypatch.setattr(program, "_recovery_readiness", Mock(return_value="stable-input"))
    error = ("(psycopg.errors.UndefinedFunction) operator does not exist: text = integer\n"
             "LINE 5: ...earch_proposal_list_revision.fields, $7::VARCHAR) = $8::INTE...")
    def enqueue(db, **kwargs):
        row = JobRun(job_type=kwargs["job_type"], target=kwargs["target"], status="error",
            error_message=error, request_json=json.dumps(kwargs["request"]))
        db.add(row)
        db.commit()
        return row, True
    monkeypatch.setattr(program.jobs, "enqueue_job", enqueue)
    with Session(engine) as db:
        source = seed_observation(db, "pg-read")
        row = JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="error", error_message=error)
        payload = {"readiness_token": "stable-input", "revision_id": source.revision_id, "evidence_hash": "different"}
        row.request_json = json.dumps(payload)
        db.add(row)
        db.commit()
        assert not program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"]
        row.request_json = json.dumps({**payload, "evidence_hash": source.evidence_hash})
        db.commit()
        ids = program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"]
        assert len(ids) == 1
        receipt = json.loads(db.get(JobRun, ids[0]).request_json)
        assert receipt["recovery_of_job_id"] == row.id and receipt["recovery_reason"] == "DIRECTION_PROJECTION_REPAIRED"
        assert not program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"]


def test_warm_verified_token_still_recovers_interrupted_journal_append(engine, monkeypatch):
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    monkeypatch.setattr(program, "_recovery_probe_hint", lambda *args: "stable")
    monkeypatch.setattr(program, "_recovery_readiness", Mock(return_value="stable-input"))
    with Session(engine) as db:
        source = seed_observation(db, "interrupted-warm")
        row = JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="success",
            request_json='{"readiness_token":"stable-input"}', result_json='{"status":"data_blocked"}')
        db.add(row)
        db.commit()
        assert program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"] == []
        old_id = row.id
        row.status = "error"
        row.result_json = json.dumps({**json.loads(row.result_json), "reason_codes": ["RESEARCH_JOURNAL_WRITE_BUSY"]})
        db.commit()
    def enqueue(db, **kwargs):
        row = JobRun(job_type=kwargs["job_type"], target=kwargs["target"], status="queued",
            request_json=json.dumps(kwargs["request"]))
        db.add(row)
        db.commit()
        return row, True
    with Session(engine) as db:
        monkeypatch.setattr(program.jobs, "enqueue_job", enqueue)
        monkeypatch.setattr(journal, "_decode", Mock(side_effect=AssertionError("unnecessary recovery decode")))
        ids = program.resume_ready_analyses(db, basis=DECISION.date())["job_ids"]
        assert len(ids) == 1
        payload = json.loads(db.get(JobRun, ids[0]).request_json)
        assert payload["revision_id"] == source.revision_id and payload["recovery_of_job_id"] == old_id
        assert program._recovery_readiness.call_count == 1


def test_program_worker_uses_latest_full_observation_after_folder_move(engine, monkeypatch):
    from sqlalchemy.orm import sessionmaker
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program.jobs, "SessionLocal", sessionmaker(engine))
    monkeypatch.setattr(program, "utc_now", lambda: DECISION + timedelta(seconds=1))
    review = Mock(return_value={"status": "watching"})
    monkeypatch.setattr(program, "_analyze_screening", review)
    with Session(engine) as db:
        source = seed_observation(db, "folder-move")
        payload = {"creation_id": source.creation_id, "revision_id": source.revision_id, "evidence_hash": source.evidence_hash}
        job = program.jobs.create_job(db, job_type=program.JOB_TYPE, target=source.creation_id, request=payload)
        job_id = job.id
        moved = journal.move_proposal(db, creation_id=source.creation_id, expected_revision_id=source.revision_id,
                                      origin="AI_NOMINATION", now=program.utc_now())
        db.commit()
    assert moved.revision_id != payload["revision_id"] and moved.evidence_hash == payload["evidence_hash"]
    program.run_analysis(job_id, payload)
    with Session(engine) as db:
        row = db.get(JobRun, job_id)
        assert row.status == "success" and json.loads(row.result_json)["status"] == "watching"
        assert review.call_args.args[1] == moved
        assert review.call_args.args[2] == {"creation_id": source.creation_id, "evidence_hash": source.evidence_hash}
        assert program.analyze(db, payload)["status"] == "watching"
        with pytest.raises(program.JournalHttpError, match="Reload") as rejected:
            program.enqueue_analysis(db, source.creation_id, source.revision_id)
        assert rejected.value.code == "REVISION_CONFLICT"


@pytest.mark.parametrize("invalid", ["evidence_hash", "deleted", "retired"])
def test_program_worker_rejects_invalid_frozen_binding_before_research(engine, monkeypatch, invalid):
    from sqlalchemy.orm import sessionmaker
    JobRun.__table__.create(engine)
    monkeypatch.setattr(program.jobs, "SessionLocal", sessionmaker(engine))
    monkeypatch.setattr(program, "utc_now", lambda: DECISION + timedelta(seconds=1))
    review = Mock(side_effect=AssertionError("invalid binding entered research"))
    monkeypatch.setattr(program, "_analyze_screening", review)
    with Session(engine) as db:
        source = seed_observation(db, "frozen-source")
        if invalid == "retired":
            item = source.evidence.items[0].model_copy(update={"snapshot_json": '{"observation":{"settings":{"screening":{"version":3}}}}'})
            source = journal.create_observation(db, creation_id="retired-source", now=DECISION, symbol=source.symbol,
                evidence=source.evidence.model_copy(update={"items": (item,)}), strategy=source.strategy)
        payload = {"creation_id": source.creation_id, "revision_id": source.revision_id, "evidence_hash": source.evidence_hash}
        if invalid == "evidence_hash":
            payload["evidence_hash"] = seed_observation(db, "different-frozen-input", day=1).evidence_hash
        job = program.jobs.create_job(db, job_type=program.JOB_TYPE, target=source.creation_id, request=payload)
        job_id = job.id
        if invalid == "deleted":
            journal.delete_proposal(db, creation_id=source.creation_id, expected_revision_id=source.revision_id, now=program.utc_now())
            db.commit()
    program.run_analysis(job_id, payload)
    with Session(engine) as db:
        row = db.get(JobRun, job_id)
        if invalid == "retired":
            assert row.status == "success" and json.loads(row.result_json)["reason_codes"] == ["SCREENING_CONFIGURATION_RETIRED"]
        else:
            assert row.status == "error"
            assert row.error_message == {"deleted": "The observation is unavailable.",
                "evidence_hash": "The frozen observation evidence changed."}[invalid]
    review.assert_not_called()


def test_probe_hint_tracks_publication_mode_visible_receipts_journal_and_extended_history(engine, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from app.db.models import (Base, SourceRegistry, RawFetchResult, InstitutionalTradeDaily,
                               TaiwanPriceMapSnapshot, TaiwanTechnicalInputRevision)
    from app.market import tw_corporate_events as events, price_map_snapshot_repository as maps
    from test_next_session_plan import add_stock
    Base.metadata.create_all(engine)
    migration = Path(__file__).parents[1] / "alembic/versions/20260914_0087_tw_price_map_snapshots.py"
    spec = importlib.util.spec_from_file_location("nomination_revision_triggers", migration)
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        owner.upgrade()
    path = tmp_path / "actions.json"
    path.write_text('{"providers":{}}')
    monkeypatch.setattr(events.settings, "tw_corporate_event_cache_path", path)
    monkeypatch.setattr(events.settings, "market_calendar_cache_path", path)
    calls = []
    monkeypatch.setattr(maps, "read_price_map_external_revision", lambda: calls.append("external") or "calendar/events")
    now = [DECISION]
    monkeypatch.setattr(program, "utc_now", lambda: now[0])
    basis = DECISION.date()
    monkeypatch.setattr(program, "expected_daily_research_date", lambda now: basis)
    with Session(engine) as db:
        add_stock(db)
        actual = seed_observation(db, "frozen")
        db.commit()
        def hint(mode):
            item = SimpleNamespace(snapshot_json=json.dumps({"observation": {"technical_parameter_revision": "p",
                "research_evaluation_context": {"mode": mode}, "extended_history_input": {"sessions": 1000}}}))
            src = SimpleNamespace(symbol="2330", creation_id=actual.creation_id, revision_id=actual.revision_id,
                evidence_hash=actual.evidence_hash, strategy=actual.strategy, evidence=SimpleNamespace(
                    items=[item], cutoff=DECISION, as_of_trade_date=basis))
            head = journal.read_journal_head(db, creation_id=src.creation_id, as_of=DECISION)
            return program._recovery_probe_hint(db, head, program._frozen_probe_scope(src, head))
        with program._page_inputs():
            hist, active = hint("historical_reconstruction"), hint("current_basis")
            assert hist and active != hist and calls == ["external"]
            db.add(TaiwanPriceMapSnapshot(stock_id="2330", timeframe="daily", basis_date=basis, claim_token="new",
                status="partial", claimed_at=DECISION, input_revision=1, parameter_revision="p",
                corporate_revision="e", methodology_version="m"))
            db.commit()
            assert hint("historical_reconstruction") == hist and hint("current_basis") != active
        registry = SourceRegistry(source_name="fixture", source_type="official", category="market")
        db.add(registry)
        db.flush()
        raw = RawFetchResult(source_id=registry.id, fetched_at=DECISION + timedelta(seconds=10))
        db.add(raw)
        db.flush()
        db.add(InstitutionalTradeDaily(source_id=registry.id, raw_result_id=raw.id, stock_id="2330",
            trade_date=basis, total_institutional_net=10))
        db.commit()
        fixed = hint("point_in_time")
        hist = hint("historical_reconstruction")
        now[0] += timedelta(minutes=1)
        assert hint("point_in_time") == fixed and hint("historical_reconstruction") != hist
        hist = hint("historical_reconstruction")
        import test_screening_quality_lifecycle as seed
        monkeypatch.setattr(seed, "DECISION", DECISION - timedelta(days=1))
        previous = actual.evidence.items[0]
        monkeypatch.setattr(seed, "evidence", lambda: actual.evidence.model_copy(update={"items": (
            previous.model_copy(update={"source_available_at": previous.source_available_at - timedelta(days=1),
                                        "received_at": previous.received_at - timedelta(days=1)}),)}))
        seed_observation(db, "earlier-journal")
        db.commit()
        assert hint("historical_reconstruction") != hist
        # An old price correction outside a 400-row chart increments the
        # same instrument generation consumed by the full accumulation window.
        token = hint("historical_reconstruction")
        from app.db.models import MarketDailyPrice
        db.add(MarketDailyPrice(source_id=registry.id, raw_result_id=raw.id, stock_id="2330",
            trade_date=basis - timedelta(days=800), close_price=100))
        db.commit()
        assert db.get(TaiwanTechnicalInputRevision, "2330").generation > 1
        assert hint("historical_reconstruction") != token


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


def test_identity_migration_preserves_payloads_and_current_heads_use_indexed_identity(engine):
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
        def plan(query):
            sql, params = query
            return [row[-1] for row in db.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        assert any("SEARCH" in line and "ix_research_list_market_symbol" in line for line in plan(queries[0]))
        assert any("SEARCH research_trade_proposal_version" in line and "(revision_id=?)" in line
                   for line in plan(queries[-1]))
        queries.clear()
        assert journal.read_journal_head(db, creation_id=version.creation_id, as_of=DECISION).revision_id == version.revision_id
        assert len(queries) == 1 and "payload_json" not in queries[0][0]
        exact_plan = plan(queries[0])
        assert any("SEARCH research_trade_proposal_version" in line and "(creation_id=?)" in line for line in exact_plan)
        assert any("SEARCH research_proposal_list_revision" in line and "(revision_id=?)" in line for line in exact_plan)
        assert "ix_research_proposal_market_symbol_head" in {
            row[1] for row in db.connection().exec_driver_sql("PRAGMA index_list(research_trade_proposal_version)")}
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


def test_restart_recovers_only_exact_watch_observation_without_a_readiness_token(engine, monkeypatch):
    JobRun.__table__.create(engine)
    admitted = []
    with Session(engine) as db:
        example = seed_observation(db, "watch-source")
        watch = example.strategy.screening.model_copy(update={"plan_ready": False})
        source = journal.create_observation(
            db, creation_id="restart-watch", now=DECISION, symbol=example.symbol,
            evidence=example.evidence, strategy=example.strategy.model_copy(update={"screening": watch}))
        binding = {"creation_id": source.creation_id, "revision_id": source.revision_id,
                   "evidence_hash": source.evidence_hash}
        previous = JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="error",
                          error_message="Job interrupted by application restart.", request_json=json.dumps(binding))
        db.add(previous)
        db.commit()

        def enqueue(db, *, request, **kwargs):
            admitted.append(request)
            job = JobRun(job_type=program.JOB_TYPE, target=source.creation_id, status="queued",
                         request_json=json.dumps(request))
            db.add(job)
            db.commit()
            return job, True

        monkeypatch.setattr(program.jobs, "enqueue_job", enqueue)
        successor = program.enqueue_analysis(db, source.creation_id, source.revision_id)
        assert successor["id"] != previous.id
        assert program.enqueue_analysis(db, source.creation_id, source.revision_id)["id"] == successor["id"]
        assert len(admitted) == 1 and admitted[0]["recovery_of_job_id"] == previous.id
        assert program.analyze(db, admitted[0])["status"] == "watching"
