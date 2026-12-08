from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
import json
import pytest

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.models import (
    Base,
    MarketIntradayBar,
    MarketIntradayBarLineage,
    RawFetchResult,
    SourceRegistry,
    TaiwanCurrentIndexSnapshot,
)
from app.db.session import SessionLocal
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_bar_materialization_transaction import (
    TaiwanBarMaterializationTransaction,
)
from app.market.tw_bar_materializer import materialize_index_minute_candidates
from app.market.tw_bar_service import TaiwanBarService
from app.market.tw_current_market_capabilities import (
    TW_CURRENT_INDEX_CAPABILITY_ID,
    current_source_binding,
)
from app.market.tw_current_market_repository import TaiwanCurrentMarketRepository


TRADE_DATE = date(2026, 9, 1)


@pytest.mark.parametrize("legacy_source", [False, True])
def test_materialization_promotes_existing_provider_key_and_preserves_lineage(legacy_source):
    db, engine = _db()
    try:
        _event(db, provider="twse_mis", source_name="twse_mis_index_snapshot",
            event_at=datetime(2026, 9, 1, 9, 0, 20, tzinfo=TAIWAN_TZ), close=45000)
        db.commit()
        candidate = materialize_index_minute_candidates(db, index_id="TAIEX", trade_date=TRADE_DATE,
            as_of=datetime(2026, 9, 1, 9, 2, tzinfo=TAIWAN_TZ)).candidates[0]
        # Legacy writer persisted the same provider/bar without canonical identity.
        row = MarketIntradayBar(provider="twse_mis", stock_id="TAIEX", interval="1m",
            bar_time=candidate.observation.start_at, source="twse_mis_index_snapshot", close_price=1)
        if legacy_source:
            source = SourceRegistry(source_name="legacy-index-source", source_type="test", category="market_data")
            db.add(source)
            db.flush()
            row.source_id, row.canonical_market, row.venue, row.instrument_type = source.id, "TW", "TWSE", "index"
            db.add(RawFetchResult(source_id=source.id, raw_text="legacy evidence", content_hash="legacy"))
        db.add(row)
        db.commit()
        original_id = row.id
        original_raw_count = db.query(RawFetchResult).count()
        owner = TaiwanBarMaterializationTransaction(db)
        owner.persist_materialized_bars((candidate, candidate))
        assert db.query(MarketIntradayBar).count() == 1
        row = db.query(MarketIntradayBar).one()
        assert row.id == original_id and row.close_price == 45000
        assert row.source_id == candidate.source_id and row.instrument_type == "index"
        lineage = db.query(MarketIntradayBarLineage).one()
        assert lineage.bar_id == original_id and lineage.source_id == candidate.source_id
        assert json.loads(lineage.component_raw_result_ids_json) == list(candidate.component_raw_result_ids)
        assert owner.persist_materialized_bars((candidate,)).committed
        assert db.query(MarketIntradayBar).one().id == original_id
        assert db.query(RawFetchResult).count() == original_raw_count
    finally:
        db.close()
        engine.dispose()


def test_materialization_rolls_back_promoted_bar_if_later_candidate_invalid():
    db, engine = _db()
    try:
        _event(db, provider="twse_mis", source_name="twse_mis_index_snapshot",
            event_at=datetime(2026, 9, 1, 9, 0, 20, tzinfo=TAIWAN_TZ), close=45000)
        db.commit()
        candidate = materialize_index_minute_candidates(db, index_id="TAIEX", trade_date=TRADE_DATE,
            as_of=datetime(2026, 9, 1, 9, 2, tzinfo=TAIWAN_TZ)).candidates[0]
        legacy = MarketIntradayBar(provider="twse_mis", stock_id="TAIEX", interval="1m",
            bar_time=candidate.observation.start_at, source="twse_mis_index_snapshot", close_price=1)
        db.add(legacy)
        db.commit()
        invalid = replace(candidate, component_content_hashes=("mismatched",))
        with pytest.raises(ValueError, match="digest mismatch"):
            TaiwanBarMaterializationTransaction(db).persist_materialized_bars((candidate, invalid))
        row = db.query(MarketIntradayBar).one()
        assert row.close_price == 1 and row.source_id is None
        assert db.query(MarketIntradayBarLineage).count() == 0
    finally:
        db.close()
        engine.dispose()


def _db() -> tuple[Session, object]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    # Use production Session options, while binding only the isolated engine.
    return SessionLocal(bind=engine), engine


@pytest.mark.parametrize("existing_bar", [False, True])
@pytest.mark.parametrize("flush_next_bar", [False, True])
def test_same_provider_sources_reuse_pending_lineage(existing_bar, flush_next_bar):
    db, engine = _db()
    try:
        assert db.autoflush is False
        for source, close in (("fugle_http_index_quote", 45000), ("fugle_indices_stream", 45002)):
            _event(db, provider="fugle_marketdata", source_name=source,
                event_at=datetime(2026, 9, 1, 9, 0, 20, tzinfo=TAIWAN_TZ), close=close)
        if flush_next_bar:
            _event(db, provider="fugle_marketdata", source_name="fugle_indices_stream",
                event_at=datetime(2026, 9, 1, 9, 1, 20, tzinfo=TAIWAN_TZ), close=45003)
        db.commit()
        candidates = materialize_index_minute_candidates(db, index_id="TAIEX", trade_date=TRADE_DATE,
            as_of=datetime(2026, 9, 1, 9, 2, tzinfo=TAIWAN_TZ)).candidates
        assert [c.observation.lineage.source for c in candidates[:2]] == [
            "fugle_http_index_quote", "fugle_indices_stream"]
        if existing_bar:
            first = candidates[0]
            db.add(MarketIntradayBar(provider="fugle_marketdata", stock_id="TAIEX", interval="1m",
                bar_time=first.observation.start_at, source=first.observation.lineage.source,
                source_id=first.source_id, canonical_market="TW", venue="TWSE", instrument_type="index"))
            db.commit()
        raw_count = db.query(RawFetchResult).count()
        owner = TaiwanBarMaterializationTransaction(db)
        assert owner.persist_materialized_bars(candidates).committed
        assert db.query(MarketIntradayBar).count() == 1 + int(flush_next_bar)
        assert db.query(MarketIntradayBarLineage).count() == 1 + int(flush_next_bar)
        for candidate in candidates[1:]:
            bar = db.query(MarketIntradayBar).filter_by(bar_time=candidate.observation.start_at).one()
            lineage = db.query(MarketIntradayBarLineage).filter_by(bar_id=bar.id).one()
            assert bar.source_id == lineage.source_id == candidate.source_id
            assert bar.source == lineage.source == "fugle_indices_stream"
            assert bar.close_price == float(candidate.observation.close_price)
            assert json.loads(lineage.component_raw_result_ids_json) == list(candidate.component_raw_result_ids)
            assert lineage.finalization == candidate.observation.finalization.value
        assert owner.persist_materialized_bars(candidates).committed
        assert db.query(MarketIntradayBarLineage).count() == 1 + int(flush_next_bar)
        assert db.query(RawFetchResult).count() == raw_count
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("existing_bar", [False, True])
def test_duplicate_revisions_finalize_and_rollback_as_one_batch(existing_bar):
    db, engine = _db()
    try:
        _event(db, provider="fugle_marketdata", source_name="fugle_indices_stream",
            event_at=datetime(2026, 9, 1, 9, 0, 20, tzinfo=TAIWAN_TZ), close=45000)
        db.commit()
        provisional = materialize_index_minute_candidates(db, index_id="TAIEX", trade_date=TRADE_DATE,
            as_of=datetime(2026, 9, 1, 9, 0, 30, tzinfo=TAIWAN_TZ)).candidates[0]
        owner = TaiwanBarMaterializationTransaction(db)
        if existing_bar:
            owner.persist_materialized_bars((provisional,))
        _event(db, provider="fugle_marketdata", source_name="fugle_indices_stream",
            event_at=datetime(2026, 9, 1, 9, 0, 45, tzinfo=TAIWAN_TZ), close=45005)
        db.commit()
        final = materialize_index_minute_candidates(db, index_id="TAIEX", trade_date=TRADE_DATE,
            as_of=datetime(2026, 9, 1, 9, 2, tzinfo=TAIWAN_TZ)).candidates[0]
        assert provisional.observation.finalization.value == "provisional"
        assert final.observation.finalization.value == "final"
        assert len(final.component_raw_result_ids) == 2
        # A later new minute flushes pending writes before the invalid candidate.
        next_bar = replace(final, observation=final.observation.model_copy(update={
            "start_at": datetime(2026, 9, 1, 9, 1, tzinfo=TAIWAN_TZ),
            "end_at": datetime(2026, 9, 1, 9, 2, tzinfo=TAIWAN_TZ)}))
        invalid = replace(final, component_content_hashes=("mismatched",))
        with pytest.raises(ValueError, match="digest mismatch"):
            owner.persist_materialized_bars((provisional, final, final, next_bar, invalid))
        assert db.query(MarketIntradayBar).count() == int(existing_bar)
        assert db.query(MarketIntradayBarLineage).count() == int(existing_bar)
        if existing_bar:
            assert db.query(MarketIntradayBar).one().close_price == 45000
            lineage = db.query(MarketIntradayBarLineage).one()
            assert lineage.finalization == "provisional"
            assert json.loads(lineage.component_raw_result_ids_json) == list(provisional.component_raw_result_ids)
        assert owner.persist_materialized_bars((provisional, final, final)).committed
        bar = db.query(MarketIntradayBar).one()
        lineage = db.query(MarketIntradayBarLineage).one()
        assert bar.open_price == bar.low_price == 45000
        assert bar.high_price == bar.close_price == 45005
        assert lineage.bar_id == bar.id and lineage.raw_result_id is None
        assert lineage.finalization == "final"
        assert json.loads(lineage.component_raw_result_ids_json) == list(final.component_raw_result_ids)
        original_ids = bar.id, lineage.id
        assert owner.persist_materialized_bars((final, final)).committed
        assert (db.query(MarketIntradayBar).one().id, db.query(MarketIntradayBarLineage).one().id) == original_ids
        assert db.query(MarketIntradayBar).one().close_price == 45005
        assert db.query(MarketIntradayBarLineage).one().finalization == "final"
        assert json.loads(db.query(MarketIntradayBarLineage).one().component_raw_result_ids_json) == list(final.component_raw_result_ids)
        assert db.query(RawFetchResult).count() == 2
    finally:
        db.close()
        engine.dispose()


def _event(
    db: Session,
    *,
    provider: str,
    source_name: str,
    event_at: datetime,
    close: float,
    index_id: str = "TAIEX",
) -> None:
    binding = current_source_binding(
        provider=provider,
        source=source_name,
        capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
    )
    assert binding is not None
    source = db.query(SourceRegistry).filter_by(source_name=source_name).first()
    if source is None:
        source = SourceRegistry(
            source_name=source_name,
            source_type=binding.source_type,
            category="market_data",
            enabled=True,
            priority=binding.descriptor.priority,
            parser_type=binding.parser_version,
            auth_type=binding.auth_type,
            reliability_level=binding.descriptor.authority.value,
        )
        db.add(source)
        db.flush()
    raw_text = (
        json.dumps({"channel": "indices", "data": {"symbol": "IX0001"}})
        if provider == "fugle_marketdata"
        else json.dumps({"index_id": index_id, "close": close})
    )
    raw = RawFetchResult(
        source_id=source.id,
        fetched_at=event_at.astimezone(timezone.utc),
        method="STREAM" if provider == "fugle_marketdata" else "GET",
        content_hash=f"{provider}:{event_at.isoformat()}:{close}",
        raw_text=raw_text,
        parser_version=binding.parser_version,
    )
    db.add(raw)
    db.flush()
    db.add(
        TaiwanCurrentIndexSnapshot(
            source_id=source.id,
            raw_result_id=raw.id,
            provider=provider,
            source=source_name,
            authority=binding.descriptor.authority.value,
            raw_contract_version=binding.parser_version,
            index_id=index_id,
            venue="TWSE" if index_id == "TAIEX" else "TPEX",
            trade_date=event_at.astimezone(TAIWAN_TZ).date(),
            event_at=event_at,
            received_at=event_at.astimezone(timezone.utc),
            fetched_at=event_at.astimezone(timezone.utc),
            session="continuous",
            close_value=close,
            price_change=close - (45_000 if index_id == "TAIEX" else 299),
            observation_state="available",
            value_semantics="current_index_snapshot",
            finalization="provisional",
            official=False,
            provisional=True,
        )
    )


def test_index_event_read_paginates_each_source_and_preserves_late_tail() -> None:
    db, engine = _db()
    try:
        for provider, source in (
            ("fugle_marketdata", "fugle_indices_stream"),
            ("twse_mis", "twse_mis_index_snapshot"),
        ):
            for minute in (0, 1, 2, 260, 269):
                _event(
                    db,
                    provider=provider,
                    source_name=source,
                    event_at=datetime(
                        2026,
                        9,
                        1,
                        9 + minute // 60,
                        minute % 60,
                        10,
                        tzinfo=TAIWAN_TZ,
                    ),
                    close=45_000 + minute,
                )
        db.commit()

        batch = TaiwanCurrentMarketRepository(db).read_market_index_series_rows(
            index_id="TAIEX",
            trade_date=TRADE_DATE,
            max_rows=2,
        )

        assert len(batch.rows) == 10
        assert "TW_INDEX_INTRADAY_ROW_BOUND_REACHED" not in batch.limitations
        tails = {
            (row.provider, row.source): row.event_at.astimezone(TAIWAN_TZ).time()
            for row in batch.rows
            if row.event_at.astimezone(TAIWAN_TZ).hour == 13
            and row.event_at.astimezone(TAIWAN_TZ).minute == 29
        }
        assert set(tails) == {
            ("fugle_marketdata", "fugle_indices_stream"),
            ("twse_mis", "twse_mis_index_snapshot"),
        }
    finally:
        db.close()
        engine.dispose()


def test_index_materializes_candidates_then_shared_resolver_composes_timestamps() -> None:
    db, engine = _db()
    try:
        # Exchange has 09:00 and 09:02; vendor has 09:01 and 09:02. If a
        # provider-side minute-hop existed, the persisted candidates would lose
        # their independent lineage. The shared resolver composes timestamps.
        for provider, source, minutes in (
            ("twse_mis", "twse_mis_index_snapshot", (0, 2)),
            ("fugle_marketdata", "fugle_indices_stream", (1, 2)),
        ):
            for minute in minutes:
                _event(
                    db,
                    provider=provider,
                    source_name=source,
                    event_at=datetime(
                        2026, 9, 1, 9, minute, 20, tzinfo=TAIWAN_TZ
                    ),
                    close=45_000 + minute,
                )
        _event(
            db,
            provider="twse_mis",
            source_name="twse_mis_index_snapshot",
            event_at=datetime(2026, 9, 1, 13, 27, tzinfo=TAIWAN_TZ),
            close=45_270,
        )
        _event(
            db,
            provider="twse_mis",
            source_name="twse_mis_index_snapshot",
            event_at=datetime(2026, 9, 1, 13, 30, tzinfo=TAIWAN_TZ),
            close=45_300,
        )
        db.commit()
        raw_count = db.query(RawFetchResult).count()

        batch = materialize_index_minute_candidates(
            db,
            index_id="TAIEX",
            trade_date=TRADE_DATE,
            as_of=datetime(2026, 9, 1, 9, 3, tzinfo=TAIWAN_TZ),
            page_size=1,
        )
        assert len(batch.candidates) == 4
        assert all(item.observation.start_at.hour == 9 for item in batch.candidates)
        assert all(
            item.observation.start_at.minute != 30
            or item.observation.start_at.hour != 13
            for item in batch.candidates
        )
        candidate_sources = {
            (
                item.observation.lineage.provider,
                item.observation.lineage.source,
            )
            for item in batch.candidates
        }
        assert candidate_sources == {
            ("fugle_marketdata", "fugle_indices_stream"),
            ("twse_mis", "twse_mis_index_snapshot"),
        }

        persistence = TaiwanBarMaterializationTransaction(
            db
        ).persist_materialized_bars(batch.candidates)
        assert persistence.receipts_written == 0
        assert persistence.observations_written == 4
        assert db.query(RawFetchResult).count() == raw_count
        assert db.query(MarketIntradayBar).count() == 4
        assert all(
            row.raw_result_id is None
            and row.component_raw_result_ids_json
            for row in db.query(MarketIntradayBarLineage).all()
        )

        read_statements: list[str] = []

        def capture_read(
            _connection,
            _cursor,
            statement,
            _parameters,
            _context,
            _executemany,
        ) -> None:
            read_statements.append(statement)

        event.listen(engine, "before_cursor_execute", capture_read)
        outward = TaiwanBarService(db).read_bars(
            instrument_id="TAIEX",
            interval="1m",
            from_time=datetime(2026, 9, 1, 9, 0, tzinfo=TAIWAN_TZ),
            to_time=datetime(2026, 9, 1, 9, 4, tzinfo=TAIWAN_TZ),
            requested_at=datetime(2026, 9, 1, 14, 0, tzinfo=TAIWAN_TZ),
        )
        event.remove(engine, "before_cursor_execute", capture_read)

        assert [bar.start_at.minute for bar in outward.bars] == [0, 1, 2]
        assert {
            (bar.lineage.provider, bar.lineage.source) for bar in outward.bars
        } == {
            ("fugle_marketdata", "fugle_indices_stream"),
            ("twse_mis", "twse_mis_index_snapshot"),
        }
        assert outward.session_resolution[0].selected_candidate_id is None
        component_receipt_reads = [
            statement
            for statement in read_statements
            if "FROM raw_fetch_result" in statement
        ]
        assert len(component_receipt_reads) <= 1
    finally:
        db.close()
        engine.dispose()


def test_tpex_uses_same_materialization_persistence_and_bar_service() -> None:
    db, engine = _db()
    try:
        for second, close in ((5, 300.0), (45, 301.5)):
            _event(
                db,
                provider="twse_mis",
                source_name="twse_mis_index_snapshot",
                event_at=datetime(
                    2026, 9, 1, 9, 0, second, tzinfo=TAIWAN_TZ
                ),
                close=close,
                index_id="TPEX",
            )
        db.commit()

        batch = materialize_index_minute_candidates(
            db,
            index_id="TPEX",
            trade_date=TRADE_DATE,
            as_of=datetime(2026, 9, 1, 9, 1, tzinfo=TAIWAN_TZ),
            page_size=1,
        )
        TaiwanBarMaterializationTransaction(db).persist_materialized_bars(
            batch.candidates
        )
        outward = TaiwanBarService(db).read_bars(
            instrument_id="TPEX",
            interval="1m",
            from_time=datetime(2026, 9, 1, 9, 0, tzinfo=TAIWAN_TZ),
            to_time=datetime(2026, 9, 1, 9, 2, tzinfo=TAIWAN_TZ),
            requested_at=datetime(2026, 9, 1, 9, 1, tzinfo=TAIWAN_TZ),
        )

        assert outward.instrument.symbol == "TPEX"
        assert outward.instrument.venue == "TPEX"
        assert len(outward.bars) == 1
        assert float(outward.bars[0].open_price) == 300.0
        assert float(outward.bars[0].close_price) == 301.5
        assert outward.bars[0].volume_status == "not_applicable"
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize(("day", "after_release"), [(1, False), (2, False), (1, True)])
def test_index_context_keeps_provisional_periods_cache_only(monkeypatch, day, after_release):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.ai import tools as ai_tools
    from app.market import indices
    from app.market.providers.tw_index_daily_bars import TaiwanIndexDailyBarAcquisitionExecutor
    from app.market.tw_chart_service import TaiwanChartService
    from app.market.tw_index_daily_platform import refresh_taiex_official_daily_bar

    now = datetime(2026, 12, day, 16 if after_release else 11, 40, tzinfo=TAIWAN_TZ)
    finalized = date(2026, 11, 30) if day == 1 else date(2026, 12, 1)
    db, engine = _db()

    def persist_official(trade_date, close):
        published = datetime.combine(trade_date, datetime.min.time(), TAIWAN_TZ).replace(hour=16)
        acquired = refresh_taiex_official_daily_bar(
            db, trade_date=trade_date, requested_at=published,
            acquisition=TaiwanIndexDailyBarAcquisitionExecutor(
                fetcher=lambda route: SimpleNamespace(
                    text=json.dumps({"stat": "OK", "data": [
                        [f"115/{trade_date:%m/%d}", "44500", "45200", "44000", str(close)]]}),
                    status_code=200, headers={"content-type": "application/json"},
                    url="https://www.twse.com.tw/indicesReport/MI_5MINS_HIST",
                ),
                clock=lambda: published,
            ),
        )
        assert acquired.postcondition_satisfied

    try:
        persist_official(finalized, 44800)
        if after_release:
            persist_official(now.date(), 45100)
        _event(db, provider="twse_mis", source_name="twse_mis_index_snapshot",
               event_at=now.replace(hour=9, minute=0, second=15), close=45000)
        db.commit()
        batch = materialize_index_minute_candidates(
            db, index_id="TAIEX", trade_date=now.date(), as_of=now,
        )
        assert TaiwanBarMaterializationTransaction(db).persist_materialized_bars(batch.candidates).committed
        bundles, request_clocks = {}, []

        def read_chart(*, db, **kwargs):
            request_clocks.append(kwargs.get("requested_at"))
            bundle = TaiwanChartService(db).read(**kwargs)
            bundles[kwargs["interval"]] = bundle
            return bundle

        provider = Mock(side_effect=AssertionError("cache-only index reader attempted acquisition"))
        monkeypatch.setattr(ai_tools, "_now", lambda: now)
        monkeypatch.setattr(ai_tools, "_read_taiwan_chart", read_chart)
        monkeypatch.setattr(indices, "_source_contribution_quote_rows", provider)
        monkeypatch.setattr(indices, "_market_index_item_for_contribution", provider)
        monkeypatch.setattr(indices, "_CONTRIBUTION_CACHE", {})
        result = ai_tools.read_tw_index_context(db, "TAIEX", bars=20)
        assert set(result["data"]["charts"]) == {"daily", "weekly", "monthly"}
        assert request_clocks == [now] * 3
        provider.assert_not_called()
        assert bundles["1d"].bars.bars[-2].start_at.date() == finalized
        for bundle in bundles.values():
            assert bundle.bars.bars[-1].close_price == (45100 if after_release else 45000)
            assert bundle.bars.bars[-1].finalization.value == ("final" if after_release else "provisional")
        assert bundles["1mo"].bars.bar_states[-1].component_missing_trading_day_count == 0
    finally:
        db.close()
        engine.dispose()
