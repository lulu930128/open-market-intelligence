"""Reverse lookup for embedded Research references. Dirty rows are a deletion barrier."""
import json
import re

# Journal-linked native commands pass through the durable candidate / pending owners.
# Fixed results and their jobs can name a revision or an analysis attempt at any depth.
PROGRAM = "tw.program_nomination"
SOURCES = {
    "job_run": ("request_json", "result_json", "result_summary_json"),
    "tw_fixed_research_result": ("summary_json", "result_json"),
    "research_candidate_revision": ("payload",),
    "research_candidate_pending_revision": ("payload",),
    "ai_report": ("prompt_json", "payload_json", "source_refs_json", "summary_json", "job_run_id"),
    "dispatch_delivery": ("preview_json", "request_json", "result_json", "job_run_id"),
    "dispatch_schedule_run": ("readiness_json", "schedule_snapshot_json", "job_run_id"),
}
JOB_FILTER = "job_type IN ('tw.program_nomination','tw.fixed_postclose_research','us.program_nomination')"
UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
ID_KEYS = {"creation_id", "proposal_id", "revision_id", "expected_revision_id", "source_id",
           "original_revision_id", "supersedes", "supersedes_observation", "evidence_hash"}
JOB_KEYS = {"id", "analysis_jobs", "job_ids", "program_analysis_jobs"}


def tokens(value, key=""):
    if isinstance(value, dict):
        for name, child in value.items():
            if name == "evidence_hash" and any(value.get(k) for k in ("creation_id", "proposal_id", "revision_id")):
                continue  # Same evidence can legitimately be frozen by independent chains.
            if key == "fixed_plan_bindings":
                yield name
            yield from UUID.findall(name)
            yield from tokens(child, name)
    elif isinstance(value, list):
        for child in value:
            yield from tokens(child, key)
    elif isinstance(value, str):
        if key in ID_KEYS:
            yield value
        else:
            yield from UUID.findall(value)
    elif type(value) is int and (key.endswith("job_id") or key in JOB_KEYS):
        yield f"job:{value}"


def key_columns(table):
    if table == "tw_fixed_research_result":
        return ("basis", "stock_id")
    if table in ("research_candidate_revision", "research_candidate_pending_revision"):
        return ("id", "revision")
    return ("id",)


def key_expression(table, alias=""):
    prefix = alias + "." if alias else ""
    return "json_array(" + ",".join(prefix + name for name in key_columns(table)) + ")"


def load_refs(conn, table, source_key):
    columns = SOURCES[table]
    names = ",".join(columns)
    predicate = " AND ".join(column + "=?" for column in key_columns(table))
    key = json.loads(source_key)
    exists = conn.execute(f"SELECT {names} FROM {table} WHERE {predicate}" +
                          (" AND " + JOB_FILTER if table == "job_run" else ""), key).fetchone()
    refs = set()
    if exists:
        try:
            for name, value in zip(columns, exists):
                if value is not None:
                    refs.update(tokens(json.loads(value) if name != "job_run_id" else value, name))
        except (ValueError, TypeError, RecursionError):
            refs.add("!unknown")
    if table == "job_run" and exists:
        # A pre-0112 attempt could commit a successor and fail before recording
        # its result. Its possible children share the parent's stock and basis.
        job = conn.execute("SELECT target,status FROM job_run WHERE id=? AND job_type=?", (key[0], PROGRAM)).fetchone()
        if job and (job[1] != "success" or not exists[1]):
            scope = conn.execute("""SELECT symbol,json_extract(fields,'$[5]') FROM research_proposal_list_revision
                WHERE creation_id=? AND revision=1""", (job[0],)).fetchone()
            if scope:
                refs.add(f"uncertain:{scope[0]}:{scope[1]}")
            elif job[0]:
                refs.add(job[0])
    return refs


def replace_refs(conn, table, source_key, refs):
    conn.execute("DELETE FROM research_retention_ref WHERE owner=? AND source_key=?", (table, source_key))
    conn.executemany("INSERT INTO research_retention_ref VALUES (?,?,?)",
                     ((table, source_key, token) for token in refs))


def prepare_pending(conn, limit):
    rows = conn.execute("SELECT generation,owner,source_key FROM research_retention_dirty ORDER BY generation LIMIT ?",
                        (limit,)).fetchall()
    return [(generation, table, source_key, load_refs(conn, table, source_key)) for generation, table, source_key in rows]


def _wake_released(conn, removed, table, key):
    queue = """INSERT INTO research_screen_due(creation_id,check_at)
        SELECT creation_id,'' FROM research_proposal_list_revision WHERE revision=1
        AND market='TW' AND origin='OMI_SCREEN' AND """
    upsert = " ON CONFLICT(creation_id) DO UPDATE SET check_at=''"
    if table == "tw_fixed_research_result":
        basis, symbol = json.loads(key)
        conn.execute(queue + "symbol=? AND json_extract(fields,'$[5]')=?" + upsert, (symbol,basis))
    if table == "job_run":
        conn.execute(queue + "creation_id=(SELECT target FROM job_run WHERE id=?)" + upsert, json.loads(key))
    for token in removed:
        if token.startswith("uncertain:"):
            _, symbol, basis = token.split(":",2)
            conn.execute(queue + "symbol=? AND json_extract(fields,'$[5]')=?" + upsert, (symbol,basis))
        elif token == "!unknown" or re.fullmatch(r"[0-9a-fA-F]{64}",token):
            # An unscoped hash/unknown can protect multiple unrelated proposals.
            # Reuse the final sweep, without materializing a full queue in this write.
            if conn.execute("UPDATE research_screen_backlog SET phase='verifying' WHERE id=1 AND phase='settled'").rowcount:
                conn.execute("UPDATE research_proposal_retention_cursor SET after_id='' WHERE id=1")
        elif token.startswith("job:") and token[4:].isdigit():
            conn.execute(queue + "creation_id=(SELECT target FROM job_run WHERE id=?)" + upsert,(token[4:],))
        else:
            conn.execute(queue + """creation_id IN (?,(SELECT creation_id FROM research_proposal_list_revision
                WHERE revision_id=?))""" + upsert, (token,token))


def accept_prepared(conn, prepared):
    count = 0
    catchup = bool(prepared) and conn.execute("SELECT phase FROM research_screen_backlog WHERE id=1").fetchone()[0] != "indexing"
    for generation, table, source_key, refs in prepared:
        if conn.execute("DELETE FROM research_retention_dirty WHERE generation=?", (generation,)).rowcount:
            if catchup:
                old = {row[0] for row in conn.execute("SELECT token FROM research_retention_ref WHERE owner=? AND source_key=?",
                                                     (table,source_key))}
                _wake_released(conn, old - refs, table, source_key)
            replace_refs(conn, table, source_key, refs)
            count += 1
    return count


REF_DDL = """CREATE TABLE research_retention_ref (
    owner TEXT NOT NULL, source_key TEXT NOT NULL, token TEXT NOT NULL,
    PRIMARY KEY(owner,source_key,token)) WITHOUT ROWID"""


def reference_schema(bind):
    sql = bind.exec_driver_sql
    sql(REF_DDL)
    sql("CREATE INDEX ix_retention_reference ON research_retention_ref(token,owner,source_key)")
    sql("""CREATE TABLE research_retention_dirty (
        generation INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, source_key TEXT NOT NULL,
        UNIQUE(owner,source_key))""")
    for table in SOURCES:
        predicate = " WHERE " + JOB_FILTER if table == "job_run" else ""
        sql(f"INSERT INTO research_retention_dirty(owner,source_key) SELECT '{table}',{key_expression(table)} FROM {table}{predicate}")
        for action, alias in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            watch = f" WHEN {alias}." + JOB_FILTER if table == "job_run" else ""
            if action == "UPDATE" and table == "job_run":
                watch += " OR OLD." + JOB_FILTER
            old_key = key_expression(table, "OLD")
            new_key = key_expression(table, alias)
            invalidate_old = ""
            if action == "UPDATE":
                invalidate_old = f"""DELETE FROM research_retention_dirty WHERE owner='{table}' AND source_key={old_key}
                    AND {old_key}<>{new_key}; INSERT INTO research_retention_dirty(owner,source_key)
                    SELECT '{table}',{old_key} WHERE {old_key}<>{new_key};"""
            sql(f"""CREATE TRIGGER retention_{table}_{action.lower()} AFTER {action} ON {table}{watch}
                BEGIN {invalidate_old} DELETE FROM research_retention_dirty WHERE owner='{table}' AND source_key={new_key};
                INSERT INTO research_retention_dirty(owner,source_key) VALUES ('{table}',{new_key}); END""")
