"""PostgreSQL write guards for an isolated 0112 target, after historical COPY.

No grant to rewrite the Journal. Until there is a PostgreSQL maintenance owner
the application may append, but no connection may issue destruction permits.
"""
from contextlib import nullcontext

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.db.migrations import create_alembic_config
from app.research.retention_references import JOB_FILTER, SOURCES, key_columns


def _trigger(conn, name, table, when, action, body):
    # Identifiers are frozen migration names and the server-owned reference map.
    if not all(s.isidentifier() and len(s) <= 63 for s in (name, table)):
        raise ValueError("Invalid trigger identity")
    result = "OLD" if action == "DELETE" else "NEW"
    conn.exec_driver_sql(f"""
        CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $fn$
        BEGIN
            {body}
            RETURN {result};
        END $fn$""")
    conn.exec_driver_sql(f"""CREATE TRIGGER {name} {when} {action} ON {table}
        FOR EACH ROW EXECUTE FUNCTION {name}()""")


def _key(table, alias):
    # SQLite json_array uses no separator whitespace. Avoid stripping spaces
    # inside string values when reproducing persisted compound keys.
    values = " || ',' || ".join(f"to_json({alias}.{c})::text" for c in key_columns(table))
    return "'[' || " + values + " || ']'"


def _references(conn):
    for table in SOURCES:
        for action in ("INSERT", "UPDATE", "DELETE"):
            aliases = ("OLD", "NEW") if action == "UPDATE" else (("OLD",) if action == "DELETE" else ("NEW",))
            body = ""
            for alias in aliases:
                upsert = f"""
                    INSERT INTO research_retention_dirty(owner, source_key)
                    VALUES ('{table}', {_key(table, alias)})
                    ON CONFLICT (owner, source_key) DO UPDATE SET generation=excluded.generation;
                """
                if alias == "OLD" and action == "UPDATE":
                    upsert = f"IF ({_key(table, 'OLD')}) <> ({_key(table, 'NEW')}) THEN {upsert} END IF;"
                body += upsert
            if table == "job_run":
                condition = " OR ".join(f"{alias}.{JOB_FILTER}" for alias in aliases)
                body = f"IF {condition} THEN {body} END IF;"
            _trigger(conn, f"retention_{table}_{action.lower()}", table, "AFTER", action, body)


def _journal(conn):
    journal = "research_trade_proposal_version"
    immutable = "RAISE EXCEPTION 'Journal maintenance unavailable' USING ERRCODE='42501';"
    for name, table, action in (
        ("research_permit_issue", "research_journal_permit", "INSERT"),
        ("research_permit_no_update", "research_journal_permit", "UPDATE"),
        ("research_expired_insert", "research_proposal_expired", "INSERT"),
        ("research_expired_no_update", "research_proposal_expired", "UPDATE"),
        ("research_expired_no_delete", "research_proposal_expired", "DELETE"),
        ("research_proposal_no_update", journal, "UPDATE"),
        ("research_proposal_no_delete", journal, "DELETE"),
    ):
        _trigger(conn, name, table, "BEFORE", action, immutable)
    for table in ("research_candidate_revision", "research_candidate_pending_revision"):
        for action in ("UPDATE", "DELETE"):
            _trigger(conn, f"{table}_no_{action.lower()}", table, "BEFORE", action, immutable)
        _trigger(conn, f"{table}_no_replace", table, "BEFORE", "INSERT", f"""
            IF EXISTS (SELECT FROM {table} WHERE id=NEW.id AND revision=NEW.revision)
            THEN {immutable} END IF;""")
    _trigger(conn, "research_proposal_no_replace", journal, "BEFORE", "INSERT", f"""
        IF EXISTS (SELECT FROM {journal} WHERE revision_id=NEW.revision_id
          OR (creation_id=NEW.creation_id AND revision=NEW.revision)
          OR supersedes=NEW.supersedes) THEN {immutable} END IF;""")
    _trigger(conn, "research_proposal_projection_writer", journal, "BEFORE", "INSERT", """
        IF NEW.writer_format IS DISTINCT FROM 2 OR EXISTS (
            SELECT FROM research_proposal_expired WHERE creation_id=NEW.creation_id)
        THEN RAISE EXCEPTION 'Journal format 2 required or identity expired'; END IF;""")
    for action in ("INSERT", "UPDATE", "DELETE"):
        _trigger(conn, "retention_format_" + action.lower(), journal, "AFTER", action,
                 "UPDATE research_screen_backlog SET format_used=1 WHERE id=1 AND format_used=0;")
    _trigger(conn, "retention_new_screen", "research_proposal_list_revision", "AFTER", "INSERT", """
        IF NEW.market='TW' AND NEW.origin='OMI_SCREEN' THEN
            INSERT INTO research_screen_due(creation_id,check_at) VALUES (NEW.creation_id,'')
            ON CONFLICT(creation_id) DO UPDATE SET check_at='';
        END IF;""")
    _trigger(conn, "retention_expired_job", "job_run", "BEFORE", "INSERT", """
        IF NEW.job_type='tw.program_nomination' AND EXISTS (
            SELECT FROM research_proposal_expired WHERE creation_id=NEW.target)
        THEN RAISE EXCEPTION 'RESEARCH_SCREEN_EXPIRED'; END IF;""")
    _trigger(conn, "retention_expired_candidate", "research_candidate_revision", "BEFORE", "INSERT", """
        IF EXISTS (SELECT FROM research_proposal_expired WHERE creation_id IN (
            NEW.payload::json #>> '{raw,reference_notes,research_proposal,proposal_id}',
            NEW.payload::json #>> '{raw,research_proposal,creation_id}',
            NEW.payload::json #>> '{raw,protection,research_management,creation_id}'))
        THEN RAISE EXCEPTION 'RESEARCH_SCREEN_EXPIRED'; END IF;""")


def install(conn, *, in_revision=False):
    if conn.dialect.name != "postgresql" or not conn.in_transaction():
        raise RuntimeError("PostgreSQL owner transaction required")
    scripts = ScriptDirectory.from_config(create_alembic_config("sqlite://"))
    # A nested Operations.context removes the outer op proxy on exit and
    # prevents the next revision in the same Alembic upgrade from running.
    context = nullcontext() if in_revision else Operations.context(MigrationContext.configure(conn))
    with context:
        # These historical revisions already own dialect-specific functions.
        for revision in ("20260914_0087", "20261006_0091", "20261101_0097",
                         "20261101_0098", "20261120_0105"):
            scripts.get_revision(revision).module.upgrade()
    _trigger(conn, "tr_us_intraday_observation_state_bar_delete", "market_intraday_bar",
             "AFTER", "DELETE", "DELETE FROM us_intraday_observation_state WHERE bar_id=OLD.id;")
    _references(conn)
    _journal(conn)
