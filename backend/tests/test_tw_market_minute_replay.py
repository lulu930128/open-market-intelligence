from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import sqlite3

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError

from app.db.models import RawFetchResult, TaiwanCurrentIndexSnapshot, TaiwanMarketMinuteState
from app.market.taiwan_market_state import persist_taiwan_market_minute_state
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_current_market_platform import build_taiwan_market_minute_replay
from test_tw_index_bar_materialization import _db, _event, TRADE_DATE
from test_tw_fugle_amount_r4 import RECEIPTS, replay


def test_busy_job_admission_keeps_requested_date(monkeypatch):
    from app.routers import tw_market_indices as routes

    def unavailable(**kwargs):
        raise OperationalError("INSERT INTO job_run", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(routes.job_service, "enqueue_job", unavailable)
    day = datetime(2026, 11, 19).date()
    with pytest.raises(HTTPException) as result:
        routes.queue_indices_summary_refresh(None, None, day)
    assert result.value.status_code == 503
    assert result.value.detail["code"] == "SQLITE_WRITE_BUSY"
    assert result.value.detail["request"]["trade_date"] == day.isoformat()


def test_dated_refresh_job_rereads_canonical_and_retains_retry_identity(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.models import Base, JobRun
    from app.jobs import service
    from app.routers import jobs, tw_market_indices

    engine = create_engine(f"sqlite:///{(tmp_path / 'tracked.sqlite').as_posix()}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    queued = []
    monkeypatch.setattr(service, "SessionLocal", sessions)
    monkeypatch.setattr(service, "submit_job_task", lambda *invocation: queued.append(invocation))
    try:
        with sessions() as db:
            start = datetime.combine(TRADE_DATE, datetime.min.time(), tzinfo=TAIWAN_TZ) + timedelta(hours=9)
            _event(db, provider="twse_mis", source_name="twse_mis_index_snapshot", event_at=start, close=45000)
            db.flush()
            db.query(TaiwanCurrentIndexSnapshot).update({"observation_state": "partial"})
            db.commit()
            admitted = tw_market_indices.queue_indices_summary_refresh(None, db, TRADE_DATE)

        task, job_id, *args = queued.pop()
        assert job_id == admitted["id"] and args == [TRADE_DATE]
        task(job_id, *args)
        with sessions() as db:
            row = db.get(JobRun, job_id)
            receipt = service.serialize_job(row)
            assert receipt["status"] == "success"
            assert receipt["result"]["verified_by_market"] == {"TWSE": 1, "TPEX": 0}
            assert db.query(TaiwanMarketMinuteState).one().trade_date == TRADE_DATE
            retry_task, retry_args, original_request = jobs._retry_config(row)
            assert retry_task is task and retry_args == (TRADE_DATE,)
            assert original_request == admitted["request"]
            assert tw_market_indices.queue_indices_summary_refresh(None, db, TRADE_DATE)["id"] == job_id
            assert not queued
    finally:
        engine.dispose()


def test_replay_uses_exact_event_day_and_includes_late_visible_receipts():
    db, engine = _db()
    try:
        start = datetime.combine(TRADE_DATE, datetime.min.time(), tzinfo=TAIWAN_TZ) + timedelta(hours=9)
        for offset in (0, 1, 3):
            _event(db, provider="twse_mis", source_name="twse_mis_index_snapshot",
                event_at=start + timedelta(minutes=offset), close=45000 + offset)
        db.commit()
        # The Base-1m fixture supplies price only. Canonical current-index
        # observations with absent volume/amount/count must declare partial.
        db.query(TaiwanCurrentIndexSnapshot).update({"observation_state": "partial"})
        delayed = db.query(TaiwanCurrentIndexSnapshot).order_by(TaiwanCurrentIndexSnapshot.id).first()
        delayed.received_at = delayed.fetched_at = (start + timedelta(hours=1)).astimezone(timezone.utc)
        db.get(RawFetchResult, delayed.raw_result_id).fetched_at = delayed.fetched_at
        db.commit()

        def publish(cutoff):
            reconstruction = build_taiwan_market_minute_replay(db, trade_date=TRADE_DATE, as_of=cutoff)
            return persist_taiwan_market_minute_state(db, payload=reconstruction["payload"], now=cutoff)

        assert publish(start + timedelta(minutes=5))["inserted_count"] == 2
        assert publish(start + timedelta(hours=2))["inserted_count"] == 1
        assert publish(start + timedelta(hours=2))["unchanged_count"] == 3
        rows = db.query(TaiwanMarketMinuteState).order_by(TaiwanMarketMinuteState.minute_at).all()
        assert [row.minute_at.minute for row in rows] == [0, 1, 3]
        assert [row.index_value for row in rows] == [45000, 45001, 45003]
        assert all(row.lineage_complete and row.cumulative_trade_value is None for row in rows)
        assert build_taiwan_market_minute_replay(db, trade_date=TRADE_DATE-timedelta(days=1),
            as_of=start)["minute_keys"] == 0
    finally:
        db.close()
        engine.dispose()


def test_replay_keeps_independent_fugle_amount_clock_and_venue(monkeypatch):
    db, engine = _db()
    try:
        for original in RECEIPTS:
            receipt = dict(original)
            payload = json.loads(receipt["raw_text"])
            payload["total"]["time"] -= 120_000_000
            receipt["raw_text"] = json.dumps(payload, ensure_ascii=False)
            receipt["content_hash"] = sha256(receipt["raw_text"].encode()).hexdigest()
            # The current refresh may consider the two-minute-old amount stale,
            # but it retains the immutable acquisition and canonical snapshot.
            replay(db, monkeypatch, receipt)
        cutoff = datetime.fromisoformat(RECEIPTS[-1]["received_at"]) + timedelta(hours=1)
        day = cutoff.astimezone(TAIWAN_TZ).date()
        result = build_taiwan_market_minute_replay(db, trade_date=day, as_of=cutoff)
        assert result["minute_keys"] == 4
        assert result["rejections"] == {}
        assert persist_taiwan_market_minute_state(db, payload=result["payload"])["inserted_count"] == 4
        rows = db.query(TaiwanMarketMinuteState).all()
        assert len({row.market for row in rows}) == 2
        for original in RECEIPTS:
            data = json.loads(original["raw_text"])
            amount_event = datetime.fromtimestamp(data["total"]["time"]/1_000_000, TAIWAN_TZ) - timedelta(minutes=2)
            minute = amount_event.replace(second=0,microsecond=0,tzinfo=None)
            venue = "TWSE" if data["exchange"] == "TWSE" else "TPEX"
            amount = next(r for r in rows if r.minute_at == minute and r.market == venue)
            assert amount.index_value is None and amount.cumulative_trade_value == data["total"]["tradeValue"]
    finally:
        db.close()
        engine.dispose()

def test_replay_keeps_superseded_breadth_amount_with_its_own_receipt():
    from app.market.providers.tw_current_market import CurrentBreadthAdapter
    from app.market.tw_current_market_acquisition import TaiwanCurrentBreadthAcquisitionExecutor
    from app.market.tw_current_market_capabilities import TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR
    from app.market.tw_current_market_platform import refresh_taiwan_current_breadth
    from test_tw_current_market_platform import _binding, _payload_reader, NOW, TW_CURRENT_BREADTH_CAPABILITY_ID

    db, engine = _db()
    try:
        start = NOW.replace(second=10)
        adapter = CurrentBreadthAdapter(
            _binding("twse_mis", "twse_mis_live_breadth", TW_CURRENT_BREADTH_CAPABILITY_ID),
            _payload_reader({"snapshot_as_of": start.isoformat(), "trade_date": start.date().isoformat(),
                "scope": "registered_universe", "universe_source": "StockMaster active TWSE",
                "universe_count": 5, "advance_count": 2, "decline_count": 1, "unchanged_count": 1,
                "received_unclassified_count": 0, "not_received_count": 1,
                "trade_value": 100, "trade_value_semantics": "estimated_latest_price_x_cumulative_volume_lots",
                "trade_value_is_estimate": True}, [], "breadth"),
            clock=lambda: start)
        refresh_taiwan_current_breadth(db, venue="TWSE", requested_at=start,
            descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,),
            acquisition=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)))
        from app.db.models import TaiwanCurrentBreadthSnapshot
        first = db.query(TaiwanCurrentBreadthSnapshot).one()
        newer_raw = RawFetchResult(source_id=first.source_id, fetched_at=first.fetched_at,
            content_hash="newer-breadth", raw_text="{}", parser_version=first.raw_contract_version)
        db.add(newer_raw)
        db.flush()
        values = {c.name:getattr(first,c.name) for c in first.__table__.columns
            if c.name not in {"id", "created_at", "updated_at"}}
        values.update(raw_result_id=newer_raw.id, event_at=first.event_at + timedelta(seconds=15),
            advance_count=2, decline_count=2, not_received_count=0, trade_value=None, currency=None, limitations_json="[]")
        db.add(TaiwanCurrentBreadthSnapshot(**values))
        db.commit()
        cutoff = start + timedelta(hours=3)
        result = build_taiwan_market_minute_replay(db, trade_date=start.date(), as_of=cutoff)
        assert result["source_rows"]["breadth"] == 2 and result["minute_keys"] == 1
        persist_taiwan_market_minute_state(db, payload=result["payload"])
        row = db.query(TaiwanMarketMinuteState).one()
        assert row.cumulative_trade_value == 100
        assert row.advance_count == 2 and row.decline_count == 2
        assert set(json.loads(row.component_raw_result_ids_json)) == {
            f"raw_fetch_result:{first.raw_result_id}", f"raw_fetch_result:{newer_raw.id}"}
    finally:
        db.close()
        engine.dispose()

def test_replay_recovers_superseded_amount_only_with_qualified_price_successor(monkeypatch):
    db, engine = _db()
    try:
        receipt = RECEIPTS[0]
        replay(db, monkeypatch, receipt)
        current = db.query(TaiwanCurrentIndexSnapshot).one()
        linked = db.get(RawFetchResult, current.raw_result_id)
        values = {column.name: getattr(linked, column.name) for column in linked.__table__.columns
            if column.name != "id"}
        original = json.loads(receipt["raw_text"])

        def add(offset, *, tamper=False, invalid_price=False, **overrides):
            data = json.loads(receipt["raw_text"])
            data["total"]["time"] -= offset * 60_000_000
            if invalid_price:
                data["closeTime"] -= 1_000_000
            text = json.dumps(data, ensure_ascii=False)
            raw = RawFetchResult(**{**values, "raw_text": text,
                "content_hash": "tampered" if tamper else sha256(text.encode()).hexdigest(), **overrides})
            db.add(raw)
            db.flush()
            return raw.id

        good_id = add(2)
        add(3, tamper=True)
        add(4, invalid_price=True)
        add(5, error_message="FUGLE_INDEX_SCHEMA_INVALID")
        add(6, status_code=503)
        add(7, parser_version="unrelated")
        db.commit()
        cutoff = datetime.fromisoformat(receipt["received_at"]) + timedelta(minutes=5)
        result = build_taiwan_market_minute_replay(db, trade_date=current.trade_date, as_of=cutoff)
        assert result["source_rows"]["superseded_amount"] == 1
        assert result["rejections"] == {"SUPERSEDED_AMOUNT_HASH_MISMATCH": 1,
            "SUPERSEDED_AMOUNT_CANONICAL_SUCCESSOR_MISSING": 1}
        persist_taiwan_market_minute_state(db, payload=result["payload"])
        rows = db.query(TaiwanMarketMinuteState).order_by(TaiwanMarketMinuteState.minute_at).all()
        assert len(rows) == 2
        assert rows[0].index_value is None and rows[0].cumulative_trade_value == original["total"]["tradeValue"]
        assert rows[0].lineage_complete
        assert json.loads(rows[0].component_raw_result_ids_json) == [f"raw_fetch_result:{good_id}"]
        assert rows[1].index_value == current.close_value
    finally:
        db.close()
        engine.dispose()
