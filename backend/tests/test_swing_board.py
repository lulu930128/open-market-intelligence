from datetime import date

from app.market.swing_opportunities import ranges, study, touch_history
from app.research.swing_board import project
from app.us_market.structure_map import completed_months


def bars(n=260):
    return [dict(time=str(i), high=110 if i % 10 == 0 else 101,
                 low=90 if i % 10 == 5 else 99, close=100) for i in range(n)]


def zone(low):
    return dict(zone_id=str(low), lower_bound=low, upper_bound=low+1)


def test_prior_box_excludes_breakout_bar_and_needs_alternation():
    points = bars()
    points[-1].update(high=150, close=120)
    boxes = ranges(points)
    assert [b["sessions"] for b in boxes] == [30, 60, 120, 250]
    assert all(b["upper"] == 110 and b["state"] == "above" for b in boxes)
    assert not ranges([dict(time=str(n), high=n+1, low=n, close=n+.5) for n in range(300)])


def test_retest_windows_disjoint_and_require_samples():
    assert touch_history(bars(101), .05, 1, 5) == dict(windows=20, touched=10, touch_pct=50)
    assert touch_history(bars(99), .05, -1, 5)["touch_pct"] is None


def test_scenarios_preserve_weekly_invalidation_and_distinct_targets():
    rows = [dict(timeframe=f, support=zone(s), resistance=zone(r)) for f,s,r in
            (("daily", 97, 103), ("weekly", 94, 115), ("monthly", 80, 130))]
    scenarios = study(bars(), rows)["scenarios"]
    assert len(scenarios) == 6
    probe, standard, deep = scenarios[:3]
    assert probe["entry"] == 100 and standard["entry"] == 98
    assert standard["invalidation"] == probe["invalidation"] < 94
    assert [t["price"] for t in deep["targets"]] == [110, 115, 130]
    assert deep["entry"] < deep["after_tp1_stop"] < 110
    assert scenarios[-1]["invalidation"] > scenarios[-1]["entry"]
    rows[1]["support"] = None
    assert all(r["invalidation"] is None for r in study(bars(), rows)["scenarios"][:3])


def test_partial_month_is_excluded():
    assert completed_months([dict(time="2026-12-01")], date(2026,12,18)) == []


def test_board_separates_early_from_review_and_skips_stale_or_blocked():
    source = dict(basis_trade_date="2026-12-18", total_symbols=3, scenarios=[
        dict(symbol="A", score=43, status="technical_rejected"),
        dict(symbol="B", score=-75, status="qualified", analyses=[dict(status="nominated")]),
        dict(symbol="C", score=99, status="data_blocked")])
    assert not project("US", "2026-12-17", source, 3)["items"]
    assert [x["symbol"] for x in project("US", "2026-12-18", source, 3)["items"]] == ["B","A"]
    assert [x["symbol"] for x in project("US", "2026-12-18", source, 3, "early")["items"]] == ["A"]
