"""Avoid invalidating stock bar evidence when only provider health changes."""

from alembic import op


revision = "20261120_0105"
down_revision = "20261117_0104"
branch_labels = None
depends_on = None

TRIGGER = "tr_tw_intraday_revision_source_registry_update"
# Preserve invalidation for registry identity and configuration. Observation
# health clocks/messages and the ORM's updated_at do not revise stored bars.
REGISTRY_FIELDS = (
    "id", "source_name", "source_type", "category", "endpoint_url", "enabled",
    "fetch_interval_minutes", "priority", "parser_type", "auth_type",
    "reliability_level", "created_at",
)
BODY = "\n".join(
    "INSERT INTO taiwan_technical_input_revision (stock_id, generation, intraday_generation) "
    f"SELECT DISTINCT stock_id, 0, 1 FROM market_intraday_bar WHERE source_id = {ref}.id "
    "AND stock_id IS NOT NULL ON CONFLICT (stock_id) DO UPDATE SET "
    "intraday_generation = taiwan_technical_input_revision.intraday_generation + 1;"
    for ref in ("OLD", "NEW")
)


def _install(*, filtered: bool) -> None:
    dialect = op.get_bind().dialect.name
    if dialect not in {"sqlite", "postgresql"}:
        raise RuntimeError("Intraday revisions require SQLite or PostgreSQL")
    comparison = "IS NOT" if dialect == "sqlite" else "IS DISTINCT FROM"
    changed = " OR ".join(f"OLD.{field} {comparison} NEW.{field}" for field in REGISTRY_FIELDS)
    condition = f" WHEN ({changed})" if filtered else ""
    if dialect == "sqlite":
        op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER}")
        op.execute(f"CREATE TRIGGER {TRIGGER} AFTER UPDATE ON source_registry{condition} BEGIN {BODY} END")
    else:
        op.execute(f"CREATE OR REPLACE FUNCTION {TRIGGER}_fn() RETURNS trigger LANGUAGE plpgsql "
                   f"AS $$ BEGIN {BODY} RETURN NULL; END $$")
        op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON source_registry")
        op.execute(f"CREATE TRIGGER {TRIGGER} AFTER UPDATE ON source_registry FOR EACH ROW{condition} "
                   f"EXECUTE FUNCTION {TRIGGER}_fn()")


def upgrade() -> None:
    _install(filtered=True)


def downgrade() -> None:
    _install(filtered=False)
