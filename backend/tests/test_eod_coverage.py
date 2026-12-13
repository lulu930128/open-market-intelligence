from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.market.daily_ohlcv_platform import qualify_taiwan_eod_universe

from app.db.models import (
    Base,
    MarketDailyPrice,
    MarketDatasetCoverageCheckpoint,
    RawFetchResult,
    SourceRegistry,
    StockMaster,
    USDailyPrice,
    USStockMaster,
)
from app.db.eod_checkpoint import cached_eod_coverage_projection, persist_eod_coverage
from app.pipelines.eod_coverage import compute_eod_coverage, reconcile_eod_coverage, should_enqueue_eod_reconcile
from app.market.tw_full_market_eod import taiwan_bulk_eod_refresh_window
from app.jobs import eod_coverage as eod_coverage_jobs
from app.jobs import service as job_service
from app.sources.defaults import TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME, TPEX_DAILY_QUOTES_SOURCE_NAME, TWSE_DAILY_TRADING_SOURCE_NAME
from app.observability.provider_http import (
    ProviderHttpError,
    ProviderHttpFailure,
    ProviderRequestContext,
)
from app.pipelines.parse_pipeline import _guard_market_daily_replacement
from app.parsers.twse_daily import parse_twse_daily_raw
from app.us_market.errors import USMarketDataFetchError
from app.us_market.full_market_eod import US_FULL_MARKET_EOD_LIFECYCLE


EXPECTED = date(2026, 8, 21)
STALE = date(2026, 8, 20)


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _source_and_raw(db: Session, source_name: str = TWSE_DAILY_TRADING_SOURCE_NAME) -> tuple[SourceRegistry, RawFetchResult]:
    source = SourceRegistry(
        source_name=source_name,
        reliability_level="official",
        parser_type="twse_daily",
        source_type="fixture",
        category="market_data",
        enabled=True,
    )
    db.add(source)
    db.flush()
    raw = RawFetchResult(source_id=source.id, raw_text="[]", content_hash="coverage-fixture", status_code=200,
                         parser_version=("tpex_mainboard_daily_close_quotes.v1" if source_name == TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME else "twse_stock_day_all.v2"),
                         fetched_at=datetime(2026, 8, 25, 8, tzinfo=timezone.utc))
    db.add(raw)
    db.flush()
    return source, raw


def _us_daily_row(
    db: Session,
    *,
    symbol: str,
    trade_date: date,
    close_price: float | None,
) -> USDailyPrice:
    source = (
        db.query(SourceRegistry)
        .filter(SourceRegistry.source_name == "us-eod-fixture")
        .first()
    )
    if source is None:
        source = SourceRegistry(
            source_name="us-eod-fixture",
            source_type="fixture",
            category="market_data",
            enabled=True,
        )
        db.add(source)
        db.flush()
    content_hash = f"{symbol}:{trade_date.isoformat()}".encode().hex().ljust(64, "0")[:64]
    raw = RawFetchResult(
        source_id=source.id,
        content_hash=content_hash,
        raw_text="fixture",
        fetched_at=datetime(2026, 8, 22, 5, tzinfo=timezone.utc),
        parser_version="yahoo.chart.v8",
    )
    db.add(raw)
    db.flush()
    return USDailyPrice(
        provider="yahoo_chart",
        symbol=symbol,
        trade_date=trade_date,
        open_price=close_price,
        high_price=close_price,
        low_price=close_price,
        close_price=close_price,
        source_id=source.id,
        raw_result_id=raw.id,
        authority="vendor",
        raw_contract_version="yahoo.chart.v8",
        event_at=datetime.combine(trade_date, datetime.min.time(), tzinfo=timezone.utc),
        finalization="final",
        price_basis="raw",
        volume_status="observed",
        volume_unit="shares",
        trade_volume=100,
        raw_payload_hash=content_hash,
    )


def test_tw_coverage_partitions_current_partial_stale_and_missing(db: Session) -> None:
    source, raw = _source_and_raw(db)
    db.add_all(
        [
            StockMaster(stock_id="1101", market="TWSE", instrument_type="stock"),
            StockMaster(stock_id="1102", market="TWSE", instrument_type="stock"),
            StockMaster(stock_id="5501", market="TPEX", instrument_type="stock"),
            StockMaster(stock_id="5502", market="TPEX", instrument_type="stock"),
            StockMaster(stock_id="0050", market="TWSE", instrument_type="ETF"),
        ]
    )
    db.add_all(
        [
            MarketDailyPrice(
                official=True, authority="exchange", finalization="final", release_status="released", trade_volume=100,
                source_id=source.id,
                raw_result_id=raw.id,
                stock_id="1101",
                trade_date=EXPECTED,
                close_price=50,
            open_price=50, high_price=50, low_price=50,),
            MarketDailyPrice(
                official=True, authority="exchange", finalization="final", release_status="released", trade_volume=100,
                source_id=source.id,
                raw_result_id=raw.id,
                stock_id="1102",
                trade_date=EXPECTED,
                close_price=None,
            ),
            MarketDailyPrice(
                official=True, authority="exchange", finalization="final", release_status="released", trade_volume=100,
                source_id=source.id,
                raw_result_id=raw.id,
                stock_id="5501",
                trade_date=STALE,
                close_price=20,
            open_price=20, high_price=20, low_price=20,),
        ]
    )
    db.commit()

    coverage = compute_eod_coverage(db, market="TW", expected_trade_date=EXPECTED, taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert coverage.universe_count == 4
    assert coverage.current_symbols == {"1101"}
    assert coverage.partial_symbols == {"1102"}
    assert coverage.stale_symbols == {"5501"}
    assert coverage.missing_symbols == {"5502"}
    assert coverage.status == "partial"
    detail = coverage.detail()
    assert detail["instrument_inventory_count"] == 5
    assert detail["eligible_count"] == 4
    assert detail["not_eligible_count"] == 1
    assert detail["classification_total"] == 5
    assert detail["classification_invariant_satisfied"] is True
    assert next(
        item
        for item in detail["symbol_classifications"]
        if item["symbol"] == "0050"
    ) == {
        "symbol": "0050",
        "venue": "TWSE",
        "instrument_type": "ETF",
        "classification": "not_eligible",
        "reason": "outside_active_ordinary_stock_dataset_scope",
    }
    venue_breakdown = detail["venue_breakdown"]
    assert venue_breakdown["TWSE"] == {
        "universe_count": 2,
        "current_count": 1,
        "partial_count": 1,
        "stale_count": 0,
        "missing_count": 0,
        "coverage_ratio": 0.5,
        "status": "partial",
    }
    assert venue_breakdown["TPEX"]["current_count"] == 0
    assert venue_breakdown["TPEX"]["stale_count"] == 1
    assert venue_breakdown["TPEX"]["missing_count"] == 1


def test_us_coverage_uses_official_active_non_etf_non_test_stock_universe(db: Session) -> None:
    db.add_all(
        [
            USStockMaster(symbol="A", exchange="NYSE", asset_type="stock", is_active=True),
            USStockMaster(symbol="B", exchange="NASDAQ", asset_type="stock", is_active=True),
            USStockMaster(symbol="C", exchange="NASDAQ", asset_type="stock", is_active=True),
            USStockMaster(symbol="D", exchange="NYSE", asset_type="stock", is_active=True),
            USStockMaster(symbol="ETF1", exchange="NYSE Arca", asset_type="ETF", is_active=True),
            USStockMaster(symbol="ADAMK", security_name="Adamas Trust - Senior Notes Due 2031", asset_type="stock", is_active=True),
            USStockMaster(symbol="AFGB", security_name="American Financial Group Subordinated Debentures due 2059", asset_type="stock", is_active=True),
            USStockMaster(symbol="EAI", security_name="Entergy First Mortgage Bonds, Series Due 2066", asset_type="stock", is_active=True),
            USStockMaster(symbol="VXX", security_name="iPath VIX Short-Term Futures ETN", asset_type="stock", is_active=True),
            USStockMaster(symbol="MET$E", nasdaq_symbol="MET-E", listing_source="nasdaq_trader",
                          security_name="MetLife, Inc. Depositary Shares", asset_type="stock", is_active=True),
            USStockMaster(
                symbol="TEST",
                exchange="NASDAQ",
                asset_type="stock",
                is_active=True,
                is_test_issue=True,
            ),
        ]
    )
    db.add_all(
        [
            _us_daily_row(db, symbol="A", trade_date=EXPECTED, close_price=10),
            _us_daily_row(db, symbol="B", trade_date=EXPECTED, close_price=None),
            _us_daily_row(db, symbol="C", trade_date=STALE, close_price=9),
        ]
    )
    db.commit()

    coverage = compute_eod_coverage(
        db,
        market="US",
        expected_trade_date=EXPECTED,
        us_port=US_FULL_MARKET_EOD_LIFECYCLE,
    taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert coverage.universe_count == 4
    assert coverage.current_symbols == {"A"}
    assert coverage.partial_symbols == {"B"}
    assert coverage.stale_symbols == {"C"}
    assert coverage.missing_symbols == {"D"}


def test_us_coverage_and_preloaded_pair_respect_original_receipt_cutoff(db):
    from app.market_data.candidate_repository import DailyBarCandidateQuery
    from app.market_data.contracts import InstrumentKey, InstrumentType, Market
    from app.us_market.daily_price_repository import USDailyBarRepository
    cutoff = datetime(2026, 8, 22, 5, tzinfo=timezone.utc)
    future = cutoff + timedelta(microseconds=1)
    for sym in ("CUTX", "CUTY", "CUTZ", "CUTA"):
        db.add(USStockMaster(symbol=sym, exchange="NYSE", asset_type="stock", is_active=True))

    def store(sym, day, when):
        row = _us_daily_row(db, symbol=sym, trade_date=day, close_price=110)
        db.get(RawFetchResult, row.raw_result_id).fetched_at = when
        db.add(row)

    store("CUTX", EXPECTED, future)
    store("CUTX", STALE, cutoff)
    store("CUTY", STALE, future)
    store("CUTZ", STALE, datetime(2026, 8, 20, 23, tzinfo=timezone.utc))
    store("CUTA", EXPECTED, cutoff)
    db.flush()
    coverage = US_FULL_MARKET_EOD_LIFECYCLE.compute_coverage(db, expected_trade_date=EXPECTED,
        available_at=cutoff.astimezone(timezone(timedelta(hours=8))))
    assert "CUTA" in coverage.current_symbols
    assert "CUTX" in coverage.stale_symbols
    assert {"CUTY", "CUTZ"} <= coverage.missing_symbols
    at_receipt = US_FULL_MARKET_EOD_LIFECYCLE.compute_coverage(db, expected_trade_date=EXPECTED,
        available_at=future)
    assert {"CUTX", "CUTA"} <= at_receipt.current_symbols
    assert "CUTY" in at_receipt.stale_symbols
    assert "CUTZ" in at_receipt.missing_symbols
    repo = USDailyBarRepository(db)
    repo.preload_market_pair(start_date=STALE, end_date=EXPECTED, available_at=future, member_symbols=["CUTX"])
    instrument = InstrumentKey(symbol="CUTX", market=Market.US, venue="NYSE", instrument_type=InstrumentType.STOCK)
    for start, at, expected in [(STALE, cutoff, 1), (EXPECTED, cutoff, 0), (EXPECTED, future, 1)]:
        q = DailyBarCandidateQuery(instrument=instrument, start_date=start, end_date=EXPECTED, available_at=at)
        pair = repo.load_daily_bars(q)
        assert pair == USDailyBarRepository(db).load_daily_bars(q)
        assert pair.rows_examined == expected

    from app.us_market.resolved_reads import (
        read_resolved_us_daily_bars_for_symbol, read_resolved_us_daily_bars_for_symbols,
    )
    db.add(USStockMaster(symbol="CUTETF", exchange="NYSE", asset_type="etf", is_etf=True, is_active=True))
    store("CUTETF", EXPECTED, cutoff)
    store("SPX", EXPECTED, cutoff)
    db.flush()
    symbols = ["CUTX", "CUTA", "CUTY", "CUTZ", "CUTETF", "^GSPC"]
    for at in (cutoff, future):
        params = dict(bars=2, now=at, expected_trade_date=EXPECTED)
        got = read_resolved_us_daily_bars_for_symbols(db, symbols=symbols + ["spx", "NYSE:CUTA"], **params)
        assert list(got) == symbols
        assert got == {s: read_resolved_us_daily_bars_for_symbol(db, symbol=s, **params) for s in symbols}
    with pytest.raises(ValueError, match="NOT_TRADING_SESSION"):
        read_resolved_us_daily_bars_for_symbols(db, symbols=symbols, bars=2, now=future,
                                               expected_trade_date=EXPECTED + timedelta(days=1))


def test_us_daily_batch_continues_after_first_page_without_per_symbol_queries(db):
    from sqlalchemy import event
    from app.us_market.resolved_reads import read_resolved_us_daily_bars_for_symbols
    symbols = [f"PG{i:04}" for i in range(501)]
    db.add_all(USStockMaster(symbol=s, exchange="NYSE", asset_type="stock", is_active=True) for s in symbols)
    # Supply the full requested pair so an IPO boundary check is not required.
    for day in (STALE, EXPECTED):
        db.add(_us_daily_row(db, symbol=symbols[-1], trade_date=day, close_price=110))
    db.flush()
    reads = []
    connection = db.connection()

    def record(conn, cursor, statement, *args):
        if "us_daily_price" in statement or "us_stock_master" in statement:
            reads.append(statement)

    event.listen(connection, "before_cursor_execute", record)
    try:
        got = read_resolved_us_daily_bars_for_symbols(db, symbols=symbols, bars=2,
            now=datetime(2026, 8, 22, 5, tzinfo=timezone.utc), expected_trade_date=EXPECTED)
    finally:
        event.remove(connection, "before_cursor_execute", record)
    assert list(got) == symbols
    assert got[symbols[-1]]["bars"] and not got[symbols[0]]["bars"]
    assert len(reads) == 4


def test_us_coverage_excludes_incompatible_daily_parser_lineage(db: Session) -> None:
    db.add(USStockMaster(symbol="A", exchange="NYSE", asset_type="stock", is_active=True))
    db.add(_us_daily_row(db, symbol="A", trade_date=EXPECTED, close_price=10))
    db.flush()
    db.query(RawFetchResult).filter(
        RawFetchResult.parser_version == "yahoo.chart.v8"
    ).one().parser_version = "yahoo.chart.v9"
    db.commit()

    coverage = compute_eod_coverage(
        db,
        market="US",
        expected_trade_date=EXPECTED,
        us_port=US_FULL_MARKET_EOD_LIFECYCLE,
    taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert coverage.current_symbols == set()
    assert coverage.partial_symbols == {"A"}


def test_us_coverage_rejects_rows_the_canonical_repository_would_reject(db: Session) -> None:
    db.add_all(
        [
            USStockMaster(symbol="HASH", exchange="NYSE", asset_type="stock", is_active=True),
            USStockMaster(symbol="LEGACY", exchange="NASDAQ", asset_type="stock", is_active=True),
        ]
    )
    hash_row = _us_daily_row(db, symbol="HASH", trade_date=EXPECTED, close_price=10)
    legacy_row = _us_daily_row(db, symbol="LEGACY", trade_date=EXPECTED, close_price=11)
    db.add_all((hash_row, legacy_row))
    db.flush()
    hash_row.raw_payload_hash = "mismatch".ljust(64, "x")
    legacy_row.raw_contract_version = "legacy_compat.v1"
    db.commit()

    coverage = compute_eod_coverage(
        db,
        market="US",
        expected_trade_date=EXPECTED,
        us_port=US_FULL_MARKET_EOD_LIFECYCLE,
    taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert coverage.current_symbols == set()
    assert coverage.partial_symbols == {"HASH", "LEGACY"}


def test_persisted_checkpoint_is_idempotent_and_cache_projection_is_read_only(db: Session) -> None:
    db.add(StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"))
    db.commit()
    coverage = compute_eod_coverage(db, market="TW", expected_trade_date=EXPECTED, taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    first = persist_eod_coverage(db, coverage)
    second = persist_eod_coverage(db, coverage)
    projection = cached_eod_coverage_projection(db, market="TW")

    assert first.id == second.id
    assert projection["cache_only"] is True
    assert projection["checkpoint_count"] == 1
    checkpoint = projection["checkpoints"][0]
    assert checkpoint["universe_count"] == 1
    assert checkpoint["missing_count"] == 1
    # Corporate-action proofs share the checkpoint table but have no EOD
    # universe. Even a newer complete row cannot stand in for the US close.
    db.add(MarketDatasetCoverageCheckpoint(dataset_id="us.corporate_actions.history", market="US",
        checkpoint_version="v1", scope_kind="instrument_history", scope_key="EXAMPLE",
        expected_trade_date=EXPECTED, universe_source="fixture", universe_hash="one", status="complete"))
    db.commit()
    assert cached_eod_coverage_projection(db, market="US")["checkpoints"] == []
    assert [r["market"] for r in cached_eod_coverage_projection(db)["checkpoints"]] == ["TW"]


def test_us_repair_rotates_after_cursor_and_resumes_only_unresolved_symbols(db: Session) -> None:
    db.add_all(
        [
            USStockMaster(symbol="A", exchange="NYSE", asset_type="stock", is_active=True),
            USStockMaster(symbol="B", exchange="NYSE", asset_type="stock", is_active=True),
            USStockMaster(symbol="C", exchange="NYSE", asset_type="stock", is_active=True),
        ]
    )
    db.add(_us_daily_row(db, symbol="A", trade_date=EXPECTED, close_price=10))
    db.commit()
    initial = compute_eod_coverage(
        db,
        market="US",
        expected_trade_date=EXPECTED,
        us_port=US_FULL_MARKET_EOD_LIFECYCLE,
    taiwan_daily_qualifier=qualify_taiwan_eod_universe)
    row = persist_eod_coverage(db, initial)
    row.cursor_symbol = "B"
    db.commit()
    calls: list[str] = []

    def fake_refresh(db: Session, *, symbol: str, **_kwargs):
        calls.append(symbol)
        db.add(
            _us_daily_row(
                db,
                symbol=symbol,
                trade_date=EXPECTED,
                close_price=20,
            )
        )
        db.commit()
        return {"status": "success", "fetched_count": 1, "inserted_count": 1, "updated_count": 0}

    with patch.object(
        US_FULL_MARKET_EOD_LIFECYCLE,
        "refresh_symbol",
        side_effect=fake_refresh,
    ):
        first = reconcile_eod_coverage(
            db,
            market="US",
            expected_trade_date=EXPECTED,
            max_symbols=1,
            max_runtime_seconds=30,
            sleep_seconds=0,
            us_port=US_FULL_MARKET_EOD_LIFECYCLE,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)
        second = reconcile_eod_coverage(
            db,
            market="US",
            expected_trade_date=EXPECTED,
            max_symbols=1,
            max_runtime_seconds=30,
            sleep_seconds=0,
            us_port=US_FULL_MARKET_EOD_LIFECYCLE,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert calls == ["C", "B"]
    assert first["postcondition_met"] is False
    assert first["checkpoint"]["current_count"] == 2
    assert first["continuation_required"] is True
    assert second["status"] == "completed"
    assert second["postcondition_met"] is True
    assert second["checkpoint"]["current_count"] == 3
    assert second["continuation_required"] is False


def test_partial_coverage_job_fails_terminal_status_but_preserves_partial_result() -> None:
    partial_result = {
        "status": "partial",
        "postcondition_met": False,
        "market": "TW",
        "universe_count": 1973,
        "current_count": 861,
        "partial_count": 19,
        "stale_count": 1091,
        "missing_count": 2,
    }
    captured: list[job_service.JobExecutionError] = []

    def execute(_job_id, worker):
        try:
            worker(object(), Mock())
        except job_service.JobExecutionError as exc:
            captured.append(exc)

    with (
        patch.object(
            eod_coverage_jobs,
            "reconcile_eod_coverage",
            return_value=partial_result,
        ) as reconcile_mock,
        patch.object(
            eod_coverage_jobs.job_service,
            "run_tracked_job",
            side_effect=execute,
        ),
    ):
        eod_coverage_jobs.run_eod_coverage_reconcile_job(
            1,
            "TW",
            True,
            EXPECTED,
            250,
            600,
            0,
            5,
            1800,
        )

    assert len(captured) == 1
    assert (
        reconcile_mock.call_args.kwargs["taiwan_venue_refresher"]
        is eod_coverage_jobs.refresh_taiwan_official_daily_venue
    )
    assert captured[0].result == partial_result
    assert "current=861/1973" in str(captured[0])


def test_daily_parser_guard_refuses_large_same_date_regression_before_delete(db: Session) -> None:
    source, raw = _source_and_raw(db)
    db.add_all(
        [
            MarketDailyPrice(
                source_id=source.id,
                raw_result_id=raw.id,
                stock_id=f"{index:04d}",
                trade_date=EXPECTED,
                close_price=10,
            open_price=10, high_price=10, low_price=10,)
            for index in range(100)
        ]
    )
    db.commit()

    with pytest.raises(ValueError, match="Refusing destructive market daily replacement"):
        _guard_market_daily_replacement(
            db,
            source_id=source.id,
            parsed_rows=[
                {"stock_id": f"{index:04d}", "trade_date": EXPECTED}
                for index in range(20)
            ],
        )

    assert db.query(MarketDailyPrice).count() == 100


def test_us_rate_limit_stops_shard_and_persists_retry_boundary(db: Session) -> None:
    db.add_all(
        [
            USStockMaster(symbol="A", exchange="NYSE", asset_type="stock", is_active=True),
            USStockMaster(symbol="B", exchange="NYSE", asset_type="stock", is_active=True),
        ]
    )
    db.commit()
    failure = ProviderHttpFailure(
        context=ProviderRequestContext(
            market="us",
            provider="yahoo_chart",
            resource="daily_price",
            target="A",
        ),
        status="rate_limited",
        source_url="https://query1.finance.yahoo.com/v8/finance/chart/A",
        http_status_code=429,
        rate_limited=True,
        retry_after_seconds=120,
        error_message="HTTP 429",
    )

    def fail_refresh(_db: Session, **_kwargs):
        provider_error = ProviderHttpError("HTTP 429", failure=failure)
        raise USMarketDataFetchError("HTTP 429") from provider_error

    with patch.object(
        US_FULL_MARKET_EOD_LIFECYCLE,
        "refresh_symbol",
        side_effect=fail_refresh,
    ) as refresh:
        result = reconcile_eod_coverage(
            db,
            market="US",
            expected_trade_date=EXPECTED,
            max_symbols=2,
            max_runtime_seconds=30,
            sleep_seconds=0,
            error_backoff_seconds=300,
            us_port=US_FULL_MARKET_EOD_LIFECYCLE,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert refresh.call_count == 1
    assert result["status"] == "partial"
    assert result["checkpoint"]["repair_status"] == "rate_limited"
    assert result["checkpoint"]["next_retry_at"] is not None
    assert result["checkpoint"]["failed_count"] == 1


def test_taiwan_bulk_window_allows_released_previous_session_catchup() -> None:
    eligible, retry_at, reason = taiwan_bulk_eod_refresh_window(
        expected_trade_date=date(2026, 8, 20),
        now=datetime(2026, 8, 21, 2, 0, tzinfo=timezone.utc),
    )
    assert eligible is True
    assert retry_at is None
    assert reason == "released_historical_session"

    eligible, retry_at, reason = taiwan_bulk_eod_refresh_window(
        expected_trade_date=date(2026, 8, 27),
        now=datetime(2026, 8, 27, 16, 13, tzinfo=timezone.utc),
    )
    assert eligible is True
    assert retry_at is None
    assert reason == "released_historical_session"

    eligible, retry_at, reason = taiwan_bulk_eod_refresh_window(
        expected_trade_date=date(2026, 8, 27),
        now=datetime(2026, 8, 28, 7, 15, tzinfo=timezone.utc),
    )
    assert eligible is True
    assert retry_at is None
    assert reason == "released_historical_session"


def test_taiwan_bulk_window_keeps_same_day_release_guard_and_rejects_future_date() -> None:
    eligible, retry_at, reason = taiwan_bulk_eod_refresh_window(
        expected_trade_date=date(2026, 8, 21),
        now=datetime(2026, 8, 21, 2, 0, tzinfo=timezone.utc),
    )
    assert eligible is False
    assert retry_at == datetime(2026, 8, 21, 7, 15, tzinfo=timezone.utc)
    assert reason == "current_trading_session_not_finalized"

    eligible, retry_at, reason = taiwan_bulk_eod_refresh_window(
        expected_trade_date=date(2026, 8, 24),
        now=datetime(2026, 8, 21, 2, 0, tzinfo=timezone.utc),
    )
    assert eligible is False
    assert retry_at is None
    assert reason == "requested_date_is_not_released"


def test_taiwan_bulk_window_allows_closed_day_latest_session() -> None:

    eligible, retry_at, reason = taiwan_bulk_eod_refresh_window(
        expected_trade_date=date(2026, 8, 21),
        now=datetime(2026, 8, 22, 4, 0, tzinfo=timezone.utc),
    )
    assert eligible is True
    assert retry_at is None
    assert reason == "closed_day_latest_bulk_snapshot"


def test_release_guard_retry_is_rechecked_without_bypassing_provider_backoff(
    db: Session,
) -> None:
    source, raw = _source_and_raw(db)
    db.add(StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"))
    db.add(
        MarketDailyPrice(
            source_id=source.id,
            raw_result_id=raw.id,
            stock_id="2330",
            trade_date=date(2026, 8, 26),
            close_price=100,
        open_price=100, high_price=100, low_price=100,)
    )
    db.commit()
    expected = date(2026, 8, 27)
    now = datetime(2026, 8, 27, 16, 13, tzinfo=timezone.utc)
    row = persist_eod_coverage(
        db,
        compute_eod_coverage(db, market="TW", expected_trade_date=expected, taiwan_daily_qualifier=qualify_taiwan_eod_universe),
    )
    row.repair_status = "deferred"
    row.next_retry_at = now + timedelta(hours=15)
    row.detail_json = json.dumps(
        {
            "repair": {
                "phase": "release_guard",
                "reason": "current_trading_session_not_finalized",
            }
        }
    )
    db.commit()

    assert should_enqueue_eod_reconcile(
        db,
        market="TW",
        expected_trade_date=expected,
        now=now,
    taiwan_daily_qualifier=qualify_taiwan_eod_universe) is True

    row.repair_status = "rate_limited"
    row.detail_json = json.dumps({"repair": {"phase": "provider_refresh"}})
    db.commit()

    assert should_enqueue_eod_reconcile(
        db,
        market="TW",
        expected_trade_date=expected,
        now=now,
    taiwan_daily_qualifier=qualify_taiwan_eod_universe) is False


def test_reconcile_bypasses_expired_release_semantics_but_keeps_pinned_date(
    db: Session,
) -> None:
    source, raw = _source_and_raw(db)
    db.add(StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"))
    db.add(
        MarketDailyPrice(
            source_id=source.id,
            raw_result_id=raw.id,
            stock_id="2330",
            trade_date=date(2026, 8, 26),
            close_price=100,
        open_price=100, high_price=100, low_price=100,)
    )
    db.commit()
    expected = date(2026, 8, 27)
    now = datetime(2026, 8, 27, 16, 13, tzinfo=timezone.utc)
    row = persist_eod_coverage(
        db,
        compute_eod_coverage(db, market="TW", expected_trade_date=expected, taiwan_daily_qualifier=qualify_taiwan_eod_universe),
    )
    row.repair_status = "deferred"
    row.next_retry_at = now + timedelta(hours=15)
    row.detail_json = json.dumps(
        {"repair": {"phase": "release_guard"}}
    )
    db.commit()

    repair_result = {
        "status": "partial",
        "postcondition_met": False,
        "market": "TW",
        "expected_trade_date": expected,
    }
    with (
        patch("app.pipelines.eod_coverage.utc_now", return_value=now),
        patch(
            "app.pipelines.eod_coverage._repair_tw_eod",
            return_value=repair_result,
        ) as repair,
    ):
        result = reconcile_eod_coverage(
            db,
            market="TW",
            expected_trade_date=expected,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert result == repair_result
    assert repair.call_args.kwargs["computation"].expected_trade_date == expected


def test_twse_parser_uses_expected_trade_date_for_dateless_weekend_payload(db: Session) -> None:
    source, _raw = _source_and_raw(db)
    raw = RawFetchResult(
        source_id=source.id,
        fetched_at=datetime(2026, 8, 22, 4, 0, tzinfo=timezone.utc),
        raw_text='[{"Code":"2330","Name":"TSMC","ClosingPrice":"100"}]',
    )
    db.add(raw)
    db.flush()

    rows, skipped = parse_twse_daily_raw(
        raw,
        fallback_trade_date=date(2026, 8, 21),
    )

    assert skipped == 0
    assert rows[0]["trade_date"] == date(2026, 8, 21)


def test_tw_healthy_lifecycle_performs_zero_provider_calls(db: Session) -> None:
    source, raw = _source_and_raw(db)
    tpex_source, tpex_raw = _source_and_raw(db, TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME)
    db.add_all(
        [
            StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"),
            StockMaster(stock_id="6488", market="TPEX", instrument_type="stock"),
            MarketDailyPrice(
                official=True, authority="exchange", finalization="final", release_status="released", trade_volume=100,
                source_id=source.id,
                raw_result_id=raw.id,
                stock_id="2330",
                trade_date=EXPECTED,
                close_price=100,
            open_price=100, high_price=100, low_price=100,),
            MarketDailyPrice(
                official=True, authority="exchange", finalization="final", release_status="released", trade_volume=100,
                source_id=tpex_source.id,
                raw_result_id=tpex_raw.id,
                stock_id="6488",
                trade_date=EXPECTED,
                close_price=200,
            open_price=200, high_price=200, low_price=200,),
        ]
    )
    db.commit()
    _seed_published(db, EXPECTED, "TWSE")
    _seed_published(db, EXPECTED, "TPEX")

    with patch("app.pipelines.eod_coverage.refresh_source") as refresh:
        result = reconcile_eod_coverage(
            db,
            market="TW",
            expected_trade_date=EXPECTED,
            repair=True,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    refresh.assert_not_called()
    assert result["status"] == "completed"
    assert result["attempted_count"] == 0
    assert result["dataset_health"]["status"] == "healthy"
    assert (
        result["dataset_lifecycle"]["refresh_operation"]
        == "tw.reconcile_full_market_eod"
    )
    assert (
        result["checkpoint"]["detail"]["dataset_lifecycle"]["health"]["status"]
        == "healthy"
    )


def test_tw_lifecycle_repairs_only_unresolved_venue_then_rereads_coverage(
    db: Session,
) -> None:
    source, raw = _source_and_raw(db)
    tpex_source = SourceRegistry(
        source_name=TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME,
        reliability_level="official",
        parser_type="tpex_daily_quotes",
        source_type="api",
        category="market_data",
        endpoint_url="https://example.test/tpex",
        enabled=True,
    )
    db.add(tpex_source)
    db.flush()
    db.add_all(
        [
            StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"),
            StockMaster(stock_id="6488", market="TPEX", instrument_type="stock"),
            MarketDailyPrice(
                official=True, authority="exchange", finalization="final", release_status="released", trade_volume=100,
                source_id=source.id,
                raw_result_id=raw.id,
                stock_id="2330",
                trade_date=EXPECTED,
                close_price=100,
            open_price=100, high_price=100, low_price=100,),
        ]
    )
    db.commit()
    _seed_published(db, EXPECTED, "TWSE")
    _seed_published(db, EXPECTED, "TPEX")
    calls: list[int] = []

    def fake_refresh(*, db: Session, source_id: int, trade_date: date):
        calls.append(source_id)
        receipt = RawFetchResult(
            source_id=source_id,
            fetched_at=datetime(2026, 8, 25, tzinfo=timezone.utc),
            raw_text="[]",
            content_hash="tpex-lifecycle-fixture", status_code=200, parser_version="tpex_mainboard_daily_close_quotes.v1",
        )
        db.add(receipt)
        db.flush()
        db.add(
            MarketDailyPrice(
                official=True, authority="exchange", finalization="final", release_status="released", trade_volume=100,
                source_id=source_id,
                raw_result_id=receipt.id,
                stock_id="6488",
                trade_date=trade_date,
                close_price=200,
            open_price=200, high_price=200, low_price=200,)
        )
        db.commit()
        return {
            "fetch_status": "success",
            "parse_status": "success",
            "parsed_count": 1,
            "data_quality_status": "valid",
            "error_message": None,
        }

    with (
        patch(
            "app.pipelines.eod_coverage.taiwan_bulk_eod_refresh_window",
            return_value=(True, None, "test_completed_session"),
        ),
        patch(
            "app.pipelines.eod_coverage.refresh_source",
            side_effect=fake_refresh,
        ),
    ):
        result = reconcile_eod_coverage(
            db,
            market="TW",
            expected_trade_date=EXPECTED,
            repair=True,
            max_symbols=500,
            max_runtime_seconds=1800,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert calls == [tpex_source.id]
    assert result["status"] == "completed"
    assert result["attempted_count"] == 1
    assert result["checkpoint"]["current_count"] == 2
    assert result["dataset_health"]["status"] == "healthy"
    from app.market_data.eod_coverage import eod_reconcile_bounds
    assert result["dataset_lifecycle"]["refresh_bounds"]["max_calls"] == eod_reconcile_bounds("TW").max_calls


def test_tw_transport_success_with_previous_date_payload_is_not_repair_success(
    db: Session,
) -> None:
    source, raw = _source_and_raw(db)
    tpex_source = SourceRegistry(
        source_name=TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME,
        source_type="api",
        category="market_data",
        endpoint_url="https://example.test/tpex",
        enabled=True,
    )
    db.add(tpex_source)
    db.flush()
    db.add_all(
        [
            StockMaster(stock_id="6488", market="TPEX", instrument_type="stock"),
            MarketDailyPrice(
                source_id=source.id,
                raw_result_id=raw.id,
                stock_id="6488",
                trade_date=STALE,
                close_price=200,
            open_price=200, high_price=200, low_price=200,),
        ]
    )
    db.commit()

    with (
        patch(
            "app.pipelines.eod_coverage.taiwan_bulk_eod_refresh_window",
            return_value=(True, None, "test_completed_session"),
        ),
        patch(
            "app.pipelines.eod_coverage.refresh_source",
            return_value={
                "fetch_status": "success",
                "parse_status": "success",
                "parsed_count": 1,
                "data_quality_status": "valid",
                "raw_result_id": 99,
                "fetched_at": datetime(2026, 8, 21, 8, 0, tzinfo=timezone.utc),
                "is_duplicate": True,
                "replaced_trade_dates": [STALE],
                "error_message": None,
            },
        ),
    ):
        result = reconcile_eod_coverage(
            db,
            market="TW",
            expected_trade_date=EXPECTED,
            repair=True,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)

    assert result["status"] == "partial"
    assert result["postcondition_met"] is False
    assert result["success_count"] == 0
    assert result["transport_success_count"] == 1
    assert result["unchanged_count"] == 1
    assert result["checkpoint"]["succeeded_count"] == 0
    assert result["checkpoint"]["last_success_at"] is None
    provider_result = result["checkpoint"]["detail"]["repair"][
        "provider_results"
    ][0]
    assert provider_result["dataset_status"] == "stale_payload"
    assert provider_result["expected_trade_date_observed"] is False
    assert provider_result["dataset_advanced"] is False
    assert provider_result["coverage_before"] == provider_result["coverage_after"]


def test_scheduler_decision_recomputes_persisted_coverage_instead_of_trusting_checkpoint(
    db: Session,
) -> None:
    source, raw = _source_and_raw(db)
    db.add(StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"))
    row = MarketDailyPrice(
        source_id=source.id,
        raw_result_id=raw.id,
        stock_id="2330",
        trade_date=EXPECTED,
        close_price=100,
    open_price=100, high_price=100, low_price=100,)
    db.add(row)
    db.commit()
    persist_eod_coverage(
        db,
        compute_eod_coverage(db, market="TW", expected_trade_date=EXPECTED, taiwan_daily_qualifier=qualify_taiwan_eod_universe),
    )
    row.trade_date = STALE
    db.commit()

    with patch(
        "app.pipelines.eod_coverage.expected_eod_trade_date",
        return_value=EXPECTED,
    ):
        assert should_enqueue_eod_reconcile(db, market="TW", taiwan_daily_qualifier=qualify_taiwan_eod_universe) is True


def test_daily_healthy_missing_published_repairs_only_highlight(db, monkeypatch):
    from app.db.models import TaiwanPublishedBreadthSnapshot
    from app.market.daily_ohlcv_platform import refresh_taiwan_official_daily_venue
    from app.market.daily_ohlcv_acquisition import TaiwanOfficialDailyAcquisitionExecutor
    from app.market.providers.tw_official_daily import TPEX_DAILY_RESOURCE_ID, TPEX_HIGHLIGHT_RESOURCE_ID
    from test_tpex_published_breadth import acquire, DAY, NOW, RAW, FakeResponse

    db.add(StockMaster(stock_id="6488", market="TPEX", instrument_type="stock", is_active=True))
    db.commit()
    acquire(db)
    db.query(TaiwanPublishedBreadthSnapshot).delete()
    db.commit()
    before = db.query(MarketDailyPrice).one().raw_result_id
    daily = Mock(side_effect=AssertionError("qualified daily must not be refreshed"))
    highlight = Mock(return_value=FakeResponse(text=RAW.decode("utf-8")))
    executor = TaiwanOfficialDailyAcquisitionExecutor(fetchers={
        TPEX_DAILY_RESOURCE_ID: daily, TPEX_HIGHLIGHT_RESOURCE_ID: highlight}, clock=lambda: NOW)
    def refresh(**kwargs):
        return refresh_taiwan_official_daily_venue(**kwargs, acquisition=executor, requested_at=NOW)
    monkeypatch.setattr("app.pipelines.eod_coverage.utc_now", lambda: NOW)
    monkeypatch.setattr("app.pipelines.eod_coverage.taiwan_bulk_eod_refresh_window", lambda **_: (True, None, "test"))
    result = reconcile_eod_coverage(db, market="TW", expected_trade_date=DAY,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe, taiwan_venue_refresher=refresh)
    assert result["postcondition_met"] is True
    assert highlight.call_count == 1
    daily.assert_not_called()
    assert db.query(MarketDailyPrice).one().raw_result_id == before
    assert db.query(TaiwanPublishedBreadthSnapshot).count() == 1
    assert reconcile_eod_coverage(db, market="TW", expected_trade_date=DAY,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe, taiwan_venue_refresher=refresh)["attempted_count"] == 0
    assert highlight.call_count == 1


def _seed_published(db, day, venue):
    from app.market.daily_ohlcv_acquisition import TaiwanOfficialDailyAcquisitionExecutor
    from app.market.daily_ohlcv_platform import refresh_taiwan_official_daily_venue
    from app.market.providers.tw_official_daily import TWSE_RWD_DAILY_RESOURCE_ID, TPEX_HIGHLIGHT_RESOURCE_ID
    from test_tpex_published_breadth import RAW, FakeResponse
    from test_tw_published_breadth import payload
    raw = payload() if venue == "TWSE" else json.loads(RAW)
    raw["date"] = day.strftime("%Y%m%d")
    if venue == "TPEX":
        raw["tables"][0]["date"] = f"{day.year - 1911:03d}/{day:%m/%d}"
    now = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    resource = TWSE_RWD_DAILY_RESOURCE_ID if venue == "TWSE" else TPEX_HIGHLIGHT_RESOURCE_ID
    executor = TaiwanOfficialDailyAcquisitionExecutor(fetchers={resource: lambda _: FakeResponse(text=json.dumps(raw))},
        clock=lambda: now, monotonic=lambda: 0.0)
    return refresh_taiwan_official_daily_venue(db, venue=venue, trade_date=day,
        requested_at=now, acquisition=executor, refresh_daily=False)


@pytest.mark.parametrize("failure", ["http", "parser", "source", "receipt_date"])
def test_published_failure_preserves_daily_and_backs_off_same_job(db, monkeypatch, failure):
    from app.db.models import TaiwanPublishedBreadthSnapshot
    from app.market.daily_ohlcv_platform import refresh_taiwan_official_daily_venue
    from app.market.daily_ohlcv_acquisition import TaiwanOfficialDailyAcquisitionExecutor
    from app.market.providers.tw_official_daily import TPEX_DAILY_RESOURCE_ID, TPEX_HIGHLIGHT_RESOURCE_ID
    from test_tpex_published_breadth import acquire, DAY, NOW, RAW, FakeResponse

    db.add(StockMaster(stock_id="6488", market="TPEX", instrument_type="stock", is_active=True))
    db.commit()
    acquire(db, highlight=FakeResponse(text="failed", status_code=503))
    before = db.query(MarketDailyPrice).one().raw_result_id
    bad_response = FakeResponse(text="invalid" if failure == "parser" else RAW.decode("utf-8"),
                                status_code=503 if failure == "http" else 200)
    fetch = Mock(return_value=bad_response)
    denied = Mock(side_effect=AssertionError("no daily refresh"))
    executor = TaiwanOfficialDailyAcquisitionExecutor(fetchers={
        TPEX_DAILY_RESOURCE_ID: denied, TPEX_HIGHLIGHT_RESOURCE_ID: fetch}, clock=lambda: NOW)
    def refresh(**kwargs):
        result = refresh_taiwan_official_daily_venue(**kwargs, requested_at=NOW, acquisition=executor)
        if failure in {"source", "receipt_date"}:
            snapshot = db.query(TaiwanPublishedBreadthSnapshot).one()
            raw = db.get(RawFetchResult, snapshot.raw_result_id)
            if failure == "source":
                raw.source_id = db.query(MarketDailyPrice).one().source_id
            else:
                raw.fetched_at = datetime(2026, 10, 22, 5, 0)
            db.commit()
        return result
    monkeypatch.setattr("app.pipelines.eod_coverage.utc_now", lambda: NOW)
    monkeypatch.setattr("app.pipelines.eod_coverage.taiwan_bulk_eod_refresh_window", lambda **_: (True, None, "test"))
    monkeypatch.setattr(eod_coverage_jobs, "refresh_taiwan_official_daily_venue", refresh)
    checkpoint = persist_eod_coverage(db, compute_eod_coverage(db, market="TW", expected_trade_date=DAY,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe))
    assert checkpoint.status == "healthy"
    assert should_enqueue_eod_reconcile(db, market="TW", expected_trade_date=DAY, now=NOW,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)
    def tracked(_job_id, worker):
        return worker(db, lambda *_: None)
    monkeypatch.setattr(job_service, "run_tracked_job", tracked)
    with pytest.raises(job_service.JobExecutionError) as error:
        eod_coverage_jobs.run_eod_coverage_reconcile_job(123, "TW", True, DAY, 2, 120, 0, 5, 60)
    result = error.value.result
    assert result["postcondition_met"] is False
    assert result["checkpoint"]["status"] == "healthy"
    assert result["published_breadth"] == {"TPEX": False}
    assert db.query(MarketDailyPrice).one().raw_result_id == before
    assert fetch.call_count == 1
    denied.assert_not_called()
    assert not should_enqueue_eod_reconcile(db, market="TW", expected_trade_date=DAY, now=NOW,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)
    again = reconcile_eod_coverage(db, market="TW", expected_trade_date=DAY,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe, taiwan_venue_refresher=refresh)
    assert again["attempted_count"] == 0 and not again["postcondition_met"]
    assert fetch.call_count == 1
    assert should_enqueue_eod_reconcile(db, market="TW", expected_trade_date=DAY, now=NOW + timedelta(seconds=61),
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)


def test_existing_job_two_call_budget_defers_only_missing_companion(db, monkeypatch):
    from app.market.daily_ohlcv_platform import refresh_taiwan_official_daily_venue
    from app.market.daily_ohlcv_acquisition import TaiwanOfficialDailyAcquisitionExecutor
    from app.market.providers.tw_official_daily import TPEX_DAILY_RESOURCE_ID, TPEX_DAILY_CLOSE_RESOURCE_ID, TPEX_HIGHLIGHT_RESOURCE_ID, TWSE_RWD_DAILY_RESOURCE_ID
    from test_tpex_published_breadth import DAY, NOW, RAW, FakeResponse, _fixture
    from test_tw_published_breadth import payload
    db.add_all([StockMaster(stock_id="3711", market="TWSE", instrument_type="stock", is_active=True),
                StockMaster(stock_id="6488", market="TPEX", instrument_type="stock", is_active=True)])
    db.commit()
    twse = payload(); twse["date"] = DAY.strftime("%Y%m%d")
    tpex = _fixture("tpex_mainboard_quotes_excerpt_20260825.json")["payload"]
    tpex["date"] = DAY.strftime("%Y%m%d")
    fetchers = {resource: Mock(return_value=FakeResponse(text=json.dumps(raw))) for resource, raw in [
        (TWSE_RWD_DAILY_RESOURCE_ID, twse), (TPEX_DAILY_RESOURCE_ID, tpex), (TPEX_DAILY_CLOSE_RESOURCE_ID, tpex), (TPEX_HIGHLIGHT_RESOURCE_ID, json.loads(RAW))]}
    executor = TaiwanOfficialDailyAcquisitionExecutor(fetchers=fetchers, clock=lambda: NOW, monotonic=lambda: 0.0)
    def refresh(**kwargs):
        return refresh_taiwan_official_daily_venue(**kwargs, requested_at=NOW, acquisition=executor)
    monkeypatch.setattr("app.pipelines.eod_coverage.utc_now", lambda: NOW)
    monkeypatch.setattr("app.pipelines.eod_coverage.taiwan_bulk_eod_refresh_window", lambda **_: (True, None, "test"))
    result = reconcile_eod_coverage(db, market="TW", max_symbols=2, expected_trade_date=DAY,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe, taiwan_venue_refresher=refresh, error_backoff_seconds=60)
    assert result["external_call_budget_used"] == 2
    assert result["checkpoint"]["current_count"] == 1
    assert result["missing_published_venues"] == ["TPEX"]
    assert not result["postcondition_met"]
    assert fetchers[TPEX_HIGHLIGHT_RESOURCE_ID].call_count == 0
    monkeypatch.setattr("app.pipelines.eod_coverage.utc_now", lambda: NOW + timedelta(seconds=61))
    result = reconcile_eod_coverage(db, market="TW", max_symbols=2, expected_trade_date=DAY,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe, taiwan_venue_refresher=refresh)
    assert result["postcondition_met"]
    assert result["external_call_budget_used"] == 2
    assert all(fetch.call_count == 1 for fetch in fetchers.values())
    assert not should_enqueue_eod_reconcile(db, market="TW", expected_trade_date=DAY, now=NOW + timedelta(seconds=61),
        taiwan_daily_qualifier=qualify_taiwan_eod_universe)


@pytest.mark.parametrize("duration,expected_timeouts", [(7, [10, 3]), (10, [10]), (15, [10])])
def test_tw_job_remaining_runtime_controls_next_venue(db, monkeypatch, duration, expected_timeouts):
    db.add_all([StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"),
                StockMaster(stock_id="6488", market="TPEX", instrument_type="stock")])
    db.commit()
    tick = [0.0]
    received = []
    def refresh(**kwargs):
        received.append(kwargs)
        tick[0] += duration
        return {"external_call_count": 1, "fetch_status": "error", "parse_status": "error"}
    monkeypatch.setattr("app.pipelines.eod_coverage.monotonic", lambda: tick[0])
    monkeypatch.setattr("app.pipelines.eod_coverage.taiwan_bulk_eod_refresh_window", lambda **_: (True, None, "test"))
    result = reconcile_eod_coverage(db, market="TW", max_symbols=2, expected_trade_date=EXPECTED, max_runtime_seconds=10,
        taiwan_daily_qualifier=qualify_taiwan_eod_universe, taiwan_venue_refresher=refresh)
    assert [item["timeout_seconds"] for item in received] == expected_timeouts
    assert [item["max_external_calls"] for item in received] == [1, 1][:len(expected_timeouts)]
    assert result["external_call_budget_used"] == len(expected_timeouts) and not result["postcondition_met"]


def test_tw_call_budget_reserves_each_venue_before_fallback_and_rotates(db, monkeypatch):
    db.add_all([StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"),
                StockMaster(stock_id="6488", market="TPEX", instrument_type="stock")])
    db.commit()
    now = [datetime(2026, 8, 21, 10, tzinfo=timezone.utc)]
    venues = []
    def refresh(**kwargs):
        venues.append(kwargs["venue"])
        assert kwargs["max_external_calls"] == 1
        return {"external_call_count": 1, "fetch_status": "error", "parse_status": "error"}
    monkeypatch.setattr("app.pipelines.eod_coverage.utc_now", lambda: now[0])
    monkeypatch.setattr("app.pipelines.eod_coverage.taiwan_bulk_eod_refresh_window", lambda **_: (True, None, "test"))
    for _ in range(2):
        result = reconcile_eod_coverage(db, market="TW", max_symbols=2, expected_trade_date=EXPECTED,
            taiwan_daily_qualifier=qualify_taiwan_eod_universe, taiwan_venue_refresher=refresh, error_backoff_seconds=60,
            priority_symbols=lambda: ("2330",))
        assert result["external_call_budget_used"] == 2
        assert result["attempted_count"] == 2
        assert not result["postcondition_met"]
        now[0] += timedelta(seconds=61)
    assert venues == ["TWSE", "TPEX", "TWSE", "TPEX"]


def test_tw_terminal_write_failure_is_reconciled_under_original_target(db, monkeypatch):
    from app.db.write_coordination import SqliteWriteBusyError
    from app.jobs.cooperative import JobStopToken, current_job_stop

    job = job_service.create_job(db, job_type="market_data.eod_coverage_reconcile", target="TW:full_market_stock_universe")
    token = JobStopToken(job_id=job.id, task_identity=("app.jobs.eod_coverage", "run_eod_coverage_reconcile_job"),
                         task_args=("TW",))
    assert not job_service.reconcile_failed_worker(db, job)
    context = current_job_stop.set(token)
    try:
        monkeypatch.setattr(job_service, "run_with_sqlite_write_retry", Mock(side_effect=SqliteWriteBusyError("busy")))
        with pytest.raises(SqliteWriteBusyError):
            job_service._record_worker_failure(db, job.id, "original checkpoint failure", {"stage": "checkpoint"})
    finally:
        current_job_stop.reset(context)
    same, created = eod_coverage_jobs.enqueue_eod_coverage_reconcile(db, market="TW")
    assert not created and same.id == job.id
    assert same.status == "error" and same.ended_at and same.error_message == "original checkpoint failure"
    assert json.loads(same.result_json) == {"stage": "checkpoint"}
    assert not job_service.reconcile_failed_worker(db, same)
