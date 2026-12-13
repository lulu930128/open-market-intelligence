"""Explicit maintenance entry point for the independent PostgreSQL graph."""
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect


def _config():
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parent))
    return cfg


def head_revision():
    return ScriptDirectory.from_config(_config()).get_current_head()


def upgrade_catalog(conn):
    if conn.dialect.name != "postgresql" or not conn.in_transaction():
        raise RuntimeError("PostgreSQL transaction required")
    if not conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(5197129, 112)").scalar_one():
        raise RuntimeError("PostgreSQL migration busy")
    if not inspect(conn).has_schema("omi"):
        conn.exec_driver_sql("CREATE SCHEMA omi")
        conn.exec_driver_sql("REVOKE ALL ON SCHEMA omi FROM PUBLIC")
    conn.exec_driver_sql("SET LOCAL search_path=omi,pg_catalog")
    cfg = _config()
    cfg.attributes["connection"] = conn
    command.upgrade(cfg, "head")
    return conn.exec_driver_sql("SELECT version_num FROM omi.omi_pg_revision").scalar_one()
