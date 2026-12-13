"""Retain unzoned legacy capture evidence without manufacturing an instant."""
from alembic import op

revision = "pg_0118"
down_revision = "pg_0117"
branch_labels = depends_on = None


def upgrade():
    op.alter_column("taiwan_quote_contract_snapshot", "captured_at", nullable=True, schema="omi")
    op.execute("""CREATE TABLE omi_release.quote_clock_evidence (
        phase text NOT NULL CHECK (phase IN ('stage','pg_temp')),
        snapshot_id bigint NOT NULL,
        captured_text text NOT NULL,
        created_text text,
        updated_text text,
        payload_sha256 text NOT NULL,
        capture_zone text NOT NULL CHECK (capture_zone IN ('UTC','Asia/Taipei','unknown','explicit')),
        PRIMARY KEY (phase,snapshot_id)
    )""")


def downgrade():
    raise RuntimeError("Do not discard archived quote clock evidence")
