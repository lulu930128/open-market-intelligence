from datetime import date, timedelta

from app.research.cross_asset_watch import summarize

TODAY = date(2026, 12, 18)


def build(prices, **kwargs):
    values = dict(symbol="BTC", name="BTC", unit="USDT", provider="test", status="current",
                  expected=TODAY, group="crypto",
                  bars=[(TODAY - timedelta(days=i), p) for i, p in enumerate(reversed(prices))][::-1])
    return summarize(**{**values, **kwargs})


def test_returns_use_completed_closes_and_exclude_today_from_baseline():
    r = build([100, 101] * 10 + [120])
    assert r.change_1 == 18.81188 and r.change_5 == 18.81188 and r.change_20 == 20
    assert r.trend == "up" and r.unusual is True and r.high_20 == 120
    assert build([100]*21).unusual is None
    assert build(range(22, 1, -1)).trend == "down"
    assert build([100]*15+[150]*5+[120]).trend == "mixed"


def test_missing_and_partial_do_not_emit_current_signals():
    assert build([]).close is None
    assert build([1, 0]).status == "missing"
    assert build([1, 2]).change_5 is None
    assert build([1, 2]).status == "partial"
    assert build([1]*21, status="partial").trend is None
    old = build([1, 2]*10+[3], expected=TODAY+timedelta(days=1))
    assert old.status == "stale" and old.trend is None and old.unusual is None
    assert build([], bars=[(TODAY, 10), (TODAY, 11)]).status == "missing"
    assert build([1]*21, expected=None).status == "partial"
