"""Persist fixed post-close obligations and the policy frozen for each session."""
from alembic import op
import sqlalchemy as sa
from datetime import datetime, timedelta, timezone
import json

revision = "20261126_0109"
down_revision = "20261126_0108"
branch_labels = depends_on = None


def upgrade():
    op.create_table("tw_fixed_research_session", sa.Column("basis", sa.Date, primary_key=True),
        sa.Column("policy_json", sa.Text, nullable=False), sa.Column("policy_revision", sa.String(64), nullable=False),
        sa.Column("roster_revision", sa.String(64), nullable=False), sa.Column("enabled_json", sa.Text, nullable=False),
        if_not_exists=True)
    op.create_table("tw_fixed_research_result",
        sa.Column("basis", sa.Date, sa.ForeignKey("tw_fixed_research_session.basis"), primary_key=True),
        sa.Column("stock_id", sa.String(8), primary_key=True), sa.Column("position", sa.Integer, nullable=False),
        sa.Column("status", sa.String(24), nullable=False), sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("next_check", sa.DateTime), sa.Column("summary_json", sa.Text), sa.Column("result_json", sa.Text),
        if_not_exists=True)
    op.create_index("ix_tw_fixed_due", "tw_fixed_research_result", ["next_check", "basis", "stock_id"], if_not_exists=True)
    op.create_index("ix_tw_fixed_symbol_basis", "tw_fixed_research_result", ["stock_id", "basis"], if_not_exists=True)
    now = datetime.now(timezone.utc)
    # Freeze the initial product defaults in this revision. Downgrade retains user membership.
    insert_setting = sa.text("""
        INSERT INTO app_setting (setting_key, value_json, source, description, created_at, updated_at)
        VALUES (:key, :value, 'migration', :description, :now, :now)
        ON CONFLICT(setting_key) DO NOTHING
    """)
    stocks = [{"stock_id": s, "enabled": True} for s in ("3711", "2327", "2408", "3008", "3037", "8046", "1303")]
    for key, value, description in (
        ("tw_fixed_postclose_adoption", {"day": now.astimezone(timezone(timedelta(hours=8))).date().isoformat()},
            "First supported fixed research date"),
        ("tw_fixed_postclose_research", {"changes": [{"day": "0001-01-01", "roster": {"stocks": stocks}}]},
            "Taiwan fixed post-close research membership"),
    ):
        op.get_bind().execute(insert_setting, {"key": key, "value": json.dumps(value), "description": description,
            "now": now.strftime("%Y-%m-%d %H:%M:%S.%f")})


def downgrade():
    op.execute("DELETE FROM app_setting WHERE setting_key = 'tw_fixed_postclose_adoption'")
    op.drop_table("tw_fixed_research_result")
    op.drop_table("tw_fixed_research_session")
