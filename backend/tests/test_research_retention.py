"""Real append-only Journal + isolated JobRun; no production DB or API IO."""
from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.jobs import research_retention as maintenance
from app.market import trading_calendar as calendar
from app.research import proposal_retention as retention, trade_journal as journal
from app.research import trade_journal_http_service as http
from app.research.trade_journal_http_schemas import ProposalMove
from app.research.trade_proposal import ObservationStrategy
from test_research_trade_journal import engine, create, evidence


def local(day, hour=9, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=calendar.TAIWAN_TZ)


@pytest.fixture(autouse=True)
def known_calendar(monkeypatch):
    monkeypatch.setattr(calendar, "has_taiwan_calendar_year", lambda year: year == 2026)
    monkeypatch.setattr(calendar, "is_taiwan_trading_day", lambda day: day.weekday() < 5)


def install_reference_owners(engine):
    from app.db.models import Base
    from app.research.retention_references import SOURCES
    from app.research.screen_reclamation import JOB_FOREIGN_KEYS
    names = set(SOURCES) | {table for table, _ in JOB_FOREIGN_KEYS}
    tables = {t for t in Base.metadata.sorted_tables if t.name in names}
    while dependencies := {fk.column.table for t in tables for fk in t.foreign_keys} - tables:
        tables.update(dependencies)
    Base.metadata.create_all(engine, tables=list(tables))


@pytest.fixture
def database(engine):
    from test_research_trade_journal import migration, MIGRATION_PATH
    install_reference_owners(engine)
    with engine.begin() as conn:
        migration(MIGRATION_PATH.with_name("20261211_0112_tw_screen_retention.py")).install_references(conn)
    return engine


def proposal(db, kind="observation", identifier="retention-test", at=None):
    at = at or local(13, 22)
    if kind == "observation":
        from app.research.screening_contract import ScreeningSignal
        basis = evidence().as_of_trade_date
        signal = ScreeningSignal(family="range", research_category="CONSOLIDATION_UNDECIDED", direction=0,
            settings_revision="fixture", event_id=identifier, state="watching", label=identifier,
            basis_date=basis, anchor_start=basis, anchor_end=basis, rank_value=0, metrics={},
            reason_codes=(), counter_evidence=())
        item = evidence().items[0].model_copy(update={"source_ref":"research.stock_nomination.v1",
            "snapshot_json":json.dumps({"request":{"nomination_origin":"OMI_SCREEN"}})})
        frozen = evidence().model_copy(update={"items":(item,), "as_of_trade_date":signal.basis_date})
        return journal.create_observation(db, symbol="2330", evidence=frozen,
            strategy=ObservationStrategy(direction=signal.direction, screening=signal, thesis="Observation fixture"),
            creation_id=identifier, now=at)
    return create(db, creation_id=identifier, now=at, effective_at=at,
        workflow_origin="PROGRAM_NOMINATION" if kind == "program" else "OMI_SCREEN",
        evidence=evidence().model_copy(update={"market": "US" if kind == "us" else "TW"}),
        market="US" if kind == "us" else "TW")


def rejection(db, version, ended=None, outcome="rejected", status="success", binding=None):
    payload = binding or {"creation_id": version.creation_id, "evidence_hash": version.evidence_hash}
    job = JobRun(job_type="tw.program_nomination", target=version.creation_id, status=status,
        request_json=json.dumps(payload), result_json=json.dumps({"status": outcome, "observation_source": payload}),
        created_at=version.recorded_at, ended_at=(ended or local(13, 23)).astimezone(timezone.utc))
    db.add(job)
    db.flush()
    return job


@pytest.mark.parametrize("outcome", [None, "watching", "rejected", "data_blocked"])
def test_screen_exits_at_next_complete_close_without_review_dependency(database, outcome):
    with Session(database) as db:
        head = proposal(db)
        if outcome:
            rejection(db, head, outcome=outcome)
        db.commit()
        expires = local(16,13,30)
        before = retention.assess_retention(db,head,as_of=expires-timedelta(microseconds=1))
        assert before["status"] == "scheduled" and datetime.fromisoformat(before["expires_at"]) == expires
        assert retention.assess_retention(db,head,as_of=expires)["status"] == "due"


@pytest.mark.parametrize("created,due", [(local(13, 22), local(18)), (local(16, 2), local(18)),
    (local(16, 9), local(19)), (local(16, 10), local(19))])
def test_program_preserves_two_full_sessions(database, created, due):
    with Session(database) as db:
        head = proposal(db, "program", at=created)
        db.commit()
        assert retention.assess_retention(db, head, as_of=due - timedelta(seconds=1))["status"] == "scheduled"
        assert retention.assess_retention(db, head, as_of=due)["expires_at"] == due.isoformat()


def test_holiday_and_emergency_closure_shift_expiry(database, monkeypatch):
    monkeypatch.setattr(calendar, "is_taiwan_trading_day", lambda day: day.weekday() < 5 and day.day not in (16, 17))
    with Session(database) as db:
        head = proposal(db, "program")
        db.commit()
        assert retention.assess_retention(db, head, as_of=local(18))["expires_at"] == local(20).isoformat()


def test_unknown_cross_year_never_uses_weekday_fallback(database, monkeypatch):
    with Session(database) as db:
        head = proposal(db, "program", at=datetime(2026, 12, 31, 22, tzinfo=calendar.TAIWAN_TZ))
        db.commit()
        result = retention.assess_retention(db, head, as_of=datetime(2027, 1, 10, tzinfo=calendar.TAIWAN_TZ))
        assert result["status"] == "blocked" and result["expires_at"] is None


@pytest.mark.parametrize("kind", ["observation", "program"])
def test_manual_ai_move_preserves_evidence_and_exempts_cleanup(database, monkeypatch, kind):
    with Session(database) as db:
        head = proposal(db, kind)
        if kind == "observation":
            rejection(db, head)
        db.commit()
        monkeypatch.setattr(http, "utc_now", lambda: local(14, 1))
        moved = http.move(db, head.creation_id, ProposalMove(expected_revision_id=head.revision_id, origin="AI_NOMINATION"))
        assert moved.workflow_origin == "AI_NOMINATION"
        assert moved.proposal.evidence_hash == head.evidence_hash
        assert retention.assess_retention(db, moved.proposal, as_of=local(25))["status"] == "retained"
    result = maintenance.run_cycle(lambda: Session(database), now=local(25))
    assert result["deleted"] == 0
    with Session(database) as db:
        assert journal.proposal_at(db, creation_id=head.creation_id, decision_at=local(25)).workflow_origin == "AI_NOMINATION"


def test_stale_cleanup_intent_cannot_delete_moved_head(database):
    with Session(database) as db:
        head = proposal(db)
        rejection(db, head)
        db.commit()
        moved = journal.move_proposal(db, creation_id=head.creation_id, expected_revision_id=head.revision_id,
            origin="AI_NOMINATION", now=local(16, 8))
        db.commit()
        result = maintenance.run_cycle(lambda: Session(database),now=local(18))
        assert result["deleted"] == result["retired"] == 0
        assert journal.list_versions(db, creation_id=head.creation_id, as_of=local(16))[-1] == moved


def test_expiry_is_idempotent_and_removes_private_history(database):
    with Session(database) as db:
        head = proposal(db)
        rejection(db, head)
        db.add(JobRun(job_type="unrelated", status="success"))
        db.commit()
    before = maintenance.run_cycle(lambda: Session(database), now=local(16,13,29))
    assert before["purged"] == 0
    result = maintenance.run_cycle(lambda: Session(database), now=local(16,13,30))
    assert result["purged"] == result["purged_jobs"] == 1 and result["errors"] == 0
    assert maintenance.run_cycle(lambda: Session(database), now=local(17))["purged"] == 0
    with Session(database) as db:
        with pytest.raises(journal.ScreenExpiredError):
            journal.list_versions(db, creation_id=head.creation_id, as_of=local(16,13,29))
        assert journal.list_proposal_heads(db, as_of=local(17), limit=20, offset=0) == ()
        assert db.query(JobRun).one().job_type == "unrelated"


def test_bounded_keyset_cleanup_does_not_skip_after_deleting(database):
    with Session(database) as db:
        for identifier in ("a", "b", "c"):
            rejection(db, proposal(db, identifier=identifier))
        db.add(JobRun(job_type="unrelated", status="success"))
        proposal(db, "legacy", identifier="legacy")
        proposal(db, "us", identifier="us")
        db.commit()
    results = [maintenance.run_cycle(lambda: Session(database), now=local(16,14), limit=1) for _ in range(12)]
    assert sum(row["purged"] for row in results) == 3
    with Session(database) as db:
        assert {head.creation_id for head in journal.list_proposal_heads(db, as_of=local(16,14), limit=10, offset=0)} == {"legacy", "us"}


def test_offline_catchup_and_original_program_creation_time(database):
    with Session(database) as db:
        head = proposal(db, "program")
        moved = journal.move_proposal(db, creation_id=head.creation_id, expected_revision_id=head.revision_id,
            origin="AI_NOMINATION", now=local(14))
        restored = journal.move_proposal(db, creation_id=head.creation_id, expected_revision_id=moved.revision_id,
            origin="PROGRAM_NOMINATION", now=local(17))
        db.commit()
        assert retention.assess_retention(db, restored, as_of=local(17))["expires_at"] == local(18).isoformat()
    assert maintenance.run_cycle(lambda: Session(database), now=local(19, 14))["deleted"] == 1


def test_scheduler_runs_at_open_and_can_catch_up_after_restart():
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler()
    maintenance.add_research_retention_job(scheduler)
    job = scheduler.get_job("research_proposal_retention")
    assert job.trigger.get_next_fire_time(None, local(16, 8, 59) + timedelta(seconds=1)) == local(16)
    assert job.trigger.get_next_fire_time(None, local(16, 10, 2) + timedelta(seconds=1)) == local(16, 10, 3)
    assert job.max_instances == 1 and job.coalesce


def test_retention_status_http_is_pure_and_does_not_open_database(monkeypatch):
    from fastapi import FastAPI
    from app.db.session import get_db
    from app.routers.research_trade_journal import router
    from test_research_trade_journal_http import OfflineClient, PREFIX
    app = FastAPI()
    app.include_router(router, prefix=PREFIX)
    def forbidden():
        pytest.fail("Status read must not acquire a database or run cleanup")
    app.dependency_overrides[get_db] = forbidden
    monkeypatch.setattr(maintenance, "run_cycle", forbidden)
    snapshot = {"status": "completed_scan", "examined": 23, "deleted": 0, "errors": 0}
    monkeypatch.setattr(maintenance, "_status", snapshot)
    result = OfflineClient(app).get(PREFIX + "/retention-status")
    assert result.status_code == 200 and result.body == snapshot


def test_old_receipt_and_later_adoption(database, monkeypatch):
    from sqlalchemy import select
    from app.config import settings
    monkeypatch.setattr(settings, "tw_screen_reclamation_enabled", False)
    from app.research.candidate_store import candidates
    with Session(database) as db, db.begin():
        head = proposal(db)
    factory = lambda: Session(database)
    assert maintenance.run_cycle(factory, now=local(16, 14))["retired"] == 1
    with Session(database) as db, db.begin():
        db.execute(candidates.insert().values(id="adopted", candidate_id="adopted", revision=1,
            payload=json.dumps({"raw":{"reference_notes":{"research_proposal":{"proposal_id":head.creation_id}}}}),
            digest="fixture", recorded_at=local(16, 15).isoformat()))
    monkeypatch.setattr(settings, "tw_screen_reclamation_enabled", True)
    assert maintenance.run_cycle(factory, now=local(17))["purged"] == 0
    with Session(database) as db:
        assert journal.list_proposal_heads(db, as_of=local(16, 14), limit=20, offset=0) == ()
        assert journal.list_proposal_heads(db, as_of=local(16, 15), limit=20, offset=0) == (head,)
        # The PostgreSQL page ranks immutable IDs without carrying summaries.
        p = journal.projection.c
        compact = select(p.creation_id, p.revision_id).subquery()
        for hour, expected in ((14, [head.revision_id]), (15, [])):
            retired = retention.retirement_visible(compact, local(16, hour))
            assert list(db.scalars(select(compact.c.revision_id).where(retired))) == expected


def test_us_thanksgiving_and_early_close(database):
    from zoneinfo import ZoneInfo
    from app.research.trade_proposal import EvidenceItem
    zone = ZoneInfo("America/New_York")
    wed = datetime(2026, 11, 25, 17, tzinfo=zone)
    close = datetime(2026, 11, 27, 13, tzinfo=zone)
    with Session(database) as db:
        frozen = evidence().model_copy(update={"market":"US","items":(EvidenceItem(
            source_ref="research.us_watchlist_nomination.v1", source_available_at=wed,received_at=wed,
            data_revision="fixture",snapshot_json='{"request":{"nomination_origin":"OMI_SCREEN"}}'),), "cutoff":wed})
        head=journal.create_observation(db,market="US",symbol="TEST",creation_id="short-session",now=wed,
            evidence=frozen,strategy=ObservationStrategy(version="us.research.observation.v1",direction=1,thesis="test"))
        before=retention.assess_retention(db,head,as_of=close-timedelta(microseconds=1))
        assert before["status"]=="scheduled" and datetime.fromisoformat(before["expires_at"])==close
        assert retention.assess_retention(db,head,as_of=close)["status"]=="due"
