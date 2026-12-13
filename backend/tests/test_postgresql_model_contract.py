"""Offline dialect checks. No driver, DSN, server or application startup required."""

import pytest
from sqlalchemy import create_mock_engine

from app.db.models import Base


def test_packaged_main_db_respects_publication_and_original_sqlite_path(tmp_path, monkeypatch):
    from uuid import uuid4
    from pydantic import ValidationError
    from app.config import Settings

    path = tmp_path / "main db.sqlite"
    monkeypatch.setenv("OMI_PACKAGED_SQLITE_PATH", str(path))
    pg = "postgresql+psycopg://fixture@localhost/example"
    configured = Settings(_env_file=None, database_url="sqlite:///obsolete", postgres_publication_id=None)
    assert configured.database_url == "sqlite:///" + path.as_posix()
    assert Settings(_env_file=None, database_url=pg, postgres_publication_id=uuid4()).database_url == pg
    for url, publication in [(pg, None), ("sqlite:///obsolete", uuid4())]:
        with pytest.raises(ValidationError, match="POSTGRESQL_PUBLICATION_CONFIGURATION_MISMATCH"):
            Settings(_env_file=None, database_url=url, postgres_publication_id=publication)


def _compile(url):
    statements = []

    def capture(ddl, *_args, **_kwargs):
        statements.append(str(ddl.compile(dialect=engine.dialect)).strip())

    engine = create_mock_engine(url, capture)
    Base.metadata.create_all(engine, checkfirst=False)
    return statements


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
def test_model_ddl_and_partial_uniqueness(dialect):
    statements = _compile(f"{dialect}://")
    assert sum(sql.startswith("CREATE TABLE ") for sql in statements) == len(Base.metadata.tables)
    for table in Base.metadata.tables.values():
        for index in table.indexes:
            predicate = index.dialect_options["sqlite"].get("where")
            if predicate is not None and index.unique:
                prefix = f"CREATE UNIQUE INDEX {index.name} ON "
                matches = [sql for sql in statements if sql.startswith(prefix)]
                assert len(matches) == 1, index.name
                assert matches[0].endswith(f" WHERE {predicate}")
    for name, column, width in (("us_sec_company_fact", "tag", 160),
                                ("us_stock_master", "security_name", 240),
                                ("us_security_identifier_map", "exchange_code", 20),
                                ("taiwan_market_minute_state", "breadth_scope", 40)):
        stmt = next(sql for sql in statements if sql.startswith(f"CREATE TABLE {name} "))
        expected_type = f"VARCHAR({width})" if dialect == "sqlite" else "VARCHAR"
        assert f"{column} {expected_type}" in stmt
        assert (f"{column} VARCHAR(" in stmt) == (dialect == "sqlite")
    auction = next(sql for sql in statements if sql.startswith("CREATE TABLE taiwan_stock_auction_snapshot "))
    expected = "1" if dialect == "sqlite" else "true"
    assert f"ck_tw_stock_auction_provisional CHECK (provisional = {expected})" in auction
