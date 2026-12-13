"""Physical TW expiry through real isolated SQLite transactions and HTTP routes."""
import json
from datetime import timedelta
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.db.models import JobRun, ProviderEvent
from app.jobs import research_retention as maintenance, tw_program_nomination as program
from app.research import retention_references as refs, screen_reclamation, trade_journal as journal
from app.research.candidate_store import candidates
from test_research_retention import database, engine, known_calendar, local, proposal, rejection


def finish(engine, now=local(19, 15)):
    for _ in range(50):
        result = maintenance.run_cycle(lambda: Session(engine), now=now, limit=2)
        assert not result["errors"], result
        if result["backlog"]["phase"] == "settled":
            return result
    pytest.fail("backlog did not settle")


def test_writer_waits_for_existing_owner_before_short_transaction(database):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import sleep
    from sqlalchemy import event

    attempting = Event()
    @event.listens_for(database, "before_cursor_execute")
    def observe(conn, cursor, statement, parameters, context, executemany):
        if statement == "BEGIN IMMEDIATE":
            attempting.set()

    with ThreadPoolExecutor(max_workers=1) as executor, database.connect() as holder:
        holder.exec_driver_sql("BEGIN IMMEDIATE")
        attempting.clear()
        work = executor.submit(maintenance.run_cycle, lambda: Session(database), limit=1)
        assert attempting.wait(5)
        sleep(0.65)
        holder.rollback()
        result = work.result(timeout=5)
    assert result["errors"] == result["conflicts"] == 0, result
    assert result["max_writer_wait_seconds"] >= 0.60
    assert result["max_transaction_seconds"] < result["max_writer_wait_seconds"]


def test_busy_backlog_resumes_on_same_scheduler_after_writer_release(database):
    from datetime import datetime, timezone
    from threading import Event
    from apscheduler.events import EVENT_JOB_EXECUTED
    from apscheduler.schedulers.background import BackgroundScheduler
    from sqlalchemy import event

    with Session(database) as db, db.begin():
        proposal(db, identifier="busy-backlog")
    @event.listens_for(database, "checkout")
    def bounded_fixture_wait(conn, record, proxy):
        conn.execute("PRAGMA busy_timeout=350")

    busy, settled = Event(), Event()
    cycles = []
    scheduler = BackgroundScheduler()
    maintenance.add_research_retention_job(scheduler)
    scheduler.modify_job("research_proposal_retention", kwargs={
        "session_factory": lambda: Session(database), "now": local(19, 15)},
        next_run_time=datetime.now(timezone.utc))
    def observe(event):
        result = event.retval
        cycles.append(result)
        if result["conflicts"]:
            busy.set()
        if result.get("backlog", {}).get("phase") == "settled":
            settled.set()
    scheduler.add_listener(observe, EVENT_JOB_EXECUTED)
    try:
        with database.connect() as holder:
            holder.exec_driver_sql("BEGIN IMMEDIATE")
            scheduler.start()
            assert busy.wait(5)
            holder.rollback()
        assert cycles[0].get("continue_accepted_work") and cycles[0]["continue_after_seconds"] > 0, cycles[0]
        assert settled.wait(10), cycles
    finally:
        scheduler.shutdown(wait=True)
    assert sum(c["purged"] for c in cycles) == 1


def test_retention_admitted_after_busy_executor_releases(database):
    from datetime import datetime, timezone
    from threading import Event
    from time import sleep
    from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED, EVENT_JOB_SUBMITTED
    from apscheduler.executors.pool import ThreadPoolExecutor
    from apscheduler.schedulers.background import BackgroundScheduler

    release, submitted, finished = Event(), Event(), Event()
    outcomes = []
    scheduler = BackgroundScheduler(executors={"default": ThreadPoolExecutor(1)})
    now = datetime.now(timezone.utc)
    scheduler.add_job(release.wait, "date", args=[8], run_date=now, id="foreground")
    maintenance.add_research_retention_job(scheduler)
    scheduler.modify_job("research_proposal_retention", next_run_time=now + timedelta(milliseconds=20),
                         kwargs={"session_factory": lambda: Session(database), "limit": 1})
    def observe(event):
        if event.job_id == "research_proposal_retention":
            if event.code == EVENT_JOB_SUBMITTED:
                submitted.set()
            else:
                outcomes.append(event.code)
                finished.set()
    scheduler.add_listener(observe, EVENT_JOB_SUBMITTED | EVENT_JOB_EXECUTED | EVENT_JOB_MISSED)
    try:
        scheduler.start()
        assert submitted.wait(5)
        sleep(1.3)
        release.set()
        assert finished.wait(5)
    finally:
        release.set()
        scheduler.shutdown(wait=True)
    assert outcomes[0] == EVENT_JOB_EXECUTED


def test_superseded_jobs_foreign_keys_and_terminal_attempts(database):
    with Session(database) as db, db.begin():
        parent, child, free, fk = (proposal(db, identifier=i) for i in ("parent","child","free","fk"))
        cj = rejection(db, child)
        pj = rejection(db, parent)
        binding = {"creation_id": parent.creation_id, "evidence_hash":parent.evidence_hash}
        pj.result_json = json.dumps({"observation_source":binding,"status":"superseded",
            "successor_refs":[{"creation_id":"child","revision_id":child.revision_id}],"analysis_jobs":[cj.id]})
        # More than 64 terminal attempts including an older error. Remove them together.
        for _ in range(66):
            rejection(db, free)
        rejection(db, free, status="error")
        fj = rejection(db, fk)
        db.add(ProviderEvent(market="TW", provider="fixture", resource="fixture", target="fixture",
                             status="ok", job_run_id=fj.id))
        db.add(JobRun(job_type="other",status="success"))
    result = finish(database)
    assert result["backlog"]["purged"] == 3
    with Session(database) as db:
        assert journal.expired(db,"free")
        assert db.query(JobRun).filter_by(target="free").count() == 0
        assert db.query(JobRun).filter_by(target="fk").count() == 1
        assert all(journal.expired(db, i) for i in ("parent","child"))
        assert db.query(JobRun).filter(JobRun.target.in_(("parent","child"))).count() == 0
        assert not journal.expired(db,"fk")


@pytest.mark.parametrize("automatic,partial,protection", [
    (True,True,None),(False,False,None),(False,True,None),(True,True,"active"),(False,True,"candidate")])
def test_reevaluated_successor_from_analysis_producer(database, monkeypatch, automatic, partial, protection):
    from types import SimpleNamespace as NS
    from app.market import technical_parameters
    from app.research import observation_screening, screening_frozen_settings

    with Session(database) as db, db.begin():
        a,b = proposal(db,identifier="parent"),proposal(db,identifier="child")
        job = rejection(db,a)
        child_job = rejection(db,b) if automatic else None
        policy = NS(automatic_analysis=automatic,revision="policy")
        signal = NS(plan_ready=True,model_dump=lambda **_: {})
        frozen = {"dependency_fingerprint":"old","technical_parameter_revision":"parameters"}
        source = NS(creation_id=a.creation_id,symbol=a.symbol,evidence_hash=a.evidence_hash,
            strategy=NS(screening=signal),evidence=NS(as_of_trade_date=local(13).date(),
            items=[NS(snapshot_json=json.dumps({"observation":frozen}))]))
        monkeypatch.setattr(program,"_watch_demand",lambda *_: None)
        monkeypatch.setattr(program,"_research_cutoff",lambda *_: (local(13),"point_in_time"))
        monkeypatch.setattr(program,"fixed_plan_attached",lambda *a,**kw: False)
        monkeypatch.setattr(screening_frozen_settings,"observation_policy",lambda *_: policy)
        monkeypatch.setattr(technical_parameters,"get_technical_analysis_parameters",lambda: NS(revision="parameters"))
        monkeypatch.setattr(observation_screening,"_evaluate_screening",lambda *a,**kw: {
            "decision_usable":True,"dependency_fingerprint":"new"})
        monkeypatch.setattr(observation_screening,"incomplete_families",lambda *_: ["volume"] if partial else [])
        monkeypatch.setattr(observation_screening,"save_observation",lambda *a,**kw: {"candidates":[
            {"proposal":{"proposal":{"revision_id":b.revision_id,"creation_id":b.creation_id}}}]})
        monkeypatch.setattr(program,"enqueue_analysis",lambda *_: {"id":child_job.id})
        out=program._analyze_screening(NS(rollback=lambda: None),source,{
            "creation_id":a.creation_id,"evidence_hash":a.evidence_hash})
        assert out["status"] == ("data_blocked" if partial else "superseded")
        assert out["analysis_jobs"] == ([child_job.id] if automatic else [])
        job.result_json=json.dumps(out)
        if protection=="active":
            child_job.status="running"
        if protection=="candidate":
            db.execute(candidates.insert().values(id="external",revision=1,candidate_id="external",digest="fixture",
                recorded_at=local(14).isoformat(),payload=json.dumps({"revision_id":b.revision_id})))
        db.add(JobRun(job_type="unrelated",status="success"))
    finish(database)
    with Session(database) as db:
        assert all(bool(journal.expired(db,key)) is (protection is None) for key in ("parent","child"))


def paired_job(job, source, child, successor_job):
    job.result_json = json.dumps({"status":"superseded","observation_source":{
        "creation_id":source.creation_id,"evidence_hash":source.evidence_hash},
        "successor_refs":[{"creation_id":child.creation_id,"revision_id":child.revision_id}],
        "analysis_jobs":[successor_job.id]})


def test_retained_report_reads_terminal_attempt_and_actual_downstream_type(database):
    import importlib.util
    from pathlib import Path
    with Session(database) as db, db.begin():
        parent = proposal(db,identifier="auto")
        downstream = proposal(db,"program",identifier="other-owner")
        job = rejection(db,parent)
        result = json.loads(job.result_json)
        result.update(status="nominated",proposal_refs=[{"creation_id":downstream.creation_id,
                                                       "revision_id":downstream.revision_id}])
        job.result_json=json.dumps(result)
        db.add(JobRun(job_type="later",status="success"))
    finish(database)
    spec = importlib.util.spec_from_file_location("retained_report",
        Path(__file__).resolve().parents[2]/"scripts/research-journal-maintenance.py")
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    inventory = report.retained(Path(database.url.database).resolve())
    reason = "SHARED_OR_UNRESOLVED_ATTEMPT"
    assert inventory["counts"][reason] == 1
    sample, = inventory["samples"][reason + "/proposal_refs"]
    assert sample["outcomes"] == {"tw.program_nomination/success/nominated":1}
    assert sample["downstream"][0]["projection"] == (downstream.creation_id,downstream.revision_id,"TW","PROGRAM_NOMINATION")


def test_operator_retry_rechecks_settled_without_restarting_encoder(tmp_path, monkeypatch):
    import importlib.util
    import sqlite3
    import sys
    from contextlib import closing
    from pathlib import Path
    path=tmp_path/"journal.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""CREATE TABLE alembic_version(version_num TEXT);
            INSERT INTO alembic_version VALUES ('20261211_0112');
            CREATE TABLE research_screen_backlog(id INTEGER PRIMARY KEY,phase TEXT,exceptions INTEGER);
            INSERT INTO research_screen_backlog VALUES (1,'settled',0);
            CREATE TABLE research_proposal_retention_cursor(id INTEGER PRIMARY KEY,after_id TEXT);
            INSERT INTO research_proposal_retention_cursor VALUES (1,'past'),(2,'encoded-position');""")
    entry=Path(__file__).resolve().parents[2]/"scripts/research-journal-maintenance.py"
    spec=importlib.util.spec_from_file_location("reclamation_operator_retry",entry)
    script=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(sys,"argv",[str(entry),"retry","--database",str(path),"--apply"])
    fence=tmp_path/".omi-compact-fence.json"
    fence.write_text('"fixture"')
    with pytest.raises(SystemExit):
        script.main()
    fence.unlink()
    assert script.main()==0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT phase FROM research_screen_backlog").fetchone()==("verifying",)
        assert db.execute("SELECT after_id FROM research_proposal_retention_cursor ORDER BY id").fetchall()==[("",),("encoded-position",)]


@pytest.mark.parametrize("protection", ["fixed","active","wrong_pair","later","rollback"])
def test_private_cycle_preserves_whole_group_until_proven(database, protection):
    with Session(database) as db, db.begin():
        a = proposal(db,identifier="a")
        b = proposal(db,identifier="b",at=local(19,15) if protection=="later" else local(13,22))
        aj, bj = rejection(db,a), rejection(db,b)
        paired_job(aj,a,b,bj)
        paired_job(bj,b,a,aj if protection!="wrong_pair" else bj)
        if protection=="active":
            bj.status="running"
        conn = db.connection()
        for child,parent in ((a,b),(b,a)):
            conn.exec_driver_sql("INSERT INTO research_screen_predecessor VALUES (?,?)",(child.revision_id,parent.creation_id))
        if protection=="fixed":
            conn.exec_driver_sql("INSERT INTO tw_fixed_research_session VALUES ('2026-11-01','{}','p','r','[]')")
            conn.exec_driver_sql("""INSERT INTO tw_fixed_research_result
                (basis,stock_id,position,status,attempts,result_json) VALUES ('2026-11-01','X',1,'OBSERVED',1,?)""",
                (json.dumps({"nested":{"creation_id":"b"}}),))
        if protection=="rollback":
            conn.exec_driver_sql("""CREATE TRIGGER reject_member BEFORE DELETE ON research_trade_proposal_version
                WHEN OLD.creation_id='b' BEGIN SELECT RAISE(ABORT,'stop'); END""")
        db.add(JobRun(job_type="later-unrelated",status="success"))
    factory=lambda: Session(database)
    if protection=="rollback":
        assert maintenance.run_cycle(factory,now=local(19,15))["errors"]
    else:
        finish(database)
    with Session(database) as db, db.begin():
        assert not journal.expired(db,"a") and not journal.expired(db,"b")
        assert db.query(JobRun).filter(JobRun.target.in_(("a","b"))).count()==2
        if protection=="fixed":
            db.connection().exec_driver_sql("UPDATE tw_fixed_research_result SET result_json='{}'")
            db.connection().exec_driver_sql("UPDATE research_proposal_retention_cursor SET after_id='z' WHERE id=1")
        elif protection=="rollback":
            db.connection().exec_driver_sql("DROP TRIGGER reject_member")
    if protection in ("fixed","rollback","later"):
        for _ in range(8):
            result=maintenance.run_cycle(factory,now=local(23,15),limit=2)
            if result["purged"]:
                break
        assert result["purged"] == 2
        assert maintenance.run_cycle(factory,now=local(23,15))["purged"] == 0


def test_active_mid_swing_owns_next_check_at_frozen_close(database):
    with Session(database) as db, db.begin():
        proposal(db,identifier="middle")
        conn=db.connection()
        conn.exec_driver_sql("""UPDATE research_proposal_list_revision SET mid_swing=1,
            fields=json_set(fields,'$[18]','2026-11-19','$[19]',1) WHERE creation_id='middle'""")
    factory=lambda: Session(database)
    at_close=local(19,13,30)
    assert not maintenance.run_cycle(factory,now=at_close)["purged"]
    with Session(database) as db, db.begin():
        conn=db.connection()
        assert conn.exec_driver_sql("SELECT check_at FROM research_screen_due WHERE creation_id='middle'").scalar_one() == journal.utc_text(at_close+timedelta(microseconds=1))
        conn.exec_driver_sql("UPDATE research_proposal_retention_cursor SET after_id='z' WHERE id=1")
        conn.exec_driver_sql("UPDATE research_screen_backlog SET prefer_due=1")
    assert maintenance.run_cycle(factory,now=at_close+timedelta(microseconds=1),limit=1)["purged"] == 1


def test_terminal_rollback_and_direct_sql_guard(database):
    with Session(database) as db, db.begin():
        head = proposal(db)
        marker = journal.delete_proposal(db, creation_id=head.creation_id,
            expected_revision_id=head.revision_id, now=local(15))
        rejection(db, head)
        db.add(JobRun(job_type="other",status="success"))
        db.connection().exec_driver_sql("""CREATE TRIGGER inject_failure BEFORE DELETE ON research_trade_proposal_version
            WHEN OLD.revision=1 BEGIN SELECT RAISE(ABORT,'injected'); END""")
    result = maintenance.run_cycle(lambda: Session(database),now=local(19))
    assert result["errors"] and not result["purged"]
    with Session(database) as db, db.begin():
        assert not journal.expired(db, head.creation_id)
        assert journal.list_versions(db, creation_id=head.creation_id, as_of=local(19)) == (head,marker)
        assert db.query(JobRun).filter_by(target=head.creation_id).count() == 1
        db.connection().exec_driver_sql("DROP TRIGGER inject_failure")
    finish(database)
    with Session(database) as db:
        assert journal.expired(db,head.creation_id)
        for sql,args in [
            ("DELETE FROM research_proposal_expired",()),
            ("INSERT INTO research_journal_permit VALUES ('update',?)",(head.revision_id,)),
        ]:
            with pytest.raises((IntegrityError,OperationalError)):
                db.connection().exec_driver_sql(sql,args)
            db.rollback()
        with pytest.raises(IntegrityError):
            proposal(db)
        db.rollback()
        assert program.enqueue_checkpoint_analysis(db, head.creation_id, head.revision_id) is None


def test_stable_keys_late_nested_reference_and_range_plan(database):
    with Session(database) as db, db.begin():
        head = proposal(db)
        # The nested management link omits the ordinary proposal_id path.
        for i,raw in (("first",{}),("second",{"protection":{"research_management":{"revision_id":head.revision_id}}})):
            db.execute(candidates.insert().values(id=i, revision=1, candidate_id=i, digest=i,
                recorded_at=local(14).isoformat(),payload=json.dumps({"raw":raw})))
    with database.connect() as c:
        raw = c.connection.driver_connection
        prepared = refs.prepare_pending(raw,100)
        refs.accept_prepared(raw,prepared)
        raw.commit()
        raw.execute("VACUUM")
        assert raw.execute("SELECT source_key FROM research_retention_ref WHERE token=?", (head.revision_id,)).fetchone() == ('["second",1]',)
        details = [row[-1] for row in raw.execute("EXPLAIN QUERY PLAN "+maintenance.REENCODE_QUERY,("",))]
        assert any("revision_id>?" in line for line in details) and all("TEMP B-TREE" not in line for line in details)
    finish(database)
    with Session(database) as db:
        assert not journal.expired(db,head.creation_id)


def test_read_routes_and_rescan_through_screen_writer(database, monkeypatch):
    from app.db.session import get_db
    from app.market import price_map_snapshot_repository as snapshots
    from app.research import observation_screening as observation
    from app.research.screening_contract import DIRECTION_POLICY
    from app.routers.research_trade_journal import router
    from test_multi_strategy_screening import frozen_signal
    from test_research_trade_journal_http import OfflineClient, PREFIX
    signal = frozen_signal("volume")
    policy = observation.TaiwanObservationSettings()
    now = local(13,22)
    monkeypatch.setattr(observation, "utc_now", lambda: now)
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *a: {"2330":1})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "test")
    def save(signal):
        assessment = {"policy":DIRECTION_POLICY,"decision_usable":True,"input_revision":1,
            "external_revision":"test","technical_revisions":{"daily":"one"},"technical_parameter_revision":"one",
            "settings_revision":policy.revision,"signals":[signal.model_dump(mode="json")]}
        with Session(database) as db:
            return observation.save_observation(db,stock_id="2330",basis=signal.basis_date,cutoff=now,assessment=assessment)
    first = save(signal)
    identity = first["candidates"][0]["proposal"]["proposal"]["creation_id"]
    app = FastAPI()
    app.include_router(router,prefix=PREFIX)
    def fixture_db():
        with Session(database) as db:
            yield db
    app.dependency_overrides[get_db] = fixture_db
    client = OfflineClient(app)
    assert client.get(PREFIX + "/ai/"+identity).status_code == 200
    finish(database)
    for suffix in ("/"+identity,"/"+identity+"/revisions","/ai/"+identity,"/ai/"+identity+"/revisions"):
        got = client.get(PREFIX+suffix)
        assert got.status_code == 410 and got.body["detail"]["code"] == "RESEARCH_SCREEN_EXPIRED"
    repeated = save(signal)
    assert repeated["created"] == 0 and repeated["deduplicated"] == 1 and repeated["candidates"] == []
    basis = signal.basis_date + timedelta(days=1)
    new = save(signal.model_copy(update={"basis_date":basis}))
    assert new["created"] == 1 and new["candidates"][0]["proposal"]["proposal"]["creation_id"] != identity


def test_late_fixed_reference_invalidates_prepared_batch_and_survives_vacuum(database):
    with Session(database) as db, db.begin():
        source = proposal(db)
    with database.connect() as c:
        raw = c.connection.driver_connection
        raw.execute("INSERT INTO tw_fixed_research_session VALUES ('2026-11-01','{}','p','r','[]')")
        for symbol in ("X","Y"):
            raw.execute("""INSERT INTO tw_fixed_research_result(basis,stock_id,position,status,attempts,result_json)
                VALUES ('2026-11-01',?,1,'OBSERVED',1,'{}')""", (symbol,))
        raw.commit()
        prepared = refs.prepare_pending(raw,100)
        raw.execute("DELETE FROM tw_fixed_research_result WHERE stock_id='X'")
        raw.execute("UPDATE tw_fixed_research_result SET result_json=? WHERE stock_id='Y'",
                    (json.dumps({"program_leaf_outcomes":[{"proposal_refs":[{"revision_id":source.revision_id}]}]}),))
        raw.commit()
        assert refs.accept_prepared(raw,prepared) == 0
        raw.commit()
        raw.execute("VACUUM")
        assert refs.accept_prepared(raw,refs.prepare_pending(raw,100)) == 2
        raw.commit()
        assert raw.execute("SELECT source_key FROM research_retention_ref WHERE token=?", (source.revision_id,)).fetchone() == ('["2026-11-01","Y"]',)
    finish(database)
    with Session(database) as db:
        assert not journal.expired(db,source.creation_id)


def test_urgent_expiry_and_old_cursor_both_advance_across_one_chain_restarts(database):
    with Session(database) as db, db.begin():
        for identity in ("a","b","y","z"):
            proposal(db,identifier=identity)
        conn = db.connection()
        conn.exec_driver_sql("DELETE FROM research_screen_due WHERE creation_id IN ('a','b')")
        conn.exec_driver_sql("UPDATE research_screen_backlog SET phase='purging'")
    factory = lambda: Session(database)
    results = [maintenance.run_cycle(factory,now=local(19),limit=1) for _ in range(2)]
    assert [r["purged"] for r in results] == [1,1]
    with Session(database) as db:
        assert journal.expired(db,"a") and journal.expired(db,"y")
        assert not journal.expired(db,"b") and not journal.expired(db,"z")


def test_compact_snapshot_keeps_schema_hashes_expiry_and_stable_reference(tmp_path):
    import importlib.util
    from pathlib import Path
    from sqlite3 import connect
    from contextlib import closing
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL
    from app.db.migrations import run_database_migrations

    source = tmp_path / "source.db"
    compact = tmp_path / "compact.db"
    url = URL.create("sqlite", database=str(source))
    run_database_migrations(str(url))
    engine = create_engine(url)
    try:
        with Session(engine) as db, db.begin():
            kept = proposal(db, identifier="keep-by-fixed-reference")
            gone = proposal(db, identifier="unreferenced")
            untouched = proposal(db, "program", identifier="separate-program-owner")
            conn = db.connection()
            conn.exec_driver_sql("INSERT INTO tw_fixed_research_session VALUES ('2026-11-01','{}','p','r','[]')")
            conn.exec_driver_sql("""INSERT INTO tw_fixed_research_result
                (basis,stock_id,position,status,attempts,result_json) VALUES ('2026-11-01','X',1,'OBSERVED',1,?)""",
                (json.dumps({"proposals": [{"revision_id": kept.revision_id}]}),))
        spec = importlib.util.spec_from_file_location("omi_compact_fixture",
            Path(__file__).resolve().parents[2] / "scripts/omi_sqlite_compaction.py")
        offline = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(offline)
        cycles = []
        offline.drain(source, lambda phase, **fields: cycles.append(fields["cycle"]))
        assert cycles[-1]["backlog"]["phase"] == "settled" and cycles[-1]["backlog"]["purged"] == 1
        with Session(engine) as db:
            assert journal.list_versions(db, creation_id=untouched.creation_id, as_of=local(19)) == (untouched,)
    finally:
        engine.dispose()
    with closing(connect(source.as_uri()+"?mode=ro", uri=True)) as db:
        source_revision = db.execute("SELECT version_num FROM alembic_version").fetchone()
        original_hash = db.execute("SELECT payload_hash FROM research_trade_proposal_version WHERE revision_id=?",
                                   (kept.revision_id,)).fetchone()
        assert source_revision and original_hash
        db.execute("VACUUM INTO ?", (str(compact),))
    with closing(connect(compact.as_uri()+"?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == source_revision
        assert db.execute("SELECT phase FROM research_screen_backlog").fetchone() == ("settled",)
        assert db.execute("SELECT creation_id FROM research_proposal_expired").fetchone() == (gone.creation_id,)
        assert db.execute("SELECT source_key FROM research_retention_ref WHERE token=?",
                          (kept.revision_id,)).fetchone() == ('["2026-11-01","X"]',)
        assert db.execute("SELECT payload_hash FROM research_trade_proposal_version WHERE revision_id=?",
                          (kept.revision_id,)).fetchone() == original_hash
    reader = create_engine("sqlite://", creator=lambda: connect(compact.as_uri()+"?mode=ro", uri=True))
    try:
        with Session(reader) as db:
            assert list(journal.read_frozen_proposals(db, [kept.revision_id], local(19, 15))) == [kept]
    finally:
        reader.dispose()
