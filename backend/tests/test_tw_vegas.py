from datetime import date, timedelta
from types import SimpleNamespace

from app.market.tw_vegas import tunnel_points, vegas_series
from app.research.vegas_screen import project_screen


def test_breakout_pullback_and_long_warmup():
    days = [date(2020, 1, 1) + timedelta(days=i) for i in range(676)]
    closes = [100.] * 169 + [110.] * 507
    lows = closes.copy()
    lows[170] = 100.25
    points = tunnel_points(days, closes, lows, [(days[169], 0.5)])
    assert points[0].ema144 == 200 and points[0].signal is None
    assert points[1].signal == "breakout" and points[1].weight is None
    assert points[2].signal == "pullback" and points[2].retest
    assert points[3].signal is None
    assert points[-2].ema676 is None
    assert points[-1].weight == 1


def test_gap_resets_both_seeds():
    from datetime import datetime, time
    from app.market.trading_calendar import TAIWAN_TZ
    days = [date(2020, 1, 1) + timedelta(days=i) for i in range(700)]
    bars = [SimpleNamespace(start_at=datetime.combine(day, time.min, TAIWAN_TZ),
        close_price=100, low_price=99, finalization=SimpleNamespace(value="final")) for day in days]
    series = SimpleNamespace(bars=bars, bar_states=[SimpleNamespace(technical_eligible=True)] * 700,
        instrument=SimpleNamespace(symbol="1234"), expected_sessions=days, day_states=[],
        analysis_basis={"status": "ready"})
    series.bar_states[-171] = SimpleNamespace(technical_eligible=False)
    result = vegas_series(series, days[-1])
    assert result.sessions == 170 and result.points[-1].weight is None
    series.analysis_basis["status"] = "partial"
    assert not vegas_series(series, days[-1]).points


def test_independent_filter_and_ranking():
    day = date(2026, 12, 18)
    records = {}
    for symbol, weight in (("1001", -1), ("1002", None), ("1003", 1), ("1004", 0)):
        point = dict(day=str(day), ema144=99, ema169=98, ema576=None, ema676=None,
                     signal="breakout" if symbol != "1004" else "pullback",
                     retest=False, weight=weight, distance_pct=None)
        records[symbol] = {"observation_assessment": {"stock_id": symbol, "basis_date": str(day),
            "vegas": {"sessions": 700, "latest": point}}}
    state = dict(version="tw.observation.rotation.v1", basis_trade_date=str(day),
                 universe_stock_ids=list(records), deferred=records)
    assert [r["symbol"] for r in project_screen(state, day, "breakout")["items"]] == ["1003", "1002", "1001"]
    assert project_screen(state, day, "pullback")["items"][0]["symbol"] == "1004"
    records["1004"]["source_change_pending"] = True
    assert not project_screen(state, day, "pullback")["items"]
    assert not project_screen(state, day + timedelta(days=1), "breakout")["items"]
