"""Private offline steps of the Launcher ApplyUpdate owner. No standalone entry."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import time
from uuid import UUID, uuid4


CHUNK = 8 * 1024 * 1024


def normal_path(path):
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("COMPACT_ABSOLUTE_PATH_REQUIRED")
    for part in (path, *path.parents):
        if part.exists() or part.is_symlink():
            attrs = part.lstat()
            if part.is_symlink() or getattr(attrs, "st_file_attributes", 0) & 0x400:
                raise ValueError("COMPACT_PATH_ALIAS")
            if stat.S_ISREG(attrs.st_mode) and attrs.st_nlink != 1:
                raise ValueError("COMPACT_FILE_LINKED")


def stamp(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def move(source, destination, *, replace=False):
    """Same-volume rename with Windows write-through; never copy across volumes."""
    import ctypes
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.MoveFileExW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.DWORD]
    if not kernel.MoveFileExW(str(source), str(destination), 8 | int(replace)):
        raise ctypes.WinError(ctypes.get_last_error())


def save(path, value, *, replace=True):
    tmp = path.with_name(path.name + "." + uuid4().hex + ".new")
    with tmp.open("x", encoding="utf-8") as output:
        json.dump(value, output, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    move(tmp, path, replace=replace)


@contextmanager
def guard(path, *, create=False, writing=False, allow_rename=False):
    """Kernel sharing denies writers. A returning file also denies readers."""
    import ctypes
    from ctypes import wintypes as w
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    share = (0 if writing else 1) | (4 if allow_rename else 0)
    access = 0xC0000000 if writing else 0x80000000
    handle = kernel.CreateFileW(str(path), access, share, None, 1 if create else 3, 0x80, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_RDWR if writing else os.O_RDONLY))
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(descriptor, "r+b" if writing else "rb", buffering=0) as file:
        yield file


def read_db(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)


def journal_snapshot(path):
    """Digest stable keys and stored Journal hashes; never deserialize all payloads."""
    queries = {
        "journal": """SELECT revision_id,creation_id,revision,payload_hash,writer_format
            FROM research_trade_proposal_version ORDER BY revision_id""",
        "evidence": """SELECT revision_id,json_extract(summary_json,'$.evidence_hash')
            FROM research_proposal_list_revision ORDER BY revision_id""",
        "references": "SELECT owner,source_key,token FROM research_retention_ref ORDER BY owner,source_key,token",
        "expired": "SELECT * FROM research_proposal_expired ORDER BY creation_id",
        "backlog": "SELECT * FROM research_screen_backlog ORDER BY id",
        "predecessor": "SELECT * FROM research_screen_predecessor ORDER BY revision_id,source_id",
        "due": "SELECT * FROM research_screen_due ORDER BY creation_id",
        "cursor": "SELECT * FROM research_proposal_retention_cursor ORDER BY id",
        "dirty": "SELECT * FROM research_retention_dirty ORDER BY generation",
    }
    result = {}
    with closing(read_db(path)) as db:
        for name, query in queries.items():
            digest = hashlib.sha256()
            count = 0
            for row in db.execute(query):
                digest.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
                count += 1
            result[name] = [count, digest.hexdigest()]
    return result


def settled(path, at=None):
    from app.research.trade_journal import utc_text
    with closing(read_db(path)) as db:
        return (db.execute("SELECT phase,exceptions FROM research_screen_backlog WHERE id=1").fetchone() == ("settled", 0)
                and not db.execute("SELECT 1 FROM research_retention_dirty LIMIT 1").fetchone()
                and not db.execute("SELECT 1 FROM research_screen_due WHERE check_at<=? LIMIT 1",
                                   (utc_text(at or datetime.now(timezone.utc)),)).fetchone())


def retained_inventory(path, at):
    from collections import Counter
    from app.market.exchange_calendar_cache import exchange_calendar_read_scope
    from app.research.screen_reclamation import plan
    counts = Counter()
    with closing(read_db(path)) as db, exchange_calendar_read_scope():
        cursor = db.execute("""SELECT creation_id FROM research_proposal_list_revision
            WHERE revision=1 AND market='TW' AND origin='OMI_SCREEN' ORDER BY creation_id""")
        for (key,) in cursor:
            decision = plan(db, key, at)
            counts[decision.get("reason",decision["status"])] += 1
    return dict(counts)


def drain(path, progress):
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from app.jobs.research_retention import run_cycle
    from app.config import settings
    from app.research.journal_storage import transaction_bytes

    if not settings.tw_screen_reclamation_enabled:
        raise RuntimeError("COMPACT_RETENTION_DISABLED")
    # One reusable connection on the stopped owner. Each call to the original
    # Journal still reserves/commits exactly one chain per writer transaction.
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(path.as_uri()+"?mode=rw", uri=True, timeout=30))
    @event.listens_for(engine, "connect")
    def enable_keys(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")
    factory = sessionmaker(bind=engine)
    try:
        samples = []
        with engine.connect() as session:
            page_size = session.exec_driver_sql("PRAGMA page_size").scalar_one()
            default_cache = session.exec_driver_sql("PRAGMA cache_size").scalar_one()
            default_checkpoint = session.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one()
        configs = {"default":(default_cache,default_checkpoint),
                   "chain_sized":(-(transaction_bytes() // 1024),max(1,transaction_bytes() // page_size))}
        selected = "default"
        while not settled(path):
            # Compare successful purging slices on this disk. The freezer has no
            # market writers. Keep per-chain commits and SQLite's durability level.
            profile = ("default","chain_sized","chain_sized","default")[len(samples)] if len(samples)<4 else selected
            cache, checkpoint = configs[profile]
            with engine.connect() as session:
                session.exec_driver_sql(f"PRAGMA cache_size={cache}")
                session.exec_driver_sql(f"PRAGMA wal_autocheckpoint={checkpoint}")
            result = run_cycle(factory, time_budget_seconds=10, tw_screen_only=True)
            if len(samples)<4 and result.get("purged",0)>0:
                samples.append({"profile":profile,"purged":result["purged"],"bytes":result["payload_bytes"],
                                "seconds":result["elapsed_seconds"],"timings_seconds":result["timings_seconds"]})
                if len(samples)==4:
                    def throughput(name):
                        runs = [s for s in samples if s["profile"]==name]
                        return sum(s["bytes"] for s in runs)/sum(s["seconds"] for s in runs)
                    selected = max(configs, key=throughput)
            progress("DRAINING", cycle=result, sqlite_profiles=samples, selected_profile=selected,
                     active_cache_size=cache,active_wal_autocheckpoint=checkpoint)
            if result["errors"] or result.get("reencoding", {}).get("errors"):
                raise RuntimeError("COMPACT_RETENTION_ERROR")
            if result["status"] == "writer_busy" or result.get("backlog", {}).get("phase") == "attention_required":
                raise RuntimeError("COMPACT_DRAIN_REQUIRES_INSPECTION")
    finally:
        engine.dispose()


def offline_checkpoint(path):
    with closing(sqlite3.connect(path.as_uri()+"?mode=rw", uri=True, isolation_level=None, timeout=30)) as db:
        result = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if result[0] or db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise RuntimeError("COMPACT_SQLITE_CONNECTIONS_NOT_DRAINED")
    sidecars_absent(path)


def sidecars_absent(path):
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RuntimeError("COMPACT_SQLITE_SIDECAR_PRESENT")


def frozen_read_budget():
    """Two simultaneous readers may each grow their private page cache."""
    import ctypes
    from ctypes import wintypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
            (name, ctypes.c_ulonglong) for name in (
                "total", "available", "page_total", "page_available",
                "virtual_total", "virtual_available", "extended_available")]

    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise ctypes.WinError()
    # Leave at least three quarters of observed available RAM for the OS,
    # file cache, and other applications even if both page caches fill.
    return {"available_bytes": memory.available, "cache_kib_per_reader": max(1, memory.available // (8 * 1024)),
            "requested_mmap_bytes": 2147418112}


class CompactOperation:
    def __init__(self, database, directory, volume, request):
        if str(UUID(request)) != request:
            raise ValueError("COMPACT_REQUEST_ID_INVALID")
        self.request = request
        self.db = database
        self.state_file = directory / (request + ".compact.json")
        self.fence = database.parent / ".omi-compact-fence.json"
        self.work = volume / ("OMI-compact-" + request)
        self.copy = self.work / database.name
        self.returning = database.with_name(database.name + "." + request + ".returning")
        self.placeholder = database.with_name(database.name + "." + request + ".fence")
        self.displaced = database.with_name(database.name + "." + request + ".displaced")
        for path in (database, self.state_file, self.fence, self.copy, self.returning, self.placeholder, self.displaced):
            normal_path(path)
        self.state = {"request_id": request, "database": str(database), "working_copy": str(self.copy),
                      "phase": "INTENT"}
        if self.state_file.exists():
            prior = json.loads(self.state_file.read_text(encoding="utf-8"))
            if any(prior.get(k) != self.state[k] for k in ("request_id","database","working_copy")):
                raise ValueError("COMPACT_RECEIPT_TARGET_MISMATCH")
            self.state = prior

    def progress(self, phase, **fields):
        self.state.update(fields, phase=phase, updated_at=datetime.now(timezone.utc).isoformat())
        save(self.state_file, self.state)

    def repair_daily_lineage(self, digest):
        """Consume a reviewed row manifest inside the original stopped operation."""
        import gzip
        from app.market.daily_price_transaction import finish_orphaned_daily_lineage_cascades

        prior = self.state.get("daily_lineage_repair", {})
        if prior.get("digest") == digest and prior.get("completed"):
            return
        if (self.state["phase"] not in ("COMPACTING", "DAILY_LINEAGE_REPAIR_INTENT")
                or self.state.get("copy_intent") or self.state.get("verified")
                or json.loads(self.fence.read_text(encoding="utf-8")) != self.request):
            raise RuntimeError("LINEAGE_REPAIR_OUTSIDE_FROZEN_SOURCE")
        recovering = self.state["phase"] == "DAILY_LINEAGE_REPAIR_INTENT"
        if recovering and prior.get("digest") != digest:
            raise RuntimeError("LINEAGE_REPAIR_EVIDENCE_CHANGED")
        original = self.state["original"]
        current = stamp(self.db)
        generation = self.work / self.state["generation"]
        normal_path(generation)
        if (generation.parent != self.work or stamp(self.work)[:2] != self.state["workspace_id"]
                or stamp(generation)[:2] != self.state["generation_id"] or any(generation.iterdir())
                or current[:2] != original[:2] or (not recovering and current != original)):
            raise RuntimeError("LINEAGE_REPAIR_SOURCE_OR_GENERATION_CHANGED")
        evidence = self.state_file.with_name(self.request + ".daily-lineage-evidence.json.gz")
        normal_path(evidence)
        with guard(evidence, writing=True) as archive:
            os.fsync(archive.fileno())
            raw = gzip.decompress(archive.read())
        if hashlib.sha256(raw).hexdigest() != digest:
            raise RuntimeError("LINEAGE_REPAIR_EVIDENCE_CHANGED")
        manifest = json.loads(raw)
        if (manifest["request_id"] != self.request or manifest["source_stamp"] != original
                or manifest["table"] != "market_daily_price_lineage" or manifest["reason"] != "missing_cascade_parent"):
            raise RuntimeError("LINEAGE_REPAIR_EVIDENCE_SCOPE_INVALID")
        inventory = self.state_file.with_name(self.request + ".source-fk-inventory.jsonl")
        normal_path(inventory)
        records = [json.loads(line) for line in inventory.read_text(encoding="utf-8").splitlines()]
        count = len(manifest["rows"])
        checked = {r["table"] for r in records if r["phase"] == "table_done"}
        broken = [(r["table"], g["parent"], g["count"]) for r in records if r["phase"] == "table_done"
                  for g in r["groups"]]
        if (records[0].get("source") != original or records[-1].get("phase") != "complete"
                or records[0]["tables"] != len(checked) or records[-1]["tables"] != len(checked)
                or records[-1]["violations"] != count or broken != [(manifest["table"], "market_daily_price", count)]):
            raise RuntimeError("LINEAGE_REPAIR_FOREIGN_KEY_INVENTORY_UNVERIFIED")
        intent = {"digest": digest, "source_stamp": original, "row_count": count, "evidence": str(evidence)}
        if not recovering:
            sidecars_absent(self.db)
            self.progress("DAILY_LINEAGE_REPAIR_INTENT", daily_lineage_repair=intent)
        start = time.monotonic()
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=rw", uri=True, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            if stamp(self.db)[:2] != original[:2] or (not recovering and stamp(self.db) != original):
                raise RuntimeError("LINEAGE_REPAIR_SOURCE_CHANGED")
            result = finish_orphaned_daily_lineage_cascades(db, manifest, recovering=recovering)
        self.progress("DAILY_LINEAGE_REPAIRED", frozen_sweep_started=False, daily_lineage_repair={
            **intent, **result, "completed": True, "seconds": round(time.monotonic()-start, 3),
            "source_after": stamp(self.db), "mapping_counts": manifest["counts"]})

    def confirm_returned(self):
        """After publication and before the successor, verify in place without recreating a fence."""
        if self.state["phase"] != "C_VERIFIED" or self.fence.exists():
            raise RuntimeError("COMPACT_RETURN_UNCONFIRMED")
        with guard(self.db) as current:
            sidecars_absent(self.db)
            if (stamp(self.db)[:2] != self.state["return_id"]
                    or hashlib.file_digest(current,"sha256").hexdigest() != self.state["verified"]["sha256"]):
                raise RuntimeError("COMPACT_PUBLISHED_HASH_MISMATCH")

    def release_working_copy(self, readbacks):
        """Release only this verified D artifact after the operator's live readbacks."""
        parent = json.loads(self.state_file.with_name(self.request+".json").read_text(encoding="utf-8-sig"))
        successor = parent.get("successor") or {}
        if (self.state["phase"] not in ("C_VERIFIED","D_RELEASE_INTENT","WORKSPACE_RELEASED")
                or self.fence.exists() or stamp(self.db)[:2] != self.state.get("return_id")
                or parent.get("request_id") != self.request or parent.get("status") != "UPDATE_BACKEND_READY"
                or successor.get("backend_verified") is not True or readbacks.get("readyz") != 200
                or readbacks.get("backend_pid") != (successor.get("backend") or {}).get("pid")
                or not readbacks.get("backend_pid") or not readbacks.get("release_id")
                or readbacks["release_id"] != successor.get("application_release_id")
                or not all(readbacks.get(name) is True for name in ("journal_verified","schema_verified","execution_restored"))):
            raise RuntimeError("COMPACT_LIVE_READBACK_UNVERIFIED")
        if self.state["phase"] == "WORKSPACE_RELEASED":
            return
        generation = self.work / self.state["generation"]
        normal_path(generation)
        if generation.parent != self.work:
            raise RuntimeError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
        if self.work.exists():
            if stamp(self.work)[:2] != self.state["workspace_id"] or any(
                    p not in (generation,self.copy) for p in self.work.iterdir()):
                raise RuntimeError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
        if generation.exists():
            checkpoint = generation / (self.db.name + ".vacuum.json")
            if (stamp(generation)[:2] != self.state["generation_id"]
                    or any(p != checkpoint for p in generation.iterdir())):
                raise RuntimeError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
            if checkpoint.exists():
                normal_path(checkpoint)
                with guard(checkpoint, allow_rename=True):
                    if stamp(checkpoint) != self.state.get("vacuum_receipt_stamp"):
                        raise RuntimeError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
                    checkpoint.unlink()
        if self.copy.exists():
            with guard(self.copy,allow_rename=True):
                if stamp(self.copy) != self.state["verified"]["stamp"]:
                    raise RuntimeError("VERIFIED_WORKING_COPY_CHANGED")
                self.progress("D_RELEASE_INTENT", live_readbacks=readbacks)
                self.copy.unlink()
        elif self.state["phase"] != "D_RELEASE_INTENT":
            raise RuntimeError("VERIFIED_WORKING_COPY_MISSING")
        if generation.exists():
            generation.rmdir()
        if self.work.exists():
            self.work.rmdir()
        self.progress("WORKSPACE_RELEASED")

    def run(self, helper):
        if self.state["phase"] == "C_VERIFIED" and not self.fence.exists():
            raise RuntimeError("COMPACT_ALREADY_PUBLISHED_DO_NOT_REPLAY")
        if self.fence.exists():
            if json.loads(self.fence.read_text(encoding="utf-8")) != self.request:
                raise ValueError("ANOTHER_COMPACT_OPERATION_OWNS_FENCE")
        else:
            if self.state_file.exists():
                raise RuntimeError("COMPACT_REQUIRED_FENCE_MISSING")
            save(self.fence, self.request, replace=False)
        if not self.state_file.exists():
            self.progress("INTENT")
        if "workspace_id" not in self.state:
            if self.work.exists():
                raise FileExistsError(self.work)
            staging = self.work.with_name(self.work.name + "." + uuid4().hex)
            staging.mkdir()
            self.progress("WORKSPACE_INTENT", staging=str(staging), workspace_id=stamp(staging)[:2])
        if not self.work.exists():
            staging = Path(self.state["staging"])
            normal_path(staging)
            if staging.parent != self.work.parent or stamp(staging)[:2] != self.state["workspace_id"]:
                raise ValueError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
            move(staging, self.work)
        if self.state["workspace_id"] != stamp(self.work)[:2]:
            raise ValueError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
        while "verified" not in self.state:
            self.prepare(helper)
        self.return_copy()
        if not settled(self.db, datetime.fromisoformat(self.state["inventory_at"])):
            raise RuntimeError("COMPACT_RETURNED_DATABASE_UNVERIFIED")
        self.progress("C_VERIFIED")
        if self.placeholder.exists():
            with guard(self.placeholder, allow_rename=True) as marker:
                if stamp(self.placeholder)[:2] != self.state["placeholder_id"] or marker.read(128) != self.request.encode():
                    raise RuntimeError("COMPACT_PLACEHOLDER_OWNER_UNKNOWN")
                self.placeholder.unlink()
        self.fence.unlink()

    def prepare(self, helper):
        generation = self.work / self.state.get("generation", uuid4().hex)
        normal_path(generation)
        if generation.parent != self.work or (generation.exists() and
                stamp(generation)[:2] != self.state.get("generation_id")):
            raise ValueError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
        output = generation / self.db.name
        checkpoint = output.with_name(output.name + ".vacuum.json")
        resuming = checkpoint.exists() or "copy_intent" in self.state
        if not resuming:
            if generation.exists() and any(generation.iterdir()):
                raise RuntimeError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
            if not self.state.get("frozen_sweep_started"):
                with closing(sqlite3.connect(self.db.as_uri()+"?mode=rw",uri=True)) as conn, conn:
                    if conn.execute("""UPDATE research_screen_backlog SET phase='verifying'
                            WHERE id=1 AND phase='settled'""").rowcount:
                        conn.execute("UPDATE research_proposal_retention_cursor SET after_id='' WHERE id=1")
                self.progress("DRAINING", frozen_sweep_started=True)
            while True:
                drain(self.db, self.progress)
                at = datetime.now(timezone.utc)
                if settled(self.db, at):
                    break
            self.progress("CHECKPOINTING", inventory_at=at.isoformat())
            offline_checkpoint(self.db)
        with guard(self.db, allow_rename=True):
            sidecars_absent(self.db)
            original = stamp(self.db)
            if not generation.exists():
                generation.mkdir()
            elif stamp(generation)[:2] != self.state.get("generation_id"):
                raise ValueError("COMPACT_WORKSPACE_OWNER_UNKNOWN")
            if resuming and self.state.get("original") != original:
                raise RuntimeError("COMPACT_SOURCE_CHANGED_BEFORE_PUBLICATION")
            if "copy_intent" in self.state:
                self.publish_working_copy(output)
                return
            if not resuming:
                at = datetime.now(timezone.utc)
                if not settled(self.db, at):
                    return False
                counts = retained_inventory(self.db, at)
                if counts.get("eligible"):
                    self.progress("DRAINING", frozen_sweep_started=False)
                    return False
                self.progress("COMPACTING", original=original, generation=generation.name,
                              generation_id=stamp(generation)[:2], retained_reasons=counts, inventory_at=at.isoformat())
            elif self.state.get("phase") != "COMPACTING":
                raise RuntimeError("COMPACT_VACUUM_PHASE_MISMATCH")
            budget = frozen_read_budget()
            self.progress("COMPACTING", verification_memory=budget)
            os.environ["TEMP"] = os.environ["TMP"] = str(generation)
            verification = helper.backup_sqlite_database(source=self.db, output=output, mode="compact-copy",
                integrity_check="full", discard_failed_partial=True, frozen_request_id=self.request,
                read_cache_kib=budget["cache_kib_per_reader"], read_mmap_bytes=budget["requested_mmap_bytes"])
            source_hashes = journal_snapshot(self.db)
            if journal_snapshot(output) != source_hashes or stamp(self.db) != original:
                raise RuntimeError("COMPACT_JOURNAL_OR_SOURCE_MISMATCH")
            self.progress("D_PUBLISH_INTENT", copy_intent={"sha256": verification["sha256"],
                "size": verification["size_bytes"], "stamp": stamp(output)},
                vacuum_receipt_stamp=stamp(checkpoint), copy_verification=verification, journal_hashes=source_hashes)
            self.publish_working_copy(output)

    def publish_working_copy(self, output):
        expected = self.state["copy_intent"]
        if not self.copy.exists():
            if stamp(output) != expected["stamp"]:
                raise RuntimeError("VERIFIED_WORKING_COPY_CHANGED")
            move(output, self.copy)
        if stamp(self.copy) != expected["stamp"]:
            raise RuntimeError("VERIFIED_WORKING_COPY_CHANGED")
        self.progress("D_VERIFIED", verified=expected)

    def return_copy(self):
        verified = self.state["verified"]
        if (self.state["phase"] in {"D_VERIFIED","SOURCE_ADVANCED"} and self.db.exists()
                and not any(p.exists() for p in (self.placeholder,self.displaced,self.returning))):
            with guard(self.db):
                current = stamp(self.db)
                if current[:2] == self.state["original"][:2] and current != self.state["original"]:
                    # The same C file is still canonical and no cutover started.
                    # A committed later revision invalidates this frozen snapshot.
                    with closing(read_db(self.db)) as db:
                        if not db.execute("SELECT version_num FROM alembic_version").fetchone():
                            raise RuntimeError("COMPACT_SOURCE_IDENTITY_UNKNOWN")
                    with guard(self.fence, allow_rename=True) as marker:
                        if json.load(marker) != self.request:
                            raise ValueError("ANOTHER_COMPACT_OPERATION_OWNS_FENCE")
                        self.progress("SOURCE_ADVANCED", observed_original=current)
                        self.fence.unlink()
                    raise RuntimeError("COMPACT_SOURCE_CHANGED_BEFORE_PUBLICATION")
        with guard(self.copy) as source:
            if stamp(self.copy) != verified["stamp"]:
                raise RuntimeError("VERIFIED_WORKING_COPY_CHANGED")
            if self.db.exists() and self.state.get("return_id") == stamp(self.db)[:2]:
                with guard(self.db) as returned:
                    if hashlib.file_digest(returned, "sha256").hexdigest() != verified["sha256"]:
                        raise RuntimeError("COMPACT_PUBLISHED_HASH_MISMATCH")
                return
            if self.state["phase"] == "PUBLISH_INTENT" and not self.db.exists():
                with guard(self.returning, allow_rename=True) as returned:
                    if (stamp(self.returning)[:2] != self.state["return_id"]
                            or hashlib.file_digest(returned, "sha256").hexdigest() != verified["sha256"]):
                        raise RuntimeError("COMPACT_RETURN_HASH_MISMATCH")
                    move(self.returning, self.db)
                return
            if self.displaced.exists() or (self.db.exists() and stamp(self.db) == self.state["original"]):
                if hashlib.file_digest(source, "sha256").hexdigest() != verified["sha256"]:
                    raise RuntimeError("VERIFIED_WORKING_COPY_CHANGED")
                source.seek(0)
                self.reserve_path()
            if self.state.get("placeholder_id") != stamp(self.db)[:2]:
                raise RuntimeError("COMPACT_CANONICAL_PATH_IDENTITY_CHANGED")
            with guard(self.db, allow_rename=True) as placeholder:
                if placeholder.read(128) != self.request.encode():
                    raise RuntimeError("COMPACT_CANONICAL_PLACEHOLDER_MISMATCH")
                sidecars_absent(self.db)
                self.copy_back(source, verified)

    def reserve_path(self):
        original = self.displaced if self.displaced.exists() else self.db
        with guard(original, allow_rename=True):
            if stamp(original) != self.state["original"]:
                raise RuntimeError("COMPACT_SOURCE_CHANGED_BEFORE_PUBLICATION")
            sidecars_absent(self.db)
            # The verified D file stays deny-write/deny-delete through publication.
            # Move, never replace, either name. A raced open without delete-sharing
            # refuses the first move. A raced new file refuses the second and the
            # old database remains intact at its recorded displaced path.
            if original == self.db and "placeholder_id" not in self.state:
                if not self.state.get("marker_creation_intent"):
                    if self.placeholder.exists():
                        raise RuntimeError("COMPACT_PLACEHOLDER_OWNER_UNKNOWN")
                    self.progress("CREATING_MARKER", marker_creation_intent=True)
                expected = self.request.encode()
                with guard(self.placeholder, create=not self.placeholder.exists(), writing=True) as marker:
                    prefix = marker.read(len(expected)+1)
                    if not expected.startswith(prefix):
                        raise RuntimeError("COMPACT_PLACEHOLDER_OWNER_UNKNOWN")
                    marker.write(expected[len(prefix):])
                    os.fsync(marker.fileno())
                self.progress("REPLACE_INTENT", placeholder_id=stamp(self.placeholder)[:2])
            if original == self.db:
                if stamp(self.placeholder)[:2] != self.state.get("placeholder_id"):
                    raise RuntimeError("COMPACT_PLACEHOLDER_OWNER_UNKNOWN")
                move(self.db, self.displaced)
            if not self.db.exists():
                if stamp(self.placeholder)[:2] != self.state["placeholder_id"]:
                    raise RuntimeError("COMPACT_PLACEHOLDER_OWNER_UNKNOWN")
                move(self.placeholder, self.db)
            with guard(self.db) as marker:
                if stamp(self.db)[:2] != self.state["placeholder_id"] or marker.read(128) != self.request.encode():
                    raise RuntimeError("COMPACT_CANONICAL_PLACEHOLDER_MISMATCH")
                self.displaced.unlink()

    def copy_back(self, source, verified):
        new = not self.returning.exists()
        if "return_id" not in self.state and not self.state.get("return_creation_intent"):
            if not new:
                raise RuntimeError("COMPACT_RETURN_FILE_OWNER_UNKNOWN")
            self.progress("CREATING_RETURN", return_creation_intent=True)
        if not new and "return_id" in self.state and self.state["return_id"] != stamp(self.returning)[:2]:
            raise RuntimeError("COMPACT_RETURN_FILE_OWNER_UNKNOWN")
        with guard(self.returning, create=new, writing=True, allow_rename=True) as output:
            current = os.fstat(output.fileno()).st_size
            if current > verified["size"] or shutil.disk_usage(self.db.parent).free < verified["size"] - current:
                raise RuntimeError("COMPACT_RETURN_SIZE_OR_SPACE_INVALID")
            while output.tell() < current:
                chunk = output.read(min(CHUNK, current-output.tell()))
                if not chunk or chunk != source.read(len(chunk)):
                    raise RuntimeError("COMPACT_RETURN_PREFIX_MISMATCH")
            if new or "return_id" not in self.state:
                self.progress("RETURNING", return_id=stamp(self.returning)[:2], copied_bytes=current)
            last = time.monotonic()
            while chunk := source.read(CHUNK):
                if output.write(chunk) != len(chunk):
                    raise OSError("COMPACT_SHORT_WRITE")
                if time.monotonic() - last >= 20:
                    self.progress("RETURNING", copied_bytes=output.tell())
                    last = time.monotonic()
            os.fsync(output.fileno())
            output.seek(0)
            if hashlib.file_digest(output, "sha256").hexdigest() != verified["sha256"]:
                raise RuntimeError("COMPACT_RETURN_HASH_MISMATCH")
            self.progress("PUBLISH_INTENT", copied_bytes=verified["size"])
            move(self.db, self.placeholder)
            move(self.returning, self.db)
