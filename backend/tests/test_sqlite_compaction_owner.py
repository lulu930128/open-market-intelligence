"""Exercise the Windows compaction file owner on disposable, same-volume paths."""

from contextlib import closing, contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest


pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires Windows file sharing and MoveFileExW")
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load_script(filename):
    spec = importlib.util.spec_from_file_location(Path(filename).stem, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


owner = _load_script("omi_sqlite_compaction.py")
backup = _load_script("backup-omi-sqlite.py")


class InjectedInterruption(Exception):
    """A controlled interruption before the next state file can be published."""


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _logical_snapshot(path):
    with closing(owner.read_db(path)) as db:
        schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()
        counts = {}
        for _, name, kind, *_ in db.execute("PRAGMA main.table_list").fetchall():
            if kind != "view" and name != "sqlite_schema":
                quoted = name.replace('"', '""')
                counts[name] = db.execute(f'SELECT COUNT(*) FROM main."{quoted}"').fetchone()[0]
        return {
            "schema": schema,
            "counts": counts,
            "application_id": db.execute("PRAGMA application_id").fetchone()[0],
            "user_version": db.execute("PRAGMA user_version").fetchone()[0],
            "version": db.execute("SELECT version_num FROM alembic_version").fetchall(),
            "sequences": db.execute("SELECT name,seq FROM sqlite_sequence ORDER BY name").fetchall(),
            "facts": db.execute("SELECT id,label,length(payload),hex(substr(payload,1,4)) FROM facts").fetchall(),
        }


class Scenario:
    def __init__(self, operation):
        self.op = operation
        self.logical = _logical_snapshot(operation.db)
        self.journal = owner.journal_snapshot(operation.db)
        self.initial_pages = operation.db.stat().st_size
        self.helper_receipts = []

    def receipt(self):
        return json.loads(self.op.state_file.read_text(encoding="utf-8"))

    def reopen(self):
        return owner.CompactOperation(self.op.db, self.op.state_file.parent, self.op.work.parent, self.op.request)

    def assert_published(self):
        op = self.op
        state = self.receipt()
        assert state["request_id"] == op.request and state["phase"] == "C_VERIFIED"
        assert state["copy_verification"]["live_cutover_performed"] is False
        assert state["copy_verification"]["count_validation"]["scope"] == "all_persistent_tables"
        assert state["copy_verification"]["snapshot"]["counts"] == self.logical["counts"]
        assert state["journal_hashes"] == self.journal == owner.journal_snapshot(op.db) == owner.journal_snapshot(op.copy)
        assert _logical_snapshot(op.db) == _logical_snapshot(op.copy) == self.logical
        assert op.db.stat().st_size == state["verified"]["size"] < self.initial_pages
        assert state["return_id"] == owner.stamp(op.db)[:2]
        assert _sha256(op.db) == _sha256(op.copy) == state["verified"]["sha256"]
        with closing(owner.read_db(op.db)) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("PRAGMA freelist_count").fetchone()[0] == 0
        assert not any(path.exists() for path in (op.fence, op.placeholder, op.displaced, op.returning))
        assert len(self.helper_receipts) == 1, "the owner must reuse the verified snapshot"


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    live, staged, receipts = (root / name for name in ("c-host", "d-stage", "receipts"))
    for path in (live, staged, receipts):
        path.mkdir()
    assert live.stat().st_dev == staged.stat().st_dev
    # Roll back process environment changes made by the private owner.
    monkeypatch.setenv("TEMP", str(root))
    monkeypatch.setenv("TMP", str(root))
    db_path = live / "fixture.sqlite"
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.executescript('''
            PRAGMA user_version=112;
            PRAGMA application_id=8142;
            PRAGMA foreign_keys=ON;
            CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY);
            INSERT INTO alembic_version VALUES ('fixture');
            CREATE TABLE research_trade_proposal_version(revision_id TEXT PRIMARY KEY, creation_id TEXT,
                revision INTEGER, payload_hash TEXT, writer_format INTEGER);
            INSERT INTO research_trade_proposal_version VALUES ('r1','survivor',1,'stored-v2-hash',2);
            CREATE TABLE research_proposal_list_revision(revision_id TEXT PRIMARY KEY, creation_id TEXT,
                revision INTEGER, market TEXT, origin TEXT, summary_json TEXT);
            INSERT INTO research_proposal_list_revision VALUES
                ('r1','survivor',1,'US','manual','{"evidence_hash":"stable-evidence"}');
            CREATE TABLE research_retention_ref(owner TEXT, source_key TEXT, token TEXT,
                PRIMARY KEY(owner,source_key,token));
            INSERT INTO research_retention_ref VALUES ('fixture','ref-1','r1');
            CREATE TABLE research_proposal_expired(creation_id TEXT PRIMARY KEY);
            INSERT INTO research_proposal_expired VALUES ('expired-1');
            CREATE TABLE research_screen_backlog(id INTEGER PRIMARY KEY,phase TEXT,exceptions INTEGER);
            INSERT INTO research_screen_backlog VALUES (1,'settled',0);
            CREATE TABLE research_screen_predecessor(revision_id TEXT, source_id TEXT);
            CREATE TABLE research_screen_due(creation_id TEXT PRIMARY KEY, check_at TEXT);
            INSERT INTO research_screen_due VALUES ('future','2999-01-01T00:00:00Z');
            CREATE TABLE research_proposal_retention_cursor(id INTEGER PRIMARY KEY, after_id TEXT);
            INSERT INTO research_proposal_retention_cursor VALUES (1,'');
            CREATE TABLE research_retention_dirty(generation INTEGER PRIMARY KEY);
            CREATE TABLE facts(id INTEGER PRIMARY KEY AUTOINCREMENT,label TEXT,payload BLOB);
            INSERT INTO facts VALUES (10,'stable',zeroblob(65536)), (99,'deleted',zeroblob(524288));
            DELETE FROM facts WHERE id=99;
            CREATE TABLE fact_link(fact_id INTEGER PRIMARY KEY REFERENCES facts(id));
            INSERT INTO fact_link VALUES (10);
            CREATE INDEX label_index ON facts(label);
            CREATE VIEW live_facts AS SELECT id,label FROM facts;
        ''')
        assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0

    def finish_frozen_sweep(path, _progress):
        assert path == db_path
        # Research drain has its own owner. Stand in for its settled output
        # while exercising the real SQLite checkpoint and file handoff.
        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute("SELECT phase FROM research_screen_backlog WHERE id=1").fetchone() == ("verifying",)
            db.execute("UPDATE research_screen_backlog SET phase='settled' WHERE id=1")

    monkeypatch.setattr(owner, "drain", finish_frozen_sweep)
    sandbox = Scenario(owner.CompactOperation(db_path, receipts, staged, str(uuid4())))
    compact = backup.backup_sqlite_database

    def record_helper(**kwargs):
        assert kwargs["source"] == db_path
        assert kwargs["output"].is_relative_to(staged)
        assert kwargs["mode"] == "compact-copy"
        receipt = compact(**kwargs)
        sandbox.helper_receipts.append(receipt)
        return receipt

    monkeypatch.setattr(backup, "backup_sqlite_database", record_helper)
    return sandbox


def _lose_receipt(scenario, monkeypatch, phase):
    op = scenario.op
    save = owner.save

    def fail_before_save(path, value, **options):
        if path == op.state_file and value["phase"] == phase:
            raise InjectedInterruption(phase)
        return save(path, value, **options)

    with monkeypatch.context() as fault:
        fault.setattr(owner, "save", fail_before_save)
        with pytest.raises(InjectedInterruption, match=phase):
            op.run(backup)
    return scenario.receipt()


def _stop_before_return(scenario, monkeypatch):
    def stop():
        raise InjectedInterruption("before C reservation")

    with monkeypatch.context() as fault:
        fault.setattr(scenario.op, "return_copy", stop)
        with pytest.raises(InjectedInterruption, match="before C reservation"):
            scenario.op.run(backup)
    state = scenario.receipt()
    assert state["phase"] == "D_VERIFIED" and "placeholder_id" not in state
    return state


def test_normal_compact_uses_real_exclusive_handles_and_rejects_terminal_replay(scenario, monkeypatch):
    op = scenario.op
    actual_guard = owner.guard
    observed = []

    @contextmanager
    def observe(path, **options):
        with actual_guard(path, **options) as handle:
            if path == op.returning and options.get("writing"):
                with actual_guard(op.copy) as concurrent_d_read:
                    assert concurrent_d_read.read(16) == b"SQLite format 3\0"
                for name, write in ((op.copy, True), (op.db, True), (op.returning, False), (op.returning, True)):
                    with pytest.raises(OSError) as error, actual_guard(name, writing=write):
                        pytest.fail(f"unexpected handle admission for {name.name}")
                    assert error.value.winerror == 32
                with pytest.raises(OSError) as delete_conflict:
                    owner.move(op.copy, op.work / "unwanted-renamed-copy.sqlite")
                assert delete_conflict.value.winerror == 32
                observed.append(path)
            yield handle

    monkeypatch.setattr(owner, "guard", observe)
    op.run(backup)
    assert observed == [op.returning]
    scenario.assert_published()
    published_stamp = owner.stamp(op.db)
    with pytest.raises(RuntimeError, match="COMPACT_ALREADY_PUBLISHED_DO_NOT_REPLAY"):
        scenario.reopen().run(backup)
    assert owner.stamp(op.db) == published_stamp and not op.fence.exists()


def test_resume_d_move_completed_before_d_verified_receipt_is_durable(scenario, monkeypatch):
    op = scenario.op
    state = _lose_receipt(scenario, monkeypatch, "D_VERIFIED")
    assert state["phase"] == "D_PUBLISH_INTENT" and "verified" not in state
    assert not (op.work / state["generation"] / op.db.name).exists()
    assert owner.stamp(op.copy) == state["copy_intent"]["stamp"]
    assert _sha256(op.copy) == state["copy_intent"]["sha256"]
    assert owner.stamp(op.db) == state["original"]
    scenario.reopen().run(backup)
    scenario.assert_published()


@pytest.mark.parametrize("not_yet_saved", ["REPLACE_INTENT", "RETURNING"])
def test_resume_created_file_without_durable_identity(scenario, monkeypatch, not_yet_saved):
    op = scenario.op
    before = _lose_receipt(scenario, monkeypatch, not_yet_saved)
    if not_yet_saved == "REPLACE_INTENT":
        assert before["phase"] == "CREATING_MARKER" and "placeholder_id" not in before
        assert op.placeholder.read_bytes() == op.request.encode()
        assert owner.stamp(op.db) == before["original"]
        recorded_key, file = "placeholder_id", op.placeholder
    else:
        assert before["phase"] == "CREATING_RETURN" and "return_id" not in before
        assert op.returning.read_bytes() == b""
        assert op.db.read_bytes() == op.request.encode()
        recorded_key, file = "return_id", op.returning
    original_identity = owner.stamp(file)[:2]
    scenario.reopen().run(backup)
    scenario.assert_published()
    assert scenario.receipt()[recorded_key] == original_identity


class WriteHook:
    def __init__(self, stream, on_write):
        self.stream = stream
        self.on_write = on_write

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, chunk):
        return self.on_write(self.stream, chunk)


def _interrupt_copy_with_prefix(scenario, monkeypatch):
    op = scenario.op
    actual_guard = owner.guard
    monkeypatch.setattr(owner, "CHUNK", 4096)
    writes = []

    def stop_after_two_chunks(stream, chunk):
        count = stream.write(chunk)
        writes.append(count)
        if len(writes) == 2:
            os.fsync(stream.fileno())
            raise InjectedInterruption("return bytes persisted")
        return count

    @contextmanager
    def intercept(path, **options):
        with actual_guard(path, **options) as stream:
            yield WriteHook(stream, stop_after_two_chunks) if path == op.returning and options.get("writing") else stream

    with monkeypatch.context() as fault:
        fault.setattr(owner, "guard", intercept)
        with pytest.raises(InjectedInterruption, match="return bytes persisted"):
            op.run(backup)
    receipt = scenario.receipt()
    assert receipt["phase"] == "RETURNING" and receipt["copied_bytes"] < sum(writes)
    assert receipt["return_id"] == owner.stamp(op.returning)[:2]
    assert op.db.read_bytes() == op.request.encode()
    assert sum(writes) == 8192 < receipt["verified"]["size"]
    assert op.returning.read_bytes() == op.copy.read_bytes()[:8192]
    return receipt


def test_resume_ahead_of_durable_copy_offset_checks_and_reuses_verified_prefix(scenario, monkeypatch):
    first = _interrupt_copy_with_prefix(scenario, monkeypatch)
    op = scenario.op
    actual_guard = owner.guard
    appended_at = []

    def trace_append(stream, chunk):
        appended_at.append(stream.tell())
        return stream.write(chunk)

    @contextmanager
    def observe(path, **options):
        with actual_guard(path, **options) as stream:
            yield WriteHook(stream, trace_append) if path == op.returning and options.get("writing") else stream

    monkeypatch.setattr(owner, "guard", observe)
    scenario.reopen().run(backup)
    scenario.assert_published()
    assert appended_at[0] == 8192
    assert scenario.receipt()["return_id"] == first["return_id"]


@pytest.mark.parametrize("damage", ["prefix", "oversize"])
def test_invalid_resume_bytes_cannot_publish(scenario, monkeypatch, damage):
    receipt = _interrupt_copy_with_prefix(scenario, monkeypatch)
    op = scenario.op
    with op.returning.open("r+b") as stream:
        if damage == "prefix":
            stream.write(b"!")
        else:
            stream.truncate(receipt["verified"]["size"] + 1)
        os.fsync(stream.fileno())
    reason = "COMPACT_RETURN_PREFIX_MISMATCH" if damage == "prefix" else "COMPACT_RETURN_SIZE_OR_SPACE_INVALID"
    with pytest.raises(RuntimeError, match=reason):
        scenario.reopen().run(backup)
    assert scenario.receipt()["phase"] == "RETURNING"
    assert owner.stamp(op.db)[:2] == receipt["placeholder_id"] and op.db.read_bytes() == op.request.encode()
    assert _sha256(op.copy) == receipt["verified"]["sha256"]
    assert op.fence.exists()


def test_equal_length_corrupt_return_fails_full_hash_before_publish_intent(scenario, monkeypatch):
    op = scenario.op
    actual_guard = owner.guard
    corruptions = []

    def corrupt(stream, chunk):
        if not corruptions:
            corruptions.append(stream.tell())
            chunk = bytes([chunk[0] ^ 1]) + chunk[1:]
        return stream.write(chunk)

    @contextmanager
    def intercept(path, **options):
        with actual_guard(path, **options) as stream:
            yield WriteHook(stream, corrupt) if path == op.returning and options.get("writing") else stream

    monkeypatch.setattr(owner, "guard", intercept)
    with pytest.raises(RuntimeError, match="COMPACT_RETURN_HASH_MISMATCH"):
        op.run(backup)
    receipt = scenario.receipt()
    assert corruptions == [0] and receipt["phase"] == "RETURNING"
    assert op.returning.stat().st_size == receipt["verified"]["size"]
    assert _sha256(op.returning) != receipt["verified"]["sha256"]
    assert _sha256(op.copy) == receipt["verified"]["sha256"]
    assert op.db.read_bytes() == op.request.encode() and op.fence.exists()


def test_unchanged_d_stamp_is_insufficient_if_its_bytes_changed(scenario, monkeypatch):
    receipt = _stop_before_return(scenario, monkeypatch)
    op = scenario.op
    stat = op.copy.stat()
    original_c = _sha256(op.db)
    with op.copy.open("r+b") as stream:
        stream.seek(100)
        byte = stream.read(1)
        stream.seek(100)
        stream.write(bytes([byte[0] ^ 1]))
        os.fsync(stream.fileno())
    os.utime(op.copy, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert owner.stamp(op.copy) == receipt["verified"]["stamp"]
    assert _sha256(op.copy) != receipt["verified"]["sha256"]
    with pytest.raises(RuntimeError, match="VERIFIED_WORKING_COPY_CHANGED"):
        scenario.reopen().run(backup)
    assert _sha256(op.db) == original_c
    assert not any(path.exists() for path in (op.placeholder, op.displaced, op.returning))


@pytest.mark.parametrize("prior_fence", [False, True], ids=["operator-released", "owned-fence-still-present"])
def test_replay_with_new_c_write_does_not_publish_stale_d_or_strand_a_fence(scenario, monkeypatch, prior_fence):
    receipt = _stop_before_return(scenario, monkeypatch)
    op = scenario.op
    if not prior_fence:
        op.fence.unlink()
    with closing(sqlite3.connect(op.db)) as db, db:
        db.execute("INSERT INTO facts(label,payload) VALUES ('new C write', x'ABCD')")
    newer_hash = _sha256(op.db)
    assert owner.stamp(op.db) != receipt["original"]
    reason = ("COMPACT_(CANONICAL_PATH_IDENTITY_CHANGED|SOURCE_CHANGED_BEFORE_PUBLICATION)"
              if prior_fence else "COMPACT_REQUIRED_FENCE_MISSING")
    with pytest.raises(RuntimeError, match=reason):
        scenario.reopen().run(backup)
    with closing(owner.read_db(op.db)) as db:
        assert db.execute("SELECT hex(payload) FROM facts WHERE label='new C write'").fetchall() == [("ABCD",)]
    assert _sha256(op.db) == newer_hash and _sha256(op.copy) == receipt["verified"]["sha256"]
    assert "return_id" not in scenario.receipt()
    assert not any(path.exists() for path in (op.placeholder, op.displaced, op.returning))
    assert not op.fence.exists(), "a rejected stale snapshot must not fence the newer, intact C database"


def test_retry_cannot_clear_another_request_fence(scenario, monkeypatch):
    receipt = _stop_before_return(scenario, monkeypatch)
    op = scenario.op
    another = str(uuid4())
    # Model the maintenance fence changing ownership between attempts.
    owner.save(op.fence, another)
    with closing(sqlite3.connect(op.db)) as db, db:
        db.execute("INSERT INTO facts(label,payload) VALUES ('new owner write', x'DCBA')")
    source_hash = _sha256(op.db)
    fence = owner.stamp(op.fence)
    with pytest.raises(ValueError, match="ANOTHER_COMPACT_OPERATION_OWNS_FENCE"):
        scenario.reopen().run(backup)
    assert owner.stamp(op.fence) == fence and json.loads(op.fence.read_text(encoding="utf-8")) == another
    assert _sha256(op.db) == source_hash and _sha256(op.copy) == receipt["verified"]["sha256"]
    assert scenario.receipt()["phase"] == "D_VERIFIED"


def _interrupt_verification_with_durable_vacuum(scenario, monkeypatch):
    op = scenario.op
    snapshot = backup._compact_snapshot

    def interrupt_output_read(connection, *args):
        target = Path(connection.execute("PRAGMA main.database_list").fetchone()[2])
        if target.is_relative_to(op.work) and target.name.endswith(".partial"):
            raise InjectedInterruption("target verification interrupted")
        return snapshot(connection, *args)

    with monkeypatch.context() as fault:
        fault.setattr(backup, "_compact_snapshot", interrupt_output_read)
        with pytest.raises(InjectedInterruption, match="target verification interrupted"):
            op.run(backup)

    generation = op.work / scenario.receipt()["generation"]
    stage = json.loads((generation / (op.db.name + ".vacuum.json")).read_text(encoding="utf-8"))
    partial = generation / (op.db.name + ".partial")
    assert stage["phase"] == "VACUUM_DURABLE" and stage["request_id"] == op.request
    assert stage["source_stamp"] == owner.stamp(op.db)
    assert stage["partial_stamp"] == owner.stamp(partial)
    assert op.fence.exists() and not op.copy.exists() and not scenario.helper_receipts
    return partial, stage


def test_owner_reuses_durable_vacuum_without_redrain_after_verify_interruption(scenario, monkeypatch):
    partial, stage = _interrupt_verification_with_durable_vacuum(scenario, monkeypatch)
    expected_digest = _sha256(partial)
    monkeypatch.setattr(owner, "drain", lambda *args: pytest.fail("would change the frozen source"))
    monkeypatch.setattr(owner, "offline_checkpoint", lambda *args: pytest.fail("frozen source recheckpointed"))
    scenario.reopen().run(backup)
    scenario.assert_published()
    resumed = scenario.helper_receipts[0]
    assert resumed["resumed_durable_vacuum"] and resumed["sha256"] == expected_digest
    assert resumed["phase_timings"]["vacuum_into"] == stage["phase_timings"]["vacuum_into"]
    assert owner.stamp(scenario.op.copy)[:2] == stage["partial_stamp"][:2]


def test_owner_refuses_changed_c_after_durable_vacuum_before_full_verification(scenario, monkeypatch):
    partial, stage = _interrupt_verification_with_durable_vacuum(scenario, monkeypatch)
    op = scenario.op
    with closing(sqlite3.connect(op.db)) as db, db:
        db.execute("INSERT INTO facts(label,payload) VALUES ('committed after interruption', x'CAFE')")
    updated_c = _sha256(op.db)
    assert owner.stamp(op.db) != stage["source_stamp"]
    monkeypatch.setattr(owner, "drain", lambda *args: pytest.fail("would change a newer source"))
    with pytest.raises((ValueError, RuntimeError), match="(?i)(source|checkpoint).*(changed|mismatch)"):
        scenario.reopen().run(backup)
    assert not scenario.helper_receipts and not op.copy.exists() and not op.returning.exists()
    assert owner.stamp(partial) == stage["partial_stamp"] and _sha256(op.db) == updated_c
    with closing(owner.read_db(op.db)) as db:
        assert db.execute("SELECT hex(payload) FROM facts WHERE label='committed after interruption'").fetchone() == ("CAFE",)


def test_release_only_owned_work_after_live_readback(scenario):
    op = scenario.op
    op.run(backup)
    proof = {"readyz":200,"backend_pid":77,"release_id":"fixture",
             "journal_verified":True,"schema_verified":True,"execution_restored":True}
    owner.save(op.state_file.with_name(op.request+".json"), {
        "request_id":op.request,"status":"UPDATE_BACKEND_READY",
        "successor":{"backend_verified":True,"application_release_id":"fixture","backend":{"pid":77}}})
    with pytest.raises(RuntimeError, match="LIVE_READBACK_UNVERIFIED"):
        op.release_working_copy({**proof,"execution_restored":False})
    stranger = op.work / "unowned"
    stranger.write_text("fixture")
    with pytest.raises(RuntimeError, match="WORKSPACE_OWNER_UNKNOWN"):
        op.release_working_copy(proof)
    assert stranger.read_text()=="fixture" and op.copy.is_file()
    stranger.unlink()
    before=_sha256(op.db)
    op.release_working_copy(proof)
    assert not op.work.exists() and _sha256(op.db)==before
    assert scenario.receipt()["phase"]=="WORKSPACE_RELEASED"
    scenario.reopen().release_working_copy(proof)
