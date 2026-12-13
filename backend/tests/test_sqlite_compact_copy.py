"""VACUUM INTO receipts and failure paths on disposable SQLite files."""

from contextlib import closing
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from uuid import uuid4

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup-omi-sqlite.py"
spec = importlib.util.spec_from_file_location("backup_compact", SCRIPT)
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source #1.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript('''
            PRAGMA user_version=27;
            PRAGMA application_id=123456;
            CREATE TABLE alembic_version(version_num TEXT);
            INSERT INTO alembic_version VALUES ('two'), ('one');
            CREATE TABLE parent(id INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT);
            INSERT INTO parent VALUES (42, 'kept'), (91, 'removed');
            DELETE FROM parent WHERE id=91;
            CREATE TABLE child(id INTEGER PRIMARY KEY, parent INTEGER REFERENCES parent(id));
            INSERT INTO child VALUES (7, 42);
            CREATE TABLE legacy(k TEXT PRIMARY KEY, value TEXT);
            INSERT INTO legacy(rowid,k,value) VALUES (401, 'a', 'first'), (900, 'b', 'second');
            CREATE TABLE ipk_desc(id INTEGER PRIMARY KEY DESC, value TEXT);
            INSERT INTO ipk_desc(rowid,id,value) VALUES (808,123,'explicit key');
            CREATE TABLE clustered(k TEXT PRIMARY KEY) WITHOUT ROWID;
            INSERT INTO clustered VALUES ('stable');
            CREATE TABLE "data ""counts""" (id INTEGER PRIMARY KEY);
            CREATE INDEX child_parent ON child(parent);
            CREATE VIEW current_parent AS SELECT * FROM parent;
            CREATE TRIGGER child_updated AFTER UPDATE ON child BEGIN SELECT 1; END;
            CREATE TABLE old_pages(id INTEGER PRIMARY KEY, payload BLOB);
        ''')
        db.executemany("INSERT INTO old_pages(payload) VALUES(zeroblob(8192))", [()] * 400)
        db.execute("DELETE FROM old_pages WHERE id <> 1")
        db.commit()
        assert db.execute("PRAGMA freelist_count").fetchone()[0] > 100
    return path


def run(source, **kwargs):
    return backup.backup_sqlite_database(
        source=source, output=source.parent / "compact #1.sqlite3",
        mode="compact-copy", **kwargs,
    )


class ConnectionProbe:
    def __init__(self, connection, before, after):
        self.connection = connection
        self.before = before
        self.after = after

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def execute(self, statement, *args):
        if statement.startswith("VACUUM INTO"):
            assert not self.connection.in_transaction
            self.before()
            result = self.connection.execute(statement, *args)
            self.after()
            return result
        return self.connection.execute(statement, *args)


def probe_vacuum(monkeypatch, source, *, before=lambda: None, after=lambda: None):
    connect = sqlite3.connect

    def wrapped(path, **kwargs):
        db = connect(path, **kwargs)
        if path == source.as_uri() + "?mode=ro":
            return ConnectionProbe(db, before, after)
        return db

    monkeypatch.setattr(backup.sqlite3, "connect", wrapped)


def test_compact_uses_occupied_pages_preserves_metadata_and_leaves_main_unchanged(source, monkeypatch):
    before = source.read_bytes()
    usage = shutil.disk_usage(source.parent)
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _: usage._replace(free=1024 * 1024))
    counts = ("legacy", "parent", "old_pages", 'data "counts"')
    receipt = run(source, count_tables=counts, compact_workspace_bytes=65_536)
    output = Path(receipt["output"])
    assert receipt["source_used_page_bytes"] < 1024 * 1024 < receipt["source_logical_bytes"]
    assert receipt["size_bytes"] == output.stat().st_size < len(before) // 5
    assert receipt["output_freelist_pages"] == 0
    assert receipt["sha256"] == backup._sha256(output)
    assert receipt["integrity_check"] == receipt["foreign_key_check"] == "ok"
    snapshot = receipt["snapshot"]
    assert snapshot["alembic_versions"] == ["one", "two"]
    assert snapshot["autoincrement_sequences"] == [["parent", 91]]
    assert snapshot["database_header"]["user_version"] == 27
    assert snapshot["database_header"]["application_id"] == 123456
    assert snapshot["counts"] == {"legacy": 2, "parent": 1, "old_pages": 1, 'data "counts"': 0}
    assert receipt["count_validation"]["scope"] == "explicit_subset"
    assert snapshot["tables_with_unqualified_implicit_rowid"] == ["alembic_version", "ipk_desc", "legacy"]
    assert set(snapshot["tables"]) >= {"parent", "child", "legacy", "clustered", "sqlite_sequence"}
    with closing(sqlite3.connect(output)) as db:
        assert db.execute("SELECT id,value FROM parent").fetchall() == [(42, "kept")]
        assert db.execute("SELECT k,value FROM legacy ORDER BY k").fetchall() == [("a", "first"), ("b", "second")]
        assert db.execute("SELECT id,value FROM ipk_desc").fetchall() == [(123, "explicit key")]
        assert db.execute("SELECT * FROM current_parent").fetchall() == [(42, "kept")]
    assert source.read_bytes() == before
    assert not output.with_name(output.name + ".partial").exists()
    with pytest.raises(ValueError, match="insufficient free space for backup"):
        backup.backup_sqlite_database(source=source, output=source.with_name("regular.db"), integrity_check="full")


def test_wal_uncommitted_writer_does_not_block_snapshot_or_prove_writer_exclusion(source):
    with closing(sqlite3.connect(source)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO parent(value) VALUES ('committed in WAL')")
        writer.commit()
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO parent(value) VALUES ('uncommitted')")
        wal = source.with_name(source.name + "-wal")
        original_main, original_wal = source.read_bytes(), wal.read_bytes()
        receipt = run(source, count_tables=("parent",))
        assert receipt["source_journal_mode"] == "wal"
        assert receipt["source_writer_exclusion_verified"] is False
        assert receipt["live_cutover_performed"] is False
        assert receipt["snapshot"]["counts"]["parent"] == 2
        assert writer.in_transaction
        assert source.read_bytes() == original_main and wal.read_bytes() == original_wal
        output = Path(receipt["output"])
        with closing(sqlite3.connect(output)) as copy:
            assert copy.execute("SELECT value FROM parent ORDER BY id").fetchall() == [
                ("kept",), ("committed in WAL",)
            ]
        writer.rollback()


def test_committed_source_change_with_unchanged_counts_is_rejected(source, monkeypatch):
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL").fetchone()

        def revise():
            writer.execute("UPDATE parent SET value='new' WHERE id=42")
            writer.commit()

        probe_vacuum(monkeypatch, source, before=revise)
        with pytest.raises(RuntimeError, match="source changed"):
            run(source, count_tables=("parent",))
    assert not source.with_name("compact #1.sqlite3").exists()
    assert source.with_name("compact #1.sqlite3.partial").exists()


def test_wal_source_change_during_hash_is_rejected(source, monkeypatch):
    original_hash = backup._sha256
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL").fetchone()

        def hashing(path):
            digest = original_hash(path)
            writer.execute("UPDATE parent SET value='change during verification' WHERE id=42")
            writer.commit()
            return digest

        monkeypatch.setattr(backup, "_sha256", hashing)
        with pytest.raises(RuntimeError, match="source changed"):
            run(source)
    assert not source.with_name("compact #1.sqlite3").exists()


@pytest.mark.parametrize("suffix", ["", ".partial", "-wal", ".partial-journal"])
def test_existing_destination_family_is_preserved(source, suffix):
    existing = source.with_name("compact #1.sqlite3" + suffix)
    existing.write_bytes(b"existing owner")
    with pytest.raises(ValueError, match="exists|sidecar"):
        run(source)
    assert existing.read_bytes() == b"existing owner"


@pytest.mark.parametrize("difference", ["counts", "database_header", "schema_sha256", "autoincrement_sequences"])
def test_default_snapshot_checks_fail_closed(source, monkeypatch, difference):
    output = source.with_name("compact #1.sqlite3.partial")
    connect = sqlite3.connect

    def change_snapshot():
        with closing(connect(output)) as db:
            db.execute({
                "counts": "INSERT INTO legacy VALUES ('c', 'unexpected')",
                "database_header": "PRAGMA user_version=99",
                "schema_sha256": "DROP VIEW current_parent",
                "autoincrement_sequences": "UPDATE sqlite_sequence SET seq=99 WHERE name='parent'",
            }[difference])
            db.commit()

    probe_vacuum(monkeypatch, source, after=change_snapshot)
    with pytest.raises(ValueError, match=f"snapshot differs.*{difference}"):
        run(source)
    assert output.exists() and not source.with_name("compact #1.sqlite3").exists()


def test_default_counts_cover_main_virtual_and_shadow_tables(source):
    with closing(sqlite3.connect(source)) as db:
        try:
            db.execute("CREATE VIRTUAL TABLE search USING fts5(title, content='parent', content_rowid='id')")
        except sqlite3.OperationalError as exc:
            if "no such module: fts5" in str(exc):
                pytest.skip("SQLite test build does not ship FTS5")
            raise
        db.execute("ALTER TABLE parent ADD COLUMN title TEXT")
        db.execute("UPDATE parent SET title='compact snapshot'")
        db.execute("INSERT INTO search(search) VALUES ('rebuild')")
        db.execute("ANALYZE")
        db.commit()
        expected = {}
        for _, name, kind, *_ in db.execute("PRAGMA main.table_list").fetchall():
            if kind != "view" and name != "sqlite_schema":
                escaped = name.replace('"', '""')
                expected[name] = db.execute(f'SELECT COUNT(*) FROM main."{escaped}"').fetchone()[0]
    receipt = run(source)
    snapshot = receipt["snapshot"]
    assert snapshot["counts"] == expected
    assert snapshot["tables"]["search"] == "virtual"
    shadow_tables = {name for name, kind in snapshot["tables"].items() if kind == "shadow"}
    assert shadow_tables and shadow_tables <= snapshot["counts"].keys()
    assert {"sqlite_sequence", "sqlite_stat1", "alembic_version"} <= snapshot["counts"].keys()
    assert receipt["count_validation"] == {
        "scope": "all_persistent_tables",
        "checked_table_count": len(expected),
        "persistent_table_count": len(expected),
    }


def test_non_alias_rowids_are_not_compared_as_explicit_identity(source, monkeypatch):
    output = source.with_name("compact #1.sqlite3.partial")
    connect = sqlite3.connect

    def renumber_hidden_ids():
        with closing(connect(output)) as db:
            db.execute("UPDATE legacy SET rowid=rowid+2000")
            db.commit()

    probe_vacuum(monkeypatch, source, after=renumber_hidden_ids)
    receipt = run(source)
    with closing(connect(source)) as input_db, closing(connect(receipt["output"])) as output_db:
        first = input_db.execute("SELECT rowid,k,value FROM legacy ORDER BY k").fetchall()
        second = output_db.execute("SELECT rowid,k,value FROM legacy ORDER BY k").fetchall()
    assert [row[1:] for row in second] == [row[1:] for row in first]
    assert [row[0] for row in second] != [row[0] for row in first]
    assert "legacy" in receipt["snapshot"]["tables_with_unqualified_implicit_rowid"]


def test_corrupt_output_does_not_publish(source, monkeypatch):
    partial = source.with_name("compact #1.sqlite3.partial")

    def truncate():
        with partial.open("r+b") as handle:
            handle.truncate(4096)

    probe_vacuum(monkeypatch, source, after=truncate)
    with pytest.raises((ValueError, sqlite3.DatabaseError), match="integrity check failed|malformed"):
        run(source)
    assert partial.exists() and not source.with_name("compact #1.sqlite3").exists()


def test_foreign_key_violation_blocks_publish(source):
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO child VALUES (9, 98765)")
        db.commit()
    with pytest.raises(ValueError, match="foreign key check failed"):
        run(source)
    assert not source.with_name("compact #1.sqlite3").exists()


@pytest.mark.parametrize("failure", ["hash", "fsync", "link"])
def test_prepublication_failures_keep_unpublished_partial(source, monkeypatch, failure):
    original = source.read_bytes()

    def fail(*_args, **_kwargs):
        raise OSError(f"fixture {failure} failure")

    if failure == "hash":
        monkeypatch.setattr(backup, "_sha256", fail)
    else:
        monkeypatch.setattr(backup.os, failure, fail)
    with pytest.raises(OSError, match=f"{failure} failure"):
        run(source)
    assert source.read_bytes() == original
    assert not source.with_name("compact #1.sqlite3").exists()
    assert source.with_name("compact #1.sqlite3.partial").exists()


def test_output_created_during_hash_never_gets_overwritten(source, monkeypatch):
    original_hash = backup._sha256
    output = source.with_name("compact #1.sqlite3")

    def competing_owner(path):
        digest = original_hash(path)
        output.write_bytes(b"competing publisher")
        return digest

    monkeypatch.setattr(backup, "_sha256", competing_owner)
    with pytest.raises(FileExistsError):
        run(source)
    assert output.read_bytes() == b"competing publisher"


def test_preflight_and_running_space_failures_do_not_publish(source, monkeypatch):
    usage = shutil.disk_usage(source.parent)
    free = usage.free
    ticks = 0.0
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _: usage._replace(free=free))

    free = 0
    with pytest.raises(ValueError, match="compact-copy used pages"):
        run(source)
    assert not source.with_name("compact #1.sqlite3.partial").exists()
    free = usage.free
    with closing(sqlite3.connect(source)) as db:
        db.executemany("INSERT INTO legacy(k,value) VALUES(?, 'load')", ((f"row-{i}",) for i in range(10_000)))
        db.commit()

    def consume_free_space():
        nonlocal free, ticks
        free = 0
        ticks += 2

    monkeypatch.setattr(backup.time, "monotonic", lambda: ticks)
    probe_vacuum(monkeypatch, source, before=consume_free_space)
    with pytest.raises(OSError, match="space while running compact-copy"):
        run(source)
    assert not source.with_name("compact #1.sqlite3").exists()
    assert source.with_name("compact #1.sqlite3.partial").exists()


def test_sqlite_disk_full_can_discard_only_the_reserved_partial(source, monkeypatch):
    def fail():
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise error

    probe_vacuum(monkeypatch, source, before=fail)
    with pytest.raises(sqlite3.OperationalError) as caught:
        run(source, discard_failed_partial=True)
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert not source.with_name("compact #1.sqlite3").exists()
    assert not source.with_name("compact #1.sqlite3.partial").exists()


@pytest.mark.parametrize("phase", ["vacuum", "fsync"])
def test_cancellation_cannot_publish(source, monkeypatch, phase):
    marker = source.with_name("cancel")
    if phase == "vacuum":
        with closing(sqlite3.connect(source)) as db:
            db.executemany("INSERT INTO legacy(k,value) VALUES(?, 'load')", ((f"row-{i}",) for i in range(10_000)))
            db.commit()
        probe_vacuum(monkeypatch, source, before=marker.touch)
    else:
        original_fsync = backup.os.fsync

        def cancel_at_fsync(fd):
            original_fsync(fd)
            marker.touch()

        monkeypatch.setattr(backup.os, "fsync", cancel_at_fsync)
    with pytest.raises(InterruptedError, match="cancelled cooperatively"):
        run(source, cancel_file=marker)
    assert not source.with_name("compact #1.sqlite3").exists()
    assert source.with_name("compact #1.sqlite3.partial").exists()


def test_expired_deadline_cannot_publish_after_vacuum(source, monkeypatch):
    ticks = 0

    def advance():
        nonlocal ticks
        ticks = 2

    monkeypatch.setattr(backup.time, "monotonic", lambda: ticks)
    probe_vacuum(monkeypatch, source, after=advance)
    with pytest.raises(TimeoutError, match="deadline exceeded"):
        run(source, max_seconds=1)
    assert not source.with_name("compact #1.sqlite3").exists()
    assert source.with_name("compact #1.sqlite3.partial").exists()


def test_compact_rejects_external_active_snapshot_mode_and_missing_tables(source):
    with pytest.raises(ValueError, match="pinned WAL transaction"):
        run(source, pin_wal_snapshot=True)
    with pytest.raises(ValueError, match="requested count tables are absent"):
        run(source, count_tables=("missing",))
    with pytest.raises(ValueError, match="nonempty selection"):
        run(source, count_tables=())
    assert not source.with_name("compact #1.sqlite3.partial").exists()


def test_compact_cli_and_default_backup_keep_separate_contracts(source):
    def invoke(output, *args):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--source", str(source), "--output", str(output), *args],
            capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    compact = invoke(source.with_name("cli #1.sqlite3"), "--mode", "compact-copy")
    selected = invoke(source.with_name("cli subset.sqlite3"), "--mode", "compact-copy", "--count-table", "parent")
    regular = invoke(source.with_name("backup.sqlite3"))
    assert compact["contract_version"] == "omi.sqlite-compact-copy.v1"
    assert "parent" in compact["snapshot"]["counts"] and compact["count_validation"]["scope"] == "all_persistent_tables"
    assert selected["snapshot"]["counts"] == {"parent": 1}
    assert selected["count_validation"]["scope"] == "explicit_subset"
    assert regular["contract_version"] == "omi.sqlite-backup.v1"
    assert regular["size_bytes"] == source.stat().st_size


def test_source_fk_failure_stops_before_metadata_vacuum_or_allocation(source, monkeypatch, capsys):
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("INSERT INTO child VALUES(888,98765)")
    monkeypatch.setattr(backup, "_compact_snapshot", lambda *_: pytest.fail("source counts before FK admission"))
    probe_vacuum(monkeypatch, source, before=lambda: pytest.fail("vacuum before FK admission"))
    with pytest.raises(ValueError, match=r"source foreign key check failed: .*child.*888.*parent"):
        run(source, frozen_request_id=str(uuid4()), discard_failed_partial=True)
    assert not list(source.parent.glob("compact #1.sqlite3*"))
    events = [json.loads(v) for v in capsys.readouterr().err.splitlines()]
    failed = next(v for v in events if v.get("event") == "end")
    assert failed["phase"] == "source_foreign_keys" and failed["error_type"] == "ValueError"
    assert failed["started_at"] <= failed["ended_at"] and failed["elapsed_seconds"] >= 0


def test_new_output_fk_violation_fails_strict_verification(source, monkeypatch):
    partial = source.with_name("compact #1.sqlite3.partial")
    connect = sqlite3.connect
    def orphan_output_only():
        with closing(connect(partial)) as db, db:
            db.execute("UPDATE child SET parent=9999 WHERE id=7")
    probe_vacuum(monkeypatch, source, after=orphan_output_only)
    with pytest.raises(ValueError, match=r"output foreign key check failed: .*child.*7.*parent"):
        run(source)
    with closing(connect(source)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert not source.with_name("compact #1.sqlite3").exists()


def interrupt_after_vacuum(source, request, monkeypatch, **options):
    def stop(*args, **kwargs):
        raise OSError("fixture hash interruption")
    with monkeypatch.context() as fault:
        fault.setattr(backup, "_sha256", stop)
        with pytest.raises(OSError, match="fixture hash interruption"):
            run(source, frozen_request_id=request, discard_failed_partial=True, **options)
    partial = source.with_name("compact #1.sqlite3.partial")
    stage = source.with_name("compact #1.sqlite3.vacuum.json")
    record = json.loads(stage.read_text(encoding="utf-8"))
    assert record["phase"] == "VACUUM_DURABLE" and record["request_id"] == request
    assert record["partial_stamp"] == backup._stamp(partial.stat())
    assert record["source_stamp"] == backup._stamp(source.stat())
    return partial, stage, record


def test_durable_resume_rechecks_source_and_target_and_reports_stage_times(source, monkeypatch, capsys):
    request = str(uuid4())
    partial, _, interrupted = interrupt_after_vacuum(source, request, monkeypatch)
    capsys.readouterr()
    probe_vacuum(monkeypatch, source, before=lambda: pytest.fail("unexpected second vacuum"))
    receipt = run(source, frozen_request_id=request, discard_failed_partial=True,
                  read_cache_kib=16384, read_mmap_bytes=8*1024**2)
    assert receipt["resumed_durable_vacuum"]
    assert receipt["phase_timings"]["vacuum_into"] == interrupted["phase_timings"]["vacuum_into"]
    required = {"source_foreign_keys", "source_metadata_and_counts", "output_foreign_keys",
                "output_integrity", "output_metadata_and_counts", "hash", "fsync", "publish"}
    entries = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    for phase in required:
        assert [e["event"] for e in entries if e["phase"] == phase] == ["start", "end"]
        timing = receipt["phase_timings"][phase]
        assert timing["elapsed_seconds"] >= 0 and timing["started_at"] <= timing["ended_at"]
    for role in ("source", "verify"):
        assert receipt["read_settings"][role]["cache_size"] == -16384
        assert "mmap_bytes" in receipt["read_settings"][role]
    output = Path(receipt["output"])
    assert receipt["sha256"] == backup._sha256(output) and not partial.exists()
    # The outer owner may have stopped after helper publication, before receiving
    # its result. Recheck the same output in place without overwriting it.
    again = run(source, frozen_request_id=request, discard_failed_partial=True)
    assert again["resumed_durable_vacuum"] and again["sha256"] == receipt["sha256"]


@pytest.mark.parametrize("mutation", ["source", "partial", "request", "missing_receipt", "stray_output"])
def test_durable_resume_rejects_changed_bindings(source, monkeypatch, mutation):
    request = str(uuid4())
    partial, stage, _ = interrupt_after_vacuum(source, request, monkeypatch)
    if mutation == "source":
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("INSERT INTO parent(value) VALUES ('another owner updated source')")
    elif mutation == "partial":
        partial.rename(partial.with_suffix(".first"))
        partial.write_bytes(b"another inode")
    elif mutation == "request":
        request = str(uuid4())
    elif mutation == "missing_receipt":
        stage.unlink()
    else:
        source.with_name("compact #1.sqlite3").write_bytes(b"unrelated output")
    retained = partial.read_bytes()
    with pytest.raises((RuntimeError,ValueError), match="checkpoint|unknown|already exists"):
        run(source, frozen_request_id=request, discard_failed_partial=True)
    assert partial.read_bytes() == retained


def test_allocation_receipt_only_admits_a_fresh_vacuum(source, monkeypatch):
    request = str(uuid4())
    save = backup._save_vacuum_stage
    def stop_before_record(file, value, replace):
        if value["phase"] == "VACUUM_DURABLE":
            raise OSError("fixture receipt failure")
        return save(file, value, replace)
    with monkeypatch.context() as fault:
        fault.setattr(backup, "_save_vacuum_stage", stop_before_record)
        with pytest.raises(OSError, match="fixture receipt failure"):
            run(source, frozen_request_id=request, discard_failed_partial=True)
    partial = source.with_name("compact #1.sqlite3.partial")
    stage = source.with_name("compact #1.sqlite3.vacuum.json")
    assert partial.is_file() and json.loads(stage.read_text())["phase"] == "ALLOCATED"
    vacuums = []
    probe_vacuum(monkeypatch, source, before=lambda: vacuums.append(1))
    receipt = run(source, frozen_request_id=request, discard_failed_partial=True)
    assert vacuums == [1] and not receipt["resumed_durable_vacuum"]


def test_resume_accepts_only_the_known_hardlink_publication_gap(source, monkeypatch):
    request = str(uuid4())
    partial = source.with_name("compact #1.sqlite3.partial")
    output = source.with_name("compact #1.sqlite3")
    unlink = Path.unlink
    def interrupted_unlink(path, *args, **kwargs):
        if path == partial:
            assert output.is_file() and partial.samefile(output)
            raise OSError("fixture after exclusive publish")
        return unlink(path, *args, **kwargs)
    with monkeypatch.context() as fault:
        fault.setattr(Path, "unlink", interrupted_unlink)
        with pytest.raises(OSError, match="after exclusive publish"):
            run(source, frozen_request_id=request, discard_failed_partial=True)
    assert partial.samefile(output)
    probe_vacuum(monkeypatch, source, before=lambda: pytest.fail("second vacuum"))
    receipt = run(source, frozen_request_id=request, discard_failed_partial=True)
    assert not partial.exists() and receipt["sha256"] == backup._sha256(output)
