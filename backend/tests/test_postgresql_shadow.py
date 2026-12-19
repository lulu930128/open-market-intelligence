"""Opt-in only. Use a new local Docker container, never a caller-supplied DB."""

from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import time
from datetime import timezone

import pytest
from sqlalchemy import URL, create_engine, inspect, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.db.models import (
    Base, JobRun, MarketIntradayBar, MarketIntradayBarLineage, RawFetchResult, SourceRegistry,
    USIntradayObservationState,
)

pytestmark = pytest.mark.skipif(
    os.getenv("OMI_TEST_POSTGRESQL") != "1", reason="requires explicit local Docker opt-in",
)
if os.getenv("OMI_TEST_POSTGRESQL") == "1":
    from test_us_intraday_receipt_ordering import db_engine  # noqa: F401

_IMAGE = "postgres:17-alpine@sha256:69bacad2d537e24ac7f3e54cf875c3f0c2e8a985a40db3f63d27ab777748cd67"


def _docker(*args, **kwargs):
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=True, timeout=60, **kwargs,
    ).stdout.strip()


@pytest.fixture(scope="module")
def postgres():
    import psycopg  # noqa: F401 - fail before creating a container if missing
    from app.research import candidate_store, journal_projection, retention_schema, trade_journal

    if os.environ.get("DOCKER_HOST") or not _docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    ).startswith(("npipe://", "unix://")):
        pytest.fail("Use a local Docker context without DOCKER_HOST")
    password = secrets.token_hex(32)
    container = _docker(
        "run", "--detach", "--rm", "--pull=never", "--env", "POSTGRES_PASSWORD",
        "--publish", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data:rw,size=512m",
        _IMAGE, env={**os.environ, "POSTGRES_PASSWORD": password},
    )
    try:
        address = _docker("port", container, "5432/tcp")
        host, port = address.split(":")
        assert host == "127.0.0.1"
        url = URL.create("postgresql+psycopg", username="postgres", password=password,
                         host=host, port=int(port), database="postgres")
        engine = create_engine(url, connect_args={
            "hostaddr": host, "connect_timeout": 3,
            "options": "-c statement_timeout=15000 -c lock_timeout=3000 -c timezone=UTC",
        })
        try:
            deadline = time.monotonic() + 45
            while True:
                try:
                    with engine.connect() as connection:
                        print("PostgreSQL", connection.exec_driver_sql("SHOW server_version").scalar_one())
                    break
                except OperationalError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.5)
            # Disposable model contract only. No runtime initialization or migration stamps.
            with engine.begin() as connection:
                for owner in (Base, candidate_store, journal_projection, retention_schema, trade_journal):
                    owner.metadata.create_all(connection, checkfirst=False)
            yield engine
        finally:
            engine.dispose()
    finally:
        _docker("rm", "--force", container)


def test_final_lineage_clock_uses_changed_bar_and_unchanged_parent(postgres, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from omi_postgres_publish import _bar_clock_join, bar_zone

    with postgres.connect() as conn:
        conn.exec_driver_sql("""CREATE TEMP VIEW market_intraday_bar AS
            SELECT 11 AS id, 'TWSE' AS market, 'twse' AS provider, 'twse' AS source
            UNION ALL SELECT 12, 'US', 'alpaca', 'alpaca.sip.stock_bars.1m'""")
        rows = conn.exec_driver_sql(
            f"SELECT s.bar_id, {bar_zone('b')} FROM (VALUES (11),(12),(12)) s(bar_id)"
            + _bar_clock_join("pg_temp") + " ORDER BY s.bar_id"
        ).all()
        assert rows == [(11, "Asia/Taipei"), (12, "UTC"), (12, "UTC")]


def test_postgresql_catalog(postgres, tmp_path):
    from alembic import command
    from app.db.migrations import create_alembic_config

    # Compare against the actual SQLite upgrade chain, including non-ORM tables.
    url = URL.create("sqlite", database=str(tmp_path / "reference.db"))
    config = create_alembic_config(str(url))
    # Keep Alembic's fileConfig from replacing the caller's pytest log handlers.
    config.config_file_name = None
    command.upgrade(config, "head")
    reference = create_engine(url)
    try:
        sqlite = inspect(reference)
        names = set(sqlite.get_table_names()) - {"alembic_version"}
        columns = {name: {c["name"] for c in sqlite.get_columns(name)} for name in names}
        primary_keys = {n: sqlite.get_pk_constraint(n)["constrained_columns"] for n in names}
        with reference.connect() as connection:
            triggers = connection.exec_driver_sql(
                "SELECT tbl_name,name FROM sqlite_master WHERE type='trigger'"
            ).all()
            print(f"SQLite reference: {len(names)} tables, {len(triggers)} triggers")
    finally:
        reference.dispose()
    catalog = inspect(postgres)
    assert set(catalog.get_table_names()) == names
    assert {t: {c["name"] for c in cs} for (_, t), cs in catalog.get_multi_columns().items()} == columns
    assert {t: pk["constrained_columns"] for (_, t), pk in catalog.get_multi_pk_constraint().items()} == primary_keys
    for table in Base.metadata.tables.values():
        expected = {index.name for index in table.indexes if index.unique}
        if expected:
            actual = {index["name"] for index in catalog.get_indexes(table.name) if index["unique"]}
            assert expected <= actual, table.name
    from postgres.guards_0112 import install

    with postgres.connect() as connection:
        connection.begin()
        install(connection)
        installed = connection.exec_driver_sql("""
            SELECT c.relname,t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            WHERE c.relnamespace=current_schema()::regnamespace AND NOT t.tgisinternal AND t.tgenabled='O'
        """).all()
        assert set(installed) == set(triggers)
        _assert_guard_behavior(connection)
        connection.rollback()


def test_portfolio_inventory_and_regional_clocks(postgres):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.market.stock_volume_pace import mutate_market_intraday_history
    from app.portfolio import kgi_sync, service
    from test_portfolio_positions import snapshot, position

    with postgres.connect() as conn:
        conn.begin()
        with Session(conn, join_transaction_mode="create_savepoint") as db:
            value = snapshot(1, position())
            applied = kgi_sync.apply_native_snapshot(db, value)
            assert applied["revision"] == kgi_sync.apply_native_snapshot(db, value)["revision"]
            summary = service.holdings_summary(db, market="tw", account_ref=value["account_ref"])
            assert summary["revision"] == summary["latest_observation"]["revision"] == applied["revision"]
            assert summary["holding_count"] == 1
            for market, tzname in (("JP", "Asia/Tokyo"), ("KR", "Asia/Seoul"), ("US", "America/New_York")):
                zone = ZoneInfo(tzname)
                at = datetime(2026, 7, 16, 9, 30, tzinfo=zone)
                kwargs = dict(provider="yahoo_finance_chart", stock_id=market, market=market, symbol=market,
                              interval="1m", source="yahoo_finance_chart", source_url=None,
                              points=[dict(time=at.isoformat(), price=1)], market_timezone=zone)
                assert mutate_market_intraday_history(db, **kwargs) == 1
                db.flush()
                assert mutate_market_intraday_history(db, **kwargs) == 0
                assert db.scalar(select(MarketIntradayBar.bar_time).where(
                    MarketIntradayBar.stock_id == market)) == at.astimezone(timezone.utc)
        conn.rollback()


def _assert_guard_behavior(connection):
    from sqlalchemy.exc import DBAPIError

    sql = connection.exec_driver_sql
    sql("INSERT INTO research_screen_backlog(id,phase) VALUES(1,'indexing')")
    sql("""INSERT INTO research_trade_proposal_version
        (revision_id,creation_id,revision,recorded_at,effective_at,payload_json,payload_hash,writer_format)
        VALUES ('r1','c1',1,'now','now','{}','x',2)""")
    assert sql("SELECT format_used FROM research_screen_backlog").scalar_one() == 1
    for statement in (
        "UPDATE research_trade_proposal_version SET payload_json='{}'",
        "DELETE FROM research_trade_proposal_version",
        "INSERT INTO research_journal_permit VALUES ('delete','r1')",
        "INSERT INTO research_proposal_expired VALUES ('c1','r1','now')",
    ):
        with pytest.raises(DBAPIError) as failure, connection.begin_nested():
            sql(statement)
        assert failure.value.orig.sqlstate == "42501"
    sql("""INSERT INTO research_candidate_revision(id,revision,candidate_id,recorded_at,payload,digest)
           VALUES ('a b',1,'c','now','{}','x')""")
    assert sql("SELECT source_key FROM research_retention_dirty WHERE owner='research_candidate_revision'").scalar_one() == '["a b",1]'
    connection.execute(MarketIntradayBar.__table__.insert().values(
        provider="fixture", stock_id="ZZ1", interval="1m", source="fixture",
        bar_time="2026-12-01 03:00:00+00",
    ))
    assert sql("SELECT intraday_generation FROM taiwan_technical_input_revision WHERE stock_id='ZZ1'").scalar_one() == 1


def test_taiwan_replay_cutoff_excludes_later_events_across_databases(postgres, db_engine):
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from app.db.models import TaiwanStockQuoteSnapshot
    from app.market.public_quote_repository import TaiwanPublicQuoteRepository
    from app.market.trading_calendar import TAIWAN_TZ
    from app.market.tw_bar_materialization_transaction import _bar_key

    cutoff = datetime(2026, 12, 11, 9, 5, tzinfo=TAIWAN_TZ)
    received = (cutoff - timedelta(minutes=6)).astimezone(timezone.utc)
    day = cutoff.date()
    instrument = SimpleNamespace(symbol="CLOCK", venue="TWSE")
    revisions = []
    TaiwanStockQuoteSnapshot.__table__.create(db_engine, checkfirst=True)
    for engine in (db_engine, postgres):
        with Session(engine) as db:
            source = SourceRegistry(source_name="cutoff-clock", source_type="fixture", category="fixture")
            db.add(source)
            db.flush()
            raw = RawFetchResult(source_id=source.id,id=-201,fetched_at=received)
            db.add(raw)
            db.flush()
            read = TaiwanPublicQuoteRepository(db)
            def version():
                return read.session_evidence_revision(instrument, day, cutoff)
            empty = version()
            for pk,minute in ((-201,20),(-202,1)):
                db.add(TaiwanStockQuoteSnapshot(id=pk, raw_result_id=raw.id, source_id=source.id,
                        stock_id=instrument.symbol,provider="fixture", market=instrument.venue,
                        trade_date=day,quote_time=cutoff.replace(minute=minute),session_phase="regular",
                        source="fixture",received_at=received,fetched_at=received))
                db.flush()
                current = version()
                if minute == 20:
                    assert current == empty
                else:
                    assert current != empty
            revisions.append(current)
            local = cutoff.replace(tzinfo=None)
            assert _bar_key("p","i","1m",local) == _bar_key("p","i","1m",cutoff.astimezone(timezone.utc))
            db.rollback()
    assert revisions[0] == revisions[1]


def test_nomination_recovery_json_and_cursor_parity(postgres):
    from test_tw_research_recovery import assert_nomination_recovery_json_contract

    with Session(postgres) as db:
        assert_nomination_recovery_json_contract(db)


def test_crypto_daily_replay_and_competing_writers_keep_latest_complete(postgres, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from datetime import datetime, timedelta
    from threading import Barrier
    from app.crypto_market import service, sources

    opened = datetime(2026, 12, 11, tzinfo=timezone.utc)
    close = opened + timedelta(days=1)
    bar = sources.CryptoOhlcvBarRecord(
        provider="binance", exchange="Binance", symbol="ETH-USDT", provider_symbol="ETHUSDT",
        base_asset="ETH", quote_asset="USDT", instrument_type="spot", interval="1d", bar_time=opened,
        open_price=100, high_price=103, low_price=99, close_price=100,
        base_volume=0, quote_volume=0, raw_payload=[], raw_payload_hash="fixture", source_url="fixture",
        fetched_at=close,
    )
    barrier = Barrier(2)

    def read(db):
        return service.list_latest_crypto_ohlcv_bars(
            db, provider="binance", symbols=["ETH-USDT"], interval="1d", limit=2,
            closed_only=True, as_of=close + timedelta(hours=1),
        )

    def write(revision):
        with Session(postgres) as db:
            item = replace(bar, fetched_at=close + timedelta(seconds=revision), close_price=100 + revision)
            barrier.wait(timeout=15)
            service._write_refresh_ohlcv(db, [item, item, replace(item, fetched_at=opened)])
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, (0, 1)))
    with Session(postgres) as db:
        # Neither an old provisional candle nor today's still-open candle qualifies.
        service._write_refresh_ohlcv(db, [
            replace(bar, bar_time=opened - timedelta(days=1), fetched_at=opened - timedelta(seconds=1)),
            replace(bar, bar_time=close, fetched_at=close + timedelta(minutes=1)),
            replace(bar, close_price=102, fetched_at=close + timedelta(seconds=2)),
        ])
        assert [item.close_price for item in read(db)] == [102]
        from app.crypto_market.source_health import stored_crypto_health_entries
        service._write_refresh_ohlcv(db, [
            replace(bar, interval="1m", provider_symbol="ETHUSDT_2",
                    fetched_at=close + timedelta(minutes=1)),
            replace(bar, provider="okx", provider_symbol="ETH-USDT",
                    fetched_at=close + timedelta(minutes=2)),
        ])
        def health(**options):
            entries = stored_crypto_health_entries(
                db, normalized_base="ETH", generated_at=close + timedelta(minutes=3), **options
            )
            return {x.provider: (x.row_count, x.latest_data_key) for x in entries
                    if x.resource == "crypto_ohlcv" and x.target == "ETH-USDT"}

        assert health(observations={}) == health() == {
            "binance": (4, "ETHUSDT_2"), "okx": (1, "ETH-USDT")
        }
        db.rollback()
        assert health(observations={})["binance"] == (1, "ETHUSDT")
        rows = read(db)
        assert [(item.bar_time, item.close_price, item.base_volume) for item in rows] == [(opened, 101, 0)]
        from app.routers.crypto_market import get_crypto_ohlcv_coverage, get_latest_crypto_ohlcv
        monkeypatch.setattr(service, "_now", lambda: close + timedelta(hours=1))
        args = dict(db=db, interval="1d", limit=2, symbols="ETH-USDT", research=True)
        assert [b.id for b in get_latest_crypto_ohlcv(**args)] == [rows[0].id]
        coverage = get_crypto_ohlcv_coverage(**args)[0]["daily_coverage"]
        assert coverage["current"] and coverage["qualified_bars"] == 1 and coverage["missing_bars"] == 1
        absent = get_crypto_ohlcv_coverage(**{**args, "symbols": "ETH-TWD"})[0]
        assert absent["provider"] == "bitopro" and absent["daily_coverage"]["qualified_bars"] == 0


def test_resource_snapshot_and_bar_ordering_transaction(postgres):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from datetime import datetime, timedelta
    from threading import Barrier
    from app.db.models import ResourceOhlcvBar, ResourceQuoteSnapshot
    from app.resource_market import service
    from app.resource_market.contract import list_resource_instruments
    from app.resource_market.sources import parse_yahoo_ohlcv_records, parse_yahoo_quote_record

    instrument = list_resource_instruments(symbol="USD-TWD")[0]
    label = datetime(2026, 6, 4, 23, tzinfo=timezone.utc)
    captured = datetime(2026, 6, 5, 22, tzinfo=timezone.utc)
    fixture = {"chart": {"result": [{
        "meta": {"symbol": instrument.provider_symbol, "exchangeTimezoneName": "Europe/London",
                 "regularMarketPrice": 31.0, "regularMarketTime": int(captured.timestamp())},
        "timestamp": [int(label.timestamp())],
        "indicators": {"quote": [{"open": [31.0], "high": [33.0], "low": [30.0], "close": [31.0]}]},
    }]}}
    bar, = parse_yahoo_ohlcv_records(fixture, instrument=instrument, interval="1d",
                                      source_url="fixture", limit=1)
    quote = parse_yahoo_quote_record(fixture, instrument=instrument, source_url="fixture")
    barrier = Barrier(2)

    def write(revision):
        at = captured + timedelta(seconds=revision)
        value = 31.0 + revision
        with Session(postgres) as db:
            barrier.wait(timeout=15)
            service._upsert_resource_ohlcv_many(db, [replace(bar, close_price=value, fetched_at=at)])
            try:
                service._upsert_resource_quote(db, replace(quote, last_price=value, event_time=at, fetched_at=at))
            except ValueError as exc:
                assert revision == 0 and str(exc) == "resource_quote_event_time_regressed"
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, (0, 1)))
    with Session(postgres) as db:
        row = db.query(ResourceOhlcvBar).filter_by(symbol=instrument.symbol).one()
        assert row.close_price == 32.0 and row.fetched_at == captured + timedelta(seconds=1)
        assert db.query(ResourceQuoteSnapshot).filter_by(symbol=instrument.symbol).one().last_price == 32.0
        assert service._persist_resource_bars(db, [replace(bar, close_price=32.0)]) == 0
        assert service._upsert_resource_ohlcv_many(db, [replace(bar, fetched_at=captured)]) == 0
        newer = captured + timedelta(hours=1)
        assert service._upsert_resource_ohlcv_many(db, [replace(bar, fetched_at=newer)]) == 1
        service._upsert_resource_quote(db, replace(quote, event_time=newer, fetched_at=newer))
        db.rollback()
        assert row.close_price == 32.0 and row.fetched_at == captured + timedelta(seconds=1)
        assert db.query(ResourceQuoteSnapshot).filter_by(symbol=instrument.symbol).one().last_price == 32.0
        bars = service.list_resource_ohlcv_bars(db, symbols=instrument.symbol, interval="1d", limit=1)
        assert service.resource_ohlcv_bar_to_public_dict(bars[0])["data_date"] == "2026-06-05"
        from app.resource_market.source_health import build_resource_source_health
        health = build_resource_source_health(
            db, symbols=instrument.symbol, intervals="1d", now=newer, daily_limit=3, include_events=False,
        )
        window = health["entries"][1]["daily_coverage"]
        assert window["qualified_bars"] == 1 and window["latest_data_date"] == "2026-06-05"
        assert window["coverage_status"] == "partial"


def test_resource_bar_batch_replays_duplicate_keys(postgres):
    from dataclasses import replace
    from app.db.models import ResourceOhlcvBar
    from app.resource_market.contract import list_resource_instruments
    from app.resource_market.sources import parse_yahoo_ohlcv_records
    from app.resource_market.service import _upsert_resource_ohlcv_many

    instrument = list_resource_instruments(symbol="GC")[0]
    payload = {"chart": {"result": [{"timestamp": [1735660800],
               "indicators": {"quote": [{"close": [100.0]}]}}]}}
    record, = parse_yahoo_ohlcv_records(payload, instrument=instrument, interval="1d",
                                        source_url="fixture", limit=1)
    with Session(postgres, autoflush=False) as db:
        _upsert_resource_ohlcv_many(db, [record, replace(record, close_price=101.0)])
        _upsert_resource_ohlcv_many(db, [replace(record, close_price=102.0)])
        row = db.scalars(select(ResourceOhlcvBar).filter_by(symbol=instrument.symbol)).one()
        assert row.bar_time == record.bar_time and row.close_price == 102.0


def test_market_writers_reserve_only_shared_identities(postgres):
    from app.db.postgres_coordination import reserve_market_writes
    with Session(postgres) as owner, Session(postgres) as peer:
        reserve_market_writes(owner, ["source:b","source:a","source:b"])
        reserve_market_writes(peer, ["source:c"])
        peer.commit()
        peer.connection().exec_driver_sql("SET LOCAL lock_timeout='100ms'")
        with pytest.raises(OperationalError) as caught:
            reserve_market_writes(peer, ["source:a"])
        assert caught.value.orig.sqlstate == "55P03"
        peer.rollback()
        owner.rollback()
        reserve_market_writes(peer, ["source:b"])
        peer.commit()


def test_pg_domain_writes_leave_job_admission_available_and_rollback_only_their_unit(postgres):
    from app.db.postgres_coordination import reserve_market_writes, reserve_jobs
    from app.db.write_coordination import run_with_sqlite_write_retry

    def reserve(session):
        reserve_market_writes(session, ["radar-publication:fixture:rule"])

    with Session(postgres) as writer, Session(postgres) as job, Session(postgres) as rival:
        def publish():
            reserve(writer)
            assert reserve_jobs(job.connection(), deadline=time.monotonic() + 1)
            # A competing publication is blocked, not the JobRun writer.
            rival.connection().exec_driver_sql("SET LOCAL lock_timeout='100ms'")
            with pytest.raises(OperationalError) as blocked:
                run_with_sqlite_write_retry(rival, lambda: reserve(rival), reserve_writer=True)
            assert blocked.value.orig.sqlstate == "55P03" and not rival.in_transaction()
            writer.commit()
        run_with_sqlite_write_retry(writer, publish, reset_session_before_attempt=True, reserve_writer=True)
        reserve(rival)
        rival.rollback()
        job.rollback()
        def job_transition():
            assert not reserve_jobs(rival.connection(), deadline=time.monotonic() + .1)
            job.commit()
        run_with_sqlite_write_retry(job, job_transition, reserve_writer=True, reserve_job_target=True)
        assert reserve_jobs(rival.connection(), deadline=time.monotonic() + 1)


def test_research_reservation_and_release(postgres):
    from app.db.postgres_coordination import ResearchWriteBusy, reserve_research, reserve_jobs
    from app.research import candidate_service, trade_journal

    with Session(postgres) as db, Session(postgres) as other:
        with candidate_service.write(db):
            with pytest.raises(ResearchWriteBusy) as contention:
                reserve_research(other.connection(), deadline=time.monotonic() + 0.1)
        trade_journal.reserve_write(db)
        assert trade_journal.write_contention(contention.value)
        assert not trade_journal.write_contention(TimeoutError())
        other.rollback()
        assert reserve_jobs(other.connection(), deadline=time.monotonic() + 1)
        other.rollback()
        db.rollback()
        reserve_research(other.connection(), deadline=time.monotonic() + 1)
        other.commit()
        reserve_research(db.connection(), deadline=time.monotonic() + 1)


def test_job_claims_are_scoped_and_independent(postgres):
    from app.jobs.taiwan_intraday_demand import _require_index
    from app.us_market.intraday_materializer import _eod_begin, _eod_worker_lease
    from app.jobs.service import JobExecutionCapacityFull, job_target_transaction

    with Session(postgres) as db, Session(postgres) as other:
        _require_index(db)
        _eod_begin(db)
        with pytest.raises(JobExecutionCapacityFull):
            with job_target_transaction(other, max_wait_seconds=0.1):
                pytest.fail("Two writers reserved the same job decision")
        db.rollback()
        with job_target_transaction(other, max_wait_seconds=1):
            pass
        with _eod_worker_lease(db) as owns, _eod_worker_lease(other) as competing:
            assert owns and not competing
        with _eod_worker_lease(other) as next_owner:
            assert next_owner
        db.connection().exec_driver_sql("DROP INDEX uq_job_run_tw_intraday_active_demand")
        with pytest.raises(RuntimeError, match="TW_INTRADAY_DEMAND_SCHEMA_NOT_READY"):
            _require_index(db)
        db.rollback()
    jobs = JobRun.__table__
    tw = dict(job_type="tw.bootstrap_intraday_base_1m", target="tw-demand:fixture")
    us = dict(job_type="us.intraday_eod_obligation", target="fixture")
    with postgres.begin() as first, postgres.connect() as other:
        first.execute(jobs.insert(), dict(tw, status="running"))
        # The first transaction is still open. An unrelated writer must be able to commit.
        with other.begin():
            other.execute(jobs.insert(), dict(us, status="queued"))
    with postgres.begin() as connection:
        for duplicate in (tw, us):
            with pytest.raises(IntegrityError) as conflict, connection.begin_nested():
                connection.execute(jobs.insert(), dict(duplicate, status="queued"))
            assert conflict.value.orig.sqlstate == "23505"
        connection.execute(jobs.update().where(jobs.c.target == tw["target"]).values(status="succeeded"))
        connection.execute(jobs.insert(), dict(tw, status="queued"))
        for _ in range(2):
            connection.execute(jobs.insert(), dict(tw, target="legacy", status="queued"))


def test_retention_counters_and_singleton(postgres):
    from app.research.retention_schema import backlog

    with postgres.begin() as connection:
        payload_bytes = 384 * 1024**3
        connection.execute(backlog.insert(), dict(id=1, phase="indexing", payload_bytes=payload_bytes))
        row = connection.execute(select(backlog)).one()
        assert (row.payload_bytes, row.prefer_due, row.format_used) == (payload_bytes, 1, 0)
        with pytest.raises(IntegrityError) as invalid, connection.begin_nested():
            connection.execute(backlog.insert(), dict(id=2, phase="indexing"))
        assert invalid.value.orig.sqlstate == "23514"


def test_postgres_retention_cycle_retires_only_the_expired_fixture(postgres, monkeypatch):
    from app.jobs import research_retention as maintenance
    from app.market import trading_calendar as calendar
    from app.research import trade_journal as journal
    from postgres.catalog import upgrade_catalog
    from test_research_retention import local, proposal, rejection

    monkeypatch.setattr(calendar, "has_taiwan_calendar_year", lambda year: year == 2026)
    monkeypatch.setattr(calendar, "is_taiwan_trading_day", lambda day: day.weekday() < 5)
    with postgres.connect() as conn:
        conn.begin()
        upgrade_catalog(conn)
        conn.exec_driver_sql("CREATE ROLE omi_journal_maintenance NOLOGIN")
        conn.exec_driver_sql("INSERT INTO research_screen_backlog(id,phase) VALUES(1,'purging')")
        def sessions():
            return Session(conn, join_transaction_mode="create_savepoint")
        with sessions() as db:
            head = proposal(db)
            rejection(db, head)
            db.add(JobRun(job_type="unrelated", status="success"))
            db.commit()
        from app.research.retention_references import SOURCES
        from app.research.screen_reclamation import JOB_FOREIGN_KEYS
        maintenance_tables = (
            "research_screen_backlog", "research_screen_due", "research_screen_predecessor",
            "research_proposal_retention_cursor", "research_proposal_expired",
            "research_proposal_active_retirement", "research_proposal_list_revision",
            "research_trade_proposal_version", "research_retention_dirty",
            "research_retention_ref", "research_journal_permit",
        )
        conn.exec_driver_sql("GRANT USAGE ON SCHEMA omi TO omi_journal_maintenance")
        conn.exec_driver_sql("GRANT SELECT ON ALL TABLES IN SCHEMA omi TO omi_journal_maintenance")
        conn.exec_driver_sql("GRANT USAGE ON ALL SEQUENCES IN SCHEMA omi TO omi_journal_maintenance")
        conn.exec_driver_sql("GRANT INSERT,UPDATE,DELETE ON " + ",".join(maintenance_tables)
                             + " TO omi_journal_maintenance")
        conn.exec_driver_sql("GRANT DELETE ON job_run TO omi_journal_maintenance")
        references = set(SOURCES) | {table for table, _ in JOB_FOREIGN_KEYS}
        conn.exec_driver_sql("GRANT MAINTAIN ON " + ",".join(sorted(references)) + " TO omi_journal_maintenance")
        conn.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION omi_journal_maintenance")
        before = maintenance.run_cycle(sessions, now=local(16,13,29))
        assert before["errors"] == before["purged"] == 0
        result = maintenance.run_cycle(sessions, now=local(16,13,30))
        assert result["errors"] == 0
        assert result["purged"] == result["purged_jobs"] == 1
        with sessions() as reader:
            assert journal.expired(reader, head.creation_id)
            assert reader.scalars(select(JobRun.job_type)).all() == ["unrelated"]
        conn.rollback()


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _snapshot(engine):
    with Session(engine) as db:
        bar = db.scalars(select(MarketIntradayBar)).one()
        lineage = db.scalars(select(MarketIntradayBarLineage)).one()
        state = db.scalars(select(USIntradayObservationState)).one()
        raw = db.get(RawFetchResult, lineage.raw_result_id)
        assert bar.id == lineage.bar_id == state.bar_id
        # US bars link to the receipt through lineage, not the optional TW candidate key.
        assert lineage.source_id == raw.source_id
        assert db.get(SourceRegistry, raw.source_id).source_name == lineage.source == bar.source
        return (
            bar.stock_id, _utc(bar.bar_time), bar.close_price, bar.trade_volume, bar.volume_status,
            lineage.finalization, lineage.authority, _utc(lineage.fetched_at), raw.content_hash,
            _utc(state.observed_fetched_at), state.observed_content_hash,
            sorted(db.execute(select(RawFetchResult.content_hash, RawFetchResult.raw_text)).all()),
            bar.source_id, lineage.source,
        )


def test_intraday_receipt_parity_and_rollback(postgres, db_engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.db.postgres_coordination import reserve_us_bars
    from app.market_data.contracts import BarFinalization
    from app.us_market.intraday_transaction import USIntradayBarTransaction
    from test_us_intraday_receipt_ordering import _batch, _persist

    new = _batch(3, "110", BarFinalization.CORRECTED)
    for batch in (_batch(1, "100"), new, _batch(2, "90"), new):
        outcomes = [_persist(engine, batch) for engine in (db_engine, postgres)]
        assert outcomes[0].observations_written == outcomes[1].observations_written
        assert _snapshot(postgres) == _snapshot(db_engine)
    before = _snapshot(postgres)
    assert before[2:4] == (110, None)
    assert before[5] == "corrected"
    assert before[8] == before[10] == new[1].receipts[0].content_hash
    for engine in (db_engine, postgres):
        with pytest.raises(ValueError, match="US_INTRADAY_RECEIPT_TIME_CONFLICT"):
            _persist(engine, _batch(3, "120"))
        assert _snapshot(engine) == before
    started = Event()
    def late_writer():
        started.set()
        return _persist(postgres, _batch(4, "111", BarFinalization.CORRECTED))

    with ThreadPoolExecutor(max_workers=1) as pool, Session(postgres, autoflush=False) as owner:
        reserve_us_bars(owner.connection())
        late = pool.submit(late_writer)
        assert started.wait(5)
        USIntradayBarTransaction(owner).persist_bar_acquisition(*_batch(5, "115", BarFinalization.CORRECTED))
        assert late.result(timeout=10).observations_written == 0
        assert _snapshot(postgres)[2] == 115


def test_import_range_commit_resume_tamper_and_rollback(postgres, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import omi_postgres_import as importer

    tables = importer.inventory()
    table = tables["raw_fetch_result"]
    source = sqlite3.connect(":memory:")
    source.execute('CREATE TABLE raw_fetch_result (' + ','.join(
        '"id" INTEGER PRIMARY KEY AUTOINCREMENT' if c.name == "id" else importer.ident(c.name)
        for c in table.columns
    ) + ')')
    with postgres.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        pg = conn.connection.driver_connection
        try:
            importer.initialize(pg, tables, "fixture")
            source.executemany("INSERT INTO raw_fetch_result (id,raw_text,fetched_at) VALUES (?,?,?)", [
                (1, "研究\\\t\n", "2026-12-12 00:00:00.000001"),
                (5010, "invalid\0body", None),
            ])
            with pytest.raises(ValueError, match="Non-PostgreSQL text"):
                importer.transfer(source, pg, table, lambda: None)
            assert pg.execute("SELECT id FROM stage.raw_fetch_result").fetchall() == [(1,)]
            assert pg.execute("SELECT count(*) FROM stage._verified").fetchone() == (0,)
            source.execute("UPDATE raw_fetch_result SET raw_text=NULL WHERE id=5010")
            source.execute("INSERT INTO raw_fetch_result (id) VALUES (7001)")
            source.execute("DELETE FROM raw_fetch_result WHERE id=7001")
            for _ in range(2):
                assert importer.transfer(source, pg, table, lambda: None) == 2
            assert pg.execute("SELECT nextval('stage.raw_fetch_result_id_seq')").fetchone() == (7002,)
            with pytest.raises(ValueError, match="merge snapshots"):
                importer.initialize(pg, tables, "other")
            from omi_postgres_audit import inspect_table
            count, issues = inspect_table(pg, table, importer.ident)
            assert count == 2 and issues["fetched_at.missing"] == 1
            pg.execute("UPDATE stage.raw_fetch_result SET fetched_at='2026-12-12T08:00:00.000001+08:00' WHERE id=1")
            assert "fetched_at.invalid_timestamp_or_offset" not in inspect_table(pg, table, importer.ident)[1]
            pg.execute("UPDATE stage.raw_fetch_result SET fetched_at='2026-02-31 00:00:00' WHERE id=1")
            assert inspect_table(pg, table, importer.ident)[1]["fetched_at.invalid_timestamp_or_offset"] == 1
            pg.execute("UPDATE stage.raw_fetch_result SET method=repeat('x',21) WHERE id=1")
            assert inspect_table(pg, table, importer.ident)[1]["method.too_long"] == 1
            pg.execute("UPDATE stage.raw_fetch_result SET raw_text='changed' WHERE id=1")
            with pytest.raises(ValueError, match="verification failed"):
                importer.transfer(source, pg, table, lambda: None)
        finally:
            source.close()
            pg.execute("SELECT pg_advisory_unlock_all()")

def test_native_pg_restart_lease_excludes_uncooperative_writers_and_sequences(postgres):
    from uuid import uuid4
    from app.db.postgres_coordination import PostgresWriterLease
    from postgres.catalog import upgrade_catalog
    from sqlalchemy.exc import DBAPIError

    # This database and login live only in the opt-in disposable container.
    with postgres.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        admin.exec_driver_sql("CREATE DATABASE lease_fixture")
    db = create_engine(postgres.url.set(database="lease_fixture"))
    password = secrets.token_hex(24)
    writer = create_engine(db.url.set(username="restart_writer", password=password))
    publication = uuid4()
    try:
        with db.begin() as conn:
            upgrade_catalog(conn)
            conn.exec_driver_sql("CREATE SCHEMA stage")
            conn.exec_driver_sql("CREATE ROLE restart_writer LOGIN PASSWORD '" + password + "'")
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA omi,omi_release TO restart_writer")
            conn.exec_driver_sql("GRANT SELECT ON omi_release.main_publication,omi.omi_pg_revision TO restart_writer")
            conn.exec_driver_sql("GRANT EXECUTE ON FUNCTION omi_release.reserve_main_writer(uuid) TO restart_writer")
            conn.exec_driver_sql("""INSERT INTO omi_release.main_publication
                (publication_id,system_identifier,database_oid,schema_oid,writer_oid,journal_maintenance_oid,
                 revision,frozen_source_sha256,reconciliation_sha256,rollback_rehearsal_sha256)
                SELECT %s,system_identifier,(SELECT oid FROM pg_database WHERE datname=current_database()),
                    'omi'::regnamespace,'restart_writer'::regrole,current_user::regrole,
                    version_num,repeat('a',64),repeat('b',64),repeat('c',64)
                FROM pg_control_system(),omi.omi_pg_revision""", (publication,))
        import psycopg
        deadline = time.monotonic() + 10
        with db.begin() as conflict:
            conflict.exec_driver_sql("LOCK TABLE omi.job_run IN ROW EXCLUSIVE MODE")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                PostgresWriterLease.acquire(writer, publication, deadline)
            # A failed reservation must release the partial set of locks
            # before the next attempt. It must not pin the publication row.
            conflict.exec_driver_sql("LOCK TABLE omi_release.main_publication IN ACCESS EXCLUSIVE MODE NOWAIT")
        lease = PostgresWriterLease.acquire(writer, publication, deadline)
        try:
            assert lease.held
            for sql in ("UPDATE omi.job_run SET id=id WHERE false", "SELECT nextval('omi.job_run_id_seq')"):
                with db.connect() as other, pytest.raises(DBAPIError) as busy:
                    other.exec_driver_sql("SET LOCAL lock_timeout='100ms'")
                    other.exec_driver_sql(sql)
                assert busy.value.orig.sqlstate == "55P03"
        finally:
            lease.release()
        assert not lease.held
        with db.begin() as other:
            other.exec_driver_sql("SET LOCAL lock_timeout='1s'")
            assert other.exec_driver_sql("SELECT nextval('omi.job_run_id_seq')").scalar_one() == 1
            other.exec_driver_sql("UPDATE omi.job_run SET id=id WHERE false")
    finally:
        writer.dispose()
        db.dispose()


def test_materialized_rows_and_unused_identity_are_verified_on_resume(postgres, monkeypatch):
    import sqlalchemy as sa
    from contextlib import closing
    from postgres.catalog import head_revision
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import omi_postgres_import as importer
    from omi_postgres_publish import materialize, verify_typed

    meta = sa.MetaData()
    table = sa.Table("sample", meta, sa.Column("id", sa.Integer, primary_key=True),
                     sa.Column("body", sa.Text))
    with postgres.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        admin.exec_driver_sql("CREATE DATABASE typed_fixture")
    engine = create_engine(postgres.url.set(database="typed_fixture"), isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn, closing(sqlite3.connect(":memory:")) as source:
            pg = conn.connection.driver_connection
            source.executescript("""CREATE TABLE sample(id INTEGER PRIMARY KEY AUTOINCREMENT, body);
                INSERT INTO sample VALUES (-5,'raw'),(2,NULL),(200010,'later'),(201000,'deleted');
                DELETE FROM sample WHERE id=201000;""")
            pg.execute("CREATE SCHEMA omi")
            pg.execute("CREATE SCHEMA omi_release")
            pg.execute("CREATE TABLE omi_release.main_publication (singleton boolean)")
            pg.execute("CREATE TABLE omi.omi_pg_revision(version_num text)")
            pg.execute("INSERT INTO omi.omi_pg_revision VALUES (%s)", (head_revision(),))
            pg.execute("CREATE TABLE omi.sample(id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,body text)")
            identity = importer.identity_for(meta.tables, "snapshot")
            importer.initialize(pg, meta.tables, "snapshot")
            importer.transfer(source, pg, table, lambda: None)
            rows, digest = pg.execute("SELECT rows,digest FROM stage._verified").fetchone()
            receipt = {"source":"snapshot","verified":[{"table":"sample","rows":rows,"digest":digest}]}
            materialize(pg, meta.tables, identity, lambda: None, receipt)
            materialize(pg, meta.tables, identity, lambda: None, receipt)
            assert verify_typed(pg, meta.tables, identity, receipt, lambda: None)["rows"] == 3
            assert pg.execute("SELECT nextval('omi.sample_id_seq')").fetchone() == (201001,)
            with pytest.raises(ValueError, match="Historical identity verification failed"):
                verify_typed(pg, meta.tables, identity, receipt, lambda: None)
            pg.execute("UPDATE omi.sample SET body='edited' WHERE id=-5")
            with pytest.raises(ValueError, match="Historical range verification failed"):
                verify_typed(pg, meta.tables, identity, receipt, lambda: None)
    finally:
        engine.dispose()


def test_private_final_delta_reconciles_unchanged_rows_and_rolls_back(postgres, monkeypatch, tmp_path):
    import shutil
    from contextlib import closing
    import sqlalchemy as sa
    from postgres.catalog import head_revision

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import omi_postgres_import as importer
    from omi_postgres_delta import apply_delta, capture_delta
    from omi_postgres_publish import materialize

    original, final = tmp_path/"original.db", tmp_path/"final.db"
    with closing(sqlite3.connect(original)) as db:
        db.executescript("""CREATE TABLE sample(id INTEGER PRIMARY KEY AUTOINCREMENT,body TEXT);
            CREATE TABLE refs(day DATE, name TEXT, parent INTEGER REFERENCES sample(id), PRIMARY KEY(day,name));
            INSERT INTO sample VALUES (-1,NULL),(1,'unchanged'),(500000,'old');
            INSERT INTO refs VALUES ('2026-01-01','keep',1),('2026-01-01','drop',500000);""")
    shutil.copyfile(original, final)
    with closing(sqlite3.connect(final)) as db:
        db.executescript("""PRAGMA foreign_keys=ON;
            DELETE FROM refs WHERE name='drop'; DELETE FROM sample WHERE id=500000;
            UPDATE sample SET body='corrected' WHERE id=-1;
            INSERT INTO sample VALUES (4,'new'); INSERT INTO refs VALUES ('2026-01-03','added',4);""")
    meta = sa.MetaData()
    sa.Table("sample", meta, sa.Column("id", sa.Integer, primary_key=True), sa.Column("body", sa.Text))
    sa.Table("refs", meta, sa.Column("day", sa.Date, primary_key=True), sa.Column("name", sa.Text, primary_key=True),
             sa.Column("parent", sa.Integer, sa.ForeignKey("sample.id")))
    tables = meta.tables
    identity = importer.identity_for(tables, "old")
    def check():
        pass
    delta = capture_delta(tmp_path, tables, original, final, ("old","final"))
    with postgres.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        admin.exec_driver_sql("CREATE DATABASE delta_fixture")
    engine = create_engine(postgres.url.set(database="delta_fixture"), isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn, closing(importer.source_connection(original)) as source:
            pg = conn.connection.driver_connection
            pg.execute("CREATE SCHEMA omi")
            pg.execute("CREATE SCHEMA omi_release")
            pg.execute("CREATE TABLE omi_release.main_publication(singleton boolean)")
            pg.execute("CREATE TABLE omi.omi_pg_revision(version_num text)")
            pg.execute("INSERT INTO omi.omi_pg_revision VALUES (%s)", (head_revision(),))
            pg.execute("CREATE TABLE omi.sample(id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, body text)")
            pg.execute("""CREATE TABLE omi.refs(day date,name text,parent bigint REFERENCES omi.sample(id),
                       PRIMARY KEY(day,name))""")
            importer.initialize(pg,tables,"old")
            for table in tables.values():
                importer.transfer(source, pg, table, check)
            receipt = {"source":"old","verified":[dict(table=n,rows=c,digest=d) for n,c,d in
                       pg.execute("SELECT relation,rows,digest FROM stage._verified")]}
            materialize(pg,tables,identity,check,receipt)
            def apply():
                return apply_delta(pg,tables,identity,original,final,"final",delta,check)
            pg.execute("UPDATE omi.sample SET body='corrupt' WHERE id=1")
            with pytest.raises(ValueError,match="Final content mismatch"):
                apply()
            assert pg.execute("SELECT body FROM omi.sample WHERE id=500000").fetchone() == ("old",)
            assert not pg.execute("SELECT to_regclass('stage._applied_delta')").fetchone()[0]
            pg.execute("UPDATE omi.sample SET body='unchanged' WHERE id=1")
            result = apply()
            assert result["changes"] == dict(insert=2,update=1,delete=2) and result["rows"] == 5
            assert apply()["reused"] is True
            assert pg.execute("SELECT body FROM omi.sample WHERE id=-1").fetchone() == ("corrected",)
            assert pg.execute("SELECT parent FROM omi.refs WHERE name='added'").fetchone() == (4,)
            assert pg.execute("SELECT last_value,is_called FROM omi.sample_id_seq").fetchone() == (500001,False)
            assert pg.execute("SELECT body FROM stage.sample WHERE id=500000").fetchone() == ("old",)
            with pytest.raises(RuntimeError,match="Final data installed"):
                materialize(pg,tables,identity,check,receipt)
    finally:
        engine.dispose()


def test_pg_0112_to_head_alembic_upgrade_and_queries(postgres):
    from datetime import date, datetime
    from sqlalchemy import func, literal
    from app.db.query_expressions import json_integer, nonnegative, time_text, utf8_length
    from app.jobs.taiwan_intraday_demand import _due_materialization_jobs
    from app.research.us_fixed_postclose import reopen_new_evidence
    from app.us_market.corporate_action_history import action_snapshot
    from postgres.catalog import upgrade_catalog

    with postgres.connect() as connection:
        connection.begin()
        from postgres.catalog import head_revision
        assert upgrade_catalog(connection) == upgrade_catalog(connection) == head_revision()
        catalog = inspect(connection)
        assert set(catalog.get_table_names(schema="omi")) - {"omi_pg_revision"} == set(
            catalog.get_table_names(schema="public")
        )
        def columns(schema):
            return {name: [(c["name"], str(c["type"]), c["nullable"]) for c in cols]
                    for (_, name), cols in catalog.get_multi_columns(schema=schema).items()
                    if name != "omi_pg_revision"}
        from postgres.versions.pg_0114 import NULLABLE_INGESTION_TIMES
        expected = columns("public")
        for table in NULLABLE_INGESTION_TIMES:
            expected[table] = [(name, kind, nullable or name in {"created_at", "updated_at"})
                               for name, kind, nullable in expected[table]]
        quote_table = "taiwan_quote_contract_snapshot"
        expected[quote_table] = [(name, kind, nullable or name == "captured_at")
                                 for name, kind, nullable in expected[quote_table]]
        assert columns("omi") == expected
        _assert_guard_behavior(connection)
        from app.db.postgres_coordination import verify_publication
        from uuid import uuid4
        publication = uuid4()
        driver = connection.connection.driver_connection
        with pytest.raises(RuntimeError, match="NOT_ATTESTED"):
            verify_publication(driver, None)
        connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS stage")
        connection.exec_driver_sql("REVOKE ALL ON SCHEMA stage FROM PUBLIC")
        connection.exec_driver_sql("CREATE ROLE fixture_main_writer NOLOGIN")
        connection.exec_driver_sql("CREATE ROLE omi_journal_maintenance NOLOGIN")
        connection.exec_driver_sql("GRANT USAGE ON SCHEMA omi,omi_release TO fixture_main_writer,omi_journal_maintenance")
        connection.exec_driver_sql("GRANT SELECT ON omi_release.main_publication,omi.omi_pg_revision TO fixture_main_writer,omi_journal_maintenance")
        connection.exec_driver_sql("GRANT EXECUTE ON FUNCTION omi_release.reserve_main_writer(uuid) TO fixture_main_writer")
        connection.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION fixture_main_writer")
        with pytest.raises(RuntimeError, match="IDENTITY_MISMATCH"):
            verify_publication(driver, publication)
        connection.exec_driver_sql("RESET SESSION AUTHORIZATION")
        connection.exec_driver_sql("""INSERT INTO omi_release.main_publication
            (publication_id, system_identifier,database_oid,schema_oid,writer_oid,journal_maintenance_oid,revision,
             frozen_source_sha256,reconciliation_sha256,rollback_rehearsal_sha256)
            SELECT %s,system_identifier,(SELECT oid FROM pg_database WHERE datname=current_database()),
              'omi'::regnamespace,'fixture_main_writer'::regrole,'omi_journal_maintenance'::regrole,
              version_num,repeat('a',64),repeat('b',64),repeat('c',64)
              FROM pg_control_system(),omi.omi_pg_revision""", (publication,))
        connection.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION fixture_main_writer")
        binding = verify_publication(driver, publication)
        assert (binding["revision"], binding["publication_id"]) == (head_revision(), str(publication))
        with pytest.raises(RuntimeError, match="IDENTITY_MISMATCH"):
            verify_publication(driver, uuid4())
        connection.exec_driver_sql("RESET SESSION AUTHORIZATION")
        with pytest.raises(RuntimeError, match="IDENTITY_MISMATCH"):
            verify_publication(driver, publication)
        # A scheduler-only group may mint a permit for exactly one row. A
        # forgotten permit fails the deferred check and cannot escape the transaction.
        from app.research.journal_storage import permit
        from sqlalchemy.exc import DBAPIError
        connection.exec_driver_sql("GRANT SELECT,INSERT,DELETE ON omi.research_journal_permit TO omi_journal_maintenance")
        connection.exec_driver_sql("GRANT SELECT,UPDATE ON omi.research_trade_proposal_version TO omi_journal_maintenance")
        connection.exec_driver_sql("GRANT SELECT,UPDATE ON omi.research_screen_backlog TO omi_journal_maintenance")
        connection.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION omi_journal_maintenance")
        assert verify_publication(driver, publication, journal_maintenance=True)["revision"] == head_revision()
        with pytest.raises(RuntimeError, match="IDENTITY_MISMATCH"):
            verify_publication(driver, publication)
        with Session(connection, join_transaction_mode="create_savepoint") as maint:
            with permit(maint, "update", "r1"):
                connection.exec_driver_sql("""UPDATE research_trade_proposal_version
                    SET payload_json='{}' WHERE revision_id='r1'""")
                with pytest.raises(DBAPIError), connection.begin_nested():
                    connection.exec_driver_sql("""UPDATE research_trade_proposal_version
                        SET payload_hash='another' WHERE revision_id='r1'""")
            assert connection.exec_driver_sql("SELECT count(*) FROM research_journal_permit").scalar_one() == 0
            with pytest.raises(DBAPIError), connection.begin_nested():
                connection.exec_driver_sql("INSERT INTO research_journal_permit VALUES ('expire','r1')")
                connection.exec_driver_sql("SET CONSTRAINTS research_permit_end IMMEDIATE")
        connection.exec_driver_sql("RESET SESSION AUTHORIZATION")
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            moment = datetime(2026, 1, 1, 7, 15, tzinfo=timezone.utc)
            document = '{"a":true,"b":false,"n":24,"s":"1","arr":[1,2]}'
            values = db.execute(select(*[json_integer(document, "$." + k)
                                         for k in ("a", "b", "n", "s", "unknown")],
                                       nonnegative(literal(-1)), time_text(moment),
                                       utf8_length(literal("台股")), func.json_type(document, "$.arr"))).one()
            assert tuple(values) == (1, 0, 24, None, None, 0, "07:15:00", 6, "array")
            assert db.scalar(select(func.json_valid("bad"))) == 0
            assert db.scalar(select(func.json_extract(document, "$.s"))) == "1"
            assert db.scalar(select(func.json_set("{}", "$.status", "ok", "$.reasons", func.json("[]"))))
            from app.research.trade_journal import first_screening_basis
            connection.exec_driver_sql("""INSERT INTO research_proposal_list_revision
                (revision_id,creation_id,revision,recorded_at,market,symbol,fields,summary_json,mid_swing)
                VALUES ('r1','c1',1,'2025-12-29','TW','ZZ1',
                '["TW","ZZ1",null,null,null,"2025-12-29",-1,null,null,null,null,"evt"]','{}',0)""")
            assert first_screening_basis(db, market="TW", as_of=moment) == {
                ("ZZ1", "evt", "short"): "2025-12-29"
            }
            assert _due_materialization_jobs(db, moment) == []
            assert reopen_new_evidence(db) is None
            day = date(2026, 1, 1)
            assert action_snapshot(db, start=day, end=day, cutoff=moment) == ((), {})
            _check_post_migration_consumer_queries(db, moment)
        connection.rollback()
        assert not inspect(connection).has_schema("omi")


def _check_post_migration_consumer_queries(db, moment):
    import json
    from datetime import date, datetime, timedelta
    from decimal import Decimal
    from sqlalchemy import func, literal
    from sqlalchemy.dialects.postgresql import JSONB
    from app.db.query_expressions import json_boolean, json_number, count_value
    from app.db.models import TaiwanIntradayStockState, TaiwanPriceMapSnapshot
    from app.jobs import taiwan_intraday_repair as repair
    from app.market.price_map_snapshot_repository import read_price_map_publication_targets
    from app.market.trading_calendar import TAIWAN_TZ
    from app.market.tw_intraday_state import INTRADAY_STATE_VERSION
    from app.market.tw_workspace import build_tw_workspace_header
    from app.research.trade_journal import _compact_head_field, _proposal_heads_query
    from app.us_market.catalog_store import us_common_stock_universe_filters

    for raw in (None, False, True, 1.2, 0.0, "-1", "1", -1, 0, 1):
        fields = select(literal(json.dumps([None] * 6 + [raw])).cast(JSONB).label("fields")).subquery()
        direction_key = _compact_head_field(fields.c, "$.strategy.direction")
        assert db.scalar(select(direction_key)) == (raw if type(raw) is int else None)
    for direction, expected in [("short", ["r1"]), ("neutral", []), ("long", [])]:
        for latest in (False, True):
            query, order = _proposal_heads_query(as_of=moment, market="TW", direction=direction,
                                                symbol="ZZ1", latest_events=latest, postgres=True)
            assert list(db.scalars(query.with_only_columns(query.selected_columns.revision_id)
                .order_by(*(sort(col) for col, sort in order)).limit(2))) == expected
    entries = func.json_each('[{"v":10},{"v":2},{"v":"1"},{"v":false}]').table_valued("value")
    n = json_number(entries.c.value, "$.v")
    assert list(db.scalars(select(n).select_from(entries).order_by(n.asc().nulls_last()))) == [2, 10, None, None]
    records = [dict(symbol=f"T{i}", is_etf=etf, is_test_issue=test, security_name="Example",
                    asset_type="stock", listing_source="nasdaq_trader", nasdaq_symbol=f"T{i}")
               for i, (etf, test) in enumerate(((None, False), (False, False), (True, False), (False, None),
                                              (False, True), (False, "false")))]
    from sqlalchemy import literal
    entries = func.json_each(json.dumps(records)).table_valued("value")
    directory = select(literal(True).label("is_active"), *(
        (json_boolean if key.startswith("is_") else func.json_extract)(entries.c.value, "$." + key).label(key)
        for key in records[0])).select_from(entries).subquery().c
    assert set(db.scalars(select(directory.symbol).where(*us_common_stock_universe_filters(directory)))) == {"T0", "T1"}
    day = date(2026, 12, 11)
    now = datetime(2026, 12, 13, 11, tzinfo=TAIWAN_TZ)
    for i, payload in enumerate(('{"candidate":{"target_trade_date":"2026-12-14"}}', '{}', None, '{', '{"candidate":{"target_trade_date":"bad"}}')):
        db.add(TaiwanPriceMapSnapshot(stock_id=str(i), timeframe="daily", claim_token=str(i), input_revision=1,
            parameter_revision="p", corporate_revision="c", methodology_version="m", status="ready", basis_date=day,
            claimed_at=now, payload_json=payload))
    event = datetime(2026, 12, 11, 13, 30, tzinfo=TAIWAN_TZ)
    state = TaiwanIntradayStockState(provider="test", source="test", market="TWSE", stock_id="2330", trade_date=day,
        event_time=event - timedelta(seconds=1), snapshot_as_of=event, state_contract_version=INTRADAY_STATE_VERSION)
    db.add(state)
    db.flush()
    assert read_price_map_publication_targets(db, timeframe="daily", stock_ids=list("01234")) == {
        "0": date(2026, 12, 14), "1": None, "2": None, "3": None, "4": None}
    assert build_tw_workspace_header(db, now=now)["freshness"]["status"] != "latest_completed_session"
    state.event_time = event
    db.flush()
    assert build_tw_workspace_header(db, now=now)["freshness"]["status"] == "latest_completed_session"
    db.add(JobRun(job_type=repair.JOB_TYPE, target=f"{repair.PREFIX}TW:TWSE:2330:{day}:tw.intraday.1m:1m", status="error",
        request_json=json.dumps(dict(trade_date=str(day), consumer="completed_session")),
        result_json=json.dumps(dict(provider_failure_count=2, provider_backoff_count=1, attempt_count=3))))
    row, data = repair.checkpoint(db, repair.AUDIT_PREFIX + str(day))
    repair._summary(db, row, data, day, now)
    assert [json.loads(row.state_json)[key] for key in ("provider_failure_count", "provider_backoff_count",
            "provider_retry_count", "provider_metrics_unknown_jobs")] == [2, 1, 2, 0]
    assert count_value(Decimal("9007199254740993")) == 9007199254740993
    for invalid in (Decimal("-1"), Decimal("1.1"), Decimal("NaN"), Decimal("Infinity"), True):
        with pytest.raises(ValueError):
            count_value(invalid)


@pytest.fixture(scope="module")
def migrated_pg(postgres):
    with _disposable_migrated_database(postgres) as engine:
        yield engine


@contextmanager
def _disposable_migrated_database(postgres):
    """Separate databases for scenarios that need to commit and re-open a snapshot."""
    from postgres.catalog import upgrade_catalog
    database = "omi_test_consumers_" + secrets.token_hex(6)
    with postgres.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.exec_driver_sql(f"CREATE DATABASE {database}")
    engine = create_engine(postgres.url.set(database=database), connect_args={
        "options": "-c search_path=omi,pg_catalog -c timezone=UTC -c statement_timeout=15000 -c lock_timeout=5000"})
    try:
        with engine.begin() as connection:
            upgrade_catalog(connection)
        yield engine
    finally:
        engine.dispose()


def test_pg_rotation_score_reader_refuses_writes_and_mixed_transactions(migrated_pg, monkeypatch):
    from uuid import uuid4
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.orm import sessionmaker
    from app.config import settings
    from app.db import session
    from app.jobs.taiwan_swing_scoring import _read_score
    from app.research import observation_screening as scoring
    publication = uuid4()
    monkeypatch.setattr(settings, "postgres_publication_id", publication)
    monkeypatch.setattr(session, "SessionLocal", sessionmaker(migrated_pg))

    def observe(db, **kwargs):
        assert db.execute(text("SHOW transaction_read_only")).scalar_one() == "on"
        assert db.execute(text("SHOW transaction_isolation")).scalar_one() == "repeatable read"
        return {"stock_id": kwargs["stock_id"]}

    monkeypatch.setattr(scoring, "evaluate_observation", observe)
    assert _read_score(publication, "2330", None, None, None)[0] == {"stock_id": "2330"}
    with pytest.raises(RuntimeError, match="PUBLICATION_CHANGED"):
        _read_score(uuid4(), "2330", None, None, None)
    monkeypatch.setattr(scoring, "evaluate_observation", lambda db, **kw: db.execute(
        text("UPDATE stock_master SET stock_id=stock_id WHERE false")))
    with pytest.raises(DBAPIError) as error:
        _read_score(publication, "2330", None, None, None)
    assert error.value.orig.sqlstate == "25006"
    monkeypatch.setattr(scoring, "evaluate_observation", lambda db, **kw: db.rollback())
    with pytest.raises(RuntimeError, match="TRANSACTION_CHANGED"):
        _read_score(publication, "2330", None, None, None)
    def changed(db, **kwargs):
        db.rollback()
        db.execute(text("SELECT 1"))
    monkeypatch.setattr(scoring, "evaluate_observation", changed)
    with pytest.raises(RuntimeError, match="TRANSACTION_CHANGED"):
        _read_score(publication, "2330", None, None, None)


def test_pg_futures_regular_receipt_coverage_order_and_rollback(migrated_pg, monkeypatch):
    from datetime import date
    from app.market import tw_futures as tf
    from test_taiwan_futures import sample_daily_html
    d1, d2 = date(2026, 6, 11), date(2026, 6, 12)
    calls = []
    def fetch(symbol, trade_date):
        assert not db.in_transaction()
        calls.append(trade_date)
        return sample_daily_html(trade_date), "https://example.test/daily"
    monkeypatch.setattr(tf, "fetch_taifex_daily_market_html", fetch)
    from test_taiwan_futures import sample_daily_download
    def download(**kwargs):
        assert not db.in_transaction()
        calls.append((kwargs["start"], kwargs["end"]))
        return sample_daily_download()
    monkeypatch.setattr(tf.taifex, "download_daily_market", download)
    with Session(migrated_pg) as db:
        options = dict(symbols=["MXF"], start_date=d1, end_date=d2)
        original = tf._upsert_daily_bar
        def broken(*, db, bar):
            if bar["trade_date"] == d2:
                raise RuntimeError("fixture write interrupted")
            value = original(db=db, bar=bar)
            db.flush()
            return value
        monkeypatch.setattr(tf, "_upsert_daily_bar", broken)
        with pytest.raises(RuntimeError, match="fixture write interrupted"):
            tf.refresh_taiwan_futures_daily_bars(db, **options)
        with Session(migrated_pg) as peer:
            assert tf.list_taiwan_futures_daily_bars(peer, symbol="MXF") == []
        monkeypatch.setattr(tf, "_upsert_daily_bar", original)
        assert len(tf.refresh_taiwan_futures_daily_bars(db, **options)) == 2
        assert tf.taiwan_futures_daily_coverage(db, symbols=["MXF"], start=d1, end=d2)["postcondition_met"]
        with pytest.raises(RuntimeError, match="CLEAN_SESSION"):
            tf.refresh_taiwan_futures_daily_bars(db, **options)
        db.rollback()
        calls.clear()
        assert not tf.refresh_taiwan_futures_daily_bars(db, **options) and not calls
        base = tf.parse_taifex_daily_market_html(symbol="MXF", trade_date=d2, html_text=sample_daily_html())[0]
        original(db=db, bar={**base, "trade_date": date(2026, 6, 13)})
        db.commit()
        assert all(row.trade_date != date(2026, 6, 13) for row in
                   tf.list_taiwan_futures_daily_bars(db, symbol="MXF", active_only=False, limit=2))
        for index in range(18):
            original(db=db, bar={**base, "total_volume": None, "contract_month": f"20{27+index}01"})
        db.commit()
        active = tf.list_taiwan_futures_daily_bars(db, symbol="MXF", limit=2)
        assert [(r.trade_date, r.contract_month) for r in active] == [(d1, "202606"), (d2, "202606")]
        active[-1].close_price = None
        db.commit()
        assert len(tf.refresh_taiwan_futures_daily_bars(db, **options)) == 1 and calls == [d2]
        db.rollback()
        from datetime import datetime
        from app.ai.agentic_execution import _execute_tool_with_deadline
        scheduled_at = datetime(2026, 6, 12, 17, tzinfo=tf.TAIWAN_TZ)
        monkeypatch.setattr(tf, "taiwan_now", lambda now=None: now or scheduled_at)
        calls.clear()
        assert tf.taiwan_futures_daily_pages(db, symbol="MXF", bars=2, refresh_latest=False) == []
        pages = tf.taiwan_futures_daily_pages(db, symbol="MXF", bars=2, refresh_latest=True)
        assert pages == [dict(symbol="MXF", start_date=str(d2), end_date=str(d2), refresh_latest=True)]
        history = tf.taiwan_futures_daily_pages(db, symbol="MXF", bars=180, refresh_latest=False)
        assert len(history) > 3 and history[0]["end_date"] == "2026-06-10"
        assert all(p["start_date"][:7] == p["end_date"][:7] for p in history)
        assert not calls
        with pytest.raises(ValueError):
            tf.refresh_taiwan_futures_daily_page(db, symbol="MXF", start_date="2026-05-28", end_date=str(d1))
        db.rollback()
        # The registered tool uses an independent session, never the
        # planner's read transaction. Check the owner inside that session.
        rsp, status, error = _execute_tool_with_deadline(
            db=db, tool_name="tw.refresh_futures_daily", args=pages[0], timeout_seconds=15)
        assert error is None and rsp["postcondition_met"] and rsp["external_call_count"] == 1, (status, error)
        assert calls == [d2]
        with Session(migrated_pg) as consumer:
            assert tf.taiwan_futures_daily_coverage(
                consumer, symbols=["MXF"], start=d1, end=d2)["covered_count"] == 2
        monkeypatch.setattr(tf, "fetch_taifex_daily_market_html", lambda **kw: (sample_daily_html(d1), "fixture"))
        with pytest.raises(tf.TaiwanFuturesFetchError, match="DATE_OR_SESSION_UNVERIFIED"):
            tf.refresh_taiwan_futures_daily_bars(db, symbols=["MXF"], start_date=d2, end_date=d2, force=True)
        assert tf.taiwan_futures_daily_coverage(db, symbols=["MXF"], start=d1, end=d2)["covered_count"] == 2


@pytest.mark.parametrize("fault", [None, "late", "paginated", "corrupt", "earlier"])
def test_pg_history_origin_proof_requires_raw_receipts(migrated_pg, fault):
    from test_us_daily_ohlcv_platform import check_equity_history_boundary
    with migrated_pg.connect() as connection:
        connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            check_equity_history_boundary(db, fault)


def test_pg_priority_audit_reuses_only_unchanged_full_receipts(migrated_pg, monkeypatch):
    import sys
    from datetime import timedelta
    from sqlalchemy import update
    from types import SimpleNamespace
    from app.config import settings
    from app.db.models import USDailyPrice, USStockMaster
    from app.us_market import corporate_action_history as actions, ohlc_priority as owner
    from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
    from test_us_daily_ohlcv_platform import NOW, check_equity_history_boundary

    release = SimpleNamespace(verified=True, release_id="isolated-a")
    monkeypatch.setitem(sys.modules, "_omi_owned_release", release)
    monkeypatch.setattr(settings, "postgres_publication_id", "isolated")
    proof = {"VENDX": {"raw_result_ids": [12]}}
    monkeypatch.setattr(actions, "market_interval_proofs", lambda *args, **kwargs: proof)
    basis = NOW.date()
    options = dict(symbols=("VENDX",), basis=basis, bars=400, at=NOW)
    with migrated_pg.connect() as connection:
        connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            check_equity_history_boundary(db)
            basis = db.query(USDailyPrice.trade_date).filter_by(symbol="VENDX").first()[0]
            options["basis"] = basis

            def snapshot(**kw):
                return owner._priority_inputs(db, critical=(), required=(), **{**options, **kw})

            before = snapshot()
            assert before and snapshot() == before
            boundary = USDailyOhlcvPlatform(db).read(
                symbol="VENDX", to_date=basis, now=NOW, bars=400).projection["history_boundary"]
            prior = dict(checked_count=1, status="partial", history_boundaries=[boundary],
                         error_count=0, unscanned_count=0, continuation_required=False, unresolved_count=1,
                         expected_trade_date=str(basis), pass_audit=dict(
                             checks={"VENDX": False}, satisfied_count=0, input_revision=before))

            def revalidate():
                return owner._verified_priority_result(db, reference=prior, revision=snapshot(), **options)

            result = revalidate()
            assert result["boundary_reread_count"] == 1 and result["status"] == "partial"
            assert result["revision_verified_count"] == result["external_call_count"] == 0
            release.release_id = "isolated-b"
            assert revalidate() is None
            release.release_id = "isolated-a"
            assert snapshot(bars=399) != before
            assert snapshot(at=NOW - timedelta(days=5)) != before
            proof.clear()
            assert snapshot() is None
            proof.update({"VENDX": {"raw_result_ids": [12]}})
            assert snapshot() == before
            bar = db.query(USDailyPrice).filter_by(symbol="VENDX", provider="alpaca").one()
            stamp = bar.updated_at
            # Same row count and max(updated_at). A changed version still invalidates.
            db.execute(update(USDailyPrice).where(USDailyPrice.id == bar.id)
                       .values(close_price=241, updated_at=stamp))
            assert revalidate() is None
            db.rollback()
            assert snapshot() == before
            raw = db.get(RawFetchResult, bar.raw_result_id)
            raw.raw_text = "{}"
            db.flush()
            assert revalidate() is None
            db.rollback()
            db.query(USStockMaster).filter_by(symbol="VENDX").one().is_etf = True
            db.flush()
            assert revalidate() is None
            db.rollback()
            assert snapshot() == before


def test_pg_trading_cessation_receipt_cutoff_and_replay(postgres, monkeypatch):
    from test_us_grouped_eod import test_preopen_cessation_requires_exact_dated_issuer_and_replays_raw
    # Publication starts its own read-only snapshot and separate writer transaction.
    with _disposable_migrated_database(postgres) as isolated, Session(isolated) as db:
        test_preopen_cessation_requires_exact_dated_issuer_and_replays_raw(db, monkeypatch)


def test_pg_tpex_listing_as_of_and_receipts(migrated_pg):
    from test_tw_company_profile_refresh import check_tpex_listing_boundary
    with migrated_pg.connect() as connection:
        connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            check_tpex_listing_boundary(db)


def test_pg_earnings_revision_and_replay(migrated_pg):
    from test_us_corporate_events import check_calendar_revision_at_cutoff, check_calendar_escaped_symbol_and_revocation
    with migrated_pg.connect() as connection:
        connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            check_calendar_revision_at_cutoff(db)
            check_calendar_escaped_symbol_and_revocation(db)


def test_pg_us_quote_batch_respects_original_receipt_time(migrated_pg):
    from app.db.models import USStockMaster
    from test_us_intraday_shared_core import check_quote_batch_receipt_cutoff
    with migrated_pg.connect() as connection:
        connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            db.add(USStockMaster(symbol="AAPL", exchange="NASDAQ", asset_type="stock", is_etf=False))
            db.commit()
            check_quote_batch_receipt_cutoff(db)


def test_pg_eligibility_matches_stock_directory_and_dated_action_proofs(migrated_pg):
    from app.us_market import catalog_store as store
    from test_us_market_data import NASDAQ_LISTED_SAMPLE, OTHER_LISTED_SAMPLE
    from test_us_grouped_eod import DAY, NOW, check_action_interval_freshness
    from test_eod_coverage import test_us_coverage_and_preloaded_pair_respect_original_receipt_cutoff
    with migrated_pg.connect() as connection:
        connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            test_us_coverage_and_preloaded_pair_respect_original_receipt_cutoff(db)
    with migrated_pg.connect() as connection:
        connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            check_action_interval_freshness(db)
    with migrated_pg.connect() as connection:
        connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as db:
            _check_pg_directory(db, store, DAY, NOW, NASDAQ_LISTED_SAMPLE, OTHER_LISTED_SAMPLE)


def _check_pg_directory(db, store, DAY, NOW, NASDAQ_LISTED_SAMPLE, OTHER_LISTED_SAMPLE):
    from datetime import timedelta
    listed = NASDAQ_LISTED_SAMPLE.replace("File Creation Time:",
        "TEST|Test company|Q|Y|N|100|N|N\nABC|ABC Preferred Shares|Q|N|N|100|N|N\nFile Creation Time:")
    store._persist_directory(db, dict(source_date=DAY, fetched_at=NOW, files=[
        (store.nasdaq.NASDAQ_LISTED_URL, listed, None),
        (store.nasdaq.NASDAQ_OTHER_LISTED_URL, OTHER_LISTED_SAMPLE, None)]))
    db.commit()
    rows, ref = store.eod_listing_universe(db, DAY, NOW)
    assert ref["status"] == "source_dated" and len(ref["raw_result_ids"]) == 2
    assert {row.symbol for row in rows} == {"AAPL", "BRK.B", "IBM"}
    assert store.eod_listing_universe(db, DAY, NOW - timedelta(seconds=1))[1]["status"] == "current_catalog_proxy"


def test_pg_intraday_obligation_uses_operation_clock_not_shared_session_cutoff(migrated_pg):
    from datetime import timedelta, timezone
    import json
    from app.db.models import JobRun
    from app.us_market import intraday_materializer as owner
    from test_us_eod_durable import DAY, AFTER_HOURS, MISSING, fixture_route
    at = AFTER_HOURS.astimezone(timezone.utc) + timedelta(hours=7)
    times = iter(at + timedelta(minutes=i) for i in (0, 1, 3, 6, 9))
    writes = dict(symbol="SSO", trade_date=DAY, allow_call=True, clock=lambda: next(times))
    with Session(migrated_pg) as db:
        first = owner._eod_admit(db, evidence=MISSING, **writes)
        item = owner._eod_admit(db, planned_resource=fixture_route(), evidence=MISSING, **writes)
        assert first["job_id"] == item["job_id"]
        assert item["next_retry_at"] == (at + timedelta(minutes=16)).isoformat()
        with Session(migrated_pg) as peer:
            assert owner._eod_admit(peer, evidence=MISSING, **writes)["reason"] == "active_or_interrupted_reservation"
            active = peer.get(JobRun, item["job_id"])
            assert active.started_at == active.updated_at == at + timedelta(minutes=1)
            assert json.loads(active.result_json)["reason"] == "reserved"
        owner._eod_finish(db, {**item, "postcondition_satisfied": True,
                               "reason": "canonical_reread_complete"}, clock=writes["clock"])
        job = db.get(JobRun, item["job_id"])
        assert job.created_at < job.started_at < job.ended_at == job.updated_at == at + timedelta(minutes=6)
        assert job.status == "success" and job.progress_current == job.progress_total
        saved = json.loads(job.request_json)["attempts"]
        assert saved[0]["completed_at"] == job.ended_at.isoformat()
        check = owner._eod_admit(db, evidence={"postcondition_satisfied": True}, **writes)
        assert check["operation"] == "canonical_check" and not check["acquisition_attempted"]
        db.refresh(job)
        assert json.loads(job.request_json)["attempts"] == saved
        assert job.started_at == job.ended_at == job.updated_at == at + timedelta(minutes=9)
        cache_hit = owner._eod_admit(db, symbol="IBM", trade_date=DAY, allow_call=False,
                                    now=at, evidence={"postcondition_satisfied": True})
        hit = db.get(JobRun, cache_hit["job_id"])
        assert hit.created_at == hit.started_at == hit.ended_at == at
        assert json.loads(hit.request_json)["attempts"] == []
        legacy = dict(attempts=[])
        hit.request_json = json.dumps(legacy)
        hit.started_at = hit.ended_at = at - timedelta(hours=1)
        db.commit()
        checked = owner._eod_admit(db, symbol="IBM", trade_date=DAY, allow_call=False,
                                  now=at + timedelta(minutes=3), evidence={"postcondition_satisfied": True})
        db.refresh(hit)
        assert checked["job_id"] == hit.id and hit.created_at <= hit.started_at <= hit.ended_at
        assert json.loads(hit.request_json)["prior_clock"]["ended_at"] == (at - timedelta(hours=1)).isoformat()


def test_pg_taifex_dated_writers_share_identity_and_partial_cannot_erase(migrated_pg, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from datetime import timedelta
    from app.market import tw_derivatives as d
    from test_tw_derivatives import TRADE_DATE, TaiwanDerivativesPersistenceTests
    from sqlalchemy import func

    fetch = TaiwanDerivativesPersistenceTests.payload_for
    gate = Barrier(2)
    monkeypatch.setattr(d, "expected_taiwan_derivatives_date", lambda **kw: TRADE_DATE + timedelta(days=3))
    monkeypatch.setattr(d, "fetch_derivatives_rows", fetch)
    def spot(db, day):
        assert day == TRADE_DATE
        gate.wait(timeout=10)
        return 100
    monkeypatch.setattr(d, "_spot_close", spot)
    def refresh(_):
        with Session(migrated_pg) as db:
            return d.refresh_taiwan_derivatives(db, trade_date=TRADE_DATE)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(refresh, range(2)))
    assert all(r["status"] == "ready" for r in results)
    monkeypatch.setattr(d, "_spot_close", lambda db, day: 101)
    def partial(dataset, **kw):
        rows = fetch(dataset, **kw)
        if dataset == d.OPTION_DELTA_DATASET:
            return [dict(row, Date="20260716") for row in rows]
        if dataset == d.OPTIONS_LARGE_TRADER_DATASET:
            return []
        return rows
    monkeypatch.setattr(d, "fetch_derivatives_rows", partial)
    result = refresh(0)
    assert result["status"] == "partial" and result["is_stale"]
    assert result["rejected_datasets"] == sorted([d.OPTION_DELTA_DATASET, d.OPTIONS_LARGE_TRADER_DATASET])
    model = d.TaiwanOptionChainDaily
    with Session(migrated_pg) as db:
        before = db.execute(select(func.count(), func.count(model.official_delta), func.max(model.spot_reference))
                            .where(model.trade_date == TRADE_DATE)).one()
        assert before[0] == 4 and before[1] > 0 and before[2] == 100
    original = d._write_daily_rows
    def fault(db, table, rows, **kw):
        if table == d.TaiwanDerivativesLargeTraderDaily:
            raise RuntimeError("after first table")
        return original(db, table, rows, **kw)
    monkeypatch.setattr(d, "fetch_derivatives_rows", fetch)
    monkeypatch.setattr(d, "_write_daily_rows", fault)
    with pytest.raises(RuntimeError, match="after first table"):
        refresh(0)
    with Session(migrated_pg) as db:
        assert db.scalar(select(func.max(model.spot_reference)).where(model.trade_date == TRADE_DATE)) == 100


def test_pg_target_admission_ignores_poll_metadata_only_until_terminal(migrated_pg, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.jobs import service
    from app.db.models import JobRun

    submitted = []
    monkeypatch.setattr(service, "_submit_requested_task",
                        lambda task, jid, args, request: submitted.append(jid))
    barrier = Barrier(2, timeout=10)
    def enqueue(stamp):
        with Session(migrated_pg) as db:
            if stamp < 3:
                barrier.wait()
            job, created = service.enqueue_job(
                db, job_type="watchlist.scheduler.radar_snapshot", target="test-overlap",
                request={"reconciled_at": stamp}, dedupe_by_target=True, task=lambda: None)
            return job.id, created

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(enqueue, (1, 2)))
    assert first[0] == second[0] and first[1] != second[1] and submitted == [first[0]]
    with Session(migrated_pg) as db:
        db.get(JobRun, first[0]).status = "paused"
        db.commit()
        assert enqueue(3) == (first[0], False)
        db.get(JobRun, first[0]).status = "success"
        db.commit()
    assert enqueue(4)[1] and len(submitted) == 2


def test_pg_research_runs_admitted_pair_and_resumes_same_paused_ids(migrated_pg, monkeypatch):
    from threading import BoundedSemaphore, Event
    from uuid import uuid4
    from sqlalchemy.orm import sessionmaker
    from app.jobs import service, tw_program_nomination as program
    from app.research import trade_journal

    assert not service._pending_tasks and not service._active_enqueues
    monkeypatch.setattr(service.settings, "postgres_publication_id", uuid4())
    monkeypatch.setattr(service, "SessionLocal", sessionmaker(migrated_pg))
    for attr, value in {
        "_materialization_executors": {}, "_pending_tasks": {}, "_resuming_jobs": set(),
        "_admission_closed": False, "_admission_pause": None, "_paused_tasks": {},
        "_materialization_slots": {"research": BoundedSemaphore(service._RESEARCH_IN_FLIGHT)},
    }.items():
        monkeypatch.setattr(service, attr, value)
    entered, release, visits = [Event(), Event()], Event(), []

    def analyze(db, payload):
        index = int(payload["creation_id"])
        visits.append(index)
        if index < 2:
            entered[index].set()
            assert release.wait(10)
        trade_journal.reserve_write(db)
        db.rollback()
        return {"status": "watching", "execution_ready": False}

    monkeypatch.setattr(program, "analyze", analyze)
    ids = []
    try:
        for index in range(5):
            with Session(migrated_pg) as db:
                job, created = service.enqueue_job(db, job_type=program.JOB_TYPE, target=f"pair-{index}",
                    task=program.run_analysis, request={"index": index},
                    task_args=({"creation_id": str(index), "evidence_hash": f"proof-{index}"},))
                assert created
                ids.append(job.id)
        assert all(event.wait(3) for event in entered)
        for _ in range(5):
            service._resume_ready_tasks()
            assert list(service._paused_tasks) == ids[2:]
        assert sorted(visits) == [0, 1]
        with Session(migrated_pg) as db:
            assert [db.get(JobRun, i).status for i in ids] == ["running"] * 2 + ["paused"] * 3
    finally:
        release.set()
        deadline = time.monotonic() + 12
        while (service._pending_tasks or service._active_enqueues) and time.monotonic() < deadline:
            time.sleep(.005)
        for executor in service._materialization_executors.values():
            executor.shutdown(wait=True)
    assert sorted(visits) == list(range(5))
    assert not service._paused_tasks and not service._pending_tasks
    with Session(migrated_pg) as db:
        assert [db.get(JobRun, i).status for i in ids] == ["success"] * 5


def test_pg_concurrent_radar_initialization_is_once_per_contract(migrated_pg, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.db.models import RadarOutcomePath
    from app.watchlists import radar_outcome_v2_service as outcomes
    from app.watchlists.radar_shadow_v2_service import evaluate_pending_radar_v2_outcomes
    from test_watchlist_radar_active_v2 import WatchlistRadarActiveV2Tests

    with Session(migrated_pg) as db:
        ids = WatchlistRadarActiveV2Tests()._seed_slice_evaluations(
            db, group_id=709, with_bars=False, stock_base=7710)
    ready = Barrier(2, timeout=10)
    evaluate = outcomes.evaluate_radar_outcome_v2

    def overlap(**kwargs):
        # A fresh snapshot and reconciliation both observed the absent paths.
        ready.wait()
        return evaluate(**kwargs)

    monkeypatch.setattr(outcomes, "evaluate_radar_outcome_v2", overlap)

    def initialize():
        with Session(migrated_pg) as db:
            return evaluate_pending_radar_v2_outcomes(
                db=db, evaluation_ids=ids[:1], group_id=709, initialize_only=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [future.result(timeout=30) for future in [pool.submit(initialize) for _ in range(2)]]
    assert first["errors"] == second["errors"] == []
    assert sorted(item["initialized_path_count"] for item in (first, second)) == [0, 3]
    with Session(migrated_pg) as db:
        paths = db.query(RadarOutcomePath).filter_by(evaluation_id=ids[0]).all()
        assert sorted(row.horizon_trading_days for row in paths) == [1, 3, 5]
        assert all(row.status == "pending" for row in paths)


def test_pg_scheduled_radar_horizons(migrated_pg):
    from test_watchlist_radar_active_v2 import exercise_scheduled_drain
    with Session(migrated_pg) as db:
        exercise_scheduled_drain(db)


def test_pg_tw_typed_repair_metric_projection(migrated_pg):
    from test_tw_completed_repair_lifecycle import check_repair_metrics
    with Session(migrated_pg) as db:
        check_repair_metrics(db)
        db.rollback()


def test_pg_tw_coverage_history_page_and_emergency_session(migrated_pg, monkeypatch):
    from datetime import datetime
    from test_tw_completed_materialization import exercise_emergency_closure, exercise_page_membership
    from app.jobs import taiwan_intraday_repair as coordinator
    from app.market.trading_calendar import TAIWAN_TZ

    monkeypatch.setattr(coordinator.settings, "fugle_api_key", "test")
    with Session(migrated_pg) as db:
        exercise_emergency_closure(db)
        exercise_page_membership(db, datetime(2026, 12, 13, tzinfo=TAIWAN_TZ), "3028")


def test_pg_tw_dated_regular_activity_releases_only_waiting_matching_members(migrated_pg, monkeypatch):
    from app.db.models import StockMaster
    from test_tw_free_intraday import exercise_tpex_regular_activity

    with Session(migrated_pg) as db:
        db.add(StockMaster(stock_id="7541", stock_name="test", market="TPEX",
                           instrument_type="stock", is_active=True))
        db.commit()
        exercise_tpex_regular_activity(db, "7541", monkeypatch)


def test_pg_tw_dated_undercount_uses_verified_stored_board_lots(migrated_pg):
    from app.db.models import StockMaster
    from test_tw_free_intraday import exercise_verified_secondary_bars

    with Session(migrated_pg) as db:
        db.add(StockMaster(stock_id="6483", stock_name="test", market="TPEX",
                           instrument_type="stock", is_active=True))
        db.commit()
        exercise_verified_secondary_bars(db, "6483")


def test_pg_tw_page_reread_has_one_clock_and_no_second_fetch_before_publication(migrated_pg):
    from app.db.models import StockMaster
    from app.market.intraday_repository import TaiwanIntradayBarRepository
    from test_tw_free_intraday import _history_pair, INSTRUMENT

    instrument = INSTRUMENT.model_copy(update={"symbol": "6487"})
    with Session(migrated_pg) as db:
        db.add(StockMaster(stock_id=instrument.symbol, stock_name="test", market="TPEX",
                           instrument_type="stock", is_active=True))
        db.commit()
        days, at, result = _history_pair(db, symbol=instrument.symbol)
        assert result.persistence.committed and result.persistence.observations_written == 6
        owner = TaiwanIntradayBarRepository(db)
        assert owner.historical_report_days(instrument, set(days)) == set(days)
        for day in days:
            when, ids = owner.completed_repair_sample(instrument, day, at)
            assert when > at and when.hour == 16 and when.minute == 30
            assert ids == tuple(result.persistence.raw_result_ids)
            assert owner.completed_repair_sample(instrument, day, when) is None


def test_pg_completed_reads_obey_generation_clock_and_pause(migrated_pg, monkeypatch):
    from concurrent.futures import Future
    from datetime import timedelta
    from uuid import uuid4
    from sqlalchemy.orm import sessionmaker
    from app.config import settings
    from app.db import session
    from app.db.models import StockMaster, TaiwanIntradayRepairItem as Item, TaiwanTechnicalInputRevision as Revision
    from app.jobs import taiwan_intraday_repair as owner
    from app.jobs.taiwan_intraday_demand import _reread
    from test_tw_free_intraday import _history_pair

    publication = uuid4()
    monkeypatch.setattr(settings, "postgres_publication_id", publication)
    monkeypatch.setattr(settings, "taiwan_completed_coverage_read_workers", 2)
    monkeypatch.setattr(session, "SessionLocal", sessionmaker(migrated_pg))
    symbol = "7693"
    with Session(migrated_pg) as db:
        db.add(StockMaster(stock_id=symbol, stock_name="test", market="TPEX",
                           instrument_type="stock", is_active=True))
        db.commit()
        days, now, result = _history_pair(db, symbol=symbol)
        assert result.persistence.committed
        task = Future()
        task.set_result(owner._read_completed_coverage(publication, symbol, days[0], now))
        request, at, _, coverage = task.result()
        assert coverage == _reread(db, request, now)
        assert owner._consume_coverage(task, db, request, at, None) == coverage
        fallback = lambda *args: "new read"
        assert owner._consume_coverage(task, db, request, at + timedelta(seconds=1), fallback) == "new read"
        assert owner._consume_coverage(task, db, {**request, "stock_id": "2330"}, at, fallback) == "new read"
        with Session(migrated_pg) as writer:
            row = writer.get(Revision, symbol)
            assert row is not None
            row.intraday_generation += 1
            writer.commit()
        assert owner._consume_coverage(task, db, request, at, fallback) == "new read"

        items = [Item(stock_id=symbol, trade_date=day, status="pending", scanned_at=now) for day in days]
        db.add_all(items)
        db.commit()
        queued = []
        def submit(*args):
            queued.append(Future())
            return queued[-1]
        budget = owner.AuditSlice(submit_read=submit)
        stream = owner._ordered_repair_reads(db, items, 2, now, budget, fallback)
        first, read = next(stream)
        assert first.trade_date == days[0] and len(queued) == 2
        queued[0].set_exception(RuntimeError("isolated reader failure"))
        assert read(db, request, now) == "new read"
        budget.should_pause = lambda: True
        with pytest.raises(owner._AuditYield, match="scheduler_pause"):
            next(stream)
        assert queued[1].cancelled()


def test_pg_repair_settles_only_unchanged_ready_page(migrated_pg, monkeypatch):
    from concurrent.futures import Future
    from datetime import datetime, timedelta
    from uuid import uuid4
    from sqlalchemy import event
    from app.config import settings
    from app.db.models import StockMaster, TaiwanIntradayRepairItem as Item, TaiwanTechnicalInputRevision as Revision
    from app.jobs import taiwan_intraday_repair as owner

    monkeypatch.setattr(settings, "postgres_publication_id", uuid4())
    monkeypatch.setattr(settings, "taiwan_completed_coverage_read_workers", 2)
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    day = now.date() - timedelta(days=2)
    symbols = ["7" + str(i) for i in range(611, 620)]
    frozen = {s: {"venue": "TWSE", "instrument_type": "stock"} for s in symbols}
    with Session(migrated_pg) as db:
        for symbol in symbols:
            db.add(StockMaster(stock_id=symbol, stock_name="test", market="TWSE",
                               instrument_type="stock", is_active=True))
            job = JobRun(job_type=owner.JOB_TYPE, status="success", ended_at=now)
            db.add(job)
            db.flush()
            if db.get(Revision, symbol) is None:
                db.add(Revision(stock_id=symbol))
            db.add(Item(trade_date=day, stock_id=symbol, status="active", updated_at=now,
                        last_job_id=job.id, acquisition_lane="repair", scanned_at=now))
        db.commit()
        items = db.query(Item).filter(Item.stock_id.in_(symbols)).order_by(Item.stock_id).all()

        def submit(operation, publication, symbol, target, at):
            assert operation is owner._read_completed_coverage and target == day and at == now
            request = {"stock_id": symbol, "trade_date": day.isoformat(), "realtime_policy": "prefer_live"}
            verified = {"reread_trade_date": day.isoformat(), "reread_ready": True, "current_session_bar_count": 265}
            task = Future()
            if symbol == symbols[6]:
                verified["reread_trade_date"] = "2026-12-10"
            task.set_result((request, at, owner._coverage_revision(db, symbol), verified))
            return task

        # The worker count bounds CPU concurrency. Queue the whole terminal
        # page before the first wait, then collect only finished reads at yield.
        dispatched = []
        class TriggerDeadline(Future):
            def result(self, timeout=None):
                assert len(dispatched) == len(items)
                boundary.deadline = 0
                return super().result(timeout=timeout)

        def submit_boundary(*args):
            if not dispatched:
                task = TriggerDeadline()
                task.set_result(submit(*args).result())
            elif len(dispatched) == len(items) - 1:
                task = Future()
            else:
                task = submit(*args)
            dispatched.append(task)
            return task

        boundary = owner.AuditSlice(submit_read=submit_boundary)
        stream = owner._ordered_repair_reads(db, items, 0, now, boundary, None)
        batch = next(stream)
        assert [key[0] for key, _ in batch.rows] == symbols[:-1]
        with pytest.raises(owner._AuditYield, match="slice_budget"):
            next(stream)
        assert dispatched[-1].cancelled()
        assert all(item.status == "active" for item in items)

        budget = owner.AuditSlice(submit_read=submit)
        entries = list(owner._ordered_repair_reads(db, items, 0, now, budget, None))
        assert len(entries) == 1 and isinstance(entries[0], owner._ReadyPage)
        with Session(migrated_pg) as writer:
            writer.get(Revision, symbols[2]).intraday_generation += 1
            writer.get(Item, (day, symbols[3])).updated_at = now + timedelta(seconds=1)
            writer.get(JobRun, items[4].last_job_id).status = "running"
            writer.query(StockMaster).filter_by(stock_id=symbols[5]).one().market = "TPEX"
            writer.commit()
            writer.get(Item, (day, symbols[7]), with_for_update=True)
            statements = []
            def track(conn, cursor, statement, parameters, context, many):
                statements.append(statement.split()[0])
            event.listen(migrated_pg, "before_cursor_execute", track)
            try:
                owner._settle_backlog(db, day, now, None, None, 0, frozen, budget, entries)
            finally:
                event.remove(migrated_pg, "before_cursor_execute", track)
            assert statements.count("SELECT") == 1
            writer.rollback()
        assert [row.status for row in items] == [
            "complete", "complete", "active", "active", "active", "active",
            "active", "active", "complete",
        ]
        # A stale page cannot republish old evidence or overwrite a newer job.
        owner._settle_backlog(db, day, now, None, None, 0, frozen, budget, entries)
        assert items[7].status == "complete" and items[2].status == "active"
        assert items[3].updated_at == now + timedelta(seconds=1)
        # A listing change increments the technical generation. Only the next
        # read may publish the mismatch against the frozen venue.
        entries = list(owner._ordered_repair_reads(db, [items[5]], 0, now, budget, None))
        owner._settle_backlog(db, day, now, None, None, 0, frozen, budget, entries)
        assert items[5].status == "not_applicable"
        assert items[5].last_reason == "FROZEN_INSTRUMENT_CHANGED"


def test_pg_due_receipt_reread_uses_no_provider_slot_and_honours_concurrent_wait(migrated_pg, monkeypatch):
    from concurrent.futures import Future
    from datetime import datetime, timedelta
    from uuid import uuid4
    from app.config import settings
    from app.db.models import StockMaster, TaiwanIntradayRepairItem as Item
    from app.jobs import taiwan_intraday_repair as owner

    monkeypatch.setattr(settings, "postgres_publication_id", uuid4())
    monkeypatch.setattr(settings, "taiwan_completed_coverage_read_workers", 2)
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    day = now.date() - timedelta(days=3)
    future = now + timedelta(days=1)
    symbols = ("7741", "7742", "7743")
    frozen = {s: {"venue": "TPEX", "instrument_type": "stock"} for s in symbols}
    with Session(migrated_pg) as db:
        for index in range(owner.SLICE_SIZE):
            db.add(Item(trade_date=day, stock_id=str(7100 + index), status="pending", scanned_at=now))
        for symbol in symbols:
            db.add(StockMaster(stock_id=symbol, stock_name="test", market="TPEX",
                               instrument_type="stock", is_active=True))
            job = JobRun(job_type=owner.JOB_TYPE, status="error", ended_at=now)
            db.add(job)
            db.flush()
            db.add(Item(trade_date=day, stock_id=symbol, status="pending", updated_at=now,
                        last_job_id=job.id, last_reason="WAITING_FOR_NEW_MINUTE_EVIDENCE",
                        attempt_count=2, scanned_at=now, next_check_at=future if symbol == symbols[2] else now))
        db.commit()
        dispatched = []

        def submit(operation, publication, symbol, target, at):
            dispatched.append(symbol)
            request = {"stock_id": symbol, "trade_date": day.isoformat(), "realtime_policy": "prefer_live"}
            proof = {"reread_trade_date": day.isoformat(), "reread_ready": True, "current_session_bar_count": 2}
            task = Future()
            task.set_result((request, at, owner._coverage_revision(db, symbol), proof))
            if symbol == symbols[1]:
                with Session(migrated_pg) as writer:
                    writer.get(Item, (day, symbol)).next_check_at = future
                    writer.commit()
            return task

        budget = owner.AuditSlice(submit_read=submit)
        owner._process_backlog(db, day, now, None, None, lambda db: 0, frozen, budget)
        assert dispatched == list(symbols[:2])
        rows = [db.get(Item, (day, symbol)) for symbol in symbols]
        assert [row.status for row in rows] == ["complete", "pending", "pending"]
        assert all(row.next_check_at == future for row in rows[1:])
        assert all(row.attempt_count == 2 for row in rows)


def test_pg_tw_intraday_concurrent_release_preserves_late_receipt_and_rolls_back(migrated_pg):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import Barrier
    from sqlalchemy import event, func
    from app.market_data.gateway import PostAcquisitionError
    from app.db.models import StockMaster
    from test_tw_free_intraday import NOW, _history_pair

    symbol = "6486"
    with Session(migrated_pg) as db:
        db.add(StockMaster(stock_id=symbol, market="TPEX", instrument_type="stock", is_active=True))
        db.commit()
    gate = Barrier(2)
    at = NOW + timedelta(days=40)
    def collect(offset, gate=None):
        def change(payload):
            for row in payload["data"]:
                row["volume"] = 10 + offset
        with Session(migrated_pg) as db:
            return _history_pair(db, symbol=symbol, gate=gate, mutate=change,
                                 received=at + timedelta(seconds=offset))[-1].persistence
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda offset: collect(offset, gate), (1, 2)))
    assert all(r.committed for r in results)
    assert sum(r.observations_inserted for r in results) == 6
    older = collect(0)
    assert older.committed and older.observations_written == 0 and older.observations_unchanged == 6

    def read():
        with Session(migrated_pg) as db:
            rows = db.execute(select(MarketIntradayBar.trade_volume, MarketIntradayBarLineage.raw_result_id,
                                     MarketIntradayBarLineage.fetched_at)
                .join(MarketIntradayBarLineage, MarketIntradayBarLineage.bar_id == MarketIntradayBar.id)
                .where(MarketIntradayBar.stock_id == symbol)).all()
            assert len(rows) == 6 and set(rows) == {(12000, results[1].raw_result_ids[0], at + timedelta(seconds=2))}
            return db.scalar(select(func.count()).select_from(RawFetchResult)
                             .where(RawFetchResult.url.like(f"%/candles/{symbol}?%")))

    def fault(_conn, _cursor, stmt, *_a):
        if stmt.startswith("INSERT INTO market_intraday_bar_lineage "):
            raise RuntimeError("between parent and evidence")
    assert read() == 3
    event.listen(migrated_pg, "before_cursor_execute", fault)
    try:
        with pytest.raises(PostAcquisitionError):
            collect(3)
    finally:
        event.remove(migrated_pg, "before_cursor_execute", fault)
    assert read() == 3


def test_pg_tw_episode_uses_dispatch_clock_not_scheduler_cutoff(migrated_pg, monkeypatch):
    from datetime import datetime, timedelta
    from app.db.models import StockMaster
    from app.jobs import taiwan_intraday_demand as owner
    from app.market.trading_calendar import TAIWAN_TZ

    observed = datetime(2026, 9, 16, 10, tzinfo=TAIWAN_TZ)
    clock = [observed + timedelta(seconds=24)]
    dispatched = []
    monkeypatch.setattr(owner, "_now", lambda: clock[0])
    monkeypatch.setattr(owner, "_reread", lambda *a, **kw: {"reread_ready": False})
    monkeypatch.setattr(owner.jobs, "submit_job_task", lambda fn, job_id, **kw: dispatched.append(job_id))
    with Session(migrated_pg) as db:
        db.add(StockMaster(stock_id="8109", stock_name="Fixture", market="TPEX",
                           instrument_type="stock", is_active=True))
        db.commit()
        job, created = owner.enqueue_intraday_materialization_demand(
            db, stock_id="8109", requested_at=observed, consumer="scheduler")
        assert created and dispatched == [job.id]
        assert job.created_at == clock[0] == job.started_at == job.updated_at
        assert owner.materialization_request(job)["desired_coverage_end_at"] == observed.isoformat()
        clock[0] += timedelta(seconds=2)
        owner._finish(db, job, {"reread_ready": True}, "CANONICAL_COVERAGE_READY")
        job_id = job.id
    with Session(migrated_pg) as db:
        receipt = db.get(JobRun, job_id)
        assert receipt.created_at <= receipt.started_at < receipt.ended_at == receipt.updated_at == clock[0]


def test_pg_closed_quote_total_retains_original_trade_clock(migrated_pg):
    from datetime import timedelta
    from app.db.models import StockMaster
    from app.market.public_quote_repository import TaiwanPublicQuoteRepository
    from test_tw_free_intraday import (
        INSTRUMENT, NOW, test_completed_total_never_moves_last_trade_or_becomes_exchange_price as check_total,
    )
    with Session(migrated_pg) as db:
        db.add(StockMaster(stock_id="6488", stock_name="fixture", market="TPEX", instrument_type="stock", is_active=True))
        db.commit()
        check_total(db, None)
    with Session(migrated_pg) as db:
        owner = TaiwanPublicQuoteRepository(db)
        assert owner.confirmed_board_lot_close(INSTRUMENT, trade_date=NOW.date(),
            requested_at=NOW + timedelta(hours=12)) is None
        read = owner.confirmed_board_lot_close(INSTRUMENT, trade_date=NOW.date(),
            requested_at=NOW + timedelta(days=1))
        assert read.observation.lineage.event_at == NOW
        assert read.observation.cumulative_quantity.value == 6000


def test_pg_history_rotation_materializes_only_requested_obligations(migrated_pg):
    import json
    from datetime import date, datetime, timedelta, timezone
    from app.db.models import JobRun
    from app.jobs import taiwan_historical_input_repair as repair
    now = datetime(2026, 12, 13, 8, tzinfo=timezone.utc)
    day = date(2026, 12, 11)
    with Session(migrated_pg) as db:
        def work(symbol, action, *, basis=day, scope="screening_daily", status="success",
                 identity=None, **result):
            job = JobRun(job_type=repair.JOB_TYPE, target=symbol + ":daily:test", status=status,
                         request_json=json.dumps(dict(stock_id=symbol, requirement_identity=identity,
                            repair_scope=scope, basis=str(basis)), indent=2),
                         result_json=json.dumps(dict(next_action=action, **result)))
            db.add(job)
            db.flush()
            return job.id
        original = work("A", repair.CONTINUE)
        work("A", repair.CONTINUE)
        work("B", repair.WAIT_RETRY, next_retry_at=(now + timedelta(seconds=1)).isoformat())
        work("C", repair.WAIT_RETRY, next_retry_at=now.isoformat(), status="error")
        work("D", repair.CONTINUE, retirement={"reason": "legacy"})
        work("E", repair.CONTINUE, scope="daily")
        work("F", repair.WAIT_SUCCESSOR, observed_successor_identity="missing")
        work("G", repair.WAIT_SUCCESSOR, observed_successor_identity="next")
        work("G", None, identity="next", status="running")
        work("H", repair.CONTINUE, basis=day - timedelta(days=1))
        work("I", repair.WAIT_RETRY, next_retry_at="unknown")
        work("O", repair.READBACK_FAILURE)
        work("P", repair.READBACK_FAILURE, next_retry_at=(now + timedelta(seconds=1)).isoformat())
        symbols = list("ABCDEFGHIOP")
        due = repair.read_due_mid_swing_history_repairs(db, stock_ids=symbols, now=now,
            after_stock="C", basis=day, repair_scope="screening_daily")
        assert due["stock_ids"] == ["G", "O", "A", "C"]
        assert due["obligations"]["A"]["job_id"] == original
        assert repair.read_pending_historical_repair_stocks(db, now=now, basis=day) == {"E"}
        assert repair._pending_terminal_query(db, basis=day, stock_id="C").one().status == "error"
        work("J", repair.WAIT_RETRY, next_retry_at="unknown", scope="price_map_daily")
        work("K", repair.WAIT_SUCCESSOR, observed_successor_identity="next", scope="daily")
        work("L", repair.CONTINUE, basis=day - timedelta(days=1), scope=None)
        work("M", repair.WAIT_SUCCESSOR, observed_successor_identity="prior", scope="daily")
        work("M", None, identity="prior", resolution={"status": "superseded"})
        work("N", repair.CONTINUE, scope="price_map_daily", retirement={})
        assert repair.read_pending_historical_repair_stocks(db, now=now) == {"E", "K", "L"}
        assert repair.read_pending_historical_repair_stocks(db, now=now, basis=day) == {"E", "K"}
        assert repair.read_pending_historical_repair_stocks(db, now=now, repair_scope="screening_daily") == {
            "A", "C", "G", "H", "O"}
        db.rollback()


def test_pg_tw_market_aggregate_requires_exact_cutoff_and_all_sessions(migrated_pg):
    from datetime import date, datetime, timezone
    from app.db.models import StockMaster
    from app.market.tw_daily_freshness import _market_session_aggregate, read_taiwan_daily_freshness
    from app.sources.defaults import TWSE_DAILY_TRADING_SOURCE_NAME
    from test_tw_daily_freshness import _price, _source

    day = date(2026, 8, 28)
    now = datetime(2026, 8, 28, 9, tzinfo=timezone.utc)
    with Session(migrated_pg) as db:
        source = _source(db, TWSE_DAILY_TRADING_SOURCE_NAME)
        db.add(StockMaster(stock_id="2330", stock_name="fixture", market="TWSE", instrument_type="stock"))
        for number in (26, 27):
            _price(db, source=source, stock_id="2330", trade_date=day.replace(day=number))
        db.flush()
        reference = read_taiwan_daily_freshness(db, checked_at=now, expected_date=day)
        assert reference.row_count == 2
        assert _market_session_aggregate(db, expected_date=day, available_at=now) == (
            reference.latest_date, 2, reference.latest_updated_at, 0)
        # A later receipt raises only the upper bound. The full projection
        # must still exclude the missing day before its actual publication.
        _price(db, source=source, stock_id="2330", trade_date=day,
               fetched_at=datetime(2026, 8, 28, 10, tzinfo=timezone.utc))
        db.flush()
        assert _market_session_aggregate(db, expected_date=day, available_at=now) is None
        assert read_taiwan_daily_freshness(db, checked_at=now, expected_date=day).row_count == 2
        assert _market_session_aggregate(db, expected_date=day, available_at=now.replace(hour=11))[:2] == (day, 3)
        db.rollback()


def test_pg_daily_overlapping_writers_and_publisher_reread(migrated_pg, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import Barrier
    from sqlalchemy import update, text
    from app.db.models import USDailyPrice, USCompanyProfile
    from app.db.write_coordination import run_with_sqlite_write_retry
    from app.us_market import sector_distribution
    from test_us_grouped_eod import DAY, PREVIOUS, NOW, stock, profile, executor, payload, owner

    symbol = "PGDAILY"
    with Session(migrated_pg) as db:
        stock(db, symbol)
        profile(db, symbol)
        db.commit()
        assert db.execute(text("select current_schema()")).scalar_one() == "omi"
        db.rollback()
        acquisition, _ = executor(payload(PREVIOUS, (symbol,)))
        owner.refresh_grouped_daily(db, trade_date=PREVIOUS, now=NOW, acquisition=acquisition)

    barrier = Barrier(2, timeout=12)
    def publish(offset, volume, *, sync=False):
        with Session(migrated_pg, expire_on_commit=False) as db:
            when = NOW + timedelta(seconds=offset)
            acquisition, fetch = executor(payload(DAY, (symbol,), volume=volume), when)
            original = acquisition.acquire_grouped_daily
            def acquire(*args, **kwargs):
                assert not db.in_transaction()
                result = original(*args, **kwargs)
                if sync:
                    barrier.wait()
                return result
            acquisition.acquire_grouped_daily = acquire
            outcome = owner.refresh_grouped_daily(db, trade_date=DAY, now=when, acquisition=acquisition)
            assert fetch.call_count == 1
            return outcome["persistence"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        writers = [pool.submit(publish, offset, volume, sync=True)
                   for offset, volume in ((1, 231.25), (2, 412.875))]
        assert all(worker.result()["committed"] for worker in writers)
    assert publish(0, 12.5)["observations_unchanged"] == 1
    with Session(migrated_pg) as db:
        assert db.query(USDailyPrice).filter_by(symbol=symbol, trade_date=DAY).one().trade_volume_decimal == "412.875"
        receipts = db.query(RawFetchResult).count()
        with pytest.raises(ValueError, match="US_DAILY_RECEIPT_TIME_CONFLICT"):
            publish(2, 200)
        assert db.query(RawFetchResult).count() == receipts
        row = db.query(USCompanyProfile).filter_by(symbol=symbol).one()
        row.sector = "staged"
        with pytest.raises(ValueError, match="WRITE_RESET_REQUIRES_CLEAN_SESSION"):
            run_with_sqlite_write_retry(db, lambda: pytest.fail("must preserve staged work"),
                                        reset_session_before_attempt=True)
        assert row.sector == "staged"
        db.rollback()
        assert row.sector != "staged"
        txid = db.execute(text("select txid_current()")).scalar_one()
        assert run_with_sqlite_write_retry(db, lambda: db.execute(text("select txid_current()")).scalar_one(),
                                            reset_session_before_attempt=True) != txid
        at = NOW + timedelta(minutes=5)
        for value, eligible in (("0.00001", True), ("NaN", False), ("?", False),
                                ("-1", False), ("Infinity", False), (None, True)):
            db.execute(update(USDailyPrice).where(USDailyPrice.symbol == symbol, USDailyPrice.trade_date == DAY)
                       .values(trade_volume_decimal=value, trade_volume=1))
            counts = owner.compute_coverage(db, expected_trade_date=DAY, available_at=at)
            assert (symbol in counts.current_symbols) is eligible
            db.rollback()
        baseline = owner.publish_distribution(db, now=at)
        assert baseline["checkpoint_id"] > 0
        build = sector_distribution.build_us_sector_distribution
        def racing_snapshot(*args, **kwargs):
            result = build(*args, **kwargs)
            assert db.execute(text("show transaction_read_only")).scalar_one() == "on"
            with migrated_pg.begin() as writer:
                # Same count, same max(updated_at), different row contents.
                writer.execute(update(USCompanyProfile).where(USCompanyProfile.symbol == symbol)
                               .values(sector="revised", updated_at=USCompanyProfile.updated_at))
            return result
        with monkeypatch.context() as m:
            m.setattr(sector_distribution, "build_us_sector_distribution", racing_snapshot)
            with pytest.raises(RuntimeError, match="US_EOD_INPUT_REVISED"):
                owner.publish_distribution(db, now=at)
        assert not db.in_transaction()
        assert owner.publish_distribution(db, now=at)["checkpoint_id"] == baseline["checkpoint_id"]



def test_pg_kr_index_one_commit_conflicting_writers_and_rollback(migrated_pg, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from datetime import date, datetime, timedelta
    from threading import Barrier

    from app.db.models import KRIndexDailyPrice, KRMarketIndex
    from app.kr_market import service
    from app.kr_market.sources import parse_naver_index_daily_prices
    from test_kr_market_data import NAVER_KR_INDEX_SAMPLE

    barrier = Barrier(2, timeout=12)
    stamp = datetime(2026, 7, 3, 8, tzinfo=timezone.utc)

    def update(offset, close, *, concurrent=False):
        rows = parse_naver_index_daily_prices(NAVER_KR_INDEX_SAMPLE, index_id="KOSPI")
        rows[-1] = replace(rows[-1], close_value=close)
        with Session(migrated_pg, autoflush=False, expire_on_commit=False) as db:
            # A pre-existing identity map may contain a stale committed snapshot.
            loaded = db.query(KRIndexDailyPrice).filter_by(index_id="KOSPI").all()
            if concurrent:
                barrier.wait()
            outcome = service.upsert_kr_index_daily_price_records(
                db, rows + rows, fetched_at=stamp + timedelta(seconds=offset),
            )
            assert len(loaded) in {0, 3}
            return outcome

    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(update, n, 3350 + n, concurrent=True) for n in (1, 2)]
        assert sum(f.result()["inserted_count"] for f in writes) == 3
    assert update(0, 3340) == {"inserted_count": 0, "updated_count": 0}

    with Session(migrated_pg, autoflush=False) as db:
        rows = service.read_index_daily_rows(db, index_id="KOSPI", now=stamp + timedelta(seconds=5))
        assert len(rows) == 3
        assert rows[0].close_value == 3352
        assert rows[0].fetched_at == stamp + timedelta(seconds=2)
        assert rows[0].price_change == pytest.approx(3352 - 3333.4)
        assert db.query(KRMarketIndex).filter_by(index_id="KOSPI").count() == 1
        db.rollback()
        def fetch(**kwargs):
            assert not db.in_transaction()
            return NAVER_KR_INDEX_SAMPLE, "https://example.invalid/kr"
        def fault():
            db.flush()
            assert db.query(KRIndexDailyPrice).filter_by(index_id="KOSDAQ").count() == 3
            assert db.query(KRMarketIndex).filter_by(index_id="KOSDAQ").count() == 1
            raise RuntimeError("pre-commit fault")
        monkeypatch.setattr(service, "fetch_naver_index_chart_payload", fetch)
        monkeypatch.setattr(db, "commit", fault)
        with pytest.raises(RuntimeError, match="pre-commit fault"):
            service.refresh_kr_index_daily_prices(
                db, index_id="KOSDAQ", start_date=date(2026, 7, 1), end_date=date(2026, 7, 3),
            )
        db.rollback()
        assert db.query(KRIndexDailyPrice).filter_by(index_id="KOSDAQ").count() == 0
        assert db.query(KRMarketIndex).filter_by(index_id="KOSDAQ").count() == 0


def test_pg_regional_immutable_daily_replay_concurrent_and_rollback(migrated_pg, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import Barrier

    from app.db.models import KRBarEvidence, KRStockMaster, JPBarEvidence
    from app.jp_market.bar_transaction import JPBarTransaction
    from app.jp_market.daily_repository import JPDailyBarRepository
    from app.kr_market.bar_transaction import KRBarTransaction
    from test_jp_canonical_daily import FETCHED, adapted, query
    from test_kr_canonical_daily import NOW, platform, yahoo_payload

    with Session(migrated_pg) as db:
        db.add(KRStockMaster(symbol="005930.KS", local_code="005930", market_segment="KOSPI", asset_type="stock"))
        db.commit()

    def fetch(route, requirement):
        if route.provider_key == "krx_data":
            raise OSError("KRX disabled fixture")
        return yahoo_payload([9, 10, 11]), "https://example.invalid/kr"

    barrier = Barrier(2, timeout=15)
    def publish():
        with Session(migrated_pg, autoflush=False) as db:
            barrier.wait()
            jp = JPBarTransaction(db).persist_daily(adapted())
            owner = platform(db, fetch)
            barrier.wait()
            kr = owner.refresh(symbol="005930", bars=3, now=NOW, require_history_coverage=True,
                               refresh_requested=True)
            assert kr.projection["coverage_status"] == "complete"
            return jp, kr.result.persistence
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(publish) for _ in range(2)]
        results = [f.result() for f in futures]
    for pos, n in enumerate([1, 3]):
        assert sum(row[pos].observations_inserted for row in results) == n
        assert sum(row[pos].observations_unchanged for row in results) == n
        assert len({row[pos].raw_result_ids for row in results}) == 1
    with Session(migrated_pg, autoflush=False) as db:
        assert db.query(KRBarEvidence).filter_by(symbol="005930").count() == 3
        later = FETCHED + timedelta(hours=2)
        middle = FETCHED + timedelta(hours=1)
        JPBarTransaction(db).persist_daily(adapted(close=107, fetched=later))
        JPBarTransaction(db).persist_daily(adapted(close=106, fetched=middle))
        for stamp, expected in [(FETCHED, 105), (middle, 106), (later, 107)]:
            result = JPDailyBarRepository(db).load_daily_bars(query(stamp))
            assert result.series[0].bars[0].close_price == expected
        db.rollback()
        def fail_before_commit():
            db.flush()
            raise RuntimeError("aborted after flush")
        monkeypatch.setattr(db, "commit", fail_before_commit)
        with pytest.raises(RuntimeError, match="aborted after flush"):
            JPBarTransaction(db).persist_daily(adapted(close=108, fetched=later + timedelta(hours=1)))
        assert not db.in_transaction()
        assert db.query(JPBarEvidence).filter_by(symbol="7203.T").count() == 3
        db.rollback()
        captured = []
        def intercept(requirement, acquisition):
            captured.append((requirement, acquisition))
            raise RuntimeError("capture KR fixture")
        owner = platform(db, fetch, now=NOW + timedelta(minutes=2))
        monkeypatch.setattr(owner.transaction, "persist_bar_acquisition", intercept)
        from app.market_data.gateway import PostAcquisitionError
        with pytest.raises(PostAcquisitionError, match="capture KR fixture"):
            owner.refresh(symbol="005930", bars=3, now=NOW, refresh_requested=True)
        with pytest.raises(RuntimeError, match="aborted after flush"):
            KRBarTransaction(db).persist_bar_acquisition(*captured[0])
        assert not db.in_transaction()
        assert db.query(KRBarEvidence).filter_by(symbol="005930").count() == 3
