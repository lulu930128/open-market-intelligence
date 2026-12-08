"""Preserve existing holding IDs. Legacy inventory has no proven account or cash split."""
from alembic import op
import sqlalchemy as sa

revision = "20261203_0110"
down_revision = "20261126_0109"
branch_labels = depends_on = None


def upgrade():
    with op.batch_alter_table("portfolio_holding") as batch:
        batch.drop_constraint("uq_portfolio_holding_market_symbol", type_="unique")
        batch.add_column(sa.Column("account_ref", sa.String(128), nullable=False, server_default="unbound"))
        batch.add_column(sa.Column("position_type", sa.String(32), nullable=False, server_default="legacy_unclassified"))
        batch.add_column(sa.Column("side", sa.String(12), nullable=False, server_default="long"))
        batch.add_column(sa.Column("quantity_unit", sa.String(16), nullable=False, server_default="SHARES"))
        batch.add_column(sa.Column("revision", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("reconciliation_status", sa.String(40), nullable=False, server_default="unconfirmed"))
        batch.add_column(sa.Column("observed_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("confirmed_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("evidence_json", sa.Text(), nullable=False, server_default="{}"))
        batch.create_unique_constraint("uq_portfolio_position", ["account_ref", "market", "symbol", "position_type", "side"])
    op.create_table(
        "portfolio_receipt",
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("operation_id", sa.String(180), nullable=False, unique=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("account_ref", sa.String(128), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("observation_accepted", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("before_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("result_json", sa.Text(), nullable=False),
    )
    op.create_index("ix_portfolio_receipt_scope", "portfolio_receipt", ["market", "account_ref", "revision"])


def downgrade():
    db = op.get_bind()
    if db.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM portfolio_receipt)")) or db.scalar(sa.text(
        "SELECT EXISTS(SELECT 1 FROM portfolio_holding WHERE account_ref <> 'unbound' "
        "OR side <> 'long' OR position_type <> 'legacy_unclassified' OR revision <> 0 "
        "OR quantity_unit <> 'SHARES' OR reconciliation_status <> 'unconfirmed' "
        "OR observed_at IS NOT NULL OR confirmed_at IS NOT NULL OR evidence_json <> '{}')"
    )):
        raise RuntimeError("Keep the position schema and receipts. Older code cannot represent the saved positions.")
    with op.batch_alter_table("portfolio_holding") as batch:
        batch.drop_constraint("uq_portfolio_position", type_="unique")
        for column in ("account_ref", "position_type", "side", "quantity_unit", "revision",
                       "reconciliation_status", "observed_at", "confirmed_at", "evidence_json"):
            batch.drop_column(column)
        batch.create_unique_constraint("uq_portfolio_holding_market_symbol", ["market", "symbol"])
    op.drop_table("portfolio_receipt")
