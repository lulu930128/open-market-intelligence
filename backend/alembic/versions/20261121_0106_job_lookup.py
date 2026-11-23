"""Index admission, dispatch and repair-window reads on the durable job ledger."""
from alembic import op
import sqlalchemy as sa


revision = "20261121_0106"
down_revision = "20261120_0105"
branch_labels = None
depends_on = None

INDEXES = {
    "ix_job_run_type_target_id": ["job_type", "target", "id"],
    "ix_job_run_type_status_id": ["job_type", "status", "id"],
    "ix_job_run_type_created": ["job_type", "created_at"],
}


def upgrade() -> None:
    # The baseline bootstraps new databases from current ORM metadata.
    existing = {item["name"]: item for item in sa.inspect(op.get_bind()).get_indexes("job_run")}
    for name, columns in INDEXES.items():
        index = existing.get(name)
        if index is not None and (
            index["column_names"] != columns or index["unique"]
            or any(key.endswith("_where") for key in index.get("dialect_options", {}))
        ):
            raise RuntimeError(f"Unexpected existing index definition: {name}")
    for name, columns in INDEXES.items():
        if name not in existing:
            op.create_index(name, "job_run", columns)


def downgrade() -> None:
    for name in reversed(INDEXES):
        op.drop_index(name, table_name="job_run")
