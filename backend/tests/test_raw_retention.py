"""Rank-based Raw retention on an isolated SQLite WAL."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import tracemalloc

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from app.db.models import Base, FetchLog, RawFetchResult, SourceRegistry
from app.db.session import SessionLocal
from app.raw_results import retention


NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(retention, "datetime", Clock)
    engine = create_engine(f"sqlite:///{tmp_path / 'raw-retention.db'}", poolclass=NullPool)
    with engine.begin() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
        Base.metadata.create_all(connection, tables=[
            SourceRegistry.__table__, FetchLog.__table__, RawFetchResult.__table__,
        ])
        connection.execute(SourceRegistry.__table__.insert(), [
            {"id": i, "source_name": f"fixture-{i}", "source_type": "api", "category": "market_data"}
            for i in (1, 2)
        ])
    yield engine
    engine.dispose()


def _seed(engine, records):
    with engine.begin() as connection:
        connection.execute(RawFetchResult.__table__.insert(), [
            {"id": raw_id, "source_id": source, "raw_text": payload, "fetched_at": NOW - timedelta(days=days),
             "parser_version": "fixture-v1", "content_hash": f"{raw_id:064x}"}
            for raw_id, source, days, payload in records
        ])


def test_retention_preview_preserves_order_cutoff_and_exact_character_counts(engine):
    _seed(engine, [(1, 1, 5, "old"), (2, 1, 4, "臺灣\x00😀"), (3, 1, 4, "keep tied newer id"),
                   (4, 1, 1, None), (5, 2, 6, "older second source"),
                   (6, 2, 3, "at cutoff"), (7, 2, 1, "keep newest")])
    with SessionLocal(bind=engine) as db:
        result = retention.compact_raw_fetch_results(db, keep_latest_per_source=1, max_age_days=3)
        assert not db.in_transaction()
        limited = retention.compact_raw_fetch_results(db, keep_latest_per_source=1, max_age_days=3, limit=2)
    assert result["candidate_ids"] == [2, 1, 5]
    assert result["candidate_count"] == 3
    assert result["released_chars"] == len("臺灣\x00😀oldolder second source")
    assert result["compacted_count"] == 0
    assert limited["candidate_ids"] == [2, 1]


def test_preview_does_not_load_raw_orm_rows_or_reference_json(engine):
    payload = "行情" * 100_000
    _seed(engine, [(i, 1, 5, payload) for i in range(1, 81)])
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE taiwan_current_breadth_snapshot (id INTEGER, price_states_json TEXT)")
        connection.exec_driver_sql("INSERT INTO taiwan_current_breadth_snapshot VALUES (1, 'malformed reference')")
    executed = []

    def record(_connection, _cursor, sql, *_args):
        executed.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    try:
        with SessionLocal(bind=engine) as db:
            tracemalloc.start()
            try:
                result = retention.compact_raw_fetch_results(db, keep_latest_per_source=0, limit=20)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert not db.identity_map
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert result["candidate_ids"] == list(range(80, 60, -1))
    assert result["released_chars"] == 20 * len(payload)
    assert peak < 4 * 1024 * 1024  # Source rows hold ~46 MiB of UTF-8.
    assert not any("price_states_json" in sql or "json_tree" in sql for sql in executed)
    selects = [sql.split("FROM", 1)[0] for sql in executed if sql.startswith("SELECT")]
    assert len(selects) == 2
    assert "raw_text" not in selects[0]
    assert "typeof(raw_fetch_result.raw_text)" in selects[1]


def test_preview_ranks_references_and_source_replay_evidence_without_mutation(engine):
    _seed(engine, [(i, 1, 5, f"historical-{i}") for i in range(1, 4)])
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE consumer (raw_id REFERENCES raw_fetch_result(id))")
        connection.exec_driver_sql("INSERT INTO consumer VALUES (1)")
        connection.exec_driver_sql("CREATE TABLE embedded (refs TEXT)")
        connection.exec_driver_sql("INSERT INTO embedded VALUES (?)", ('["raw_fetch_result:2"]',))
    executed = []
    event.listen(engine, "before_cursor_execute", lambda _c, _cur, sql, *_a: executed.append(sql))
    with SessionLocal(bind=engine) as db:
        result = retention.compact_raw_fetch_results(db, keep_latest_per_source=0)
    assert result["dry_run"] is True
    assert result["candidate_ids"] == [3, 2, 1]
    assert result["compacted_count"] == 0
    assert not any(sql.startswith(("UPDATE", "INSERT", "DELETE", "BEGIN IMMEDIATE")) for sql in executed)
    with engine.connect() as connection:
        assert connection.scalars(select(RawFetchResult.raw_text).order_by(RawFetchResult.id)).all() == [
            "historical-1", "historical-2", "historical-3"
        ]


def test_preview_never_flushes_or_commits_borrowed_session(engine):
    _seed(engine, [(1, 1, 5, "saved")])
    with SessionLocal(bind=engine) as db:
        pending = RawFetchResult(id=2, source_id=1, fetched_at=NOW, raw_text="uncommitted")
        db.add(pending)
        result = retention.compact_raw_fetch_results(db, keep_latest_per_source=0)
        assert result["candidate_ids"] == [1]
        assert pending in db.new and db.in_transaction()
        assert not db.connection().connection.driver_connection.in_transaction
    with engine.connect() as connection:
        assert connection.scalars(select(RawFetchResult.id)).all() == [1]


def test_apply_rolls_back_when_concurrent_revision_wins(engine):
    _seed(engine, [(1, 1, 5, "old")])

    def revise(_connection, _cursor, sql, *_args):
        if sql.startswith("SELECT") and "typeof(raw_fetch_result.raw_text)" in sql:
            writer = sqlite3.connect(engine.url.database)
            try:
                writer.execute("UPDATE raw_fetch_result SET raw_text='concurrent revision' WHERE id=1")
                writer.commit()
            finally:
                writer.close()

    event.listen(engine, "before_cursor_execute", revise)
    with SessionLocal(bind=engine) as db:
        with pytest.raises(OperationalError) as conflict:
            retention.compact_raw_fetch_results(db, keep_latest_per_source=0, dry_run=False)
        assert conflict.value.orig.sqlite_errorcode == sqlite3.SQLITE_BUSY_SNAPSHOT
        assert not db.in_transaction()
    with engine.connect() as connection:
        assert connection.scalar(select(RawFetchResult.raw_text)) == "concurrent revision"


def test_apply_clears_ranked_text_across_batches_and_preserves_receipt_metadata(engine, monkeypatch):
    # The emoji starts just before the decoder chunk boundary.
    payload = "a" * 65_534 + "😀\x00行情" * 3
    _seed(engine, [(1, 1, 5, payload), (2, 1, 5, ""), (3, 1, 1, "keep")])
    monkeypatch.setattr(retention, "_FETCH_ROWS", 1)
    with SessionLocal(bind=engine) as db:
        result = retention.compact_raw_fetch_results(db, keep_latest_per_source=1, dry_run=False)
        replay = retention.compact_raw_fetch_results(db, keep_latest_per_source=1, dry_run=False)
    assert result["candidate_ids"] == [2, 1]
    assert result["candidate_count"] == result["compacted_count"] == 2
    assert result["released_chars"] == len(payload)
    assert replay["compacted_count"] == 0
    with engine.connect() as connection:
        assert connection.execute(select(
            RawFetchResult.id, RawFetchResult.raw_text, RawFetchResult.content_hash, RawFetchResult.parser_version
        ).order_by(RawFetchResult.id)).all() == [
            (raw_id, text, f"{raw_id:064x}", "fixture-v1")
            for raw_id, text in ((1, None), (2, None), (3, "keep"))
        ]


def test_apply_rolls_back_earlier_batches_when_later_update_fails(engine, monkeypatch):
    _seed(engine, [(1, 1, 5, "older"), (2, 1, 5, "old"), (3, 1, 1, "keep")])
    monkeypatch.setattr(retention, "_FETCH_ROWS", 1)
    writes = []

    def reject_second_batch(_connection, _cursor, sql, *args):
        if sql.startswith("UPDATE raw_fetch_result"):
            writes.append(sql)
            if len(writes) == 2:
                raise RuntimeError("failed second batch")

    event.listen(engine, "before_cursor_execute", reject_second_batch)
    with SessionLocal(bind=engine) as db:
        with pytest.raises(RuntimeError, match="failed second batch"):
            retention.compact_raw_fetch_results(db, keep_latest_per_source=1, dry_run=False)
    with engine.connect() as connection:
        assert connection.scalars(select(RawFetchResult.raw_text).order_by(RawFetchResult.id)).all() == [
            "older", "old", "keep"
        ]


def test_route_preserves_preview_and_explicit_apply_response(engine):
    from fastapi import FastAPI
    from app.routers.raw_results import get_db, router

    _seed(engine, [(1, 1, 5, "historical")])
    app = FastAPI()
    app.include_router(router)

    def session():
        with SessionLocal(bind=engine) as db:
            yield db

    app.dependency_overrides[get_db] = session

    async def post(query):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        await app({"type": "http", "method": "POST", "path": "/retention/compact",
                   "query_string": query, "headers": []}, receive, send)
        assert messages[0]["status"] == 200
        return json.loads(messages[1]["body"])

    preview = asyncio.run(post(b"keep_latest_per_source=0"))
    body = asyncio.run(post(b"keep_latest_per_source=0&dry_run=false"))
    assert preview["compacted_count"] == 0
    assert body["dry_run"] is False and body["compacted_count"] == 1
    assert body["candidate_count"] == 1 and body["candidate_ids"] == [1]
    assert body["released_chars"] == len("historical")
    assert set(body) == set(preview)
