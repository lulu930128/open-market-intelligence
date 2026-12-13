"""Physical TW screen expiry. All mutation runs inside the Journal writer reservation."""
from datetime import datetime
import json
from time import monotonic
from types import SimpleNamespace

from .journal_storage import transaction_bytes, permit
from .proposal_retention import screen_deadline
from .retention_references import PROGRAM
from .retention_sql import RetentionSQL

LIST = "research_proposal_list_revision"
JOURNAL = "research_trade_proposal_version"
JOB_FOREIGN_KEYS = (
    ("ai_report", "job_run_id"), ("dispatch_delivery", "job_run_id"),
    ("dispatch_schedule", "last_job_run_id"), ("dispatch_schedule_run", "job_run_id"),
    ("market_dataset_coverage_checkpoint", "last_job_id"), ("provider_event", "job_run_id"),
)


def _incoming(refs, identities):
    for start in range(0, len(identities), 128):
        batch = identities[start:start + 128]
        marks = ",".join("?" for _ in batch)
        yield from refs.execute(f"SELECT owner,source_key,token FROM research_retention_ref WHERE token IN ({marks})", batch)


def keep(reason):
    return {"status": "blocked", "reason": reason}


def _successors(conn, result):
    """A published revision is required; automatic analysis is optional for the whole result."""
    refs, jobs = result.get("successor_refs"), result.get("analysis_jobs")
    if (result.get("status") not in ("superseded","data_blocked") or not isinstance(refs, list) or not refs
            or not isinstance(jobs, list) or jobs and len(refs) != len(jobs)):
        return None
    children = set()
    for index, ref in enumerate(refs):
        if not isinstance(ref, dict):
            return None
        row = conn.execute(f"""SELECT p.creation_id,json_extract(p.summary_json,'$.evidence_hash')
            FROM {LIST} p JOIN {JOURNAL} v USING(revision_id,creation_id,revision)
            WHERE p.revision_id=? AND p.creation_id=? AND p.market='TW' AND p.origin='OMI_SCREEN'""",
            (ref.get("revision_id"), ref.get("creation_id"))).fetchone()
        if not row or not row[1] or ref.get("evidence_hash", row[1]) != row[1]:
            return None
        if jobs:
            if type(jobs[index]) is not int:
                return None
            job = conn.execute("SELECT request_json FROM job_run WHERE id=? AND job_type=? AND target=?",
                               (jobs[index], PROGRAM, row[0])).fetchone()
            request = json.loads(job[0] or "{}") if job else {}
            if (request.get("creation_id") != row[0] or request.get("evidence_hash") != row[1]
                    or request.get("revision_id") not in (None, ref["revision_id"])):
                return None
        children.add(row[0])
    return children


def _private_children(conn, result):
    historical = result.get("historical_refs")
    if not historical:
        return _successors(conn,result)
    if (result.get("status") != "historical_research" or not isinstance(historical,list)
            or result.get("proposal_refs") or result.get("successor_refs") or result.get("analysis_jobs")):
        return None
    parent = result.get("observation_source")
    if not isinstance(parent,dict) or not parent.get("creation_id") or not parent.get("evidence_hash"):
        return None
    children = set()
    for ref in historical:
        if not isinstance(ref,dict):
            return None
        row = conn.execute(f"""SELECT p.creation_id FROM {LIST} p JOIN {JOURNAL} v USING(revision_id,creation_id,revision)
            WHERE p.revision_id=? AND p.creation_id=? AND p.market='TW' AND p.origin='OMI_SCREEN'
            AND json_extract(p.fields,'$[2]')='research.observation.v1' AND (json_type(p.fields,'$[17]')='true'
            OR (json_type(p.fields,'$[17]')='integer' AND CAST(json_extract(p.fields,'$[17]') AS TEXT)='1'))
            AND p.source_id=? AND p.source_hash=?""",
            (ref.get("revision_id"),ref.get("creation_id"),parent["creation_id"],parent["evidence_hash"])).fetchone()
        if not row:
            return None
        children.add(row[0])
    return children


def _member(conn, refs, identity, now, legacy):

    rows = conn.execute(f"""SELECT p.revision_id,p.revision,p.market,p.symbol,p.origin,p.recorded_at,p.fields,
        p.mid_swing,json_extract(p.summary_json,'$.evidence_hash'),v.supersedes,octet_length(v.payload_json),
        v.creation_id,v.revision,v.recorded_at FROM {LIST} p LEFT JOIN {JOURNAL} v USING(revision_id)
        WHERE p.creation_id=? ORDER BY p.revision""", (identity,)).fetchall()
    if not rows:
        return keep("CHAIN_UNVERIFIED")
    chain = []
    hashes = set()
    for index, (rid, rev, market, symbol, origin, stamp, raw, mid, digest, parent, size, cid, physical_rev, written) in enumerate(rows):
        fields = json.loads(raw)
        if (cid != identity or physical_rev != rev or written != stamp or rev != index + 1
                or market != "TW" or origin != "OMI_SCREEN" or symbol != rows[0][3]
                or fields[:2] != ["TW", symbol] or fields[17] is not True
                or parent != (chain[-1] if chain else None) or not digest or size is None):
            return keep("CHAIN_OR_ORIGIN_UNVERIFIED")
        if datetime.fromisoformat(stamp) > now:
            return keep("FUTURE_REVISION")
        if index and (not fields[4] or index != len(rows) - 1):
            return keep("REVISED_SCREEN")
        chain.append(rid)
        hashes.add(digest)
    if conn.execute(f"SELECT count(*) FROM {JOURNAL} WHERE creation_id=?", (identity,)).fetchone()[0] != len(chain):
        return keep("MISSING_PROJECTION")
    first = rows[0]
    decision = screen_deadline(SimpleNamespace(fields=first[6], market=first[2], mid_swing=first[7], recorded_at=first[5]), now)
    if decision["status"] != "due":
        return decision
    basis = json.loads(first[6])[5]
    fixed = conn.execute("SELECT status FROM tw_fixed_research_result WHERE basis=? AND stock_id=?", (basis, first[3])).fetchone()
    if fixed and fixed[0] not in ("OBSERVED", "NO_SETUP", "SETUP", "PAUSED", "DATA_BLOCKED"):
        return keep("FIXED_RESEARCH_PENDING")
    if conn.execute("""SELECT 1 FROM job_run WHERE job_type='tw.fixed_postclose_research'
        AND target=? AND status NOT IN ('success','error') LIMIT 1""", (f"{basis}:{first[3]}",)).fetchone():
        return keep("FIXED_RESEARCH_ACTIVE_JOB")
    linked = set()
    for child, market, origin, bound in conn.execute(
            f"SELECT creation_id,market,origin,source_hash FROM {LIST} WHERE source_id=?", (identity,)):
        if market != "TW" or origin != "OMI_SCREEN" or bound not in hashes:
            return keep("OBSERVATION_SOURCE_REFERENCE")
        linked.add(child)
    for parent, digest in conn.execute(f"SELECT source_id,source_hash FROM {LIST} WHERE creation_id=? AND source_id IS NOT NULL", (identity,)):
        if not conn.execute(f"""SELECT 1 FROM {LIST} WHERE creation_id=? AND market='TW' AND origin='OMI_SCREEN'
                AND json_extract(summary_json,'$.evidence_hash')=?""", (parent,digest)).fetchone():
            return keep("OBSERVATION_SOURCE_REFERENCE")
        linked.add(parent)
    if not legacy:
        linked.update(row[0] for row in conn.execute(f"""SELECT p.creation_id FROM research_screen_predecessor e
            LEFT JOIN {LIST} p USING(revision_id) WHERE e.source_id=?""", (identity,)))
        linked.update(row[0] for row in conn.execute(f"""SELECT e.source_id FROM {LIST} p
            JOIN research_screen_predecessor e USING(revision_id) WHERE p.creation_id=?""", (identity,)))
    jobs = conn.execute("""SELECT id,job_type,status,request_json,result_json FROM job_run
        WHERE target=? ORDER BY id""", (identity,))
    owned = set()
    for jid, kind, status, request, result in jobs:
        if kind != PROGRAM or status not in ("success", "error"):
            return keep("ACTIVE_OR_OTHER_JOB")
        req, out = json.loads(request or "{}"), json.loads(result or "{}")
        binding = out.get("observation_source") or {}
        if (req.get("creation_id") != identity or req.get("evidence_hash") not in hashes
                or req.get("revision_id") and req["revision_id"] not in chain
                or (binding or status == "success") and
                (binding.get("creation_id") != identity or binding.get("evidence_hash") not in hashes)):
            return keep("ATTEMPT_BINDING_UNVERIFIED")
        reassessment = req.get("fixed_selection_reassessment")
        if reassessment is not None and reassessment != req.get("evidence_hash"):
            return keep("FIXED_REASSESSMENT_BINDING_UNVERIFIED")
        # Current fixed attachments, including nested bindings, are checked below
        # using the same transaction's reference index. The old attempt can keep
        # its evidence digest even after the fixed owner releases the attachment.
        if out.get("proposal_refs"):
            return keep("SHARED_OR_UNRESOLVED_ATTEMPT")
        if out.get("successor_refs") or out.get("analysis_jobs") or out.get("historical_refs"):
            children = _private_children(conn, out) if status == "success" else None
            if not children:
                return keep("SUCCESSOR_BINDING_UNVERIFIED")
            linked.update(children)
        elif status == "success" and out.get("status") not in ("watching", "rejected", "data_blocked", "retired"):
            return keep("SHARED_OR_UNRESOLVED_ATTEMPT")
        owned.add(jid)
        for table, column in JOB_FOREIGN_KEYS:
            if conn.execute(f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (jid,)).fetchone():
                return keep("FOREIGN_KEY_" + table.upper())
    identities = [identity, *chain, *hashes, *(f"job:{jid}" for jid in owned), "!unknown",
                  f"uncertain:{first[3]}:{basis}"]
    if owned and max(owned) == conn.execute("SELECT max(id) FROM job_run").fetchone()[0]:
        return keep("JOB_ID_HIGH_WATER")
    for owner, source_key, token in _incoming(refs, identities):
        if token.startswith("uncertain:"):
            state = conn.execute("SELECT status FROM job_run WHERE id=?", json.loads(source_key)).fetchone()
            if state and state[0] not in ("success", "error"):
                return keep("ACTIVE_SUCCESSOR_ANALYSIS")
            # A pre-0112 failed attempt can have committed a successor without its
            # result. Re-encoding this bounded stock/basis publishes exact edges.
            undecoded = conn.execute(f"""SELECT 1 FROM {LIST} p JOIN {JOURNAL} v USING(revision_id)
                WHERE p.market='TW' AND p.symbol=? AND json_extract(p.fields,'$[5]')=?
                AND (json_type(p.fields,'$[17]')='true' OR
                    (json_type(p.fields,'$[17]')='integer' AND CAST(json_extract(p.fields,'$[17]') AS TEXT)='1'))
                AND json_extract(p.fields,'$[4]') IS NULL
                AND v.writer_format IS DISTINCT FROM 2 LIMIT 1""", (first[3],basis)).fetchone()
            if undecoded:
                return keep("LEGACY_SUCCESSOR_UNVERIFIED")
            continue
        if token == "!unknown":
            return keep("REFERENCE_UNVERIFIED")
        if owner != "job_run":
            return keep("REFERENCE_" + owner.upper())
        jid, = json.loads(source_key)
        if jid not in owned:
            parent = conn.execute("SELECT target,result_json FROM job_run WHERE id=? AND job_type=? AND status='success'",
                                  (jid,PROGRAM)).fetchone()
            if not parent or identity not in (_private_children(conn,json.loads(parent[1] or "{}")) or ()):
                return keep("REFERENCE_JOB_RUN")
            linked.add(parent[0])
    size = sum(row[10] for row in rows)
    return {**decision, "status": "eligible", "identity":identity, "scope":(first[3],basis),
            "linked":linked, "chain": chain, "jobs": sorted(owned), "payload_bytes": size}


def plan(conn, identity, now, *, references=None, legacy=False):
    """Prove closure of the entire private component, including all incoming edges."""
    refs = conn if references is None else references
    members = {}
    pending = {identity}
    size = 0
    while pending:
        key = pending.pop()
        item = _member(conn, refs, key, now, legacy)
        if item["status"] != "eligible":
            return item
        if members and item["scope"] != members[identity]["scope"]:
            return keep("RELATED_SCREEN_SCOPE_UNVERIFIED")
        size += item["payload_bytes"]
        if size > transaction_bytes():
            return {**keep("TRANSACTION_BYTE_BUDGET"), "required_bytes": size}
        members[key] = item
        pending.update(item.pop("linked") - members.keys())
    return {**members[identity], "members": members, "payload_bytes": size,
            "jobs": sorted(job for item in members.values() for job in item["jobs"])}


def reclaim(db, identity, now, timings=None):
    conn = RetentionSQL(db.connection())
    if conn.postgres:
        # The decision spans incoming JSON refs, projection heads and JobRun
        # references. Serialize those writers until the expired marker commits.
        from .retention_references import SOURCES
        locked = sorted(set(SOURCES) | {table for table, _ in JOB_FOREIGN_KEYS} | {
            JOURNAL, LIST, "research_screen_predecessor", "research_proposal_active_retirement",
            "research_retention_ref", "research_retention_dirty", "research_proposal_expired",
        })
        conn.execute("LOCK TABLE " + ",".join("omi." + name for name in locked) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    else:
        driver = conn.connection.connection.driver_connection
        if not driver.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone() != (1,):
            raise RuntimeError("Journal writer reservation required")
    if conn.execute("SELECT 1 FROM research_retention_dirty LIMIT 1").fetchone():
        first = conn.execute(f"SELECT fields,market,mid_swing,recorded_at FROM {LIST} WHERE creation_id=? AND revision=1",
                             (identity,)).fetchone()
        if first:
            deadline = screen_deadline(SimpleNamespace(**dict(zip(("fields","market","mid_swing","recorded_at"), first))), now)
            if deadline["status"] == "scheduled" or deadline.get("next_check_at"):
                return deadline
        return {"status": "blocked", "reason": "REFERENCE_INDEX_PENDING"}
    start = monotonic()
    decision = plan(conn, identity, now)
    if timings is not None:
        timings["reference_plan"] += monotonic() - start
    if decision["status"] != "eligible":
        return decision
    for member in decision["members"].values():
        revisions = member["chain"]
        start = monotonic()
        with permit(db, "expire", revisions[-1]):
            conn.execute("INSERT INTO research_proposal_expired VALUES (?,?,?)",
                         (member["identity"], revisions[-1], member["expires_at"]))
        for jid in member["jobs"]:
            conn.execute("DELETE FROM job_run WHERE id=? AND job_type=? AND target=?", (jid, PROGRAM, member["identity"]))
            key = json.dumps([jid])
            conn.execute("DELETE FROM research_retention_ref WHERE owner='job_run' AND source_key=?", (key,))
            conn.execute("DELETE FROM research_retention_dirty WHERE owner='job_run' AND source_key=?", (key,))
        if timings is not None:
            timings["marker_and_jobs"] += monotonic() - start
        for rid in reversed(revisions):
            start = monotonic()
            conn.execute("DELETE FROM research_proposal_active_retirement WHERE revision_id=?", (rid,))
            conn.execute("DELETE FROM research_screen_predecessor WHERE revision_id=?", (rid,))
            conn.execute(f"DELETE FROM {LIST} WHERE revision_id=?", (rid,))
            if timings is not None:
                timings["projection_delete"] += monotonic() - start
            start = monotonic()
            with permit(db, "delete", rid):
                conn.execute(f"DELETE FROM {JOURNAL} WHERE revision_id=?", (rid,))
            if timings is not None:
                timings["journal_delete_with_triggers_and_indexes"] += monotonic() - start
        conn.execute("DELETE FROM research_screen_due WHERE creation_id=?", (member["identity"],))
    return {**decision, "status":"purged", "purged_count":len(decision["members"])}
