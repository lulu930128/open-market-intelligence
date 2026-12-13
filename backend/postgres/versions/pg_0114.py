"""Keep the nullable ingestion timestamps of the deployed SQLite 0112 schema."""
from alembic import op

revision = "pg_0114"
down_revision = "pg_0113"
branch_labels = depends_on = None

NULLABLE_INGESTION_TIMES = (
    "market_intraday_bar", "taiwan_quote_contract_snapshot", "taiwan_index_contract_snapshot",
    "taiwan_futures_quote_snapshot", "taiwan_futures_intraday_bar", "chart_drawing_snapshot",
    "market_index_daily_stat", "taiwan_market_minute_state", "market_chip_daily",
)


def upgrade():
    for table in NULLABLE_INGESTION_TIMES:
        for column in ("created_at", "updated_at"):
            op.alter_column(table, column, nullable=True, schema="omi")


def downgrade():
    # PostgreSQL checks existing values and rolls the transaction back if a
    # NULL exists. A downgrade never invents a replacement timestamp.
    for table in NULLABLE_INGESTION_TIMES:
        for column in ("created_at", "updated_at"):
            op.alter_column(table, column, nullable=False, schema="omi")
