"""Bootstrap an empty, private PostgreSQL catalog from the 0112 contracts.

The schema version is independent of SQLite's migration graph. No cutover
certificate, runtime grant or default business records are created here.
"""
from pathlib import Path

from alembic import op

from postgres.guards_0112 import install

revision = "pg_0112"
down_revision = None
branch_labels = depends_on = None


def upgrade():
    conn = op.get_bind()
    root = Path(__file__).resolve().parents[1]
    for name in ("queries_0112.sql", "tables_0112.sql"):
        conn.exec_driver_sql((root / name).read_text(encoding="utf-8"))
    # SQLite history contains constraints and expression indexes supplied by
    # migrations rather than the table declarations.
    conn.exec_driver_sql("""
        ALTER TABLE research_trade_proposal_version
          ADD CONSTRAINT ck_research_proposal_revision CHECK (revision >= 1),
          ADD FOREIGN KEY (supersedes) REFERENCES research_trade_proposal_version (revision_id);
        ALTER TABLE research_candidate_revision
          ADD CONSTRAINT ck_research_candidate_revision_revision CHECK (revision >= 1);
        ALTER TABLE research_candidate_pending_revision
          ADD CONSTRAINT ck_research_candidate_pending_revision_revision CHECK (revision >= 1);
        CREATE INDEX ix_research_proposal_market_symbol_head ON research_trade_proposal_version
          (json_extract(payload_json,'$.market'),json_extract(payload_json,'$.symbol'),creation_id,revision,recorded_at);
        CREATE INDEX ix_research_candidate_promotion_link ON research_candidate_revision
          (json_extract(payload,'$.raw.reference_notes.research_proposal.proposal_id'));
        CREATE INDEX ix_research_candidate_stage_link ON research_candidate_revision
          (json_extract(payload,'$.raw.research_proposal.creation_id'));
    """)
    install(conn, in_revision=True)


def downgrade():
    raise RuntimeError("Retain the PostgreSQL target and recover the verified source with its post-cutover delta")
