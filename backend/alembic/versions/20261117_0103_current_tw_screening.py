"""Retire TW selector-only configuration, preserving current settings and all Journal rows."""
from copy import deepcopy
import json

from alembic import op
import sqlalchemy as sa

revision = "20261117_0103"
down_revision = "20261117_0102"
branch_labels = None
depends_on = None


def migrate_payload(payload):
    """One-time data migration, never called by settings GET or the evaluator."""
    result = deepcopy(payload)
    for key in ("minimum_score", "daily_weight", "weekly_weight", "factors"):
        result.pop(key, None)
    if result.get("screening") is None:
        result["screening"] = {}
    screening = result["screening"]
    screening["version"] = 4
    reversal = screening.setdefault("reversal", {})
    for key in ("lookback", "minimum_move_pct", "minimum_deviation_atr"):
        reversal.pop(key, None)
    screening.setdefault("plan", {}).pop("stop_buffer_atr", None)
    for key in ("quality", "directions", "left_reversal", "consolidation"):
        if screening.get(key) is None:
            screening[key] = {}
    quality = screening["quality"]
    quality.pop("range_entry_mode", None)
    if quality.get("structure_break_margin_atr") is None:
        quality["structure_break_margin_atr"] = quality.get("reclaim_margin_atr", 0.2)
    if screening["directions"].get("preparation") is None:
        screening["directions"]["preparation"] = {}
    return result


def upgrade():
    settings = sa.table("app_setting", sa.column("setting_key", sa.String), sa.column("value_json", sa.Text))
    connection = op.get_bind()
    value = connection.execute(sa.select(settings.c.value_json).where(settings.c.setting_key == "tw_observation_screening")).scalar_one_or_none()
    if value is not None:
        connection.execute(settings.update().where(settings.c.setting_key == "tw_observation_screening").values(
            value_json=json.dumps(migrate_payload(json.loads(value)), ensure_ascii=False, sort_keys=True)))


def downgrade():
    raise RuntimeError("Retired selector parameters cannot be reconstructed. Restore the pre-migration owner backup before rolling back this release.")
