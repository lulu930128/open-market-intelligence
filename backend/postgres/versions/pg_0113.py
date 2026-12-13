"""Preserve observed market strings and unrounded intraday ETF premiums."""
import sqlalchemy as sa
from alembic import op

revision = "pg_0113"
down_revision = "pg_0112"
branch_labels = depends_on = None


def upgrade():
    op.alter_column("us_security_identifier_map", "exchange_code", schema="omi",
                    existing_type=sa.String(20), type_=sa.String())
    op.alter_column("us_stock_master", "security_name", schema="omi",
                    existing_type=sa.String(240), type_=sa.String())
    op.alter_column("taiwan_etf_inav_snapshot", "premium_discount_pct", schema="omi",
                    existing_type=sa.Numeric(14, 6), type_=sa.Numeric())
    op.alter_column("us_sec_company_fact", "tag", schema="omi",
                    existing_type=sa.String(160), type_=sa.String())
    op.alter_column("taiwan_market_minute_state", "breadth_scope", schema="omi",
                    existing_type=sa.String(40), type_=sa.String())


def downgrade():
    raise RuntimeError("Narrowing these columns would reject existing market evidence")
