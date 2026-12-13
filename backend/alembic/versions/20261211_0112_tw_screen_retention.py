"""Bounded TW screen reclamation. No Journal payload is read during upgrade."""
from alembic import op
from app.research.retention_references import SOURCES, reference_schema

revision = "20261211_0112"
down_revision = "20261211_0111"
branch_labels = depends_on = None
JOURNAL = "research_trade_proposal_version"


def upgrade():
    bind = op.get_bind()
    upgrade_journal(bind)
    install_references(bind)


def upgrade_journal(bind):
    sql = bind.exec_driver_sql
    if not bind.connection.driver_connection.in_transaction:
        sql("BEGIN IMMEDIATE")
    sql("""CREATE TABLE research_proposal_expired (
        creation_id TEXT PRIMARY KEY NOT NULL, revision_id TEXT NOT NULL, expires_at TEXT NOT NULL)""")
    sql("""CREATE TABLE research_screen_predecessor (
        revision_id TEXT PRIMARY KEY NOT NULL, source_id TEXT NOT NULL)""")
    sql("CREATE INDEX ix_screen_predecessor ON research_screen_predecessor(source_id)")
    sql("CREATE TABLE research_screen_due (creation_id TEXT PRIMARY KEY NOT NULL, check_at TEXT NOT NULL)")
    sql("CREATE INDEX ix_screen_due_at ON research_screen_due(check_at,creation_id)")
    sql("""CREATE TABLE research_screen_backlog (
        id INTEGER PRIMARY KEY CHECK(id=1),phase TEXT NOT NULL, purged INTEGER NOT NULL DEFAULT 0,
        payload_bytes INTEGER NOT NULL DEFAULT 0,encoded INTEGER NOT NULL DEFAULT 0,
        saved_bytes INTEGER NOT NULL DEFAULT 0,exceptions INTEGER NOT NULL DEFAULT 0,
        prefer_due INTEGER NOT NULL DEFAULT 1,format_used INTEGER NOT NULL DEFAULT 0)""")
    sql("INSERT INTO research_screen_backlog(id,phase) VALUES (1,'indexing')")
    for action in ("insert", "update", "delete"):
        sql(f"""CREATE TRIGGER retention_format_{action} AFTER {action} ON {JOURNAL}
            WHEN (SELECT format_used FROM research_screen_backlog WHERE id=1)=0
            BEGIN UPDATE research_screen_backlog SET format_used=1 WHERE id=1; END""")
    sql("""INSERT INTO research_screen_due SELECT p.creation_id,'' FROM research_proposal_list_revision p
        WHERE p.revision=1 AND p.market='TW' AND p.origin='OMI_SCREEN' AND NOT EXISTS
        (SELECT 1 FROM research_proposal_active_retirement r WHERE r.revision_id=p.revision_id)""")
    sql("""CREATE TRIGGER retention_new_screen AFTER INSERT ON research_proposal_list_revision
        WHEN NEW.market='TW' AND NEW.origin='OMI_SCREEN'
        BEGIN INSERT INTO research_screen_due VALUES (NEW.creation_id,'')
        ON CONFLICT(creation_id) DO UPDATE SET check_at=''; END""")
    sql("CREATE TABLE research_journal_permit (operation TEXT NOT NULL, revision_id TEXT PRIMARY KEY NOT NULL)")
    sql("""CREATE TRIGGER research_permit_issue BEFORE INSERT ON research_journal_permit
        WHEN omi_journal_authorize(NEW.operation,NEW.revision_id) IS NOT 1
        BEGIN SELECT RAISE(ABORT,'Journal maintenance owner required'); END""")
    sql("""CREATE TRIGGER research_permit_no_update BEFORE UPDATE ON research_journal_permit
        BEGIN SELECT RAISE(ABORT,'immutable Journal permit'); END""")
    sql("""CREATE TRIGGER research_expired_insert BEFORE INSERT ON research_proposal_expired
        WHEN NOT EXISTS (SELECT 1 FROM research_journal_permit WHERE operation='expire' AND revision_id=NEW.revision_id)
        OR EXISTS (SELECT 1 FROM research_proposal_expired WHERE creation_id=NEW.creation_id)
        BEGIN SELECT RAISE(ABORT,'immutable expiry identity'); END""")
    for action in ("update", "delete"):
        sql(f"""CREATE TRIGGER research_expired_no_{action} BEFORE {action} ON research_proposal_expired
            BEGIN SELECT RAISE(ABORT,'immutable expiry identity'); END""")
    for action in ("update", "delete"):
        sql(f"DROP TRIGGER research_proposal_no_{action}")
        immutable = ""
        if action == "update":
            immutable = " OR NEW.writer_format IS NOT 2 OR " + " OR ".join(
                f"NEW.{field} IS NOT OLD.{field}" for field in
                ("revision_id", "creation_id", "revision", "supersedes", "recorded_at", "effective_at", "payload_hash"))
        sql(f"""CREATE TRIGGER research_proposal_no_{action} BEFORE {action} ON {JOURNAL}
            WHEN NOT EXISTS (SELECT 1 FROM research_journal_permit
                WHERE revision_id=OLD.revision_id AND operation='{action}'){immutable}
            BEGIN SELECT RAISE(ABORT,'research proposal versions are immutable'); END""")
    sql("DROP TRIGGER research_proposal_projection_writer")
    sql(f"""CREATE TRIGGER research_proposal_projection_writer BEFORE INSERT ON {JOURNAL}
        WHEN NEW.writer_format IS NOT 2 OR EXISTS (SELECT 1 FROM research_proposal_expired WHERE creation_id=NEW.creation_id)
        BEGIN SELECT RAISE(ABORT,'Journal format 2 required or identity expired'); END""")


def install_references(bind):
    sql = bind.exec_driver_sql
    reference_schema(bind)
    sql("""CREATE TRIGGER retention_expired_candidate BEFORE INSERT ON research_candidate_revision
        WHEN EXISTS (SELECT 1 FROM research_proposal_expired WHERE creation_id IN
            (json_extract(NEW.payload,'$.raw.reference_notes.research_proposal.proposal_id'),
             json_extract(NEW.payload,'$.raw.research_proposal.creation_id'),
             json_extract(NEW.payload,'$.raw.protection.research_management.creation_id')))
        BEGIN SELECT RAISE(ABORT,'RESEARCH_SCREEN_EXPIRED'); END""")
    sql("""CREATE TRIGGER retention_expired_job BEFORE INSERT ON job_run
        WHEN NEW.job_type='tw.program_nomination' AND EXISTS
        (SELECT 1 FROM research_proposal_expired WHERE creation_id=NEW.target)
        BEGIN SELECT RAISE(ABORT,'RESEARCH_SCREEN_EXPIRED'); END""")


def downgrade():
    bind = op.get_bind()
    sql = bind.exec_driver_sql
    if not bind.connection.driver_connection.in_transaction:
        sql("BEGIN IMMEDIATE")
    if sql("SELECT format_used FROM research_screen_backlog WHERE id=1").scalar_one():
        raise RuntimeError("Used Journal format 0112 requires a compatible reader; disable maintenance to pause.")
    for table in SOURCES:
        for action in ("insert", "update", "delete"):
            sql(f"DROP TRIGGER retention_{table}_{action}")
    for name in ("retention_expired_job", "retention_expired_candidate", "retention_new_screen",
                 "research_proposal_projection_writer", "retention_format_insert",
                 "retention_format_update", "retention_format_delete"):
        sql(f"DROP TRIGGER {name}")
    for action in ("update", "delete"):
        sql(f"DROP TRIGGER research_proposal_no_{action}")
        sql(f"""CREATE TRIGGER research_proposal_no_{action} BEFORE {action} ON {JOURNAL}
            BEGIN SELECT RAISE(ABORT,'research proposal versions are immutable'); END""")
    sql(f"""CREATE TRIGGER research_proposal_projection_writer BEFORE INSERT ON {JOURNAL}
        WHEN NEW.writer_format IS NOT 1 BEGIN SELECT RAISE(ABORT,'Journal projection writer required'); END""")
    for table in ("research_retention_ref", "research_retention_dirty", "research_journal_permit",
                  "research_proposal_expired", "research_screen_predecessor", "research_screen_due", "research_screen_backlog"):
        sql(f"DROP TABLE {table}")
