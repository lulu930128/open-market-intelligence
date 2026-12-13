"""Explicit SQLite maintenance through the Research owners. Preview opens mode=ro."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.research import retention_references as links, screen_reclamation as screens


def metrics(conn, path):
    wal = Path(str(path) + "-wal")
    return {"page_size": conn.execute("PRAGMA page_size").fetchone()[0],
            "pages": conn.execute("PRAGMA page_count").fetchone()[0],
            "free_pages": conn.execute("PRAGMA freelist_count").fetchone()[0],
            "auto_vacuum": conn.execute("PRAGMA auto_vacuum").fetchone()[0],
            "wal_bytes": wal.stat().st_size if wal.exists() else 0}


def preview(path):
    at = datetime.now(timezone.utc)
    started = monotonic()
    counts, byte_counts = Counter(), Counter()
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as conn, sqlite3.connect(":memory:") as refs:
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("PRAGMA foreign_keys").fetchone() != (1,):
            raise RuntimeError("Foreign key enforcement unavailable")
        conn.execute("PRAGMA query_only=ON")
        initial = metrics(conn, path)
        revision = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        legacy = not conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_screen_predecessor'").fetchone()
        refs.execute(links.REF_DDL)
        refs.execute("CREATE INDEX by_token ON research_retention_ref(token)")
        for table in links.SOURCES:
            predicate = " AND " + links.JOB_FILTER if table == "job_run" else ""
            after = 0
            while True:
                rows = conn.execute(f"SELECT rowid,{links.key_expression(table)} FROM {table} NOT INDEXED WHERE rowid>?{predicate} ORDER BY rowid LIMIT 256", (after,)).fetchall()
                if not rows:
                    break
                for after, key in rows:
                    links.replace_refs(refs, table, key, links.load_refs(conn, table, key))
            print(f"Indexed {table} at {monotonic()-started:.1f}s", file=sys.stderr, flush=True)
        after, jobs, versions, receipts = "", 0, 0, 0
        with exchange_calendar_read_scope():
            while True:
                page = conn.execute(f"""SELECT creation_id FROM {screens.LIST} INDEXED BY ix_research_list_creation_revision WHERE revision=1 AND
                    market='TW' AND origin='OMI_SCREEN' AND creation_id>? ORDER BY creation_id LIMIT 128""", (after,)).fetchall()
                if not page:
                    break
                for (after,) in page:
                    try:
                        result = screens.plan(conn, after, at, references=refs, legacy=legacy)
                    except (ValueError, TypeError, IndexError, KeyError, AttributeError):
                        result = {"reason": "INVALID_RESEARCH_IDENTITY", "status": "blocked"}
                    reason = result.get("reason", result["status"])
                    counts[reason] += 1
                    if reason == "eligible":
                        member = result["members"][after]
                        byte_counts[reason] += member["payload_bytes"]
                        jobs += len(member["jobs"])
                        versions += len(result["chain"])
                        receipts += int(bool(conn.execute("SELECT 1 FROM research_proposal_active_retirement WHERE revision_id=?",
                                                         (result["chain"][-1],)).fetchone()))
                if sum(counts.values()) % 8192 == 0:
                    print(f"Examined {sum(counts.values())} chains at {monotonic()-started:.1f}s", file=sys.stderr, flush=True)
        return dict(schema=revision, as_of=at.isoformat(), scope="rolling read-only preview; apply rechecks under writer",
                    counts=counts, eligible_payload_bytes=byte_counts["eligible"], eligible_versions=versions,
                    eligible_attempts=jobs, eligible_with_receipt=receipts, initial=initial, final=metrics(conn, path),
                    seconds=round(monotonic()-started, 3))


def retained_sample(conn, identity, decision):
    revisions = conn.execute("""SELECT revision_id,json_extract(summary_json,'$.evidence_hash')
        FROM research_proposal_list_revision WHERE creation_id=?""",(identity,)).fetchall()
    jobs = conn.execute("""SELECT id,job_type,status,result_json FROM job_run WHERE target=? ORDER BY id""",
                        (identity,)).fetchall()
    sample = {"creation_id":identity,"attempts":len(jobs),"outcomes":Counter(),"downstream":[],"incoming":[]}
    if decision.get("required_bytes"):
        sample["required_bytes"] = decision["required_bytes"]
    owned = {job[0] for job in jobs}
    for jid,kind,state,raw in jobs:
        try:
            result = json.loads(raw or "{}")
        except (TypeError,ValueError):
            result = {}
        if not isinstance(result,dict):
            result = {}
        sample["outcomes"][f"{kind}/{state}/{result.get('status')}"] += 1
        for field in ("successor_refs","proposal_refs","historical_refs"):
            for ref in result.get(field) or ():
                if len(sample["downstream"]) >= 8 or not isinstance(ref,dict):
                    break
                target = ref.get("creation_id")
                revision = ref.get("revision_id")
                found = conn.execute("""SELECT creation_id,revision_id,market,origin FROM research_proposal_list_revision
                    WHERE revision_id=?""",(revision,)).fetchone()
                head = conn.execute("""SELECT origin,revision,json_extract(fields,'$[2]'),json_extract(fields,'$[4]'),
                    source_id,source_hash FROM research_proposal_list_revision
                    WHERE creation_id=? ORDER BY revision DESC LIMIT 1""",(target,)).fetchone()
                sample["downstream"].append({"job":jid,"reference":field,"target":target,"revision":revision,
                    "projection":found,"reference_keys":sorted(ref)[:8],"current_head": dict(zip(
                        ("origin","revision","contract","deleted_at","source_id","source_hash"),head)) if head else None})
    tokens = [identity, *(v for row in revisions for v in row if v), *(f"job:{j[0]}" for j in jobs)]
    scope = conn.execute("""SELECT symbol,json_extract(fields,'$[5]') FROM research_proposal_list_revision
                            WHERE creation_id=? AND revision=1""",(identity,)).fetchone()
    if scope:
        tokens.append(f"uncertain:{scope[0]}:{scope[1]}")
    for owner, key, token in screens._incoming(conn,tokens):
        if owner == "job_run" and json.loads(key)[0] in owned and not token.startswith("uncertain:"):
            continue
        edge = {"owner":owner,"source_key":key,"token":token}
        if owner == "job_run":
            edge["job"] = conn.execute("""SELECT target,job_type,status,
                CASE WHEN json_valid(result_json) THEN json_extract(result_json,'$.status') END
                FROM job_run WHERE id=?""",json.loads(key)).fetchone()
        sample["incoming"].append(edge)
        if len(sample["incoming"]) >= 8:
            break
    return sample


def retained(path, at=None):
    """Use the installed stable reference index and projections in short read snapshots."""
    counts, shapes, samples = Counter(), Counter(), {}
    stored_bytes, shape_bytes = Counter(), Counter()
    eligible_bytes = eligible_jobs = 0
    eligible_samples = []
    diagnostic_reasons = {"SHARED_OR_UNRESOLVED_ATTEMPT","REFERENCE_JOB_RUN","LEGACY_SUCCESSOR_UNVERIFIED",
                          "TRANSACTION_BYTE_BUDGET","SUCCESSOR_BINDING_UNVERIFIED","REFERENCE_UNVERIFIED"}
    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("retained --as-of requires an explicit UTC offset")
    after = ""
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as conn, exchange_calendar_read_scope():
        conn.execute("PRAGMA query_only=ON")
        while True:
            # Release the WAL read mark after each page. A dirty reference index
            # cannot establish dependency counts, even when its old phase is settled.
            conn.execute("BEGIN")
            try:
                if conn.execute("SELECT 1 FROM research_retention_dirty LIMIT 1").fetchone():
                    raise RuntimeError("REFERENCE_INDEX_PENDING")
                page = conn.execute("""SELECT creation_id FROM research_proposal_list_revision
                    INDEXED BY ix_research_list_creation_revision WHERE creation_id>? AND revision=1
                    AND market='TW' AND origin='OMI_SCREEN' ORDER BY creation_id LIMIT 64""",(after,)).fetchall()
                for (after,) in page:
                    try:
                        decision = screens.plan(conn,after,at)
                    except (ValueError,TypeError,IndexError,KeyError,AttributeError) as exc:
                        decision = {"status":"blocked","reason":"INVALID_RESEARCH_IDENTITY_" + type(exc).__name__}
                    reason = decision.get("reason",decision["status"])
                    counts[reason] += 1
                    size, = conn.execute("""SELECT coalesce(sum(octet_length(payload_json)),0)
                        FROM research_trade_proposal_version WHERE creation_id=?""",(after,)).fetchone()
                    stored_bytes[reason] += size
                    if decision["status"] == "eligible":
                        member = decision["members"][after]
                        eligible_bytes += member["payload_bytes"]
                        eligible_jobs += len(member["jobs"])
                        if len(eligible_samples)<5:
                            eligible_samples.append({"creation_id":after,"revision_id":member["chain"][-1],
                                "stored_bytes":member["payload_bytes"],"attempts":len(member["jobs"]),
                                "component_size":len(decision["members"]),"expires_at":member["expires_at"]})
                    if reason in diagnostic_reasons:
                        fields = conn.execute("""SELECT
                            max(CASE WHEN json_valid(result_json) THEN json_array_length(result_json,'$.historical_refs')>0 END),
                            max(CASE WHEN json_valid(result_json) THEN json_array_length(result_json,'$.proposal_refs')>0 END),
                            max(CASE WHEN json_valid(result_json) THEN json_array_length(result_json,'$.successor_refs')>0 END),
                            max(CASE WHEN json_valid(request_json) THEN json_type(request_json,'$.fixed_selection_reassessment')='text' END)
                            FROM job_run WHERE job_type=? AND target=?""",(links.PROGRAM,after)).fetchone()
                        labels = [name for name,found in zip(
                            ("historical_refs","proposal_refs","successor_refs","fixed_reassessment"),fields) if found]
                        shape = reason + "/" + ("+".join(labels) or "no_named_outgoing_reference")
                        shapes[shape] += 1
                        shape_bytes[shape] += size
                        if len(samples.setdefault(shape,[]))<3:
                            samples[shape].append(retained_sample(conn,after,decision))
            finally:
                conn.rollback()
            if not page:
                break
    return {"scope":"rolling read-only TW OMI_SCREEN inventory","as_of":at.isoformat(),
            "counts":counts,"stored_payload_bytes_by_reason":stored_bytes,"eligible_payload_bytes":eligible_bytes,
            "eligible_attempts":eligible_jobs,"eligible_samples":eligible_samples,"attempt_reference_shapes":shapes,
            "stored_payload_bytes_by_shape":shape_bytes,"samples":samples}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("preview", "retained", "status", "cycle", "reencode", "retry"))
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--as-of", type=datetime.fromisoformat, help="retained inventory time with a UTC offset")
    args = parser.parse_args()
    if args.as_of and args.operation != "retained":
        parser.error("--as-of applies only to retained inventory")
    path = args.database.resolve(strict=True)
    if args.operation == "status":
        if args.apply:
            parser.error("status uses read-only mode")
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.row_factory = sqlite3.Row
            result = {"schema":conn.execute("SELECT version_num FROM alembic_version").fetchone()[0],
                      "backlog":dict(conn.execute("SELECT * FROM research_screen_backlog").fetchone()),
                      "cursor":dict(conn.execute("SELECT id,after_id FROM research_proposal_retention_cursor")),
                      "unindexed":conn.execute("SELECT count(*) FROM research_retention_dirty").fetchone()[0],
                      **metrics(conn,path)}
    elif args.operation in ("preview","retained"):
        if args.apply:
            parser.error("preview uses read-only mode")
        result = preview(path) if args.operation=="preview" else retained(path,args.as_of)
    else:
        if not args.apply or not 1 <= args.seconds <= 60:
            parser.error("explicit --apply and --seconds in [1,60] required")
        if (path.parent / ".omi-compact-fence.json").exists():
            parser.error("Launcher offline maintenance owns this database; read its operation receipt")
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app.jobs.research_retention import run_cycle, reencode_cycle
        def open_writer():
            conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA foreign_keys").fetchone() != (1,):
                conn.close()
                raise RuntimeError("SQLite foreign key enforcement is required")
            return conn
        engine = create_engine("sqlite://", creator=open_writer)
        with engine.connect() as connection:
            if connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() != "20261211_0112":
                parser.error("deploy the matching 0112 schema and reader first")
            initial = metrics(connection.connection.driver_connection, path)
        if args.operation == "retry":
            with engine.begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                changed = conn.exec_driver_sql("""UPDATE research_screen_backlog SET phase='purging',exceptions=0
                    WHERE phase='attention_required'""").rowcount
                if changed:
                    conn.exec_driver_sql("UPDATE research_proposal_retention_cursor SET after_id='' WHERE id IN (1,2)")
                else:
                    changed = conn.exec_driver_sql("""UPDATE research_screen_backlog SET phase='verifying'
                        WHERE id=1 AND phase='settled' AND exceptions=0""").rowcount
                    if changed:
                        conn.exec_driver_sql("UPDATE research_proposal_retention_cursor SET after_id='' WHERE id=1")
                result = {"rearmed":bool(changed),"phase":conn.exec_driver_sql(
                    "SELECT phase FROM research_screen_backlog WHERE id=1").scalar_one()}
        else:
            operation = run_cycle if args.operation == "cycle" else reencode_cycle
            result = operation(sessionmaker(bind=engine), time_budget_seconds=args.seconds)
        with engine.connect() as connection:
            result.update(initial=initial, final=metrics(connection.connection.driver_connection, path))
        engine.dispose()
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return int(bool(result.get("errors")))


if __name__ == "__main__":
    sys.exit(main())
