from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import time
from typing import Any
from uuid import UUID, uuid4


WAL_SNAPSHOT_LIMIT_BYTES = 2 * 1024**3
COMPACT_WORKSPACE_RESERVE_BYTES = 64 * 1024**2


def _schema_sha256(connection: sqlite3.Connection) -> str:
    rows = connection.execute(
        "SELECT type,name,tbl_name,sql FROM main.sqlite_master ORDER BY type,name"
    ).fetchall()
    return hashlib.sha256(json.dumps(rows, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _database_snapshot(connection: sqlite3.Connection) -> dict[str, Any]:
    revision_row = connection.execute(
        "SELECT version_num FROM alembic_version LIMIT 1"
    ).fetchone()
    counts: dict[str, int] = {}
    for table in (
        "tw_financial_filing",
        "tw_financial_parse_run",
        "tw_financial_parse_run_review",
        "tw_financial_statement_fact",
        "tw_financial_normalized_fact",
        "tw_financial_basis_assessment",
    ):
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if exists is not None:
            counts[table] = int(
                connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            )
    return {
        "revision": str(revision_row[0]) if revision_row else None,
        "counts": counts,
        "schema_sha256": _schema_sha256(connection),
    }


def _check_deadline(deadline: float | None, cancel_file: Path | None = None) -> None:
    if cancel_file is not None and cancel_file.exists():
        raise InterruptedError("backup cancelled cooperatively; unpublished partial is preserved")
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("backup deadline exceeded; unpublished partial is preserved")


def _sha256(path: Path, *, deadline: float | None = None, cancel_file: Path | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            _check_deadline(deadline, cancel_file)
            digest.update(chunk)
    return digest.hexdigest()


def backup_sqlite_database(
    *,
    source: Path,
    output: Path,
    integrity_check: str | None = None,
    max_seconds: float | None = None,
    pin_wal_snapshot: bool = False,
    cancel_file: Path | None = None,
    discard_failed_partial: bool = False,
    mode: str = "backup",
    count_tables: tuple[str, ...] | None = None,
    compact_workspace_bytes: int | None = None,
    frozen_request_id: str | None = None,
    read_cache_kib: int | None = None,
    read_mmap_bytes: int | None = None,
) -> dict[str, Any]:
    """Publish a new, verified snapshot at an unused path.

    In compact-copy mode, None verifies every persistent table count.
    An explicit count_tables selection narrows counts only; integrity and
    foreign key checking still cover the whole output database. The offline
    owner may bind a vacuum checkpoint to its request while continuously
    excluding writers, including across a resumed invocation.
    """
    with ExitStack() as cleanup:
        discard = cleanup if discard_failed_partial else None
        if mode == "compact-copy":
            if pin_wal_snapshot:
                raise ValueError("compact-copy cannot be combined with a pinned WAL transaction")
            if integrity_check not in (None, "full"):
                raise ValueError("compact-copy requires a full integrity check")
            if count_tables is not None and (
                isinstance(count_tables, str) or not count_tables
                or any(not isinstance(name, str) or not name for name in count_tables)
            ):
                raise ValueError("count_tables must be a nonempty selection of table names or None")
            reserve = COMPACT_WORKSPACE_RESERVE_BYTES if compact_workspace_bytes is None else compact_workspace_bytes
            if type(reserve) is not int or reserve < 0:
                raise ValueError("compact_workspace_bytes must be a nonnegative integer")
            if frozen_request_id is not None and str(UUID(frozen_request_id)) != frozen_request_id:
                raise ValueError("frozen_request_id must be a canonical UUID")
            if any(v is not None for v in (read_cache_kib, read_mmap_bytes)) and not frozen_request_id:
                raise ValueError("explicit read settings require frozen_request_id")
            for name, value in (("read_cache_kib", read_cache_kib), ("read_mmap_bytes", read_mmap_bytes)):
                if value is not None and (type(value) is not int or value <= 0):
                    raise ValueError(f"{name} must be a positive integer")
            return _compact_copy(source, output, max_seconds, cancel_file, discard, count_tables, reserve,
                                 frozen_request_id, read_cache_kib, read_mmap_bytes)
        if mode != "backup":
            raise ValueError("mode must be backup or compact-copy")
        if any(v is not None for v in (count_tables, compact_workspace_bytes, frozen_request_id, read_cache_kib, read_mmap_bytes)):
            raise ValueError("count_tables and compact_workspace_bytes are only for compact-copy")
        return _backup(source, output, "quick" if integrity_check is None else integrity_check,
                       max_seconds, pin_wal_snapshot, cancel_file, discard)


def _discard_reservation(partial: Path, identity: os.stat_result) -> None:
    try:
        current = partial.lstat()
    except FileNotFoundError:
        return
    if not os.path.samestat(identity, current) or current.st_nlink != 1:
        raise RuntimeError("unpublished partial identity changed; preserved for inspection")
    partial.unlink()


def _deadline(max_seconds, started):
    if max_seconds is not None and (
        isinstance(max_seconds, bool) or not math.isfinite(max_seconds) or max_seconds <= 0
    ):
        raise ValueError("max_seconds must be finite and positive")
    return None if max_seconds is None else started + max_seconds


def _reserve_partial(partial, cleanup):
    with partial.open("xb") as reservation:
        identity = os.fstat(reservation.fileno())
        if cleanup is not None:
            cleanup.callback(_discard_reservation, partial, identity)
        return identity


def _publish_verified_partial(partial, output, deadline, cancel_file, *, before_publish=None,
                              stage=nullcontext, finish_existing=None):
    with stage("hash"):
        sha256 = (_sha256(partial) if deadline is None and cancel_file is None else
                  _sha256(partial, deadline=deadline, cancel_file=cancel_file))
    _check_deadline(deadline, cancel_file)
    with stage("fsync"), partial.open("r+b") as durable:
        os.fsync(durable.fileno())
    if before_publish is not None:
        before_publish()
    _check_deadline(deadline, cancel_file)
    # The hard link is exclusive and does not allocate another database copy.
    # Unsupported filesystems fail with the verified partial left for review.
    with stage("publish"):
        if finish_existing:
            finish_existing()
        else:
            os.link(partial, output)
            partial.unlink()
    return sha256


def _backup(source, output, integrity_check, max_seconds, pin_wal_snapshot, cancel_file, cleanup):
    # Invalid limits fail before any filesystem or database access.
    started = time.monotonic()
    deadline = _deadline(max_seconds, started)
    if pin_wal_snapshot and max_seconds is None:
        raise ValueError("pinned WAL snapshot requires a finite max_seconds")
    source = source.expanduser().resolve()
    output = output.expanduser().resolve()
    partial = output.with_name(f"{output.name}.partial")
    if not source.is_file():
        raise ValueError(f"source database does not exist: {source}")
    if output.exists():
        raise ValueError(f"refusing to overwrite existing backup: {output}")
    if partial.exists():
        raise ValueError(f"partial backup already exists: {partial}")
    if not output.parent.is_dir():
        raise ValueError(f"backup directory does not exist: {output.parent}")
    if source == output or source == partial:
        raise ValueError("source and backup paths must be different")
    if integrity_check not in {"quick", "full"}:
        raise ValueError("integrity_check must be quick or full")
    # One copy plus a small working reserve. Independent restore needs additional
    # separately verified capacity; this check is not a complete rollback gate.
    if shutil.disk_usage(output.parent).free < source.stat().st_size + 64 * 1024 * 1024:
        raise ValueError("insufficient free space for backup and working reserve")

    source_uri = source.as_uri() + "?mode=ro"
    source_db = None
    destination_db = None
    last_reported = -1
    source_snapshot_active = False

    def query_should_abort() -> int:
        if source_snapshot_active:
            try:
                check_copy_budget()
            except (OSError, ValueError, RuntimeError):
                return 1
        return int(
            (deadline is not None and time.monotonic() >= deadline)
            or (cancel_file is not None and cancel_file.exists())
        )

    def check_copy_budget() -> None:
        _check_deadline(deadline, cancel_file)
        if pin_wal_snapshot:
            wal = source.with_name(source.name + "-wal")
            try:
                wal_bytes = wal.stat().st_size
            except FileNotFoundError:
                wal_bytes = 0
            if wal_bytes > WAL_SNAPSHOT_LIMIT_BYTES:
                raise RuntimeError("WAL snapshot size limit exceeded; reader will close")
            if shutil.disk_usage(source.parent).free < WAL_SNAPSHOT_LIMIT_BYTES:
                raise RuntimeError("WAL snapshot free-space reserve exhausted; reader will close")

    def progress(status: int, remaining: int, total: int) -> None:
        nonlocal last_reported
        check_copy_budget()
        if total <= 0:
            return
        additional = max(0, total * page_size - partial.stat().st_size)
        if remaining and shutil.disk_usage(output.parent).free < additional + 64 * 1024**2:
            raise ValueError("insufficient free space to finish the reserved backup")
        percent = int(((total - remaining) * 100) / total)
        bucket = min(100, (percent // 10) * 10)
        if bucket != last_reported:
            last_reported = bucket
            print(
                json.dumps(
                    {
                        "phase": "backup",
                        "percent": bucket,
                        "remaining_pages": remaining,
                        "total_pages": total,
                        "sqlite_status": status,
                    },
                    sort_keys=True,
                ),
                file=sys.stderr,
                flush=True,
            )

    try:
        check_copy_budget()
        source_db = sqlite3.connect(source_uri, uri=True, timeout=min(60, max_seconds or 60))
        source_db.execute("PRAGMA query_only = ON")
        if deadline is not None or cancel_file is not None:
            source_db.set_progress_handler(query_should_abort, 1000)
        if pin_wal_snapshot:
            # Explicit opt-in only: a WAL read transaction pins one snapshot while
            # concurrent writers keep using WAL. Never change the source's mode.
            # Check duration and observed WAL/free space cooperatively. Close
            # releases the reader on success, cancellation, pressure, or error.
            if source_db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                raise ValueError("pinned snapshot requires an already-WAL source")
            source_db.execute("BEGIN")
            source_snapshot_active = True
        source_snapshot = _database_snapshot(source_db)
        # Committed WAL pages can extend the logical DB beyond its main file.
        page_size = source_db.execute("PRAGMA page_size").fetchone()[0]
        logical_bytes = source_db.execute("PRAGMA page_count").fetchone()[0] * page_size
        if shutil.disk_usage(output.parent).free < logical_bytes + 64 * 1024**2:
            raise ValueError("insufficient free space for logical backup and working reserve")
        check_copy_budget()
        # Reserve exclusively. A concurrent invocation must never open/truncate
        # another backup's partial. Keep failed partials for operator inspection.
        _reserve_partial(partial, cleanup)
        destination_db = sqlite3.connect(partial.as_uri() + "?mode=rw", uri=True, timeout=1)
        source_db.backup(
            destination_db,
            pages=4096,
            progress=progress,
            sleep=0.05,
        )
        destination_db.commit()
    finally:
        if destination_db is not None:
            destination_db.close()
        if source_db is not None:
            source_db.close()
        source_snapshot_active = False

    _check_deadline(deadline, cancel_file)
    verification_db = sqlite3.connect(partial.as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        verification_db.execute("PRAGMA query_only = ON")
        if deadline is not None or cancel_file is not None:
            verification_db.set_progress_handler(query_should_abort, 1000)
        pragma = "PRAGMA quick_check" if integrity_check == "quick" else "PRAGMA integrity_check"
        integrity_rows = verification_db.execute(pragma).fetchall()
        integrity_result = "ok" if integrity_rows == [("ok",)] else repr(integrity_rows)
        backup_snapshot = _database_snapshot(verification_db)
    finally:
        verification_db.close()
    if integrity_result != "ok":
        raise ValueError(
            f"backup integrity check failed; partial preserved at {partial}: "
            f"{integrity_result}"
        )
    if backup_snapshot != source_snapshot:
        raise ValueError(
            "backup snapshot differs from source; partial preserved at "
            f"{partial}: source={source_snapshot} backup={backup_snapshot}"
        )

    sha256 = _publish_verified_partial(partial, output, deadline, cancel_file)
    return {
        "contract_version": "omi.sqlite-backup.v1",
        "source": str(source),
        "output": str(output),
        "size_bytes": output.stat().st_size,
        "source_logical_bytes": logical_bytes,
        "sha256": sha256,
        "integrity_check": integrity_result,
        "source_snapshot_mode": "bounded_wal_read_transaction" if pin_wal_snapshot else "incremental_online",
        "snapshot": backup_snapshot,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "boundaries": [
            "source_opened_read_only",
            "existing_output_is_never_overwritten",
            "backup_is_published_only_after_integrity_and_snapshot_match",
        ],
    }


def _compact_snapshot(db, count_tables, check_budget):
    inventory = db.execute("PRAGMA main.table_list").fetchall()
    tables = {row[1]: row[2] for row in inventory if row[2] != "view" and row[1] != "sqlite_schema"}
    selected_tables = set(tables) if count_tables is None else set(count_tables)
    missing = sorted(selected_tables - tables.keys())
    if missing:
        raise ValueError(f"requested count tables are absent: {missing}")
    counts = {}
    # Count both virtual and shadow tables. A virtual count follows its loaded
    # module's SELECT semantics. An unavailable module or failed count is an
    # error rather than an omission from the verification receipt.
    for name in sorted(selected_tables):
        check_budget()
        quoted = '"' + name.replace('"', '""') + '"'
        counts[name] = db.execute(f"SELECT COUNT(*) FROM main.{quoted}").fetchone()[0]
    check_budget()

    rowid_unqualified = []
    for _, name, kind, _, without_rowid, *_ in sorted(inventory):
        if name.startswith("sqlite_") or without_rowid or kind == "view":
            continue
        pk = db.execute('SELECT type FROM pragma_table_info(?, \'main\') WHERE pk > 0', (name,)).fetchall()
        # INTEGER PRIMARY KEY DESC has a separate PK index and is not an alias.
        pk_index = db.execute("SELECT 1 FROM pragma_index_list(?, 'main') WHERE origin='pk'", (name,)).fetchone()
        if kind == "virtual" or [column[0].upper() for column in pk] != ["INTEGER"] or pk_index:
            rowid_unqualified.append(name)

    versions = (db.execute("SELECT version_num FROM main.alembic_version ORDER BY version_num").fetchall()
                if "alembic_version" in tables else [])
    sequences = (db.execute("SELECT name,seq FROM main.sqlite_sequence ORDER BY name,seq").fetchall()
                 if "sqlite_sequence" in tables else [])
    return {
        "schema_sha256": _schema_sha256(db),
        "tables": dict(sorted(tables.items())),
        "counts": counts,
        "alembic_versions": [row[0] for row in versions],
        "autoincrement_sequences": [list(row) for row in sequences],
        "database_header": {
            name: db.execute(f"PRAGMA main.{name}").fetchone()[0]
            for name in ("application_id", "user_version", "encoding", "auto_vacuum", "page_size")
        },
        "tables_with_unqualified_implicit_rowid": sorted(rowid_unqualified),
    }


def _sqlite_workspace_dir(db) -> Path:
    explicit = db.execute("PRAGMA temp_store_directory").fetchone()
    if explicit and explicit[0]:
        return Path(explicit[0]).resolve(strict=True)
    if os.name == "nt":
        # The standard SQLite Win32 VFS uses the system temporary directory.
        import ctypes

        path = ctypes.create_unicode_buffer(32768)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        length = kernel32.GetTempPathW(len(path), path)
        if not 0 < length < len(path):
            raise OSError("cannot resolve the SQLite Win32 VFS temporary directory")
        return Path(path.value).resolve(strict=True)
    for folder in (os.environ.get("SQLITE_TMPDIR"), os.environ.get("TMPDIR"), "/var/tmp", "/usr/tmp", "/tmp", "."):
        if folder and Path(folder).is_dir() and os.access(folder, os.W_OK | os.X_OK):
            return Path(folder).resolve(strict=True)
    raise OSError("cannot resolve a writable SQLite VFS temporary directory")


def _require_no_sidecars(path: Path) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        if os.path.lexists(sidecar):
            raise ValueError(f"unexpected SQLite destination sidecar: {sidecar}")


def _check_partial_identity(partial: Path, identity: os.stat_result, *, links=1) -> os.stat_result:
    current = partial.lstat()
    if not os.path.samestat(identity, current) or current.st_nlink != links:
        raise RuntimeError("compact-copy partial identity changed; preserved for inspection")
    return current


def _stamp(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _regular_file(path, links=1):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_nlink != links or not info.st_ino):
        raise RuntimeError(f"compact checkpoint file identity unknown: {path}")
    return info


def _save_vacuum_stage(path, value, replace):
    temporary = path.with_name(path.name + "." + uuid4().hex + ".new")
    with temporary.open("x", encoding="utf-8") as writer:
        json.dump(value, writer, sort_keys=True)
        writer.flush()
        os.fsync(writer.fileno())
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        if not kernel.MoveFileExW(str(temporary), str(path), 8 | int(replace)):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
            temporary.unlink()
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class _FrozenVacuumStage:
    """An allocation may be redone. Only a closed, flushed vacuum may be reused."""

    def __init__(self, request_id, source, output, partial):
        _require_no_sidecars(source)
        self.file = output.with_name(output.name + ".vacuum.json")
        self.partial = partial
        self.binding = {"contract_version": "omi.sqlite-compact-stage.v1", "request_id": request_id,
                        "source": str(source), "source_stamp": _stamp(_regular_file(source)),
                        "output": str(output), "partial": str(partial)}
        self.saved = {}
        self.receipt_id = None
        if os.path.lexists(self.file):
            self.receipt_id = _stamp(_regular_file(self.file))[:2]
            self.saved = json.loads(self.file.read_text(encoding="utf-8"))
            if (any(self.saved.get(k) != v for k, v in self.binding.items())
                    or self.saved.get("phase") not in {"ALLOCATED", "VACUUM_DURABLE"}):
                raise RuntimeError("compact checkpoint request, source, path or phase changed")
        self.durable = self.saved.get("phase") == "VACUUM_DURABLE"
        self.published = os.path.lexists(output)
        self.double_link = self.published and os.path.lexists(partial)
        self.candidate = output if self.published else partial
        if self.published and not self.durable:
            raise ValueError("compact-copy destination already exists without durable vacuum checkpoint")
        if self.double_link and not os.path.samestat(partial.lstat(), output.lstat()):
            raise RuntimeError("compact checkpoint publication collision")
        if os.path.lexists(self.candidate):
            info = _regular_file(self.candidate, 2 if self.double_link else 1)
            if not self.saved or self.saved["partial_stamp"][:2] != _stamp(info)[:2]:
                raise RuntimeError("compact checkpoint cannot identify existing file")
            if self.durable and self.saved["partial_stamp"] != _stamp(info):
                raise RuntimeError("durable vacuum bytes or timestamp changed")
        elif self.durable:
            raise RuntimeError("durable vacuum checkpoint has no matching file")

    def discard_incomplete(self):
        if self.saved and not self.durable and os.path.lexists(self.partial):
            current = _regular_file(self.partial)
            if self.saved["partial_stamp"][:2] != _stamp(current)[:2]:
                raise RuntimeError("compact checkpoint cannot discard unknown allocation")
            _discard_reservation(self.partial, current)

    def save(self, phase, stamp, timings):
        if self.saved and (self.receipt_id != _stamp(_regular_file(self.file))[:2]
                           or json.loads(self.file.read_text(encoding="utf-8")) != self.saved):
            raise RuntimeError("compact checkpoint receipt changed")
        updated = {**self.binding, "phase": phase, "partial_stamp": _stamp(stamp),
                   "phase_timings": dict(timings), "updated_at": datetime.now(timezone.utc).isoformat()}
        _save_vacuum_stage(self.file, updated, replace=bool(self.saved))
        self.receipt_id = _stamp(_regular_file(self.file))[:2]
        self.saved = updated


def _compact_copy(source, output, max_seconds, cancel_file, cleanup, count_tables, workspace_reserve,
                  frozen_request_id, read_cache_kib, read_mmap_bytes):
    started = time.monotonic()
    deadline = _deadline(max_seconds, started)
    if sqlite3.sqlite_version_info < (3, 37, 0):
        raise ValueError("compact-copy requires SQLite 3.37 or later for table inventory")
    _check_deadline(deadline, cancel_file)
    source = source.expanduser().resolve()
    requested = output.expanduser()
    output = requested.parent.resolve(strict=True) / requested.name
    partial = output.with_name(f"{output.name}.partial")
    if not source.is_file() or not output.parent.is_dir():
        raise ValueError("compact-copy requires an existing source file and destination directory")
    frozen = _FrozenVacuumStage(frozen_request_id, source, output, partial) if frozen_request_id else None
    resume = bool(frozen and frozen.durable)
    candidate = frozen.candidate if resume else partial
    links = 2 if resume and frozen.double_link else 1
    for path in (output, partial):
        if not frozen and os.path.lexists(path):
            raise ValueError(f"compact-copy destination already exists: {path}")
        _require_no_sidecars(path)
    source_stat = source.stat()
    abort = None
    next_space_check = started
    timings = {}
    effective_settings = {}

    @contextmanager
    def stage(name, **fields):
        began = time.monotonic()
        event = {"phase": name, "started_at": datetime.now(timezone.utc).isoformat(), **fields}
        print(json.dumps({**event, "event": "start"}), file=sys.stderr, flush=True)
        try:
            yield
        except BaseException as exc:
            event["error_type"] = type(exc).__name__
            raise
        finally:
            event.update(ended_at=datetime.now(timezone.utc).isoformat(), elapsed_seconds=round(time.monotonic()-began, 3))
            timings[name] = event
            print(json.dumps({**event, "event": "end"}), file=sys.stderr, flush=True)

    def configure_read(conn, role):
        if read_cache_kib is not None:
            conn.execute(f"PRAGMA main.cache_size={-read_cache_kib}")
        if read_mmap_bytes is not None:
            conn.execute(f"PRAGMA main.mmap_size={read_mmap_bytes}")
        mmap = conn.execute("PRAGMA main.mmap_size").fetchone()
        effective_settings[role] = {"cache_size": conn.execute("PRAGMA main.cache_size").fetchone()[0],
                                    "mmap_bytes": mmap[0] if mmap else None}
        print(json.dumps({"phase": "read_settings", "role": role, **effective_settings[role]}), file=sys.stderr, flush=True)

    def check_foreign_keys(conn, label):
        with closing(conn.execute("PRAGMA main.foreign_key_check")) as cursor:
            violation = cursor.fetchone()
        if violation is not None:
            raise ValueError(f"compact-copy {label} foreign key check failed: {violation!r}")

    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=min(60, max_seconds or 60))) as db:
        configure_read(db, "source")
        data_version = db.execute("PRAGMA main.data_version").fetchone()[0]
        journal = db.execute("PRAGMA main.journal_mode").fetchone()[0]
        if frozen and journal != "delete":
            raise ValueError("resumable compact-copy requires an offline source in DELETE journal mode")
        page_size = db.execute("PRAGMA main.page_size").fetchone()[0]
        page_count = db.execute("PRAGMA main.page_count").fetchone()[0]
        free_pages = db.execute("PRAGMA main.freelist_count").fetchone()[0]
        used_bytes = (page_count - free_pages) * page_size
        workspace = _sqlite_workspace_dir(db)
        shared_volume = workspace.stat().st_dev == output.parent.stat().st_dev
        target_free = shutil.disk_usage(output.parent).free
        workspace_free = target_free if shared_volume else shutil.disk_usage(workspace).free
        # Used pages estimate the new database. The reserve is initial headroom
        # for SQLite's transient workspace, not a bound on sorter spill.
        allocated = partial.stat().st_size if frozen and not resume and partial.exists() else 0
        needed_target = page_size + (workspace_reserve if shared_volume else 0)
        if not resume:
            needed_target += max(0, used_bytes - allocated)
        if target_free < needed_target or (not shared_volume and workspace_free < workspace_reserve):
            raise ValueError("insufficient free space for compact-copy used pages and SQLite workspace")

        def check_source():
            if frozen:
                _require_no_sidecars(source)
            version = db.execute("PRAGMA main.data_version").fetchone()[0]
            current = source.stat()
            if (version != data_version or not os.path.samestat(source_stat, current)
                    or current.st_size != source_stat.st_size or current.st_mtime_ns != source_stat.st_mtime_ns):
                raise RuntimeError("compact-copy source changed during snapshot verification")

        def check_budget():
            nonlocal next_space_check
            _check_deadline(deadline, cancel_file)
            now = time.monotonic()
            if now >= next_space_check:
                next_space_check = now + 1
                if (shutil.disk_usage(output.parent).free < page_size
                        or (not shared_volume and shutil.disk_usage(workspace).free < page_size)):
                    raise OSError("insufficient free space while running compact-copy")

        def progress():
            nonlocal abort
            try:
                check_budget()
            except OSError as exc:
                abort = exc
                return 1
            return 0

        db.set_progress_handler(progress, 10_000)
        try:
            with stage("source_foreign_keys"):
                check_foreign_keys(db, "source")
            with stage("source_metadata_and_counts"):
                source_snapshot = _compact_snapshot(db, count_tables, check_budget)
            check_source()
            check_budget()
            if resume:
                identity = _regular_file(candidate, links)
                if _stamp(identity) != frozen.saved["partial_stamp"]:
                    raise RuntimeError("durable vacuum changed before verification")
                for name in ("vacuum_into", "vacuum_fsync"):
                    timings[name] = frozen.saved["phase_timings"][name]
                print(json.dumps({"phase": "vacuum_durable_reused", "request_id": frozen_request_id,
                                  "size": identity.st_size}), file=sys.stderr, flush=True)
            else:
                if frozen:
                    frozen.discard_incomplete()
                identity = _reserve_partial(partial, None if frozen else cleanup)
                if frozen:
                    frozen.save("ALLOCATED", identity, timings)
                with stage("vacuum_into", source_used_page_bytes=used_bytes), ExitStack() as vacuum_context:
                    # Keep the source observer across copy/verification. Close the
                    # actual VACUUM handle before recording a reusable file.
                    worker = db
                    if frozen:
                        worker = vacuum_context.enter_context(closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True)))
                        configure_read(worker, "vacuum_source")
                        worker.set_progress_handler(progress, 10_000)
                    if worker.in_transaction:
                        raise RuntimeError("compact-copy requires an idle source connection")
                    _check_partial_identity(partial, identity)
                    _require_no_sidecars(partial)
                    worker.execute("VACUUM INTO ?", (partial.as_uri() + "?mode=rw",)).close()
                check_source()
                if frozen:
                    with stage("vacuum_fsync"), partial.open("r+b") as durable:
                        if not os.path.samestat(os.fstat(durable.fileno()), identity):
                            raise RuntimeError("compact-copy partial identity changed before fsync")
                        os.fsync(durable.fileno())
                    _require_no_sidecars(partial)
                    frozen.save("VACUUM_DURABLE", _check_partial_identity(partial, identity), timings)
                check_budget()
            verified_stat = _check_partial_identity(candidate, identity, links=links)
            _require_no_sidecars(candidate)
            with closing(sqlite3.connect(candidate.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)) as verification:
                configure_read(verification, "verify")
                verification.execute("PRAGMA query_only = ON")
                verification.set_progress_handler(progress, 10_000)
                with stage("output_foreign_keys", output_bytes=verified_stat.st_size):
                    check_foreign_keys(verification, "output")
                with stage("output_integrity"), closing(verification.execute("PRAGMA main.integrity_check")) as cursor:
                    integrity = cursor.fetchmany(2)
                    if integrity != [("ok",)]:
                        raise ValueError(f"compact-copy integrity check failed: {integrity!r}")
                with stage("output_metadata_and_counts"):
                    snapshot = _compact_snapshot(verification, count_tables, check_budget)
                    if snapshot != source_snapshot:
                        differences = sorted(key for key in snapshot if snapshot[key] != source_snapshot[key])
                        raise ValueError(f"compact-copy snapshot differs from source: {differences}")
                    output_pages = verification.execute("PRAGMA main.page_count").fetchone()[0]
                    output_freelist = verification.execute("PRAGMA main.freelist_count").fetchone()[0]
                    if output_pages * page_size != verified_stat.st_size:
                        raise ValueError("compact-copy output page count differs from file size")

            def before_publish():
                check_source()
                check_budget()
                for path in (output, partial):
                    _require_no_sidecars(path)
                current = _check_partial_identity(candidate, identity, links=links)
                if current.st_size != verified_stat.st_size or current.st_mtime_ns != verified_stat.st_mtime_ns:
                    raise RuntimeError("compact-copy partial changed after verification")

            def finish_existing():
                if frozen.double_link:
                    _check_partial_identity(partial, identity, links=2)
                    partial.unlink()

            sha256 = _publish_verified_partial(candidate, output, deadline, cancel_file, before_publish=before_publish,
                stage=stage, finish_existing=finish_existing if resume and frozen.published else None)
        except sqlite3.Error as exc:
            if abort is not None:
                raise abort from exc
            raise

    return {
        "contract_version": "omi.sqlite-compact-copy.v1",
        "mode": "compact-copy",
        "source": str(source),
        "output": str(output),
        "size_bytes": verified_stat.st_size,
        "source_logical_bytes": page_count * page_size,
        "source_used_page_bytes": used_bytes,
        "source_freelist_pages": free_pages,
        "output_freelist_pages": output_freelist,
        "space_preflight": {
            "target_free_bytes": target_free,
            "target_required_bytes": needed_target,
            "sqlite_workspace_directory": str(workspace),
            "workspace_free_bytes": workspace_free,
            "workspace_reserve_bytes": workspace_reserve,
            "shared_target_workspace_volume": shared_volume,
        },
        "sha256": sha256,
        "integrity_check": "ok",
        "foreign_key_check": "ok",
        "source_foreign_key_check": "ok",
        "phase_timings": timings,
        "read_settings": effective_settings,
        "resumed_durable_vacuum": resume,
        "snapshot": snapshot,
        "count_validation": {
            "scope": "all_persistent_tables" if count_tables is None else "explicit_subset",
            "checked_table_count": len(snapshot["counts"]),
            "persistent_table_count": len(snapshot["tables"]),
        },
        "source_journal_mode": journal,
        "source_snapshot_mode": "vacuum_into_transactional_snapshot",
        "source_change_observation": "none_observed_through_prepublish",
        "source_writer_exclusion_verified": False,
        "live_cutover_performed": False,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "boundaries": [
            "source_opened_read_only",
            "published_output_is_a_snapshot",
            "implicit_rowids_are_not_an_identity_contract",
            "logical_content_relies_on_sqlite_vacuum_into_contract",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Create a consistent, verified SQLite backup. The source is opened "
            "read-only and the final path is published only after verification."
        )
    )
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mode", choices=("backup", "compact-copy"), default="backup",
                        help="Published snapshot type. compact-copy uses VACUUM INTO and a full integrity check.")
    parser.add_argument("--count-table", action="append",
                        help="In compact-copy, limit exact source/output row counts to named tables (repeatable). Default counts all persistent tables.")
    parser.add_argument("--compact-workspace-bytes", type=int,
                        help="Initial SQLite temp-workspace reserve for compact-copy, default 64 MiB.")
    parser.add_argument("--pin-wal-snapshot", action="store_true",
                        help="Pin an existing WAL read snapshot; requires --max-seconds. Abort at progress checks if observed WAL exceeds 2 GiB.")
    parser.add_argument("--cancel-file", type=Path,
                        help="Stop cooperatively if this operator-owned marker appears; never kills a process.")
    parser.add_argument(
        "--max-seconds", type=float, default=None,
        help="Cooperative copy/check/hash deadline; never kills a process. Failed partials remain.",
    )
    parser.add_argument(
        "--integrity-check",
        choices=("quick", "full"),
        help="Default is quick for backup and full for compact-copy.",
    )
    args = parser.parse_args()

    try:
        summary = backup_sqlite_database(
            source=args.source,
            output=args.output,
            integrity_check=args.integrity_check,
            max_seconds=args.max_seconds,
            pin_wal_snapshot=args.pin_wal_snapshot,
            cancel_file=args.cancel_file,
            mode=args.mode,
            count_tables=tuple(args.count_table) if args.count_table is not None else None,
            compact_workspace_bytes=args.compact_workspace_bytes,
        )
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
