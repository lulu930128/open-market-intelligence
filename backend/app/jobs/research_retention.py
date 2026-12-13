"""Bounded Scheduler-owned journal maintenance, independent of provider jobs."""

import logging
import json
from collections import Counter
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from app.db.models import utc_now
from app.config import settings
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.research import proposal_retention, retention_references, screen_reclamation, trade_journal
from app.research.journal_projection import checkpoint, projection
from app.research.retention_sql import RetentionSQL
from app.db.postgres_coordination import ResearchWriteBusy

logger = logging.getLogger(__name__)
_lock = Lock()
_status = {"status": "not_started"}
ACTIVE_PHASES = {"indexing", "purging", "encoding", "verifying"}


REENCODE_QUERY = """SELECT p.revision_id,p.creation_id,p.symbol,
    json_extract(p.summary_json,'$.evidence_hash'),octet_length(v.payload_json)
    FROM research_proposal_list_revision p INDEXED BY sqlite_autoindex_research_proposal_list_revision_1
    JOIN research_trade_proposal_version v USING(revision_id)
    WHERE p.revision_id>? AND p.market='TW' AND (json_type(p.fields,'$[17]')='true'
    OR (json_type(p.fields,'$[17]')='integer' AND CAST(json_extract(p.fields,'$[17]') AS TEXT)='1'))
    AND json_extract(p.fields,'$[4]') IS NULL AND v.writer_format IS DISTINCT FROM 2
    ORDER BY p.revision_id LIMIT 1"""


def retention_status():
    return dict(_status)


def _storage_metrics(reader):
    conn = reader.connection()
    if conn.dialect.name == "postgresql":
        return {"database_bytes": conn.exec_driver_sql(
            "SELECT pg_database_size(current_database())").scalar_one()}
    path = next((row[2] for row in conn.exec_driver_sql("PRAGMA database_list") if row[1] == "main"), "")
    try:
        wal = Path(path + "-wal").stat().st_size if path else 0
    except FileNotFoundError:
        wal = 0
    return {"wal_bytes": wal, "free_pages": conn.exec_driver_sql("PRAGMA freelist_count").scalar_one(),
            "page_size": conn.exec_driver_sql("PRAGMA page_size").scalar_one()}


def run_cycle(session_factory=None, *, now=None, limit=None, time_budget_seconds=10, should_pause=None,
              tw_screen_only=False):
    global _status
    if not _lock.acquire(blocking=False):
        return {"status": "already_running"}
    resources = ExitStack()
    started = monotonic()
    phase = None
    summary = {"status": "bounded", "enabled": settings.tw_screen_reclamation_enabled,
               "observed_at": (now or utc_now()).isoformat(),
               "examined": 0, "retired": 0, "deleted": 0, "purged": 0, "purged_jobs": 0,
               "payload_bytes": 0, "blocked": 0, "indexed": 0, "conflicts": 0, "errors": 0,
               "max_transaction_seconds": 0, "max_writer_wait_seconds": 0, "reasons": Counter(),
               "timings_seconds":Counter()}
    try:
        if session_factory is None:
            from app.db.session import journal_maintenance_sessions
            session_factory = resources.enter_context(journal_maintenance_sessions())
        with session_factory() as reader:
            summary["initial"] = _storage_metrics(reader)
            phase = reader.connection().exec_driver_sql("SELECT phase FROM research_screen_backlog WHERE id=1").scalar_one()
        encode_turn = phase == "encoding" and settings.tw_screen_reclamation_enabled
        cleanup_budget = time_budget_seconds / 2 if encode_turn else time_budget_seconds
        with exchange_calendar_read_scope():
            while (limit is None or summary["examined"] < limit) and monotonic() - started < cleanup_budget:
                if should_pause and should_pause():
                    summary["status"] = "paused"
                    break
                at = now or utc_now()
                prepared = []
                if settings.tw_screen_reclamation_enabled:
                    with session_factory() as reader:
                        prepared = retention_references.prepare_pending(RetentionSQL(reader.connection()), 32)
                with session_factory() as db, db.begin():
                    _configure_maintenance(db)
                    wait_start = monotonic()
                    trade_journal.reserve_write(db)
                    transaction_start = monotonic()
                    summary["timings_seconds"]["writer_wait"] += transaction_start - wait_start
                    summary["max_writer_wait_seconds"] = max(summary["max_writer_wait_seconds"],
                        round(transaction_start - wait_start, 3))
                    conn = RetentionSQL(db.connection())
                    cursor = db.scalar(select(checkpoint.c.after_id).where(checkpoint.c.id == 1)) or ""
                    # One chain per commit. Walk the index, including hidden and terminal heads.
                    scope = " AND market='TW' AND origin='OMI_SCREEN'" if tw_screen_only else ""
                    key = conn.execute(f"""SELECT creation_id FROM research_proposal_list_revision
                        {conn.index_hint("ix_research_list_creation_revision")} WHERE creation_id>? AND revision=1
                        {scope} ORDER BY creation_id LIMIT 1""", (cursor,)).fetchone()
                    urgent = None
                    if settings.tw_screen_reclamation_enabled and conn.execute(
                            "SELECT prefer_due FROM research_screen_backlog WHERE id=1").fetchone()[0]:
                        urgent = conn.execute("SELECT creation_id FROM research_screen_due WHERE check_at<=? ORDER BY check_at,creation_id LIMIT 1",
                                              (trade_journal.utc_text(at),)).fetchone()
                    key = urgent or key
                    indexed = retention_references.accept_prepared(conn, prepared)
                    phase = conn.execute("SELECT phase FROM research_screen_backlog WHERE id=1").fetchone()[0]
                    decision = {}
                    retired = False
                    if key:
                        identity = key[0]
                        head = db.execute(select(projection).where(projection.c.creation_id == identity)
                                          .order_by(projection.c.revision.desc()).limit(1)).one()
                        try:
                            with db.begin_nested():
                                if (settings.tw_screen_reclamation_enabled and head.market == "TW"
                                        and head.origin == "OMI_SCREEN"):
                                    decision = screen_reclamation.reclaim(db, identity, at, summary["timings_seconds"])
                                if (decision.get("status") != "purged" and head.origin in ("PROGRAM_NOMINATION","OMI_SCREEN")
                                        and (not tw_screen_only or head.market == "TW" and head.origin == "OMI_SCREEN")
                                        and not json.loads(head.fields)[4]
                                        and head.recorded_at <= trade_journal.utc_text(at)
                                        and not conn.execute("SELECT 1 FROM research_proposal_active_retirement WHERE revision_id=?",
                                                             (head.revision_id,)).fetchone()):
                                    visible = proposal_retention.expire_head(db, head, now=at)
                                    retired = visible["status"] == "retired"
                                    if not decision:
                                        decision = visible
                        except (ValueError, LookupError, TypeError, AttributeError, sqlite3.IntegrityError, IntegrityError):
                            logger.exception("Invalid research chain %s", identity)
                            decision = {"status": "errors", "reason": "INVALID_RESEARCH_IDENTITY"}
                    if key and settings.tw_screen_reclamation_enabled and head.market=="TW" and head.origin=="OMI_SCREEN":
                        if decision.get("status") == "scheduled" or decision.get("next_check_at"):
                            date = decision.get("next_check_at") or decision["expires_at"]
                            due = trade_journal.utc_text(datetime.fromisoformat(date))
                            conn.execute("""INSERT INTO research_screen_due VALUES (?,?)
                                ON CONFLICT(creation_id) DO UPDATE SET check_at=excluded.check_at""", (key[0],due))
                        elif decision.get("reason") == "REFERENCE_INDEX_PENDING":
                            conn.execute("UPDATE research_screen_due SET check_at=? WHERE creation_id=?",
                                         (trade_journal.utc_text(at), key[0]))
                        else:
                            conn.execute("DELETE FROM research_screen_due WHERE creation_id=?", key)
                    pending = conn.execute("SELECT 1 FROM research_retention_dirty LIMIT 1").fetchone()
                    next_phase = phase
                    if settings.tw_screen_reclamation_enabled:
                        if phase == "indexing" and not pending:
                            next_phase = "purging"
                        elif phase in ("purging", "verifying") and not key and not pending:
                            next_phase = "encoding" if phase == "purging" else "settled"
                            if next_phase == "settled" and conn.execute(
                                    "SELECT exceptions FROM research_screen_backlog WHERE id=1").fetchone()[0]:
                                next_phase = "attention_required"
                        conn.execute("""UPDATE research_screen_backlog SET phase=?, prefer_due=?, purged=purged+?,
                            payload_bytes=payload_bytes+? WHERE id=1""", (next_phase,
                            int(not urgent), decision.get("purged_count", 0), decision.get("payload_bytes", 0)))
                    if next_phase != phase or not urgent and not (pending and phase in ("purging", "verifying")):
                        conn.execute("""INSERT INTO research_proposal_retention_cursor VALUES (1,?)
                            ON CONFLICT(id) DO UPDATE SET after_id=excluded.after_id""",
                            (key[0] if key and phase == next_phase else "",))
                    commit_start = monotonic()
                summary["timings_seconds"]["commit_and_connection_release"] += monotonic() - commit_start
                summary["max_transaction_seconds"] = max(summary["max_transaction_seconds"], round(monotonic()-transaction_start, 3))
                summary["indexed"] += indexed
                if not key:
                    summary["status"] = "completed_scan"
                    break
                summary["examined"] += 1
                summary["retired"] += int(retired)
                status = decision.get("status")
                if status in ("purged", "deleted", "blocked", "errors"):
                    summary[status] += decision.get("purged_count", 1)
                if decision.get("reason"):
                    summary["reasons"][decision["reason"]] += 1
                summary["purged_jobs"] += len(decision.get("jobs", ()))
                summary["payload_bytes"] += decision.get("payload_bytes", 0)
        if encode_turn and summary["status"] != "paused" and (remaining := time_budget_seconds - (monotonic() - started)) > 0:
            summary["reencoding"] = reencode_cycle(session_factory, time_budget_seconds=remaining, should_pause=should_pause)
            if summary["reencoding"]["status"] == "writer_busy":
                summary["status"] = "writer_busy"
                summary["conflicts"] += summary["reencoding"]["conflicts"]
        with session_factory() as reader:
            summary["backlog"] = dict(reader.connection().exec_driver_sql("SELECT * FROM research_screen_backlog").mappings().one())
            summary["final"] = _storage_metrics(reader)
            pages, growth = None, None
            if "wal_bytes" in summary["final"]:
                pages = reader.connection().exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one()
                growth = summary["final"]["wal_bytes"] - summary["initial"]["wal_bytes"]
            summary["wal_growth_bytes"] = growth
            summary["continue_accepted_work"] = (settings.tw_screen_reclamation_enabled and
                summary["backlog"]["phase"] in ACTIVE_PHASES
                and not summary["errors"] and not summary.get("reencoding", {}).get("errors")
                and summary["status"] != "paused")
            # Physical WAL length can already be large but reusable. Yield a full
            # slice after growth beyond SQLite's own passive-checkpoint target.
            summary["continue_after_seconds"] = (monotonic() - started if summary["status"] == "writer_busy" or
                pages and growth > pages * summary["final"]["page_size"] else summary["max_transaction_seconds"])
    except (OperationalError, ResearchWriteBusy) as exc:
        if trade_journal.write_contention(exc):
            summary["conflicts"] += 1
            summary["status"] = "writer_busy"
            summary["continue_accepted_work"] = (summary["enabled"] and phase in ACTIVE_PHASES
                and not summary["errors"] and not (should_pause and should_pause()))
            summary["continue_after_seconds"] = monotonic() - started
            logger.info("Journal writer busy; committed cursor retained")
        else:
            summary["status"] = "database_unavailable"
            summary["errors"] += 1
            logger.exception("Research retention deferred; database unavailable")
    except Exception:
        summary["status"] = "error"
        summary["errors"] += 1
        logger.exception("Research retention failed; unfinished proposals retained")
    finally:
        summary["timings_seconds"] = {k:round(v,4) for k,v in summary["timings_seconds"].items()}
        summary["elapsed_seconds"] = round(monotonic() - started, 3)
        _status = summary
        try:
            resources.close()
        finally:
            _lock.release()
    logger.info("RESEARCH_RETENTION %s", summary)
    return dict(summary)


def _configure_maintenance(db):
    connection = db.connection()
    if connection.dialect.name == "postgresql":
        if not connection.exec_driver_sql("""SELECT current_schema()='omi' AND
            pg_has_role(session_user,to_regrole('omi_journal_maintenance'),'MEMBER') IS TRUE
            AND current_setting('session_replication_role')='origin'""").scalar_one():
            raise RuntimeError("Journal maintenance login and enforced PostgreSQL schema required")
        return
    connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 1:
        raise RuntimeError("Foreign key enforcement required for Journal maintenance")


def reencode_cycle(session_factory, *, time_budget_seconds=10, limit=None, should_pause=None):
    """Read, compress and verify one immutable revision before taking the writer."""
    from types import SimpleNamespace
    from app.research import journal_storage
    started = monotonic()
    result = {"status": "bounded", "examined": 0, "encoded": 0, "bytes_saved": 0,
              "oversize": 0, "errors": 0, "conflicts": 0}
    while monotonic() - started < time_budget_seconds and (limit is None or result["examined"] < limit):
        if should_pause and should_pause():
            result["status"] = "paused"
            break
        try:
            with session_factory() as reader:
                conn = RetentionSQL(reader.connection())
                if not settings.tw_screen_reclamation_enabled or conn.execute(
                    "SELECT phase FROM research_screen_backlog WHERE id=1").scalar_one() != "encoding":
                    result["status"] = "not_encoding"
                    break
                cursor = conn.execute("SELECT after_id FROM research_proposal_retention_cursor WHERE id=2").scalar() or ""
                # Stable revision IDs survive VACUUM. Advance even over protected or incompatible rows.
                index_hint = "INDEXED BY sqlite_autoindex_research_proposal_list_revision_1"
                query = REENCODE_QUERY.replace(index_hint, "") if conn.postgres else REENCODE_QUERY
                entry = conn.execute(query, (cursor,)).first()
                raw = None
                pending_purge = False
                if entry and entry[4] <= journal_storage.transaction_bytes():
                    from app.research.screen_reclamation import plan
                    # A new expiry or a released dependency may postdate the first sweep.
                    try:
                        pending_purge = plan(conn, entry[1], utc_now())["status"] == "eligible"
                    except (ValueError, TypeError, LookupError, AttributeError):
                        logger.exception("Invalid chain retained during re-encoding %s", entry[1])
                        result["errors"] += 1
                if entry and entry[4] <= journal_storage.transaction_bytes() and not pending_purge:
                    raw = conn.execute("""SELECT payload_json,payload_hash FROM research_trade_proposal_version
                        WHERE revision_id=?""", (entry[0],)).first()
            encoded = None
            parents = []
            if raw:
                try:
                    version = trade_journal._decode(raw)
                    if (version.revision_id, version.creation_id, version.symbol, version.evidence_hash) != tuple(entry[:4]):
                        raise ValueError("Journal projection identity mismatch")
                    values = trade_journal.projection_row(version, predecessors=parents)
                    if version.market != "TW" or json.loads(values["fields"])[17] is not True:
                        raise ValueError("Unverified automatic research origin")
                    encoded = journal_storage.pack(raw.payload_json, version.market, version.symbol, level=6)
                    if trade_journal._decode(SimpleNamespace(payload_json=encoded, payload_hash=raw.payload_hash)) != version:
                        raise ValueError("Journal re-encoding mismatch")
                except (ValueError, TypeError, KeyError):
                    logger.exception("Journal re-encoding preserved %s", entry[0])
                    result["errors"] += 1
                    encoded = None
            with session_factory() as db, db.begin():
                _configure_maintenance(db)
                trade_journal.reserve_write(db)
                conn = RetentionSQL(db.connection())
                current = conn.execute("SELECT after_id FROM research_proposal_retention_cursor WHERE id=2").scalar() or ""
                if current != cursor:
                    result["conflicts"] += 1
                    continue
                changed = 0
                if encoded is not None:
                    with journal_storage.permit(db, "update", entry[0]):
                        changed = conn.execute("""UPDATE research_trade_proposal_version
                            SET writer_format=2,payload_json=? WHERE revision_id=? AND creation_id=?
                            AND payload_hash=? AND writer_format IS DISTINCT FROM 2""",
                            (encoded, entry[0], entry[1], raw.payload_hash)).rowcount
                    if changed:
                        for parent in parents:
                            conn.execute("INSERT INTO research_screen_predecessor VALUES (?,?)", (entry[0], parent))
                conn.execute("""INSERT INTO research_proposal_retention_cursor VALUES (2,?)
                    ON CONFLICT(id) DO UPDATE SET after_id=excluded.after_id""", (entry[0] if entry else "",))
                conn.execute("""UPDATE research_screen_backlog SET encoded=encoded+?,saved_bytes=saved_bytes+?,
                    exceptions=exceptions+? WHERE id=1""", (changed, entry[4]-len(encoded.encode("utf-8")) if changed else 0,
                    int(bool(entry and not pending_purge and (not raw or encoded is None)))))
                if pending_purge:
                    conn.execute("""INSERT INTO research_screen_due VALUES (?,'')
                        ON CONFLICT(creation_id) DO UPDATE SET check_at=''""", (entry[1],))
                if not entry:
                    advanced = conn.execute("""UPDATE research_screen_backlog SET phase='verifying'
                        WHERE phase='encoding'""").rowcount
                    if advanced:
                        conn.execute("UPDATE research_proposal_retention_cursor SET after_id='' WHERE id=1")
            if not entry:
                result["status"] = "completed_scan"
                break
            result["examined"] += 1
            result["oversize"] += int(entry[4] > journal_storage.transaction_bytes())
            result["encoded"] += changed
            if changed:
                result["bytes_saved"] += entry[4] - len(encoded.encode("utf-8"))
        except (OperationalError, ResearchWriteBusy) as exc:
            if trade_journal.write_contention(exc):
                result["status"] = "writer_busy"
                result["conflicts"] += 1
            else:
                result["status"] = "database_unavailable"
                result["errors"] += 1
            break
    result["elapsed_seconds"] = round(monotonic() - started, 3)
    return result


def add_research_retention_job(scheduler):
    # Exact open-minute trigger plus catch-up after an offline/restart interval.
    # Calendar eligibility is decided by Research, never by weekday cron math.
    scheduler.add_job(
        run_cycle,
        kwargs={"should_pause": getattr(scheduler, "restart_pause_requested", None)},
        trigger="cron",
        minute="*",
        second=0,
        timezone="Asia/Taipei",
        id="research_proposal_retention",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        # A queued sweep evaluates deadlines at execution time and uses the
        # committed cursor. Executor delay cannot make that single sweep stale.
        misfire_grace_time=None,
    )

    from app.jobs.scheduler_continuation import continue_completed_slices
    continue_completed_slices(scheduler, "research_proposal_retention")
