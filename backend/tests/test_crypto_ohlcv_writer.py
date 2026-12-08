"""File WAL regression for a history response that blocked fixed research admission."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.crypto_market import sources
from app.crypto_market.service import refresh_crypto_ohlcv
from app.db.models import Base, CryptoOhlcvBar, JobRun, ProviderEvent
from app.jobs.service import job_target_transaction


@pytest.fixture
def engine(tmp_path):
    engine = create_engine("sqlite:///" + (tmp_path / "crypto.sqlite").as_posix(), poolclass=NullPool)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("pragma journal_mode=WAL").scalar_one() == "wal"
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


_BASIS = datetime(2026, 11, 27, tzinfo=timezone.utc)


def bar(n):
    return sources.CryptoOhlcvBarRecord(
        provider="bitopro", exchange="BitoPro", symbol="BTC-TWD", provider_symbol="btc_twd",
        base_asset="BTC", quote_asset="TWD", instrument_type="spot", interval="1M",
        bar_time=_BASIS - timedelta(days=n), open_price=1, high_price=3, low_price=1,
        close_price=2, base_volume=10, quote_volume=None, source_url="https://fixture.test/ohlcv",
        raw_payload_hash="fixture", raw_payload={"index": n}, fetched_at=_BASIS,
    )


def refresh(db, records, monkeypatch):
    monkeypatch.setattr(sources, "fetch_bitopro_ohlcv", lambda *args, **kwargs: records)
    return refresh_crypto_ohlcv(db, providers="bitopro", symbols="BTC-TWD", interval="1M", limit=240)


def test_history_writer_and_fixed_admission_with_repeated_provider_keys(engine, monkeypatch):
    # Production provider receipt returned 7101 entries in the requested window, 153 natural keys.
    records = [replace(bar(i % 153), close_price=i) for i in range(7101)]
    inserts = []
    holding, admission_started = Event(), Event()

    @event.listens_for(engine, "after_cursor_execute")
    def after(connection, cursor, statement, params, context, many):
        if statement.startswith("INSERT INTO crypto_ohlcv_bar"):
            inserts.append((many, len(params)))
            holding.set()
            assert admission_started.wait(10)

    def admit_fixed():
        assert holding.wait(10)
        with Session(engine) as db:
            admission_started.set()
            with job_target_transaction(db):
                db.add(JobRun(job_type="tw.fixed_postclose_research", target="6865", status="queued"))
                db.commit()

    with ThreadPoolExecutor(1) as pool, Session(engine, autoflush=False) as db:
        admission = pool.submit(admit_fixed)
        result = refresh(db, records, monkeypatch)
        admission.result()
        assert result["status"] == "success" and result["refreshed_count"] == len(records)
        last = {record.bar_time: record.close_price for record in records}
        assert [r.close_price for r in result["rows"]] == [last[r.bar_time] for r in records]
    assert inserts == [(True, 153)]
    with Session(engine) as readback:
        assert readback.query(CryptoOhlcvBar).count() == 153
        assert readback.query(JobRun).one().target == "6865"
        assert readback.query(ProviderEvent).one().message == "Refreshed 7101 crypto OHLCV bar(s) for BTC-TWD."


def test_history_writer_replay_correction_stale_and_receipt_rollback(engine, monkeypatch):
    @event.listens_for(engine, "connect")
    def sqlite_bind_limit(connection, _):
        # Force multi-query readback through the actual SQLite bind limit.
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 40)

    records = [bar(n) for n in range(15)]
    with Session(engine) as db:
        assert len(refresh(db, records, monkeypatch)["rows"]) == len(records)
        first_id = db.query(CryptoOhlcvBar).filter_by(bar_time=records[0].bar_time).one().id
        correction = replace(records[0], close_price=3, raw_payload={"correction": True})
        stale = replace(correction, close_price=0, fetched_at=_BASIS - timedelta(seconds=1))
        for batch in ([correction, stale], [stale], [correction], [correction]):
            result = refresh(db, batch, monkeypatch)
            assert result["status"] == "success" and len(result["rows"]) == len(batch)
            assert all(row.id == first_id and row.close_price == 3 for row in result["rows"])
            assert json.loads(result["rows"][0].raw_payload_json) == {"correction": True}

        # A failed success receipt shares the bars' transaction; the error is recorded separately.
        db.connection().exec_driver_sql("""CREATE TRIGGER reject_success BEFORE INSERT ON provider_event
            WHEN NEW.status = 'success' BEGIN SELECT RAISE(ABORT, 'fixture receipt failure'); END""")
        db.commit()
        failed = refresh(db, [replace(correction, close_price=5), bar(100)], monkeypatch)
        assert failed["error_count"] == 1 and failed["refreshed_count"] == 0
        assert "fixture receipt failure" in failed["errors"][0]["error"]
    with Session(engine) as db:
        assert db.query(CryptoOhlcvBar).count() == len(records)
        assert db.get(CryptoOhlcvBar, first_id).close_price == 3
        assert db.query(ProviderEvent).order_by(ProviderEvent.id.desc()).first().status == "error"
