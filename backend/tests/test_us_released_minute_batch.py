from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest

from app.db.models import MarketIntradayBar, RawFetchResult, USStockMaster
from app.us_market.intraday_platform import USIntradayMarketPlatform
from app.us_market.providers.alpaca import alpaca_batch_request
from test_us_intraday_shared_core import _db


@pytest.mark.parametrize("utc_stamp,expected_day", [
    ("2026-11-26T16:00:00+00:00", "2026-11-25"),
    ("2026-11-27T09:15:59+00:00", "2026-11-25"),
    ("2026-11-27T09:16:00+00:00", "2026-11-27"),
])
def test_market_minutes_continue_previous_date_until_first_new_release(monkeypatch, utc_stamp, expected_day):
    from app.jobs import us_intraday_materializer_scheduler as scheduler
    observed = []
    monkeypatch.setattr(scheduler.settings, "us_canonical_market_data_mode", "on")
    monkeypatch.setattr(scheduler.settings, "alpaca_api_key_id", "offline")
    monkeypatch.setattr(scheduler.settings, "alpaca_api_secret_key", "offline")
    monkeypatch.setattr(scheduler, "_equity_source_symbols", lambda **kw: {"explicit": ("AAPL",)})
    def record(now, symbols, state, *, market_deadline, trade_day):
        observed.append(trade_day.isoformat())
        return []
    monkeypatch.setattr(scheduler, "_collect_released_equity_minutes", record)
    monkeypatch.setattr(scheduler, "_collect_rotating_equities", lambda *a, **kw: {"external_call_count": 0})
    monkeypatch.setattr(scheduler, "_publish_intraday_consumer_read_models", lambda result: result)
    scheduler._collect_dynamic_intraday_bars(datetime.fromisoformat(utc_stamp), expand_market=True)
    assert observed == [expected_day]


def test_whole_market_catchup_keeps_demand_and_resumes_across_changed_boundaries(monkeypatch):
    from contextlib import nullcontext
    from app.jobs import us_intraday_materializer_scheduler as scheduler
    from types import SimpleNamespace
    from time import monotonic

    now = datetime(2026, 11, 25, 9, 19, tzinfo=timezone.utc)
    state = scheduler._ReleasedMinuteWindows()
    fetched = []
    def refresh(_self, *, symbols, start, stop, now):
        fetched.extend((symbol, int(start.timestamp() // 60) + i) for symbol in symbols
                       for i in range((stop-start) // timedelta(minutes=1)))
        return {"eligible": len(symbols), "excluded": [], "raw_result_ids": [1], "external_calls": 1}
    monkeypatch.setattr(scheduler, "SessionLocal", lambda: nullcontext(None))
    monkeypatch.setattr(scheduler, "_RELEASED_WINDOW_SUMMARY", {})
    monkeypatch.setattr("app.us_market.history_platform.committed_minute_windows", lambda *a, **kw: {"AAPL": 7})
    monkeypatch.setattr("app.us_market.catalog_store.directory_receipts", lambda *a: [SimpleNamespace(id=22)])
    monkeypatch.setattr("app.us_market.catalog_store.eod_listing_universe", lambda *a: (
        [SimpleNamespace(symbol=s) for s in ("AAPL", "LISTED")], {}))
    monkeypatch.setattr(USIntradayMarketPlatform, "refresh_released_minutes", refresh)
    scheduler._collect_released_equity_minutes(now, ("AAPL",), state, market_deadline=monotonic()+10)
    assert len(fetched) == len(set(fetched)) == 5  # Three AAPL minutes already committed before restart.
    assert state.committed == {"AAPL": 15, "LISTED": 15}
    market = scheduler.released_minute_runtime_summary()["ordinary_stock_universe"]
    assert market["eligible_symbols"] == 2
    assert market["sessions"]["pre_market"]["queried_symbol_minutes"] == 8
    assert market["sessions"]["pre_market"]["unqueried_released_symbol_minutes"] == 0
    assert market["sessions"]["regular"]["released_minutes"] == 0
    assert market["claimed_full_session_coverage"] is False


def test_committed_sip_tail_remains_observable_after_history_failure(monkeypatch):
    from contextlib import nullcontext
    from app.jobs import us_intraday_materializer_scheduler as scheduler

    now = datetime(2026, 11, 25, 13, tzinfo=timezone.utc)
    state = scheduler._ReleasedMinuteWindows()
    windows = []

    def refresh(_self, *, symbols, start, stop, now):
        windows.append((start, stop))
        if len(windows) == 2:
            raise TimeoutError("history request timed out")
        return {"eligible": len(symbols), "excluded": [], "raw_result_ids": [19, 20],
                "start": start.isoformat(), "end_exclusive": stop.isoformat(),
                "bars": 3, "external_calls": 2, "provider_ms": 450, "write_seconds": 0.06}

    monkeypatch.setattr(scheduler, "_RELEASED_WINDOW_SUMMARY", {})
    monkeypatch.setattr(scheduler, "SessionLocal", lambda: nullcontext(None))
    monkeypatch.setattr("app.us_market.history_platform.committed_minute_windows", lambda *a, **kw: {})
    monkeypatch.setattr(USIntradayMarketPlatform, "refresh_released_minutes", refresh)
    with pytest.raises(TimeoutError):
        scheduler._collect_released_equity_minutes(now, ("KO", "AAPL"), state)
    summary = scheduler.released_minute_runtime_summary()
    tail = summary["latest_released_window"]
    assert state.tail == windows[0][1]
    assert state.history_end == windows[1][1]
    assert "history_window" not in summary
    assert (tail["receipt_count"], tail["first_raw_result_id"], tail["last_raw_result_id"]) == (2, 19, 20)
    assert (tail["eligible"], tail["bars"], tail["external_calls"], tail["provider_ms"]) == (2, 3, 2, 450)


def test_released_page_uses_one_raw_receipt_per_page_and_replays_without_io():
    start = datetime(2024, 11, 25, 12, tzinfo=timezone.utc)
    stop = start + timedelta(minutes=2)
    now = stop + timedelta(minutes=15)
    with _db() as db:
        db.add(USStockMaster(symbol="KO", security_name="KO", exchange="NYSE", asset_type="stock"))
        db.commit()
        calls = []
        def fetch(**args):
            calls.append(args["page_token"])
            symbol = "KO" if args["page_token"] else "AAPL"
            url, params = alpaca_batch_request(**{k: args[k] for k in (
                "symbols", "start", "end", "resource", "page_token", "end_at", "start_at")})
            assert params["timeframe"] == "1Min" and params["feed"] == "sip"
            bar = {"t": start.isoformat(), "o": 4, "h": 6, "l": 3, "c": 5, "v": 22}
            return {"bars": {symbol: [bar]}, "next_page_token": None if calls[-1] else "second"}, url + "?" + urlencode(params)
        platform = USIntradayMarketPlatform(db)
        args = dict(symbols=["AAPL", "KO"], start=start, stop=stop, now=now, fetcher=fetch)
        result = platform.refresh_released_minutes(**args)
        replay = platform.refresh_released_minutes(**args)
        assert result["observations_written"] == result["returned"] == result["external_calls"] == 2
        assert calls == [None, "second"] and result["raw_result_ids"] == replay["raw_result_ids"]
        assert replay["external_calls"] == replay["observations_written"] == 0
        assert db.query(MarketIntradayBar).count() == db.query(RawFetchResult).count() == 2
        assert all("?" not in row.source_url for row in db.query(MarketIntradayBar))
        assert all("symbols=" in raw.url for raw in db.query(RawFetchResult))
        from app.us_market.history_platform import committed_minute_windows
        latest = db.query(RawFetchResult).order_by(RawFetchResult.id.desc()).first()
        cutoff = latest.fetched_at.replace(tzinfo=timezone.utc) + timedelta(seconds=1)
        assert committed_minute_windows(db, opening=start, cutoff=cutoff) == {"KO": 3, "AAPL": 3}
        original_hash = latest.content_hash
        latest.content_hash = "different"
        db.commit()
        assert committed_minute_windows(db, opening=start, cutoff=cutoff) == {}
        latest.content_hash = original_hash
        db.commit()
        with pytest.raises(ValueError, match="UNRELEASED"):
            platform.refresh_released_minutes(**{**args, "now": now - timedelta(seconds=1)})


def test_bulk_minute_lineage_failure_rolls_back_raw_bars_and_state():
    from sqlalchemy import event
    from app.db.models import MarketIntradayBarLineage, USIntradayObservationState

    start = datetime(2024, 11, 25, 12, tzinfo=timezone.utc)
    stop = start + timedelta(minutes=1)
    def fetch(**args):
        base, params = alpaca_batch_request(**{k: args[k] for k in
            ("symbols", "start", "end", "resource", "page_token", "end_at", "start_at")})
        bar = {"t": start.isoformat(), "o": 4, "h": 6, "l": 3, "c": 5, "v": 22}
        return {"bars": {"AAPL": [bar]}, "next_page_token": None}, base + "?" + urlencode(params)
    with _db() as db:
        engine = db.get_bind()
        def fail_lineage(conn, cursor, statement, *args):
            if statement.lower().startswith("insert into " + MarketIntradayBarLineage.__tablename__ + " "):
                raise RuntimeError("lineage write interrupted")
        event.listen(engine, "before_cursor_execute", fail_lineage)
        try:
            with pytest.raises(RuntimeError, match="lineage write interrupted"):
                USIntradayMarketPlatform(db).refresh_released_minutes(
                    symbols=["AAPL"], start=start, stop=stop, now=stop + timedelta(minutes=15), fetcher=fetch)
        finally:
            event.remove(engine, "before_cursor_execute", fail_lineage)
        for model in (MarketIntradayBar, MarketIntradayBarLineage, USIntradayObservationState, RawFetchResult):
            assert db.query(model).count() == 0
