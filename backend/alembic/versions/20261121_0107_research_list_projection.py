"""Build research list projections without rewriting existing Journal revisions."""

from alembic import op
import sqlalchemy as sa

from app.research.journal_projection import metadata, projection, projection_row, retirements
from app.research.trade_journal import proposal_versions, _decode

revision = "20261121_0107"
down_revision = "20261121_0106"
branch_labels = depends_on = None
JOURNAL = "research_trade_proposal_version"
ADOPTION_INDEXES = {
    "ix_research_candidate_promotion_link": "$.raw.reference_notes.research_proposal.proposal_id",
    "ix_research_candidate_stage_link": "$.raw.research_proposal.creation_id",
}


def rebuild(bind):
    """Requires an empty projection and the migration owner's write transaction."""
    previous = None
    rows = bind.execute(
        sa.select(proposal_versions).order_by(proposal_versions.c.creation_id, proposal_versions.c.revision)
    )
    for batch in rows.partitions(16):
        projected = []
        for row in batch:
            version = _decode(row, previous)
            if (version.creation_id, version.revision_id, version.revision, version.supersedes) != (
                row.creation_id,
                row.revision_id,
                row.revision,
                row.supersedes,
            ):
                raise ValueError("Journal identity mismatch")
            projected.append(projection_row(version))
            previous = version
        bind.execute(projection.insert(), projected)


def upgrade():
    bind = op.get_bind()
    # SQLite legacy transaction mode does not start a transaction for DDL.
    if not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    op.add_column(JOURNAL, sa.Column("writer_format", sa.Integer(), nullable=True))
    for table in metadata.sorted_tables:
        table.create(bind)
    for name, path in ADOPTION_INDEXES.items():
        bind.exec_driver_sql(f"CREATE INDEX {name} ON research_candidate_revision(json_extract(payload,'{path}'))")
    rebuild(bind)
    bind.exec_driver_sql(
        f"CREATE TRIGGER research_proposal_projection_writer BEFORE INSERT ON {JOURNAL} "
        "WHEN NEW.writer_format IS NOT 1 BEGIN SELECT RAISE(ABORT,'Journal projection writer required'); END"
    )


def downgrade():
    bind = op.get_bind()
    compact = bind.exec_driver_sql(
        f"SELECT 1 FROM {JOURNAL} WHERE json_extract(payload_json,'$._storage') IS NOT NULL LIMIT 1"
    ).first()
    if compact or bind.execute(sa.select(retirements.c.revision_id).limit(1)).first():
        raise RuntimeError("Restore a verified compatible backup to preserve research history and visibility")
    bind.exec_driver_sql("DROP TRIGGER research_proposal_projection_writer")
    for name in ADOPTION_INDEXES:
        op.drop_index(name)
    for table in reversed(metadata.sorted_tables):
        table.drop(bind)
    op.drop_column(JOURNAL, "writer_format")
