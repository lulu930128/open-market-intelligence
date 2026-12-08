"""Exercise the actual Alembic graph and stopped maintenance owner on disposable files."""

from contextlib import closing
import sqlite3

from alembic import command
import pytest
from sqlalchemy import create_engine, inspect

from app.db import migrations
from app.db.models import MarketDailyPriceRevision, PortfolioHolding, PortfolioReceipt
from test_schema_maintenance import maintenance
from test_schema_maintenance_apply import arguments


PREVIOUS = "20261126_0109"
POSITIONS = "20261203_0110"


def config(path):
    value = migrations.create_alembic_config(f"sqlite:///{path.as_posix()}")
    value.config_file_name = None
    return value


@pytest.fixture(scope="module")
def previous(tmp_path_factory):
    # Exercise the actual historical schema, including the old uniqueness key.
    # Stamping today's ORM tables as 0109 would conceal bootstrap regressions.
    path = tmp_path_factory.mktemp("portfolio-0109") / "synthetic.sqlite"
    command.upgrade(config(path), PREVIOUS)
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("""
            INSERT INTO portfolio_holding (
                id,market,symbol,symbol_name,quantity,cost_amount,currency,note,tags,
                strategy_horizon,opened_at,is_active,created_at,updated_at,source,source_updated_at
            ) VALUES (?,?,?,?,?,?,?,'保留原始註記','legacy','swing','2026-05-01',?,
                      '2026-05-01 01:02:03','2026-12-03 04:05:06',?,?)
        """, [
            (7, "tw", "0050", "測試基金", 1000, None, "TWD", 1, "manual", None),
            (32, "tw", "2303", "舊觀測", 0, 0, "TWD", 0, "kgi", "2026-05-01 05:00:00"),
            (81, "us", "TEST", "Fractional", 0.375, 12.345, "USD", 1, "manual", None),
        ])
    return path


def fixture_copy(source, target):
    # Copy only the tiny synthetic test fixture.
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dest:
        src.backup(dest)
    return target


@pytest.fixture(scope="module")
def upgraded(previous, tmp_path_factory):
    path = fixture_copy(previous, tmp_path_factory.mktemp("portfolio-upgrade") / "owned.sqlite")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    args = arguments(path)
    receipt = maintenance.apply_stopped(**args)
    assert receipt["status"] == "SUCCEEDED", receipt
    assert receipt["before_revision"] == PREVIOUS
    assert receipt["after_revision"] == migrations.get_head_revision()
    assert receipt["migration"] == "COMMITTED"
    assert maintenance.apply_status(args["receipt_path"]) == receipt
    return path


def original_data(path, columns=None):
    with closing(sqlite3.connect(path)) as db:
        columns = columns or [row[1] for row in db.execute("PRAGMA table_info(portfolio_holding)")]
        rows = db.execute(f"SELECT {','.join(columns)} FROM portfolio_holding ORDER BY id").fetchall()
        indexes = db.execute("""
            SELECT name,sql FROM sqlite_master WHERE type='index'
            AND tbl_name='portfolio_holding' AND sql IS NOT NULL ORDER BY name
        """).fetchall()
    return columns, rows, indexes


def check_models(path):
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        schema = inspect(engine)
        for model in (PortfolioHolding, PortfolioReceipt, MarketDailyPriceRevision):
            table = model.__table__
            assert {c["name"] for c in schema.get_columns(table.name)} == set(table.columns.keys())
            assert {i["name"] for i in schema.get_indexes(table.name)} == {i.name for i in table.indexes}
            assert schema.get_pk_constraint(table.name)["constrained_columns"] == list(table.primary_key.columns.keys())
        unique, = schema.get_unique_constraints("portfolio_holding")
        assert unique["name"] == "uq_portfolio_position"
        assert unique["column_names"] == ["account_ref", "market", "symbol", "position_type", "side"]
    finally:
        engine.dispose()


def test_fresh_database_reaches_head(tmp_path):
    path = tmp_path / "empty.sqlite"
    migrations.run_database_migrations(f"sqlite:///{path.as_posix()}")
    observed = migrations.inspect_database_schema(path, check_integrity=True)
    assert observed["state"] == "DB_AT_HEAD" and observed["integrity"] == "ok"
    check_models(path)


def test_stopped_upgrade_preserves_legacy_rows_and_safe_downgrade(previous, upgraded, tmp_path):
    before = original_data(previous)
    assert original_data(upgraded, before[0]) == before
    check_models(upgraded)
    with closing(sqlite3.connect(upgraded)) as db:
        assert db.execute("""
            SELECT account_ref,position_type,side,quantity_unit,revision,reconciliation_status,
                   observed_at,confirmed_at,evidence_json FROM portfolio_holding
        """).fetchall() == [
            ("unbound", "legacy_unclassified", "long", "SHARES", 0, "unconfirmed", None, None, "{}")
        ] * len(before[1])
        assert not db.execute("SELECT 1 FROM portfolio_receipt").fetchall()
    path = fixture_copy(upgraded, tmp_path / "downgrade.sqlite")
    command.downgrade(config(path), PREVIOUS)
    assert original_data(path) == before
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("PRAGMA table_info(portfolio_receipt)").fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE portfolio_holding SET symbol='0050' WHERE id=32")


def test_position_identity_allows_parallel_accounts_and_sides(upgraded, tmp_path):
    path = fixture_copy(upgraded, tmp_path / "positions.sqlite")
    with closing(sqlite3.connect(path)) as db:
        insert = """
            INSERT INTO portfolio_holding (market,symbol,quantity,currency,is_active,created_at,
                updated_at,account_ref,position_type,side)
            VALUES ('tw','2303',1000,'TWD',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,?,?,?)
        """
        db.executemany(insert, [("a", "cash", "long"), ("a", "margin", "long"),
                                ("a", "short_selling", "short"), ("b", "cash", "long")])
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("a", "cash", "long"))


@pytest.mark.parametrize("change", [
    "account_ref='bound'", "position_type='margin'", "side='short'", "revision=1",
    "quantity_unit='unknown'", "reconciliation_status='conflict'",
    "observed_at=CURRENT_TIMESTAMP", "confirmed_at=CURRENT_TIMESTAMP",
    """evidence_json='{"retained":true}'""", "receipt",
])
def test_downgrade_refuses_unrepresentable_state(upgraded, tmp_path, change):
    path = fixture_copy(upgraded, tmp_path / "refuse.sqlite")
    command.downgrade(config(path), POSITIONS)
    with closing(sqlite3.connect(path)) as db, db:
        if change == "receipt":
            db.execute("""
                INSERT INTO portfolio_receipt (operation_id,kind,market,account_ref,recorded_at,
                    evidence_json,result_json) VALUES ('op','inventory','tw','a',CURRENT_TIMESTAMP,'{}','{}')
            """)
        else:
            db.execute(f"UPDATE portfolio_holding SET {change} WHERE id=7")
    before = original_data(path)
    with pytest.raises(RuntimeError, match="Older code cannot represent"):
        command.downgrade(config(path), PREVIOUS)
    assert original_data(path) == before
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (POSITIONS,)
        assert db.execute("SELECT operation_id FROM portfolio_receipt").fetchall() == (
            [("op",)] if change == "receipt" else []
        )


def test_owner_failure_before_commit_restores_0109(previous, tmp_path, monkeypatch):
    path = fixture_copy(previous, tmp_path / "rollback.sqlite")
    migrate = migrations.run_database_migrations
    reached = []

    def interrupt(*, connection):
        migrate(connection=connection)
        reached.append(inspect(connection).has_table("portfolio_receipt"))
        raise RuntimeError("synthetic interruption before owner commit")

    monkeypatch.setattr(migrations, "run_database_migrations", interrupt)
    receipt = maintenance.apply_stopped(**arguments(path))
    assert reached == [True]
    assert receipt["status"] != "SUCCEEDED"
    assert original_data(path) == original_data(previous)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (PREVIOUS,)
        assert not db.execute("PRAGMA table_info(portfolio_receipt)").fetchall()
