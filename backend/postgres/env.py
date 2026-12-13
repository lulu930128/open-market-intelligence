"""Only an explicit, transaction-owned PostgreSQL connection may migrate."""
from alembic import context

conn = context.config.attributes.get("connection")
if conn is None or conn.dialect.name != "postgresql" or not conn.in_transaction():
    raise RuntimeError("An existing PostgreSQL maintenance transaction is required")
if conn.exec_driver_sql("SELECT current_schema()").scalar_one() != "omi":
    raise RuntimeError("PostgreSQL migration requires the private omi schema")
context.configure(connection=conn, version_table="omi_pg_revision", version_table_schema="omi",
                  transactional_ddl=True)
with context.begin_transaction():
    context.run_migrations()
