"""Authorize exact research Journal maintenance only on the maintenance connection."""
from alembic import op

revision = "pg_0115"
down_revision = "pg_0114"
branch_labels = depends_on = None


def _guard(name, body):
    op.get_bind().exec_driver_sql(f"""
        CREATE OR REPLACE FUNCTION omi.{name}() RETURNS trigger
        LANGUAGE plpgsql SET search_path=pg_catalog,omi AS $fn$
        BEGIN {body} END $fn$""")


def upgrade():
    # The cluster administrator grants this role only to the dedicated maintenance
    # login. An absent role, an ordinary runtime login, and an unset permit all fail closed.
    authorized = "pg_has_role(session_user,to_regrole('omi_journal_maintenance'),'MEMBER') IS TRUE"
    reject = "RAISE EXCEPTION 'Journal maintenance owner required' USING ERRCODE='42501';"
    _guard("research_permit_issue", f"""
        IF NOT ({authorized}) OR NEW.operation NOT IN ('update','delete','expire') THEN {reject} END IF;
        RETURN NEW;""")
    _guard("research_expired_insert", f"""
        IF NOT ({authorized}) OR NOT EXISTS (SELECT FROM omi.research_journal_permit
            WHERE operation='expire' AND revision_id=NEW.revision_id) THEN {reject} END IF;
        RETURN NEW;""")
    for operation, result in (("update", "NEW"), ("delete", "OLD")):
        checks = ""
        if operation == "update":
            immutable = ("revision_id","creation_id","revision","supersedes","recorded_at","effective_at","payload_hash")
            checks = " OR NEW.writer_format IS DISTINCT FROM 2 OR " + " OR ".join(
                f"NEW.{col} IS DISTINCT FROM OLD.{col}" for col in immutable)
        _guard("research_proposal_no_" + operation, f"""
            IF NOT ({authorized}) OR NOT EXISTS (SELECT FROM omi.research_journal_permit
                WHERE operation='{operation}' AND revision_id=OLD.revision_id){checks} THEN {reject} END IF;
            RETURN {result};""")
    _guard("research_permit_end", """
        IF EXISTS (SELECT FROM omi.research_journal_permit WHERE revision_id=NEW.revision_id)
        THEN RAISE EXCEPTION 'Journal permit must close before commit' USING ERRCODE='23514'; END IF;
        RETURN NULL;""")
    op.get_bind().exec_driver_sql("""CREATE CONSTRAINT TRIGGER research_permit_end
        AFTER INSERT ON omi.research_journal_permit DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION omi.research_permit_end()""")


def downgrade():
    conn = op.get_bind()
    conn.exec_driver_sql("DROP TRIGGER research_permit_end ON omi.research_journal_permit")
    conn.exec_driver_sql("DROP FUNCTION omi.research_permit_end()")
    for name in ("research_permit_issue", "research_expired_insert", "research_proposal_no_update",
                 "research_proposal_no_delete"):
        _guard(name, "RAISE EXCEPTION 'Journal maintenance unavailable' USING ERRCODE='42501';")
