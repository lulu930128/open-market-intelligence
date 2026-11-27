"""Retain the receipt used to calculate current Taiwan index changes."""
from alembic import op
import sqlalchemy as sa

revision = "20261126_0108"
down_revision = "20261121_0107"
branch_labels = depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("taiwan_current_index_snapshot")
    if not any(column["name"] == "previous_close_reference_json" for column in columns):
        op.add_column("taiwan_current_index_snapshot", sa.Column("previous_close_reference_json", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("taiwan_current_index_snapshot", "previous_close_reference_json")
