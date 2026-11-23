"""Synthetic completed prefixes: no provider, DB, scheduler or live runtime."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.research.screening_contract import MultiStrategySettings
from app.research.screening_consolidation_contract import ConsolidationSettings
from app.research.screening_consolidation import analyze_structure, replay_consolidation
from test_screening_directions import box, mirror, PARAMETERS
from test_screening_quality import point


def config(**updates):
    old = MultiStrategySettings(quality={}, directions={})
    return SimpleNamespace(range=old.range, quality=old.quality, directions=old.directions,
        consolidation=ConsolidationSettings(**updates))


def structure(rows, settings=None):
    return analyze_structure(symbol="TEST", points=rows, start=date.fromisoformat(rows[-21]["time"]),
        end=date.fromisoformat(rows[-2]["time"]), parameters=PARAMETERS, settings=settings or config())


def test_box_without_contraction_keeps_explainable_quality():
    result, reason = structure(box())
    assert reason is None and result["patterns"] == ("BOX",)
    assert result["measurements"]["volume_ratio"] == 1
    assert result["conditions"]["volume_contraction"] == "fail"
    assert result["measurements"]["upper_touches"] >= 2
    assert result["measurements"]["alternating_touches"] >= 3
    assert result["background"] == "unknown"


def coil():
    return [point(i, open=100., close=100., high=105.-i*.1, low=95.+i*.1,
        volume=200.-i*4.) for i in range(21)]


def test_coil_and_contraction_are_multilabel_with_recomputable_envelopes():
    rows = coil()
    result, reason = structure(rows)
    assert reason is None
    assert set(result["patterns"]) == {"COIL", "CONTRACTION"}
    m = result["measurements"]
    assert m["coil_width_ratio"] == pytest.approx((103.5-96.5)/10)
    assert m["range_ratio"] == pytest.approx(sum(p["high"]-p["low"] for p in rows[10:20])/sum(p["high"]-p["low"] for p in rows[:10]))
    assert result["structure"].upper == 103.5


def test_nonstructure_and_missing_anchor_are_rejected():
    rows = [point(i, open=100.+i, close=100.+i, high=101.+i, low=99.+i) for i in range(21)]
    assert structure(rows)[1] == "CONSOLIDATION_PATTERNS_NOT_ESTABLISHED"
    rows = box(); rows[-2]["atr"] = {}
    assert structure(rows)[1] == "CONSOLIDATION_ANCHOR_ATR_MISSING"


@pytest.mark.parametrize("sign", [1, -1])
def test_causal_attempt_confirm_retest_failure_and_legacy_state_projection(sign):
    rows = box()
    tail = [point(30, open=102., close=103., high=105., low=102.),
        point(31, open=103., close=105., high=106., low=102., volume=140.),
        point(32, open=104., close=104., high=105., low=102.8),
        point(33, open=100., close=100., high=101., low=99.)]
    if sign == -1:
        rows, tail = mirror(rows), mirror(tail)
    anchor = structure(rows)[0]["structure"]
    expected = ["BREAKOUT_ATTEMPT", "BREAKOUT_CONFIRMED", "RETEST_HELD", "FAILED_BREAKOUT"]
    previous = ()
    for i, phase in enumerate(expected):
        result, reason = replay_consolidation(points=rows+tail[:i+1], structure=anchor, parameters=PARAMETERS, settings=config())
        assert reason is None and result["phase"] == phase
        assert result["transitions"][:len(previous)] == previous
        assert result["direction"] == (0 if i == 0 else sign)
        previous = result["transitions"]
    assert result["trigger"] == date.fromisoformat(tail[1]["time"])


@pytest.mark.parametrize("update,code", [({"volume": 100.}, "CONSOLIDATION_VOLUME_NOT_CONFIRMED"),
    ({"volume": None}, "CONSOLIDATION_VOLUME_UNKNOWN"),
    ({"high": 110.}, "CONSOLIDATION_CLOSE_NOT_CONFIRMED")])
def test_weak_breakout_is_only_attempt(update, code):
    rows = box(); anchor = structure(rows)[0]["structure"]
    tail = point(30, open=103., close=105., high=106., low=102., volume=140.)
    tail.update(update)
    result, _ = replay_consolidation(points=rows+[tail], structure=anchor, parameters=PARAMETERS, settings=config())
    assert result["phase"] == "BREAKOUT_ATTEMPT" and result["direction"] == 0
    assert code in result["reasons"]


def test_invalidation_expiry_and_unfinished_bar_rejection():
    rows = box(); anchor = structure(rows)[0]["structure"]
    breakout = point(30, open=103., close=105., high=106., low=102., volume=140.)
    broken = point(31, open=95., close=95., high=96., low=94.)
    result, _ = replay_consolidation(points=rows+[breakout, broken], structure=anchor, parameters=PARAMETERS, settings=config())
    assert result["phase"] == "INVALIDATED"
    tail = [point(i) for i in range(30, 91)]
    result, _ = replay_consolidation(points=rows+tail, structure=anchor, parameters=PARAMETERS, settings=config())
    assert result["phase"] == "EXPIRED"
    followup = [point(i, open=105., close=105., high=106., low=104.5) for i in range(31, 41)]
    result, _ = replay_consolidation(points=rows+[breakout]+followup, structure=anchor, parameters=PARAMETERS, settings=config())
    assert result["phase"] == "EXPIRED" and result["reasons"] == ("CONSOLIDATION_FOLLOWUP_EXPIRED",)
    dates = [p["time"] for p in rows+[breakout]]
    context = {"basis_ready": True, "calendar_known": True, "sessions": dates, "eligible_dates": dates[:-1]}
    assert replay_consolidation(points=rows+[breakout], structure=anchor, parameters=PARAMETERS,
        settings=config(), context=context)[1] == "CONSOLIDATION_TRANSITION_WINDOW_UNQUALIFIED"


def test_background_uses_only_pre_anchor_and_bandwidth_owner_value():
    rows = box()
    prefix = [point(i-20, open=80.+i, close=80.+i, high=81.+i, low=79.+i) for i in range(20)]
    rows = prefix+rows
    for i, p in enumerate(rows):
        p["bollinger"] = {"bandwidth20_pct": 10-i*.1}
    result, _ = structure(rows)
    assert result["background"] == "uptrend_pause"
    assert result["conditions"]["bandwidth_contraction"] == "pass"
    assert result["measurements"]["background_move_atr"] > 1


def test_corporate_action_volume_unknown_and_rebase_preserves_ratios():
    rows = box()
    event = point(30, open=103., close=105., high=106., low=102., volume=140.)
    dates = [p["time"] for p in rows+[event]]
    context = {"basis_ready": True, "calendar_known": True, "sessions": dates, "eligible_dates": dates,
        "action_dates": [rows[-5]["time"]]}
    anchor = structure(rows)[0]["structure"]
    result, _ = replay_consolidation(points=rows+[event], structure=anchor, parameters=PARAMETERS, settings=config(), context=context)
    assert result["phase"] == "BREAKOUT_ATTEMPT" and "CONSOLIDATION_VOLUME_UNKNOWN" in result["reasons"]
    original = structure(rows)[0]
    scaled = [{**p, **{key: p[key]/2 for key in ("open", "high", "low", "close")}, "atr": {"atr14": 1.}} for p in rows]
    rebased = structure(scaled)[0]
    assert rebased["structure"].structure_id == original["structure"].structure_id
    assert rebased["structure"].upper == original["structure"].upper/2
    assert rebased["patterns"] == original["patterns"]
    assert rebased["measurements"]["width_atr"] == original["measurements"]["width_atr"]
