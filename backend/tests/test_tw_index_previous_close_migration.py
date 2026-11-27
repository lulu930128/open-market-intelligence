from alembic import command
from sqlalchemy import create_engine, inspect, text

from app.db.migrations import create_alembic_config


def test_previous_close_reference_upgrade_preserves_legacy_and_reverses(tmp_path):
    url = f"sqlite:///{(tmp_path / 'index.db').as_posix()}"
    config = create_alembic_config(url)
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text("CREATE TABLE taiwan_current_index_snapshot (id INTEGER PRIMARY KEY, close_value FLOAT)"))
        db.execute(text("INSERT INTO taiwan_current_index_snapshot VALUES (17, 38195.43)"))
    try:
        command.stamp(config, "20261121_0107")
        command.upgrade(config, "20261126_0108")
        with engine.connect() as db:
            assert db.execute(text("SELECT id,close_value,previous_close_reference_json FROM taiwan_current_index_snapshot")).one() == (17, 38195.43, None)
        command.downgrade(config, "20261121_0107")
        assert [col["name"] for col in inspect(engine).get_columns("taiwan_current_index_snapshot")] == ["id", "close_value"]
        with engine.connect() as db:
            assert db.execute(text("SELECT id,close_value FROM taiwan_current_index_snapshot")).one() == (17, 38195.43)
    finally:
        engine.dispose()
