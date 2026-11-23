"""Upgrade a seeded 0104 database and measure work inside its writer lock."""
from contextlib import closing
import sqlite3

from alembic import command
from sqlalchemy import create_engine

from app.db.migrations import create_alembic_config
from app.db.models import SourceRegistry


def test_source_health_update_cost_and_semantic_invalidation(tmp_path):
    path = tmp_path / "source-revision.sqlite"
    url = f"sqlite:///{path.as_posix()}"
    engine = create_engine(url)
    SourceRegistry.__table__.create(engine)
    with engine.begin() as connection:
        connection.execute(SourceRegistry.__table__.insert(), [
            dict(id=1, source_name="one", source_type="fixture", category="quotes"),
            dict(id=2, source_name="two", source_type="fixture", category="quotes"),
        ])
    engine.dispose()
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE market_intraday_bar (source_id INTEGER, stock_id TEXT);
            CREATE INDEX bars_by_source ON market_intraday_bar (source_id);
            CREATE TABLE taiwan_technical_input_revision
                (stock_id TEXT PRIMARY KEY, generation INTEGER, intraday_generation INTEGER);
        """)
        db.executemany("INSERT INTO market_intraday_bar VALUES (?, ?)",
                       ((1, str(i % 40)) for i in range(20_000)))
        db.execute("INSERT INTO market_intraday_bar VALUES (2, 'other')")
    config = create_alembic_config(url)
    command.stamp(config, "20261117_0104")
    command.upgrade(config, "20261120_0105")

    def change(statement):
        steps = 0

        def count():
            nonlocal steps
            steps += 1
            return 0

        with closing(sqlite3.connect(path)) as db, db:
            db.set_progress_handler(count, 100)
            db.execute(statement)
        return steps

    health_update = ("UPDATE source_registry SET last_success_at = CURRENT_TIMESTAMP, "
                     "last_error_at = NULL, last_error_message = NULL, updated_at = CURRENT_TIMESTAMP WHERE id=1")
    assert change(health_update) < 5
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM taiwan_technical_input_revision").fetchone() == (0,)
    change("UPDATE source_registry SET priority = priority + 1 WHERE id=1")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*), MIN(intraday_generation), MAX(intraday_generation) "
                          "FROM taiwan_technical_input_revision").fetchone() == (40, 2, 2)
    command.downgrade(config, "20261117_0104")
    assert change(health_update) > 1000
    command.upgrade(config, "20261120_0105")
    assert change(health_update) < 5
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM market_intraday_bar").fetchone() == (20_001,)
        assert db.execute("SELECT COUNT(*), MIN(intraday_generation) "
                          "FROM taiwan_technical_input_revision").fetchone() == (40, 4)
