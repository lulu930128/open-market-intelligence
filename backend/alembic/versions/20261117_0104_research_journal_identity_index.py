"""Index immutable research identity; preserve every payload and revision."""
from alembic import op
import sqlalchemy as sa

revision = "20261117_0104"
down_revision = "20261117_0103"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "sqlite":
        op.execute(sa.text("CREATE INDEX ix_research_proposal_market_symbol_head "
            "ON research_trade_proposal_version (json_extract(payload_json, '$.market'), "
            "json_extract(payload_json, '$.symbol'), creation_id, revision, recorded_at)"))


def downgrade():
    if op.get_bind().dialect.name == "sqlite":
        op.drop_index("ix_research_proposal_market_symbol_head", table_name="research_trade_proposal_version")
