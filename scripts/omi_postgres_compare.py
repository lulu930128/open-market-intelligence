"""Bounded business readback on a sealed SQLite snapshot and its private stage."""
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone

import sqlalchemy as sa
from sqlalchemy.orm import Session


def _bars(session, ids, clock):
    statement = sa.text("""
        SELECT l.id,b.id,b.source,b.stock_id,b.interval,b.bar_time,b.close_price,b.trade_volume,
               l.authority,l.finalization,l.event_at,l.fetched_at,l.received_at,
               l.raw_result_id,r.content_hash,r.fetched_at
        FROM market_intraday_bar_lineage l
        JOIN market_intraday_bar b ON b.id=l.bar_id
        LEFT JOIN raw_fetch_result r ON r.id=l.raw_result_id
        WHERE l.id IN :ids ORDER BY l.id
    """).bindparams(sa.bindparam("ids", expanding=True))
    from app.us_market.intraday_transaction import _stored_utc

    result = []
    for row in session.execute(statement, {"ids": ids}):
        values = list(row)
        for i in (5, 10, 11, 12, 15):
            if values[i] is not None:
                value = datetime.fromisoformat(values[i]) if isinstance(values[i], str) else values[i]
                values[i] = (clock if i in (5, 10) else _stored_utc)(value)
        result.append(tuple(values))
    return result


def compare(source, target, *, include_bars=True):
    from app.market.intraday_repository import _as_taipei
    from app.research.trade_journal import read_frozen_proposals, read_journal_head
    from app.us_market.intraday_transaction import _stored_utc

    checks = {}
    samples = (
        ("TW", "SELECT id FROM market_intraday_bar WHERE market='TWSE' ORDER BY id DESC LIMIT 100",
         _as_taipei),
        ("US", "SELECT bar_id FROM us_intraday_observation_state ORDER BY bar_id DESC LIMIT 100",
         _stored_utc),
    )
    for market, query, clock in (samples if include_bars else ()):
        ids = source.scalars(sa.text(f"""
            SELECT id FROM market_intraday_bar_lineage WHERE bar_id IN ({query}) ORDER BY id DESC LIMIT 20
        """)).all()
        if not ids:
            raise ValueError(f"No {market} sample available")
        expected = _bars(source, ids, clock)
        if len(expected) != len(ids) or expected != _bars(target, ids, clock):
            raise ValueError(f"{market} lineage readback mismatch")
        checks[market] = len(expected)

    now = datetime.now(timezone.utc)
    ids = source.scalars(sa.text("""
        SELECT revision_id FROM research_trade_proposal_version
        WHERE revision=1 ORDER BY revision_id LIMIT 10
    """)).all()
    if not ids:
        raise ValueError("No Journal sample available")
    before, after = [
        {version.revision_id: version for version in read_frozen_proposals(db, ids, now)}
        for db in (source, target)
    ]
    if set(ids) != set(before) or before != after:
        raise ValueError("Frozen Journal readback mismatch")
    for version in before.values():
        heads = [read_journal_head(db, creation_id=version.creation_id, as_of=now) for db in (source, target)]
        if heads[0] is None or heads[0] != heads[1]:
            raise ValueError("Journal head mismatch")
    checks["journal"] = len(before)
    return checks


def _compare_daily(source, target, completed):
    from app.market.daily_ohlcv_platform import project_taiwan_daily_rows, read_taiwan_official_daily
    from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
    from app.us_market.intraday_transaction import _stored_utc

    checks = {}
    if {"market_daily_price", "market_daily_price_revision", "market_daily_price_lineage",
        "stock_master", "raw_fetch_result", "market_daily_price_reconciliation"} <= completed:
        day = date.fromisoformat(source.scalar(sa.text("SELECT max(trade_date) FROM market_daily_price WHERE stock_id='2330'")))
        cutoff = datetime.combine(day+timedelta(days=1), time(12), timezone.utc)
        results = []
        for db in (source, target):
            result = read_taiwan_official_daily(db, stock_id="2330", to_date=day, limit=5, requested_at=cutoff)
            results.append([replace(row, created_at=_stored_utc(row.created_at), updated_at=_stored_utc(row.updated_at))
                            for row in project_taiwan_daily_rows(db, result)])
        if not results[0] or results[0] != results[1]:
            raise ValueError("TW daily application readback mismatch")
        checks["TW_daily"] = len(results[0])
    if {"us_daily_price", "us_stock_master", "raw_fetch_result"} <= completed:
        day = date.fromisoformat(source.scalar(sa.text("SELECT max(trade_date) FROM us_daily_price WHERE symbol='NVDA'")))
        cutoff = datetime.combine(day+timedelta(days=1), time(12), timezone.utc)
        projections = [USDailyOhlcvPlatform(db).read(symbol="NVDA", bars=5, now=cutoff, to_date=day).projection
                       for db in (source, target)]
        keys = ("bars","selected_provider","selected_event_at","latest_trade_date","expected_trade_date",
                "freshness_status","decision_usable","facts_usable","request_coverage_status")
        if not projections[0]["bars"] or any(projections[0][key] != projections[1][key] for key in keys):
            raise ValueError("US daily application readback mismatch")
        checks["US_daily"] = len(projections[0]["bars"])
    return checks


def compare_application(source, target, completed):
    from app.jobs.service import list_jobs, serialize_job
    from app.market.stock_volume_pace import load_persisted_market_intraday_history
    from app.market.tw_futures import list_taiwan_futures_intraday_bars, taiwan_futures_intraday_bar_to_dict
    from app.us_market.intraday_transaction import _stored_utc
    from app.portfolio.service import holdings_summary
    from zoneinfo import ZoneInfo
    required = {"research_trade_proposal_version", "research_proposal_expired",
                "portfolio_holding", "portfolio_receipt", "job_run"}
    if required - completed:
        raise ValueError("Typed application tables incomplete")
    bars = {"market_intraday_bar", "market_intraday_bar_lineage", "raw_fetch_result", "us_intraday_observation_state"}
    checks = compare(source, target, include_bars=bars <= completed)
    checks.update(_compare_daily(source, target, completed))
    checks["pending_bar_tables"] = sorted(bars - completed)
    if "market_intraday_bar" in completed:
        for market, zone in (("JP","Asia/Tokyo"), ("KR","Asia/Seoul")):
            symbol = source.scalar(sa.text("""SELECT stock_id FROM market_intraday_bar
                WHERE market=:market AND interval='1m' LIMIT 1"""), {"market":market})
            if symbol is None:
                raise ValueError(f"No {market} intraday sample")
            before, after = [load_persisted_market_intraday_history(db, stock_id=symbol, market=market,
                             market_timezone=ZoneInfo(zone), limit=50) for db in (source,target)]
            if not before["points"] or before != after:
                raise ValueError(f"Typed intraday readback mismatch: {market}")
            checks[f"{market}_intraday"] = len(before["points"])
    if "taiwan_futures_intraday_bar" in completed:
        for session in ("regular", "after_hours"):
            results = []
            for db in (source, target):
                rows = list_taiwan_futures_intraday_bars(db, symbol="TXF", session=session, limit=50)
                bars = [taiwan_futures_intraday_bar_to_dict(row) for row in rows]
                for bar in bars:
                    for key in ("created_at", "updated_at"):
                        bar[key] = _stored_utc(bar[key])
                    bar["bar_time"] = bar["bar_time"].isoformat()
                results.append(bars)
            if not results[0] or results[0] != results[1]:
                raise ValueError(f"Typed TAIFEX intraday readback mismatch: {session}")
            checks["TXF_" + session] = len(results[0])
    for market in ("tw", "us"):
        before, after = [holdings_summary(db, market=market) for db in (source, target)]
        if before != after:
            raise ValueError(f"Typed portfolio mismatch: {market}")
        checks[f"{market}_holdings"] = before["holding_count"]
    def jobs(db):
        rows = [serialize_job(job) for job in list_jobs(db, limit=50)]
        for row in rows:
            for key in ("created_at","started_at","ended_at","updated_at"):
                if isinstance(row[key], datetime) and row[key].tzinfo is None:
                    row[key] = row[key].replace(tzinfo=timezone.utc)
        return rows
    before, after = jobs(source), jobs(target)
    if before != after or not before:
        raise ValueError("Typed job readback mismatch")
    checks["jobs"] = len(before)
    return checks


def _rehearse_yuanta(conn, snapshot):
    import sqlite3
    from contextlib import closing
    from app.db.models import TaiwanEtfInavSnapshot
    from app.market.providers.tw_etf_yuanta import parse_yuanta_etf_inav_payload
    from app.market.tw_etf import _upsert_inav

    name = "taiwan_etf_inav_snapshot"
    conn.exec_driver_sql(f"CREATE TEMP TABLE {name} (LIKE omi.{name} INCLUDING ALL EXCLUDING DEFAULTS) ON COMMIT DROP")
    # LIKE INCLUDING DEFAULTS would advance the durable serial even on rollback.
    conn.exec_driver_sql(f"ALTER TABLE pg_temp.{name} ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY")
    if not conn.exec_driver_sql(f"SELECT '{name}'::regclass='pg_temp.{name}'::regclass").scalar_one():
        raise RuntimeError("ETF rehearsal requires temporary storage")
    rows = conn.exec_driver_sql(f"""SELECT stock_id,estimated_nav,market_price,observed_at,fetched_at
        FROM omi.{name} WHERE source='yuanta_etfs' AND estimated_nav>0 AND market_price>0 ORDER BY id""").all()
    if not rows:
        raise ValueError("Yuanta historical data unavailable")
    # Reconstruct just the original parser inputs from persisted business fields.
    records = []
    for stock_id, nav, price, observed, fetched in rows:
        payload = {"M":[{"H":"compareHub","M":"compareData","A":[[{"etfId":stock_id,
            "ETFSet":{"nowNav":str(nav),"nowPrice":str(price),"updateT":observed.isoformat()}}]]}]}
        records.append((parse_yuanta_etf_inav_payload(payload,stock_id), fetched))
    with closing(sqlite3.connect(snapshot.as_uri()+"?mode=ro&immutable=1",uri=True)) as source:
        ddl = source.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()[0]
    restore = sa.create_engine("sqlite:///:memory:")
    counts = {}
    try:
        with restore.begin() as legacy:
            legacy.exec_driver_sql(ddl)
            for dialect, connection in (("postgresql",conn),("sqlite_0112",legacy)):
                with Session(connection, join_transaction_mode="create_savepoint") as writer:
                    for record, fetched in records:
                        _upsert_inav(writer,record,fetched,provider="yuanta_etfs",source_url="")
                    writer.commit()
                with Session(connection) as reader:
                    exact = 0
                    for record, _ in records:
                        value = reader.scalar(sa.select(TaiwanEtfInavSnapshot.premium_discount_pct).where(
                            TaiwanEtfInavSnapshot.stock_id==record.stock_id,
                            TaiwanEtfInavSnapshot.observed_at==record.observed_at))
                        if value is None:
                            raise ValueError("Missing committed ETF rehearsal row")
                        exact += value == record.premium_discount_pct
                    counts[dialect] = exact
    finally:
        restore.dispose()
    if counts["postgresql"] != len(records):
        raise ValueError("PostgreSQL ETF writer precision mismatch")
    return dict(provider="yuanta_etfs", samples=len(records), exact_after_new_session=counts)


def rehearse_transaction(target_connection, identity, snapshot):
    """Exercise committing owners against real copied rows visible only on this connection."""
    from app.jobs import service as jobs
    from app.settings.store import get_setting_payload, save_setting_payload
    from uuid import uuid4
    engine = sa.create_engine("postgresql+psycopg://", creator=target_connection,
                              poolclass=sa.pool.NullPool, hide_parameters=True)
    try:
        with engine.connect() as conn:
            txn = conn.begin()
            try:
                if conn.exec_driver_sql("SELECT contract,snapshot,ddl FROM stage._origin").all() != [identity]:
                    raise ValueError("Stage origin mismatch")
                copied = set(conn.exec_driver_sql("SELECT relation FROM stage._typed_complete").scalars())
                for name in ("job_run", "app_setting"):
                    if name not in copied:
                        raise ValueError("Typed rehearsal source missing")
                    conn.exec_driver_sql(f"CREATE TEMP TABLE {name} (LIKE omi.{name} INCLUDING ALL EXCLUDING DEFAULTS) ON COMMIT DROP")
                    conn.exec_driver_sql(f"INSERT INTO pg_temp.{name} SELECT * FROM omi.{name} ORDER BY id DESC LIMIT 1")
                conn.exec_driver_sql("SET LOCAL search_path=pg_temp,omi,pg_catalog")
                if not conn.exec_driver_sql("""SELECT 'job_run'::regclass='pg_temp.job_run'::regclass
                    AND 'app_setting'::regclass='pg_temp.app_setting'::regclass""").scalar_one():
                    raise RuntimeError("Temp-only write target required")
                job_id = conn.exec_driver_sql("SELECT id FROM pg_temp.job_run").scalar_one()
                key = conn.exec_driver_sql("SELECT setting_key FROM pg_temp.app_setting").scalar_one()
                marker = {"rehearsal": uuid4().hex}
                with Session(conn, join_transaction_mode="create_savepoint") as writer:
                    jobs.update_progress(writer, job_id, current=1, total=2)
                    jobs.complete_job(writer, job_id, result=marker)
                    save_setting_payload(writer, key, marker)
                with Session(conn, join_transaction_mode="create_savepoint") as reader:
                    actual = jobs.serialize_job(jobs.get_job(reader, job_id))
                    if actual["result"] != marker or actual["status"] != "success" or actual["progress_current"] != 2:
                        raise ValueError("Job transaction readback mismatch")
                    if get_setting_payload(key, db=reader, fallback_on_error=False) != marker:
                        raise ValueError("Settings transaction readback mismatch")
                etf = _rehearse_yuanta(conn, snapshot)
            finally:
                txn.rollback()
            if conn.exec_driver_sql("""SELECT to_regclass('pg_temp.job_run') IS NOT NULL
                OR to_regclass('pg_temp.app_setting') IS NOT NULL
                OR to_regclass('pg_temp.taiwan_etf_inav_snapshot') IS NOT NULL""").scalar_one():
                raise RuntimeError("Temp tables escaped transaction")
        return dict(job=True, app_setting=True, etf=etf, real_row_copy=True, rollback=True, production=False)
    finally:
        engine.dispose()


def replay(path, source_connection, target_connection, tables, identity, *, typed=False, final_hash=None):
    sqlite = sa.create_engine("sqlite://", creator=lambda: source_connection(path), poolclass=sa.pool.NullPool)
    postgres = sa.create_engine("postgresql+psycopg://", creator=target_connection,
                                poolclass=sa.pool.NullPool, hide_parameters=True)
    try:
        with Session(sqlite) as source, Session(postgres) as target:
            target.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            target.execute(sa.text("SET LOCAL search_path=omi,pg_catalog" if typed else
                                   "SET LOCAL search_path=stage,omi,pg_catalog"))
            if target.execute(sa.text("SELECT contract,snapshot,ddl FROM stage._origin")).all() != [identity]:
                raise ValueError("Stage origin mismatch")
            if set(target.scalars(sa.text("SELECT relation FROM stage._verified"))) != set(tables):
                raise ValueError("Stage incomplete")
            if typed:
                installed = None
                if target.scalar(sa.text("SELECT to_regclass('stage._applied_delta') IS NOT NULL")):
                    installed = target.scalar(sa.text("SELECT final FROM stage._applied_delta WHERE singleton"))
                if installed != final_hash:
                    raise ValueError("Typed application snapshot changed")
                completed = set(target.scalars(sa.text("SELECT relation FROM stage._typed_complete")))
                return compare_application(source, target, completed)
            return compare(source, target)
    finally:
        sqlite.dispose()
        postgres.dispose()
