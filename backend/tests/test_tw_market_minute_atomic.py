"""Isolation, duplicate replay and component eligibility at the production writer boundary."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date
import json
from threading import Barrier

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.db.models import TaiwanIntradayStockState, TaiwanMarketMinuteState
from app.market.taiwan_market_state import (
    persist_taiwan_market_minute_state,
    stage_taiwan_market_minute_state,
)
from test_taiwan_market_state import market_summary_payload


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'minutes.sqlite').as_posix()}",
        poolclass=NullPool,
        connect_args={"timeout": 30},
    )
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    TaiwanMarketMinuteState.__table__.create(engine)
    TaiwanIntradayStockState.__table__.create(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def sample(minute=5, revision=1, value=100):
    payload = market_summary_payload(
        date(2026, 11, 20), hour=10, minute=minute,
        twse_trade_value=value, tpex_trade_value=value // 2,
    )
    for venue, item in enumerate(payload["indices"]):
        for domain, component in enumerate(item["current_data_core"].values()):
            component["raw_result_id"] = f"raw_fetch_result:{revision * 10 + venue * 2 + domain}"
    return payload


def rows(db):
    return db.scalars(
        select(TaiwanMarketMinuteState).order_by(
            TaiwanMarketMinuteState.minute_at, TaiwanMarketMinuteState.market
        )
    ).all()


def test_overlapping_sessions_publish_corrected_revision_and_replay(engine):
    rendezvous = Barrier(2)

    def publish(revision):
        with Session(engine, autoflush=False) as db:
            payload = sample(revision=revision, value=revision * 100)
            rendezvous.wait(timeout=10)
            return persist_taiwan_market_minute_state(db, payload=payload)

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(publish, [1, 2]))
    assert sum(result["inserted_count"] for result in results) == 2

    with Session(engine, autoflush=False) as db:
        first = rows(db)
        assert [(r.market, r.cumulative_trade_value) for r in first] == [
            ("TPEX", 100), ("TWSE", 200),
        ]
        last_updates = [r.updated_at for r in first]
        # Simulate a lost acknowledgement. A fresh owner replays the same receipts.
    with Session(engine, autoflush=False) as db:
        persist_taiwan_market_minute_state(db, payload=sample(revision=2, value=200))
        assert [r.updated_at for r in rows(db)] == last_updates


def test_duplicate_key_and_multiple_minutes(engine):
    with Session(engine, autoflush=False) as db:
        payload = sample()
        payload["indices"].extend(deepcopy(payload["indices"]))
        persist_taiwan_market_minute_state(db, payload=payload)
        persist_taiwan_market_minute_state(db, payload=sample(minute=6, revision=2, value=110))
        assert [(r.minute_at.minute, r.market, r.cumulative_trade_value) for r in rows(db)] == [
            (5, "TPEX", 50), (5, "TWSE", 100), (6, "TPEX", 55), (6, "TWSE", 110),
        ]


def test_stock_failure_rolls_back_pending_minute_and_replay_succeeds(engine):
    with Session(engine, autoflush=False) as db:
        stage_taiwan_market_minute_state(db, payload=sample())
        db.add(TaiwanIntradayStockState(market=None))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    with Session(engine, autoflush=False) as db:
        assert rows(db) == []
        stage_taiwan_market_minute_state(db, payload=sample())
        db.commit()
    with Session(engine, autoflush=False) as db:
        assert len(rows(db)) == 2


def test_new_index_revision_preserves_missing_breadth_and_its_lineage(engine):
    with Session(engine, autoflush=False) as db:
        persist_taiwan_market_minute_state(db, payload=sample())
        quote_only = sample(revision=3)
        for item in quote_only["indices"]:
            item["close"] = 21111
            item["breadth"] = {}
            item["breadth_status"] = {"status": "missing"}
            del item["current_data_core"]["breadth"]
        persist_taiwan_market_minute_state(db, payload=quote_only)
    with Session(engine, autoflush=False) as db:
        for row in rows(db):
            assert row.index_value == 21111
            assert row.breadth_status == "ready"
            assert row.trade_value_quality_status == "ready"
            assert row.cumulative_trade_value == (100 if row.market == "TWSE" else 50)
            source_ids = set(json.loads(row.component_raw_result_ids_json))
            assert source_ids == (
                {"raw_fetch_result:30", "raw_fetch_result:11"}
                if row.market == "TWSE"
                else {"raw_fetch_result:32", "raw_fetch_result:13"}
            )


def test_misaligned_event_minute_cannot_supply_a_complete_snapshot(engine):
    payload = sample(minute=6)
    for item in payload["indices"]:
        item["current_data_core"]["index"]["as_of"] = "2026-11-20T10:05:45+08:00"
    with Session(engine, autoflush=False) as db:
        persist_taiwan_market_minute_state(db, payload=payload)
        at_six = [row for row in rows(db) if row.minute_at.minute == 6]
        assert {r.market for r in at_six} == {"TWSE", "TPEX"}
        for row in at_six:
            assert row.quote_quality_status != "ready"
            assert row.quality_status != "ready"
            assert row.cumulative_trade_value is not None


def test_busy_transaction_replays_same_acquisition_after_owner_rollback(engine):
    from sqlalchemy import event

    busy = []
    with Session(engine, autoflush=False) as holder, Session(engine, autoflush=False) as writer:
        stage_taiwan_market_minute_state(holder, payload=sample())
        # Shorten the two isolated connections' wait for this test only.
        @event.listens_for(engine, "connect")
        def test_wait(connection, record):
            connection.execute("PRAGMA busy_timeout=150")

        @event.listens_for(engine, "handle_error")
        def record_error(context):
            busy.append(context.original_exception.sqlite_errorname)

        @event.listens_for(writer, "after_rollback", once=True)
        def release_holder(session):
            holder.commit()

        result = persist_taiwan_market_minute_state(writer, payload=sample(minute=6, revision=2, value=110))
        assert busy == ["SQLITE_BUSY"]
        assert result["inserted_count"] == 2
    with Session(engine) as db:
        assert [(r.minute_at.minute, r.cumulative_trade_value) for r in rows(db)] == [
            (5, 50), (5, 100), (6, 55), (6, 110),
        ]


def test_lost_commit_ack_surfaces_original_error_and_replays_without_mutation(engine):
    from sqlalchemy import event

    with Session(engine, autoflush=False) as writer:
        @event.listens_for(writer, "after_commit", once=True)
        def lose_acknowledgement(session):
            raise ConnectionError("commit acknowledgement unavailable")

        with pytest.raises(ConnectionError, match="commit acknowledgement unavailable"):
            persist_taiwan_market_minute_state(writer, payload=sample())

    with Session(engine, autoflush=False) as reader:
        before = [(r.id, r.updated_at, r.component_sources_json) for r in rows(reader)]
        assert len(before) == 2

    with Session(engine, autoflush=False) as retry:
        result = persist_taiwan_market_minute_state(retry, payload=sample())
        assert result["unchanged_count"] == 2
        assert [(r.id, r.updated_at, r.component_sources_json) for r in rows(retry)] == before

def test_canonical_quote_owns_price_and_late_trade_date(engine):
    payload = sample()
    payload["as_of"] = "2026-11-23T09:00:00+08:00"
    for item in payload["indices"]:
        item["current_data_core"]["index"].update(close=21000, change=100, previous_close=20900,
                                                   trade_date="2026-11-20")
        item.update(close=25000, time="2026-11-23", source="daily_close")
    with Session(engine) as db:
        persist_taiwan_market_minute_state(db, payload=payload)
        assert len(rows(db)) == 2
        assert all(row.trade_date == date(2026, 11, 20) and row.index_value == 21000 for row in rows(db))


def test_quality_checks_each_venue(engine):
    from datetime import datetime
    from app.market.source_health import _market_minute_state_entry
    payload = sample()
    payload["indices"][0]["close"] = None
    with Session(engine) as db:
        persist_taiwan_market_minute_state(db, payload=payload)
        entry = _market_minute_state_entry(db, calendar_status={"phase": "regular"},
            current_time=datetime.fromisoformat("2026-11-20T10:05:50+08:00"), required=True)
        assert not entry.ok and "TWSE" in entry.reason


def test_late_correction_requalifies_following_minute(engine):
    with Session(engine) as db:
        persist_taiwan_market_minute_state(db, payload=sample(value=100))
        persist_taiwan_market_minute_state(db, payload=sample(minute=6, value=110))
        persist_taiwan_market_minute_state(db, payload=sample(revision=2, value=120))
        assert [r.trade_value_quality_status for r in rows(db) if r.minute_at.minute == 6] == [
            "invalid_value", "invalid_value"]
        persist_taiwan_market_minute_state(db, payload=sample(revision=3, value=105))
        assert all(r.trade_value_quality_status == "ready" for r in rows(db))


def test_unrelated_scope_cannot_replace_full_market_breadth(engine):
    with Session(engine) as db:
        persist_taiwan_market_minute_state(db, payload=sample())
        subset = sample(revision=3)
        for item in subset["indices"]:
            item["breadth"].update(scope="watched_subset", total_count=2, advance_count=1,
                                   decline_count=1, unchanged_count=0, decision_usable=True)
        persist_taiwan_market_minute_state(db, payload=subset)
        assert all(r.breadth_scope == "full_market" and r.total_count > 2 for r in rows(db))


def test_same_receipt_rehydrates_legacy_headline_without_second_update(engine):
    with Session(engine) as db:
        payload = sample()
        persist_taiwan_market_minute_state(db, payload=payload)
        for row in rows(db):
            row.calculation_version = "tw.market.minute_state.derived.v4"
            row.index_value = 1
        db.commit()
        corrected = persist_taiwan_market_minute_state(db, payload=payload)
        assert corrected["updated_count"] == 2
        assert all(row.index_value == 20000 for row in rows(db))
        assert persist_taiwan_market_minute_state(db, payload=payload)["unchanged_count"] == 2
