"""Display reads may borrow idle release-bound workers, never trading or job capacity."""
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Response

from app.jobs import postgres_readers as pool, terminal_market_readers as display
from app.market.tw_chart_service import TaiwanChartBundleRead, TaiwanChartSessionScope
from app.routers import market, tw_market_indices, tw_market_technical, us_market
from app.us_market import market_indices
from app.us_market.market_truth_contracts import USMarketTruthSnapshot


def test_only_idle_capacity_is_borrowed_and_failure_retires_it(monkeypatch):
    group = pool.ResearchReaders()
    executor = Mock()
    factory = Mock(return_value=executor)
    monkeypatch.setattr(pool, "reader_pool", factory)
    monkeypatch.setattr(pool, "admitted_release", lambda: object())
    assert group.try_idle_read(str, 1) is None
    factory.assert_not_called()
    done, waiting, broken = Future(), Future(), Future()
    done.set_result("ok")
    broken.set_exception(BrokenProcessPool("lost worker"))
    entered = Event()
    def submit(op, publication, n):
        if n == 2:
            entered.set()
            return waiting
        return broken if n == 4 else done
    executor.submit.side_effect = submit
    assert group.read(str, 1) == "ok"
    with group.lock:
        assert group.try_idle_read(str, 99) is None
    with ThreadPoolExecutor(max_workers=1) as caller:
        running = caller.submit(group.try_idle_read, str, 2)
        try:
            assert entered.wait(2)
            assert group.try_idle_read(str, 99) is None
            assert executor.submit.call_count == 2
        finally:
            waiting.set_result("ready")
        assert running.result() == "ready"
    assert group.try_idle_read(str, 3) == "ok"
    assert group.try_idle_read(str, 4) is None
    executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
    assert group.try_idle_read(str, 5) is None
    group.shutdown()
    assert group.try_idle_read(str, 6) is None
    factory.assert_called_once()


@pytest.fixture
def bound(monkeypatch):
    from app.db import session
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    db = Mock(new=set(), dirty=set(), deleted=set(), info={})
    db.get_bind.return_value = engine
    db.in_transaction.return_value = False
    monkeypatch.setattr(session, "engine", engine)
    monkeypatch.setattr(display, "admitted_release", lambda: object())
    remote = Mock()
    monkeypatch.setattr(display.research_readers, "try_idle_read", remote)
    return db, engine, remote


def test_display_read_requires_original_clean_session_and_free_slot(bound, monkeypatch):
    db, engine, remote = bound
    read = lambda: display.try_terminal_quote(db, "2330")
    db.in_transaction.return_value = True
    assert read() is None
    db.in_transaction.return_value = False
    db.info["archive_read"] = True
    assert read() is None
    db.info.clear()
    for changes in (db.dirty, db.new, db.deleted):
        changes.add(1)
        assert read() is None
        changes.clear()
    db.get_bind.return_value = object()
    assert read() is None
    db.get_bind.return_value = engine
    engine.dialect.name = "sqlite"
    assert read() is None
    engine.dialect.name = "postgresql"
    with display._display_slots, display._display_slots:
        assert read() is None
    monkeypatch.setattr(display, "admitted_release", lambda: None)
    assert read() is None
    remote.assert_not_called()


def test_quote_opt_in_does_not_relax_refresh_or_identity(bound, monkeypatch):
    db, _, remote = bound
    local = Mock(return_value="local")
    monkeypatch.setattr(market, "get_taiwan_stock_quote_depth", local)
    assert market.get_stock_quote_depth("2330", False, db) == "local"
    with pytest.raises(HTTPException):
        market.get_stock_quote_depth("2330", True, db, terminal_view=True)
    remote.assert_not_called()
    expected = dict(stock_id="2330", read_policy="cache_only", headline_price=None)
    for invalid in (None, {**expected, "stock_id":"0050"}, {**expected, "read_policy":"live"}):
        remote.return_value = invalid
        assert market.get_stock_quote_depth("2330", False, db, terminal_view=True) == "local"
    response = Response()
    remote.return_value = expected
    assert market.get_stock_quote_depth("2330", False, db, terminal_view=True, response=response) is expected
    remote.assert_called_with(display._quote_snapshot, "2330")
    assert "reader;dur=" in response.headers["server-timing"]
    assert local.call_count == 4


def test_only_bounded_terminal_charts_with_exact_revision_are_adopted(bound, monkeypatch):
    db, _, remote = bound
    params = SimpleNamespace(revision="settings")
    monkeypatch.setattr(tw_market_technical, "get_technical_analysis_parameters", lambda **kw: params)
    local = Mock(return_value="local")
    monkeypatch.setattr(tw_market_technical, "TaiwanChartService", lambda db: SimpleNamespace(read=local))
    opts = dict(instrument_id="2330", interval="1w", limit=120, include_partial=True,
                from_time=None, to_time=None, db=db, terminal_view=True)
    route = tw_market_technical.get_taiwan_chart_bundle
    for changes in ({"terminal_view":False}, {"from_time":object()}, {"to_time":object()},
                    {"interval":"15m"}, {"limit":501}, {"session_scope":TaiwanChartSessionScope.CURRENT_SESSION}):
        assert route(**(opts | changes)) == "local"
    remote.assert_not_called()
    value = TaiwanChartBundleRead.model_construct(
        bars=SimpleNamespace(instrument=SimpleNamespace(symbol="2330"), requested_interval="1w",
                             identity=SimpleNamespace(series_revision="bars")),
        technical=SimpleNamespace(bar_series_revision="bars", parameter_contract={"parameter_revision":"settings"}),
        series_revision="bars",
    )
    remote.return_value = value
    response = Response()
    assert route(**opts, response=response) is value
    remote.assert_called_once_with(display._chart_snapshot, "2330", "1w", 120, True, params)
    assert "reader;dur=" in response.headers["server-timing"]
    for changes in ({"instrument_id":"0050"}, {"interval":"1d"}):
        assert route(**(opts | changes)) == "local"
    value.technical.bar_series_revision = "another series"
    assert route(**opts) == "local"
    value.technical.bar_series_revision = "bars"
    value.technical.parameter_contract.clear()
    assert route(**opts) == "local"


def _us_truth(symbol, when, market="US"):
    return USMarketTruthSnapshot.model_construct(
        instrument=SimpleNamespace(symbol=symbol, market=market), evaluated_at=when,
    )


def test_us_terminal_only_accepts_current_read_and_exact_identity(bound, monkeypatch):
    db, _, remote = bound
    route = us_market.get_us_market_truth_api
    local = Mock(return_value="local")
    monkeypatch.setattr(us_market, "read_us_market_truth_snapshot", local)
    assert route("NVDA", db) == "local"
    remote.assert_not_called()
    remote.side_effect = lambda op, symbol, at: _us_truth(symbol, at)
    response = Response()
    value = route("NVDA", db, terminal_view=True, response=response)
    remote.assert_called_once_with(display._us_snapshot, "NVDA", value.evaluated_at)
    assert "reader;dur=" in response.headers["server-timing"]
    for invalid in (None, _us_truth("RTX", value.evaluated_at), _us_truth("NVDA", value.evaluated_at, "TW"),
                    _us_truth("NVDA", value.evaluated_at - timedelta(days=1))):
        remote.side_effect = None
        remote.return_value = invalid
        fallback = Response()
        assert route("NVDA", db, terminal_view=True, response=fallback) == "local"
        assert "server-timing" not in fallback.headers
        assert local.call_args.kwargs["evaluated_at"] == remote.call_args.args[-1]
    remote.return_value = None
    local.side_effect = LookupError("not found")
    with pytest.raises(HTTPException) as err:
        route("UNKNOWN", db, terminal_view=True)
    assert err.value.status_code == 404


def test_us_terminal_indices_share_aggregate_cache_and_never_handle_completed_session(bound, monkeypatch):
    db, _, remote = bound
    symbols = market_indices.US_MARKET_INDEX_SYMBOLS
    monkeypatch.setattr(market_indices, "_US_MARKET_INDICES_CACHE", {})
    compose = Mock(side_effect=lambda **kw: SimpleNamespace(evaluated_at=kw["evaluated_at"]))
    monkeypatch.setattr(market_indices, "compose_us_market_indices", compose)
    local = Mock(return_value=())
    monkeypatch.setattr(market_indices, "read_us_index_components", local)
    remote.side_effect = lambda op, at: tuple(_us_truth(s, at) for s in symbols)
    response = Response()
    first = us_market.get_us_market_indices_api(db, terminal_view=True, response=response)
    assert "reader;dur=" in response.headers["server-timing"]
    assert us_market.get_us_market_indices_api(db) is first
    assert us_market.get_us_market_indices_api(db, terminal_view=True) is first
    remote.assert_called_once_with(display._us_index_components, first.evaluated_at)
    local.assert_not_called()
    when = first.evaluated_at + timedelta(minutes=1)
    market_indices.read_us_market_indices(db, evaluated_at=when, latest_completed_session=True,
                                          on_cache_miss=lambda: pytest.fail("wrong projection"))
    local.assert_called_once_with(db, evaluated_at=when, latest_completed_session=True)
    remote.side_effect = None
    for bad in (None, (), tuple(_us_truth(s, when) for s in reversed(symbols)),
                tuple(_us_truth(s, when, "TW") for s in symbols),
                tuple(_us_truth(s, first.evaluated_at) for s in symbols)):
        remote.return_value = bad
        assert display.try_terminal_us_indices(db, when) is None
    market_indices._US_MARKET_INDICES_CACHE.clear()
    us_market.get_us_market_indices_api(db, terminal_view=True)
    assert local.call_count == 2
    assert local.call_args.kwargs["evaluated_at"] == remote.call_args.args[-1]


def test_tw_terminal_indices_are_cache_only_and_cannot_replace_full_summary(bound, monkeypatch):
    db, _, remote = bound
    local = Mock(return_value="local")
    monkeypatch.setattr(tw_market_indices, "get_market_index_summary", local)
    route = tw_market_indices.get_indices_summary
    assert route(False, db, True) == "local"
    assert route(False, db, False, terminal_view=True) == "local"
    with pytest.raises(HTTPException):
        route(True, db, True, terminal_view=True)
    remote.assert_not_called()
    def summary(at):
        return dict(as_of=at, acquisition_policy="cache_only",
                    indices=[{"index_id":"TAIEX"}, {"index_id":"TPEX"}])
    remote.side_effect = lambda op, at: summary(at)
    response = Response()
    value = route(False, db, True, terminal_view=True, response=response)
    assert "reader;dur=" in response.headers["server-timing"]
    remote.assert_called_once_with(display._tw_indices_snapshot, value["as_of"])
    when = datetime.now(timezone.utc)
    remote.side_effect = None
    for bad in (None, summary(when - timedelta(seconds=1)), dict(summary(when), indices=[]),
                dict(summary(when), acquisition_policy="refresh"), dict(summary(when), indices=[{},{}])):
        remote.return_value = bad
        assert display.try_terminal_tw_indices(db, when) is None
    assert route(False, db, True, terminal_view=True) == "local"
    assert local.call_args.kwargs["requested_at"] == remote.call_args.args[-1]
