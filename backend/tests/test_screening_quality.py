"""Strategy-quality regression cases; all inputs are synthetic completed bars."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.research.multi_strategy import evaluate_screens
from app.research.screening_contract import MultiStrategySettings, QUALITY_POLICY


PARAMETERS = SimpleNamespace(atr_period=14, ma_medium_key="ma20")


def point(i, **updates):
    return {"time": str(date(2026, 9, 1) + timedelta(days=i)), "open": 100., "close": 100.,
        "high": 103., "low": 97., "volume": 100., "turnover": 100000000.,
        "ma": {"ma20": 100.}, "atr": {"atr14": 2.}, **updates}


def screen(rows, **kwargs):
    config = kwargs.pop("settings", MultiStrategySettings(quality={}))
    return evaluate_screens(symbol="TEST", points=rows, swings=kwargs.pop("swings", {}),
        parameters=PARAMETERS, settings=config, **kwargs)


def family(result, name):
    return next(s for s in result[0] if s.family == name)


def test_quality_opt_in_preserves_legacy_serialization_and_hash():
    config = MultiStrategySettings()
    assert "quality" not in config.model_dump(mode="json")
    assert config.revision == "e3c952bfdea9cbfad390838527cbf83ea13cf06d7710a3cd0a5b8ce7cf87f32f"
    assert MultiStrategySettings.model_validate_json(config.model_dump_json()) == config
    assert MultiStrategySettings(quality={}).revision != config.revision


@pytest.mark.parametrize("quality", [{"range_minimum_alternations": 20},
    {"time_exit_sessions": 40}, {"reversal_plan": {"minimum_stop_atr": 5, "maximum_stop_atr": 4}},
    {"trailing_atr": float("nan")}, {"volume_followup_sessions": 0}])
def test_invalid_quality_settings_rejected(quality):
    with pytest.raises(ValidationError):
        MultiStrategySettings(quality=quality)


@pytest.mark.parametrize("sign", [1, -1])
def test_volume_event_survives_normal_volume_breakout_and_retest(sign):
    rows = [point(i) for i in range(30)]
    rows[-1].update(close=102.5, high=103., low=99., volume=300.)
    rows.extend([point(30, open=103., close=105., high=106., low=102.),
                 point(31, open=104., close=104., high=105., low=102.8)])
    if sign == -1:
        rows = [{**p, "open": 200-p["open"], "close": 200-p["close"],
                 "high": 200-p["low"], "low": 200-p["high"]} for p in rows]
    event = family(screen(rows[:30]), "volume")
    assert event.state == "triggered" and not event.plan_ready and event.direction == sign
    breakout = family(screen(rows[:31], previous_volume=event), "volume")
    assert breakout.state == "confirmed" and breakout.plan_ready
    assert breakout.event_id == event.event_id and breakout.anchor_start == event.anchor_start
    retest = family(screen(rows, previous_volume=breakout), "volume")
    assert retest.state == "retest_held" and retest.event_id == event.event_id
    assert retest.policy == QUALITY_POLICY
    failed_row = point(32, open=102., close=102., high=102.5, low=101.) if sign == 1 else point(32, open=98., close=98., high=99., low=97.5)
    failed = family(screen([*rows, failed_row], previous_volume=retest), "volume")
    assert failed.state == "invalidated" and not failed.plan_ready
    assert event.state == "triggered"


def test_volume_retest_mode_and_expiry_do_not_reset_on_more_volume():
    config = MultiStrategySettings(quality={"volume_entry_mode": "retest", "volume_followup_sessions": 1})
    rows = [point(i) for i in range(30)]
    rows[-1].update(open=103., close=105., high=106., low=102., volume=300.)
    event = family(screen(rows, settings=config), "volume")
    assert event.state == "confirmed" and not event.plan_ready
    rows += [point(30, open=105., close=105., high=106., low=104., volume=400.),
             point(31, open=105., close=105., high=106., low=104., volume=400.)]
    expired = family(screen(rows, settings=config, previous_volume=event), "volume")
    assert expired.event_id == event.event_id and expired.state == "expired" and not expired.plan_ready


def test_range_requires_alternating_sides_not_monotonic_or_unordered_bars():
    rising = []
    for i in range(30):
        close = 97.5 + 5*i/29
        rising.append(point(i, open=close, close=close, high=close+1, low=close-1))
    assert family(screen(rising, settings=MultiStrategySettings()), "range")
    assert not any(s.family == "range" for s in screen(rising)[0])
    assert not any(s.family == "range" for s in screen([point(i) for i in range(30)])[0])


def test_true_range_followup_and_missing_anchor_atr():
    rows = [point(i, high=101., low=99.) for i in range(30)]
    for i in [9, 17, 25]:
        rows[i].update(open=102., close=102., high=103., low=101.)
    for i in [13, 21, 28]:
        rows[i].update(open=98., close=98., high=99., low=97.)
    event = family(screen(rows), "range")
    assert event.metrics["alternating_touches"] >= 3 and not event.plan_ready
    rows.append(point(30, open=103., close=105., high=106., low=102.))
    breakout = family(screen(rows, previous_range=event), "range")
    assert breakout.state == "confirmed" and not breakout.plan_ready
    rows.append(point(31, open=104., close=104., high=105., low=102.8))
    assert family(screen(rows, previous_range=breakout), "range").plan_ready
    rows[28]["atr"] = {}
    assert screen(rows, previous_range=breakout)[1]["range"]["status"] == "data_blocked"


def test_reversal_probe_reclaim_age_and_broken_structure():
    rows = [point(i) for i in range(30)]
    rows[-2].update(open=80., close=80., high=81., low=79.)
    rows[-1].update(open=80., close=80., high=81., low=79.)
    pivot = {"type": "low", "price": 79., "pivot_time": rows[-10]["time"], "confirmed_at": rows[-8]["time"]}
    swings = {"pivots": [pivot]}
    assert family(screen(rows, swings=swings), "reversal").plan_ready
    reclaim = MultiStrategySettings(quality={"reversal_entry_mode": "reclaim"})
    assert not family(screen(rows, swings=swings, settings=reclaim), "reversal").plan_ready
    rows[-2].update(open=79.5, close=79.5, high=79.5, low=79.)
    assert family(screen(rows, swings=swings, settings=reclaim), "reversal").plan_ready
    rows[-3].update(open=78., close=78., high=79., low=77.)
    assert not any(s.family == "reversal" for s in screen(rows, swings=swings)[0])
    old = MultiStrategySettings(quality={"structure_maximum_age_sessions": 5})
    assert not any(s.family == "reversal" for s in screen(rows, swings=swings, settings=old)[0])


def setup_fixture(*, fib_only=False):
    from decimal import Decimal
    from app.research.screening_contract import ScreeningSignal
    config = MultiStrategySettings(quality={}, plan={"lot_size": 1})
    zones = []
    levels = []
    for name, low, high, side in [("entry", 98., 99., "downside"), ("tp1", 104., 105., "upside"), ("tp2", 110., 111., "upside")]:
        zones.append({"zone_id": name, "lower_bound": low, "upper_bound": high, "scanner_eligible": True,
            "geometry_status": "ready", "side": side, "timeframes": ["daily"], "evidence_ids": [name]})
        levels.append({"evidence_id": name, "timeframe": "daily", "evidence_state": "derived",
            "source_type": "fibonacci" if fib_only and name != "entry" else "support_resistance"})
    item = SimpleNamespace(stock_id="2330", price_map=SimpleNamespace(payload={"zones": zones, "levels": levels}),
        bars=SimpleNamespace(bars=[SimpleNamespace(close_price=100., turnover_value=100000000., turnover_currency="TWD") for _ in range(21)]))
    signal = ScreeningSignal(policy=QUALITY_POLICY, family="reversal", settings_revision=config.revision,
        event_id="test", direction=1, state="triggered", label="test", basis_date=date(2026, 11, 13),
        anchor_start=date(2026, 11, 6), anchor_end=date(2026, 11, 10), rank_value=2,
        metrics={"atr": 2., "structure_price": 98.5, "entry_mode": "structure_probe"},
        reason_codes=(), counter_evidence=(), plan_ready=True)
    risk = SimpleNamespace(risk_budget_twd=Decimal(10000), max_notional_twd=Decimal(1000000), lot_size=1)
    return item, signal, config, risk


def test_targets_require_structural_evidence_and_do_not_skip_near_obstacles():
    from app.research.screening_setup import build_setup
    item, signal, config, risk = setup_fixture(fib_only=True)
    with pytest.raises(ValueError, match="TWO_STRUCTURAL_TARGETS"):
        build_setup(item, signal, config.plan, risk, quality=config.quality)
    item, signal, config, risk = setup_fixture()
    plan = build_setup(item, signal, config.plan, risk, quality=config.quality)
    assert plan["prices"] == [99., 96., 104., 110.]
    assert plan["quality"]["stop_distance_atr"] == 1.5
    assert plan["quality"]["average_turnover_twd"] == 100000000.
    assert plan["quality"]["net_qualification"] == "unknown"
    item.price_map.payload["zones"].append({"zone_id": "fib", "lower_bound": 100., "upper_bound": 101.,
        "scanner_eligible": True, "geometry_status": "ready", "side": "upside", "timeframes": ["daily"], "evidence_ids": ["fib"]})
    with pytest.raises(ValueError, match="NEAR_OBSTACLE"):
        build_setup(item, signal, config.plan, risk, quality=config.quality)


def test_liquidity_capacity_excludes_burst_day_and_unknown_is_blocked():
    from app.research.screening_setup import build_setup
    item, signal, config, risk = setup_fixture()
    for bar in item.bars.bars[:-1]:
        bar.turnover_value = 100000.
    item.bars.bars[-1].turnover_value = 1e9
    plan = build_setup(item, signal, config.plan, risk, quality=config.quality)
    assert plan["shares"] * plan["prices"][0] <= 5000.
    item.bars.bars[0].turnover_value = None
    with pytest.raises(ValueError, match="LIQUIDITY_HISTORY_UNKNOWN"):
        build_setup(item, signal, config.plan, risk, quality=config.quality)


def managed_version(**management):
    import json
    from app.research.trade_proposal import PaperStrategy, PaperCosts
    _, signal, _, _ = setup_fixture()
    strategy = PaperStrategy(version="tw.screening.reversal.v2", direction=1, mode="aggressive", entry_rule="next_open",
        entry_price=100, stop_price=95, targets=({"price": 110, "fraction": .5}, {"price": 120, "fraction": .5}),
        shares=1000, thesis="fixture", paper_eligibility="eligible", qualification_refs=("fixture",),
        screening=signal, management={"entry_atr": 2, **management})
    return SimpleNamespace(strategy=strategy, costs=PaperCosts(version="unknown"), initial_risk_amount=5000,
        evidence=SimpleNamespace(items=[SimpleNamespace(snapshot_json=json.dumps({"screening_settings": MultiStrategySettings(quality={}).model_dump(mode="json")}))]),
        mid_swing=SimpleNamespace(entry_validity_sessions=5))


def test_observation_horizon_does_not_invent_a_fill_or_expiry_exit():
    from app.research.paper_outcome import _paper_assessment
    from test_research_trade_journal import bar
    version = managed_version()
    result = _paper_assessment(version, [bar(date(2026, 11, 16))], True)
    assert result["state"] == "open_at_observation_limit"
    assert result["gross_pnl"] is None and result["trade_r"] is None and not result["exits"]
    assert result["unrealized_gross_pnl"] == 2000


def test_close_invalidation_executes_next_open_not_prior_close():
    from app.research.paper_outcome import _paper_assessment
    from test_research_trade_journal import bar
    version = managed_version(close_invalidation_level=99)
    first = bar(date(2026, 11, 16), low_price=97, close_price=98)
    pending = _paper_assessment(version, [first], True)
    assert pending["pending_next_open_exit"] == "structure_exit" and not pending["exits"]
    result = _paper_assessment(version, [first, bar(date(2026, 11, 17), open_price=96, low_price=94)], True)
    assert result["exits"][0]["price"] == 96 and result["gross_pnl"] == -4000
    assert result["state"] == "structure_exit"


def test_tp1_protection_changes_only_next_bar_and_never_widens():
    from app.research.paper_outcome import _paper_assessment
    from test_research_trade_journal import bar
    version = managed_version(after_first_target="breakeven", trailing_atr=2.5)
    first = bar(date(2026, 11, 16), high_price=111, low_price=99, close_price=110)
    partial = _paper_assessment(version, [first], True)
    assert partial["remaining_fraction"] == .5 and partial["next_stop_price"] == 106
    # Low=99 preceded the newly established stop in an unknowable daily path;
    # it cannot retroactively stop the remaining half at 106 on the same day.
    assert len(partial["exits"]) == 1
    result = _paper_assessment(version, [first, bar(date(2026, 11, 17), open_price=105, high_price=108, low_price=104, close_price=107)], True)
    assert result["exits"][-1]["price"] == 105 and result["exits"][-1]["kind"] == "stop"
    assert result["gross_pnl"] == 7500 and result["net_pnl"] is None


def test_explicit_time_exit_and_same_bar_ambiguity():
    from app.research.paper_outcome import _paper_assessment
    from test_research_trade_journal import bar
    version = managed_version(time_exit_sessions=1)
    first = bar(date(2026, 11, 16))
    assert _paper_assessment(version, [first], True)["pending_next_open_exit"] == "time_exit"
    result = _paper_assessment(version, [first, bar(date(2026, 11, 17), open_price=101)], True)
    assert result["state"] == "time_exit" and result["exits"][0]["price"] == 101
    ambiguous = _paper_assessment(version, [bar(date(2026, 11, 16), high_price=111, low_price=94)], True)
    assert ambiguous["state"] == "ambiguous" and ambiguous["gross_pnl"] is None


def test_gap_inside_bracket_still_obeys_same_atr_quality_as_monitor():
    from app.research.paper_outcome import _paper_assessment
    from app.research.screening_management import entry_quality_failure
    from test_research_trade_journal import bar
    version = managed_version()
    assert entry_quality_failure(version.strategy, 104, MultiStrategySettings(quality={})) == "SCREENING_CURRENT_QUALITY_OUTSIDE_BOUNDS"
    result = _paper_assessment(version, [bar(date(2026, 11, 16), open_price=104, low_price=103, high_price=106, close_price=105)], True)
    assert result["state"] == "entry_quality_unresolved" and result["gross_pnl"] is None
    assert result["fill_assessment"] == "unknown"
