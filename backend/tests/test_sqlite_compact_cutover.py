"""Exercise the offline owner's real Windows file sharing and durable resume points."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows kernel sharing and MoveFileExW")
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def module(filename):
    spec = importlib.util.spec_from_file_location(Path(filename).stem, SCRIPTS / filename)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


owner = module("omi_sqlite_compaction.py")
backup = module("backup-omi-sqlite.py")


class InterruptedForTest(Exception):
    pass


@pytest.fixture
def operation(tmp_path, monkeypatch):
    # Each directory, including the volume stand-in, belongs to this test.
    live, work, receipts = (tmp_path / name for name in ("live", "work", "receipts"))
    for directory in (live, work, receipts):
        directory.mkdir()
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    db_path = live / "open_market_intelligence.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript("""
            CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY);
            INSERT INTO alembic_version VALUES('fixture_0112');
            CREATE TABLE research_trade_proposal_version(revision_id TEXT PRIMARY KEY,creation_id TEXT,revision INTEGER,
                payload_hash TEXT,writer_format INTEGER);
            INSERT INTO research_trade_proposal_version VALUES('r1','retained',1,'fixture-hash',2);
            CREATE TABLE research_proposal_list_revision(revision_id TEXT PRIMARY KEY,creation_id TEXT,revision INTEGER,
                market TEXT,origin TEXT,summary_json TEXT);
            INSERT INTO research_proposal_list_revision VALUES('r1','retained',1,'US','manual','{"evidence_hash":"fixture"}');
            CREATE TABLE research_retention_ref(owner TEXT,source_key TEXT,token TEXT,PRIMARY KEY(owner,source_key,token));
            CREATE TABLE research_proposal_expired(creation_id TEXT PRIMARY KEY);
            INSERT INTO research_proposal_expired VALUES('expired');
            CREATE TABLE research_screen_backlog(id INTEGER PRIMARY KEY,phase TEXT,exceptions INTEGER);
            INSERT INTO research_screen_backlog VALUES(1,'settled',0);
            CREATE TABLE research_screen_predecessor(revision_id TEXT,source_id TEXT);
            CREATE TABLE research_screen_due(creation_id TEXT PRIMARY KEY,check_at TEXT);
            CREATE TABLE research_proposal_retention_cursor(id INTEGER PRIMARY KEY,after_id TEXT);
            INSERT INTO research_proposal_retention_cursor VALUES(1,'');
            CREATE TABLE research_retention_dirty(generation INTEGER PRIMARY KEY);
            CREATE TABLE pool(id INTEGER PRIMARY KEY, value BLOB);
            INSERT INTO pool VALUES(1,zeroblob(65536)),(2,zeroblob(524288));
            DELETE FROM pool WHERE id=2;
        """)
    # The TW retention calculation has its own integration suite. Model only its
    # return from the stopped sweep; real checkpoint, compact, guards, copy,
    # verification and receipts run on these disposable files.
    def complete_sweep(path, progress):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE research_screen_backlog SET phase='settled' WHERE id=1")
    monkeypatch.setattr(owner, "drain", complete_sweep)
    return owner.CompactOperation(db_path, receipts, work, str(uuid4()))


def reopen(op):
    return owner.CompactOperation(op.db, op.state_file.parent, op.work.parent, op.request)


def read_state(op):
    return json.loads(op.state_file.read_text(encoding="utf-8"))


def verified(op):
    with closing(owner.read_db(op.db)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT creation_id FROM research_proposal_expired").fetchall() == [("expired",)]
    assert op.db.read_bytes() == op.copy.read_bytes()
    assert read_state(op)["phase"] == "C_VERIFIED"
    assert not any(p.exists() for p in (op.fence, op.placeholder, op.displaced, op.returning))


@pytest.mark.parametrize("offset", ["before", "after"])
def test_windows_resume_d_publish_intent(operation, monkeypatch, offset):
    op = operation
    move = owner.move
    def interrupt(src, dst, **options):
        if dst != op.copy:
            return move(src, dst, **options)
        if offset == "after":
            move(src, dst, **options)
        raise InterruptedForTest()
    with monkeypatch.context() as fault:
        fault.setattr(owner, "move", interrupt)
        with pytest.raises(InterruptedForTest):
            op.run(backup)
    state = read_state(op)
    assert state["phase"] == "D_PUBLISH_INTENT"
    published = op.copy if offset == "after" else op.work / state["generation"] / op.db.name
    assert hashlib.sha256(published.read_bytes()).hexdigest() == state["copy_intent"]["sha256"]
    assert owner.stamp(op.db) == state["original"]
    reopen(op).run(backup)
    verified(op)


@pytest.mark.parametrize("src_name,dst_name", [
    ("db", "displaced"), ("placeholder", "db"), ("db", "placeholder"), ("returning", "db"),
])
def test_windows_resume_after_each_c_rename(operation, monkeypatch, src_name, dst_name):
    op = operation
    move = owner.move
    def interrupt(src, dst, **options):
        move(src, dst, **options)
        if src == getattr(op, src_name) and dst == getattr(op, dst_name):
            raise InterruptedForTest()
    with monkeypatch.context() as fault:
        fault.setattr(owner, "move", interrupt)
        with pytest.raises(InterruptedForTest):
            op.run(backup)
    state = read_state(op)
    assert op.fence.exists() and state["verified"]["sha256"] == hashlib.sha256(op.copy.read_bytes()).hexdigest()
    reopen(op).run(backup)
    verified(op)


@pytest.mark.parametrize("phase", ["REPLACE_INTENT", "RETURNING"])
def test_windows_resume_between_file_creation_and_receipt(operation, monkeypatch, phase):
    op = operation
    progress = op.progress
    def interrupt(name, **fields):
        if name == phase:
            raise InterruptedForTest()
        progress(name, **fields)
    with monkeypatch.context() as fault:
        fault.setattr(op, "progress", interrupt)
        with pytest.raises(InterruptedForTest):
            op.run(backup)
    assert op.copy.is_file() and op.fence.exists()
    reopen(op).run(backup)
    verified(op)


def test_windows_crash_immediately_after_creating_empty_marker(operation, monkeypatch):
    op = operation
    real_guard = owner.guard
    @contextmanager
    def interrupt(path, **options):
        with real_guard(path, **options) as f:
            if path == op.placeholder and options.get("create"):
                raise InterruptedForTest()
            yield f
    with monkeypatch.context() as fault:
        fault.setattr(owner, "guard", interrupt)
        with pytest.raises(InterruptedForTest):
            op.run(backup)
    assert op.db.is_file() and op.copy.is_file() and op.fence.exists()
    reopen(op).run(backup)
    verified(op)


@pytest.mark.parametrize("access", ["reader", "writer"])
def test_windows_real_sqlite_client_prevents_cutover(operation, monkeypatch, access):
    op = operation
    reserve = op.reserve_path
    def occupied():
        uri = op.db.as_uri() + ("?mode=ro" if access == "reader" else "?mode=rw")
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as outsider:
            outsider.execute("BEGIN" if access == "reader" else "BEGIN IMMEDIATE")
            assert outsider.execute("SELECT phase FROM research_screen_backlog").fetchone() == ("settled",)
            reserve()
    with monkeypatch.context() as fault:
        fault.setattr(op, "reserve_path", occupied)
        with pytest.raises(OSError) as exc:
            op.run(backup)
    assert exc.value.winerror in (5, 32, 33)
    assert op.db.exists() and not op.displaced.exists() and op.copy.exists() and op.fence.exists()
    reopen(op).run(backup)
    verified(op)


def test_stale_c_replay_without_fence_cannot_block_or_overwrite(operation, monkeypatch):
    op = operation
    with monkeypatch.context() as fault:
        def stop():
            raise InterruptedForTest()
        fault.setattr(op, "return_copy", stop)
        with pytest.raises(InterruptedForTest):
            op.run(backup)
    assert read_state(op)["phase"] == "D_VERIFIED"
    op.fence.unlink()
    with closing(sqlite3.connect(op.db)) as db, db:
        db.execute("INSERT INTO research_proposal_expired VALUES('subsequent')")
    old = op.db.read_bytes()
    with pytest.raises((OSError, RuntimeError, ValueError)):
        reopen(op).run(backup)
    assert not op.fence.exists() and old == op.db.read_bytes()
    assert op.copy.is_file()


def test_settled_requires_clean_refs_due_work_and_no_exceptions(operation):
    op = operation
    instant = datetime(2026, 12, 11, tzinfo=timezone.utc)
    with closing(sqlite3.connect(op.db)) as db:
        assert owner.settled(op.db, instant)
        db.execute("INSERT INTO research_retention_dirty VALUES(1)")
        db.commit()
        assert not owner.settled(op.db, instant)
        db.execute("DELETE FROM research_retention_dirty")
        db.execute("INSERT INTO research_screen_due VALUES('due','')")
        db.commit()
        assert not owner.settled(op.db, instant)
        db.execute("UPDATE research_screen_due SET check_at='2999-01-01'")
        db.commit()
        assert owner.settled(op.db, instant)
        db.execute("UPDATE research_screen_backlog SET exceptions=1")
        db.commit()
        assert not owner.settled(op.db, instant)
