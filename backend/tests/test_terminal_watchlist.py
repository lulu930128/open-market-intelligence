"""Equivalence and failure isolation for the opt-in website ranking."""
from contextlib import nullcontext
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.jobs import terminal_watchlist as terminal
from app.market import exchange_calendar_cache as calendar
from app.market import price_map_snapshot_repository as versions
from app.market import technical_indicator_gateway as gateway
from app.routers import us_market, watchlists
from app.us_market import watchlist_operations as us
from app.watchlists import ranking_service as ranking
from app.watchlists.schemas import WatchlistGroupRankingRead


IDS = ("0050", "0010", "0080", "0090", "0020", "0030", "0060", "0040", "0070")
EXPORT = "0000012A-0000ABCD-1"
DAY = date(2026, 12, 18)


def signal(stock_id):
    i = IDS.index(stock_id)
    return dict(stock_id=stock_id, time=DAY, status="no_data" if i == 4 else "neutral", close=123,
                volume_unit="share", volume=None if i == 6 else (i * 5) % 3, score=i % 2,
                change_pct=None if i == 4 else i % 3)


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setattr(ranking, "_get_unique_watchlist_items",
                        lambda **kw: [{"stock_id":s} for s in IDS])
    monkeypatch.setattr(ranking, "_market_context_by_stock", lambda **kw: {})
    monkeypatch.setattr(ranking, "expected_daily_price_date", lambda: DAY)
    monkeypatch.setattr(ranking, "calculate_latest_stock_signals", lambda **kw: signal(kw["stock_id"]))
    monkeypatch.setattr(versions, "read_price_map_external_revision", lambda: "current")
    db = Mock()
    db.connection.return_value.exec_driver_sql.return_value.scalar_one.return_value = EXPORT
    return db


def test_all_orders_match_the_original_owner_with_ties_missing_and_unavailable_rows(source):
    read = ranking.get_watchlist_group_latest_ranking
    initial = read(source, 7, rank_by="change_pct", sort_order="desc", terminal_view=True)
    orders = WatchlistGroupRankingRead.model_validate(initial).display_orders
    assert len(orders) == 6
    for field in ("change_pct", "score", "volume"):
        for direction in ("asc", "desc"):
            original = read(source, 7, rank_by=field, sort_order=direction)
            assert "display_orders" not in WatchlistGroupRankingRead.model_validate(original).model_dump()
            assert orders[f"{field}.{direction}"] == [r["stock_id"] for r in original["results"]]
    assert orders["volume.desc"][-2:] == [IDS[4], IDS[6]]
    assert "display_orders" not in read(source, 7, rank_by="watchlist", terminal_view=True)


@pytest.mark.parametrize("mode", ["idle", "busy", "wrong_symbol", "changed"])
def test_workers_share_cutoff_and_snapshot_or_return_to_single_owner(source, monkeypatch, mode):
    seen = []
    def calculate(db, ids, limit, parameters, cutoff):
        assert db is source and limit == 500
        seen.append((cutoff, parameters.revision))
        return {s:signal(s) for s in ids}
    def worker(operation, token, ids, limit, parameters, cutoff, external):
        assert operation is terminal._signal_slice and token == EXPORT
        assert external == "current" and len(ids) <= 3
        if mode == "busy":
            return None
        if mode == "wrong_symbol":
            return {s:signal(IDS[0]) for s in ids}
        return calculate(source, ids, limit, parameters, cutoff)
    monkeypatch.setattr(terminal, "_calculate", calculate)
    monkeypatch.setattr(terminal, "borrow_display_reader", worker)
    if mode == "changed":
        monkeypatch.setattr(versions, "read_price_map_external_revision", Mock(side_effect=["current","changed"]))
    prepared = terminal._prepare(source, IDS, limit=500)
    assert prepared == ({} if mode == "changed" else {s:signal(s) for s in IDS})
    assert len(set(seen)) == 1


def test_failure_in_a_stock_does_not_drop_siblings_or_retry_the_same_error(source, monkeypatch):
    calls = []
    def calculate(db, ids, *args):
        calls.extend(ids)
        if IDS[1] in ids:
            raise ValueError("fixture")
        return {s:signal(s) for s in ids}
    monkeypatch.setattr(terminal, "_calculate", calculate)
    monkeypatch.setattr(terminal, "borrow_display_reader", lambda *a: None)
    data = ranking.get_watchlist_group_latest_ranking(
        source, 7, rank_by="score", limit=500, terminal_view=True,
        signal_reader=lambda ids, **opts: terminal._prepare(source, ids, **opts),
    )
    assert sorted(calls) == sorted(IDS)
    assert data["error_count"] == 1 and data["no_data_count"] == 1
    assert data["display_orders"]["score.desc"][-2:] == [IDS[1], IDS[4]]
    assert len(data["results"]) == len(IDS)


def test_export_is_server_only_and_never_used_for_unbounded_or_intraday_reads(source, monkeypatch):
    session = Mock(return_value=nullcontext(source))
    monkeypatch.setattr(terminal, "snapshot_session", session)
    for token in ("", "not-a-snapshot", "'; SELECT 1", "00000000-00000000-1 "):
        assert terminal._signal_slice(None, token, IDS[:1], 500, None, None, "current") is None
    assert terminal._signal_slice(None, EXPORT, IDS, 500, None, None, "current") is None
    session.assert_not_called()
    for ids in ((), IDS[:4], IDS * 14):
        assert terminal._prepare(source, ids, limit=500) == {}
    source.connection.assert_not_called()
    monkeypatch.setattr(terminal, "eligible_display_session", lambda db: True)
    service = Mock(return_value={})
    monkeypatch.setattr(ranking, "get_watchlist_group_latest_ranking", service)
    terminal.read_terminal_ranking(source, rank_by="change_pct", use_intraday=True)
    terminal.read_terminal_ranking(source, rank_by="watchlist", use_intraday=False)
    with terminal._ranking_slot:
        terminal.read_terminal_ranking(source, rank_by="change_pct", use_intraday=False)
    session.assert_not_called()
    assert all("signal_reader" not in call.kwargs for call in service.call_args_list)


def test_worker_imports_same_snapshot_before_read_and_rejects_calendar_change(source, monkeypatch):
    monkeypatch.setattr(terminal, "snapshot_session", lambda pub: nullcontext(source))
    calculate = Mock(return_value={"0050":signal("0050")})
    monkeypatch.setattr(terminal, "_calculate", calculate)
    assert terminal._signal_slice("pub", EXPORT, IDS[:1], 500, None, None, "old") is None
    calculate.assert_not_called()
    source.connection.return_value.exec_driver_sql.assert_called_once_with(f"SET TRANSACTION SNAPSHOT '{EXPORT}'")
    assert terminal._signal_slice("pub", EXPORT, IDS[:1], 500, None, None, "current") == calculate.return_value


def test_export_failure_uses_original_session_and_releases_slot(source, monkeypatch):
    monkeypatch.setattr(terminal, "snapshot_session", lambda pub: nullcontext(source))
    monkeypatch.setattr(terminal, "eligible_display_session", lambda db: True)
    source.connection.return_value.exec_driver_sql.side_effect = SQLAlchemyError("not available")
    opts = dict(db=source, group_id=7, rank_by="score", limit=500, intraday_limit=30, volume_ratio_threshold=None)
    original = watchlists.get_watchlist_group_latest_ranking(**opts)
    assert "display_orders" not in original
    source.connection.assert_not_called()
    result = watchlists.get_watchlist_group_latest_ranking(**opts, terminal_view=True)
    assert result.pop("display_orders") and result == original
    assert terminal._ranking_slot.acquire(blocking=False)
    terminal._ranking_slot.release()


def test_signal_tail_does_not_shorten_history_or_change_default_evidence(monkeypatch):
    now = datetime(2026, 12, 18, 8, tzinfo=timezone.utc)
    history = Mock(return_value=object())
    def compute(bars, **opts):
        assert bars is history.return_value
        count = opts.get("response_limit", 500)
        return SimpleNamespace(points=[{"time":now, "close":i} for i in range(500-count,500)],
            input_quality={"full":opts.get("include_day_state_details", True)}, decision_usable=True)
    monkeypatch.setattr(gateway, "TaiwanBarService", lambda db: SimpleNamespace(read_bars=history))
    monkeypatch.setattr(gateway, "TaiwanTechnicalService", lambda: SimpleNamespace(calculate=compute))
    opts = dict(db=object(), stock_id="2330", requested_at=now, limit=500)
    full = gateway.calculate_active_daily_indicators(**opts)
    tail = gateway.calculate_active_daily_indicators(**opts, signal_tail=True)
    assert len(full) == 500 and len(tail) == 2
    assert full[-1]["input_quality"]["full"] and not tail[-1]["input_quality"]["full"]
    assert all(row.kwargs["limit"] == 500 and row.kwargs["requested_at"] is now for row in history.call_args_list)
    assert [r["close"] for r in tail] == [498,499]


US_SYMBOLS = [f"TEST{i:02}" for i in range(27)]
US_NOW = datetime(2026, 12, 18, 22, tzinfo=timezone.utc)


@pytest.mark.parametrize("failure", ["none", "unavailable", "wrong_symbol", "wrong_shape", "partial"])
def test_us_history_collects_only_valid_slices_and_batches_the_rest(source, monkeypatch, failure):
    dates = {s: DAY if i % 2 else None for i, s in enumerate(US_SYMBOLS)}
    monkeypatch.setattr(calendar, "exchange_calendar_semantic_revision", lambda market: "current")
    handled, fallback = [], []

    def batch(symbols):
        return {s: {"bars": [{"symbol": s}]} for s in symbols}

    def worker(operation, token, part, limit, cutoff, revision):
        assert operation is terminal._radar_slice and token == EXPORT
        assert 1 <= len(part) <= 10 and limit == 500 and revision == "current" and cutoff is US_NOW
        assert all(dates[s] == day for s, day in part.items())
        if failure == "unavailable" or (failure == "partial" and US_SYMBOLS[-1] in part):
            return None
        if failure == "wrong_symbol":
            return batch(["WRONG"])
        if failure == "wrong_shape":
            return {s: {"bars": None} for s in part}
        handled.extend(part)
        return batch(part)

    def local(db, *, symbols, bars, now, radar_volume_dates):
        assert db is source and now is US_NOW and bars == 500 and not fallback
        assert radar_volume_dates == {s: dates[s] for s in symbols}
        fallback.extend(symbols)
        return batch(symbols)

    monkeypatch.setattr(terminal, "borrow_display_reader", worker)
    monkeypatch.setattr(us, "_read_us_watchlist_resolved_daily_batch", local)
    values = terminal._radar_history(db=source, symbols=US_SYMBOLS, bars=500, now=US_NOW, radar_volume_dates=dates)
    assert list(values) == US_SYMBOLS and values == batch(US_SYMBOLS)
    assert sorted(handled + fallback) == US_SYMBOLS
    assert bool(fallback) == (failure != "none")
    assert bool(handled) == (failure in {"partial", "none"})


def test_us_worker_imports_snapshot_before_read_and_rejects_unbounded_or_changed_inputs(source, monkeypatch):
    dates = dict.fromkeys(US_SYMBOLS[:9], DAY)
    load = Mock(return_value={})
    monkeypatch.setattr(us, "_read_us_watchlist_resolved_daily_batch", load)
    monkeypatch.setattr(calendar, "exchange_calendar_semantic_revision", lambda market: "current")
    session = Mock(return_value=nullcontext(source))
    monkeypatch.setattr(terminal, "snapshot_session", session)
    for token, part, limit in (("invalid", dates, 500), (EXPORT, {}, 500), (EXPORT, dates, 501),
                               (EXPORT, dict.fromkeys(US_SYMBOLS), 20)):
        assert terminal._radar_slice("pub", token, part, limit, US_NOW, "current") is None
    session.assert_not_called()
    assert terminal._radar_slice("pub", EXPORT, dates, 500, US_NOW, "old") is None
    load.assert_not_called()
    source.connection.return_value.exec_driver_sql.assert_called_once_with(f"SET TRANSACTION SNAPSHOT '{EXPORT}'")
    assert terminal._radar_slice("pub", EXPORT, dates, 500, US_NOW, "current") == {}
    load.assert_called_once_with(source, symbols=list(dates), bars=500, now=US_NOW, radar_volume_dates=dates)


def test_us_route_recomputes_whole_radar_if_calendar_changes_during_read(source, monkeypatch):
    monkeypatch.setattr(terminal, "eligible_display_session", lambda db: True)
    monkeypatch.setattr(terminal, "snapshot_session", lambda pub: nullcontext(source))
    monkeypatch.setattr(calendar, "exchange_calendar_semantic_revision", Mock(side_effect=["before", "after"]))
    monkeypatch.setattr(terminal, "borrow_display_reader", lambda op, token, dates, *args: {s: {"bars": []} for s in dates})
    seen = []

    def run(db, *, history_reader=None, evaluated_at=None, **opts):
        seen.append(history_reader)
        if history_reader is None:
            return "local"
        assert evaluated_at.tzinfo is timezone.utc
        return history_reader(db=db, symbols=US_SYMBOLS, bars=500, now=evaluated_at,
                              radar_volume_dates=dict.fromkeys(US_SYMBOLS))

    monkeypatch.setattr(us, "get_us_watchlist_technical_radar", run)
    route = us_market.get_us_watchlist_radar_api
    opts = dict(group_id=7, db=source, calculation_limit=500, max_results=200, mode="action", intraday_limit=30)
    assert route(**opts, terminal_view=True) == "local"
    assert seen == [terminal._radar_history, None]
    with terminal._ranking_slot:
        assert route(**opts, terminal_view=True) == "local"
    assert route(**opts, terminal_view=True, use_intraday=True) == "local"
    monkeypatch.setattr(us_market, "get_us_watchlist_technical_radar", run)
    assert route(**opts) == "local"
    assert seen[2:] == [None, None, None]
