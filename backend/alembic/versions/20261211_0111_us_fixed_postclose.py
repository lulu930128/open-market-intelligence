"""Persist fixed post-close obligations and the policy frozen for each session."""
from alembic import op
import sqlalchemy as sa
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import json

revision = "20261211_0111"
down_revision = "20261203_0110"
branch_labels = depends_on = None


def upgrade():
    op.create_table("us_fixed_research_session", sa.Column("basis", sa.Date, primary_key=True),
        sa.Column("policy_json", sa.Text, nullable=False), sa.Column("policy_revision", sa.String(64), nullable=False),
        sa.Column("roster_revision", sa.String(64), nullable=False), sa.Column("enabled_json", sa.Text, nullable=False),
        if_not_exists=True)
    op.create_table("us_fixed_research_result",
        sa.Column("basis", sa.Date, sa.ForeignKey("us_fixed_research_session.basis"), primary_key=True),
        sa.Column("stock_id", sa.String(32), primary_key=True), sa.Column("position", sa.Integer, nullable=False),
        sa.Column("status", sa.String(24), nullable=False), sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("next_check", sa.DateTime), sa.Column("summary_json", sa.Text), sa.Column("result_json", sa.Text),
        if_not_exists=True)
    op.create_index("ix_us_fixed_due", "us_fixed_research_result", ["status", "next_check", "basis", "stock_id"], if_not_exists=True)
    op.create_index("ix_us_fixed_symbol_basis", "us_fixed_research_result", ["stock_id", "basis"], if_not_exists=True)
    now = datetime.now(timezone.utc)
    day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    # Freeze the initial product defaults in this revision. Downgrade retains user membership.
    insert_setting = sa.text("""
        INSERT INTO app_setting (setting_key, value_json, source, description, created_at, updated_at)
        VALUES (:key, :value, 'migration', :description, :now, :now)
        ON CONFLICT(setting_key) DO NOTHING
    """)
    stocks = [{"stock_id": s, "enabled": True} for s in ("MCD", "YUM", "KO", "PG", "WMT", "ABBV", "WM", "RTX", "V", "DUK", "MSFT", "NVDA")]
    for key, value, description in (
        ("us_fixed_postclose_adoption", {"day": day},
            "First supported fixed research date"),
        ("us_fixed_postclose_research", {"changes": [{"day": day, "roster": {"stocks": stocks}}]},
            "US fixed post-close research membership"),
    ):
        op.get_bind().execute(insert_setting, {"key": key, "value": json.dumps(value), "description": description,
            "now": now.strftime("%Y-%m-%d %H:%M:%S.%f")})


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM us_fixed_research_session LIMIT 1")).first():
        raise RuntimeError("US_FIXED_RESEARCH_HISTORY_PRESENT")
    op.execute("DELETE FROM app_setting WHERE setting_key = 'us_fixed_postclose_adoption'")
    op.drop_table("us_fixed_research_result")
    op.drop_table("us_fixed_research_session")
