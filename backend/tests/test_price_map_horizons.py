import pytest

from app.market.price_map_horizons import SCALES, compare_horizons


def _map(frame):
    def support(price):
        return dict(zone_id=f"{frame}-{price}", lower_bound=price-1, upper_bound=price,
                    side="downside", strength="high", scanner_eligible=True, geometry_status="ready",
                    timeframes=[frame], method_family_count=1, evidence_ids=["pivot"])

    return dict(version="tw.stock.price_map.v4", stock_id="2330", status="ready",
                basis_revision=frame, parameter_contract={"parameter_revision": "same", "frame": frame},
                structure_timeframe=frame, decision_usable=True, structure_input_usable=True,
                reference=dict(price=100, trade_date="2026-12-18", official_final=True,
                               release_status="released", finalization="completed_session", freshness_status="current"),
                levels=[dict(evidence_id="pivot", timeframe=frame, source_type="swing_low", evidence_state="observed")],
                zones=[support(99), support(90)] if frame == "weekly" else [support(90 if frame == "monthly" else 97)])


def test_swing_prefers_weekly_monthly_overlap_without_inventing_targets():
    maps = {f: _map(f) for _, f, _ in SCALES}
    result = compare_horizons(maps["daily"], maps)
    short, swing, long = result["rows"]
    assert short["support"]["upper_bound"] == 97
    assert swing["support"]["overlaps"] == ["monthly"]
    assert swing["support"]["distance_pct"] == 10
    assert [z["upper_bound"] for z in swing["supports"]] == [99, 90]
    assert long["support"]["zone_id"] == "monthly-90"
    assert swing["status"] == "partial" and swing["resistance"] is None
    assert "VEGAS_UNAVAILABLE" in result["limitations"]
    assert compare_horizons(maps["daily"], maps, {"ema144": 91})["rows"] == result["rows"]


@pytest.mark.parametrize("field,value", [
    ("trade_date", "2026-12-17"), ("price", 99), ("freshness_status", "stale"),
    ("official_final", False), ("release_status", "pending"),
])
def test_bad_weekly_basis_never_borrows_daily_support(field, value):
    maps = {f: _map(f) for _, f, _ in SCALES}
    maps["weekly"]["reference"][field] = value
    short, swing, long = compare_horizons(maps["daily"], maps)["rows"]
    assert swing["status"] == "blocked" and swing["support"] is None
    assert long["support"]["overlaps"] == [] and short["support"]
    assert swing["supports"] == [] and swing["resistances"] == []


def test_keep_nearest_and_primary_without_overlaps():
    from app.market.swing_opportunities import ladder
    primary, levels = ladder([((i,), dict(lower_bound=x-2, upper_bound=x, distance_pct=100-x))
                              for i, x in enumerate([70, 75, 93, 98, 99])])
    assert primary["upper_bound"] == 70
    assert [z["upper_bound"] for z in levels] == [99, 93, 70]


def test_similar_touch_is_not_hold_or_gap():
    from app.market.swing_opportunities import similar_windows
    bars = [dict(close=100, low=98, high=102) for _ in range(121)]
    assert similar_windows(bars, 99, 97, 1, 5)["held_per_window_pct"] == 100
    assert similar_windows(bars, 101, 102, -1, 5)["held_per_window_pct"] == 0
    assert similar_windows(bars, 97, 95, 1, 5)["touched"] == 0
    assert similar_windows(bars[:100], 101, 103, -1, 5)["held_per_window_pct"] is None


@pytest.mark.parametrize("sign", [1, -1])
def test_lifecycle_only_tightens_after_confirmed_pivot(sign):
    from app.market.swing_opportunities import lifecycle
    prices = [90 if i % 10 == 0 else 110 if i % 10 == 5 else 100 for i in range(60)]
    prices += [112, 112, 137, 139, 138, 135, 137, 138, 125]
    bars = [dict(time=str(i), close=p, low=p-1, high=p+1)
            for i, x in enumerate(prices) for p in [100+sign*(x-100)]]
    assert lifecycle(bars[:-2], sign)["events"][-1]["action"] == "reduce"
    events = lifecycle(bars, sign)["events"]
    assert [e["action"] for e in events] == ["probe", "add", "reduce", "protect", "exit"]
    assert [e["units"] for e in events] == [1, 2, 1, 1, 0]
    assert events[-2]["day"] == "67"
    assert sign * (events[-2]["stop"] - events[0]["reference"]) > 0
