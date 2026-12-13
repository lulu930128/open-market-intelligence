"""Store the cutover owner's final publication receipt outside both business schemas."""
from alembic import op

revision = "pg_0116"
down_revision = "pg_0115"
branch_labels = depends_on = None


def upgrade():
    conn = op.get_bind()
    conn.exec_driver_sql("CREATE SCHEMA omi_release")
    conn.exec_driver_sql("REVOKE ALL ON SCHEMA omi_release FROM PUBLIC")
    conn.exec_driver_sql("""CREATE TABLE omi_release.main_publication (
        singleton boolean PRIMARY KEY DEFAULT TRUE CHECK (singleton),
        publication_id uuid NOT NULL UNIQUE,
        system_identifier bigint NOT NULL,
        database_oid oid NOT NULL,
        schema_oid oid NOT NULL,
        writer_oid oid NOT NULL,
        journal_maintenance_oid oid NOT NULL CHECK (journal_maintenance_oid <> writer_oid),
        revision text NOT NULL,
        frozen_source_sha256 text NOT NULL CHECK (frozen_source_sha256 ~ '^[0-9a-f]{64}$'),
        reconciliation_sha256 text NOT NULL CHECK (reconciliation_sha256 ~ '^[0-9a-f]{64}$'),
        rollback_rehearsal_sha256 text NOT NULL CHECK (rollback_rehearsal_sha256 ~ '^[0-9a-f]{64}$'),
        published_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )""")


def downgrade():
    conn = op.get_bind()
    if conn.exec_driver_sql("SELECT EXISTS(SELECT FROM omi_release.main_publication)").scalar_one():
        raise RuntimeError("Cannot remove an active publication receipt")
    conn.exec_driver_sql("DROP TABLE omi_release.main_publication")
    conn.exec_driver_sql("DROP SCHEMA omi_release")
