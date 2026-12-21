"""Synthetic causal fixtures; no provider calls and no performance claims."""
from datetime import date, timedelta
from math import sin
from statistics import median, stdev
from types import SimpleNamespace

import pytest

from app.research.multi_strategy import evaluate_screens
from app.research.screening_contract import MultiStrategySettings
from app.research.screening_left_reversal import return_distributions
from test_screening_quality import point, setup_fixture, managed_version

PARAMETERS = SimpleNamespace(atr_period=14, ma_medium_key="ma20", ma_short_key="ma5")


def history(amplitude=.2, sign=1):
    rows = []
    for i in range(300):
        close = 100 + amplitude*(sin(i*.27) + .5*sin(i*.067)) if i < 279 else 100.
        rows.append(point(i, open=close, close=close, high=close+.05, low=close-.05))
    # Same 5% adverse episode. The confirmed swing is known before observation.
    for i in range(295, 300):
        rows[i].update(open=95., close=95., low=94.8, high=95.05)
    rows[295]["low"] = 94.5
    if sign == -1:
        rows = [{**p, "open": 200-p["open"], "close": 200-p["close"],
            "high": 200-p["low"], "low": 200-p["high"]} for p in rows]
    pivot = {"type": "low" if sign == 1 else "high", "price": 94.5 if sign == 1 else 105.5,
        "pivot_time": rows[295]["time"], "confirmed_at": rows[297]["time"]}
    return rows, {"pivots": [pivot]}


def config(**updates):
    return MultiStrategySettings(quality={"structure_break_margin_atr": .2}, directions={}, left_reversal=updates)


def screen(rows, swings, policy=None, previous=(), **kwargs):
    return evaluate_screens(symbol="FIXTURE", points=rows, swings=swings, parameters=PARAMETERS,
        settings=policy or config(), previous_reversals=previous, **kwargs)


def left(result, sign=1):
    return next(s for s in result[0] if s.family == "reversal" and s.direction == sign)


@pytest.mark.parametrize("sign", [1, -1])
def test_same_five_percent_is_abnormal_only_for_low_volatility(sign):
    low, pivots = history(.2, sign)
    high, high_pivots = history(12, sign)
    signal = left(screen(low, pivots), sign)
    assert signal.reversal_evidence.benchmark == {}
    assert signal.reversal_evidence.conditions["historical_tail"] == "pass"
    assert signal.research_category == ("LEFT_LONG" if sign == 1 else "LEFT_SHORT")
    assert not any(s.family == "reversal" for s in screen(high, high_pivots)[0])
    assert "LEFT_RETURN_NOT_IN_HISTORICAL_TAIL" in screen(high, high_pivots)[1]["reversal"]["reasons"]


def test_current_atr_cannot_dilute_prior_or_median_baseline_and_formula_is_checkable():
    rows, pivots = history()
    normal = left(screen(rows, pivots))
    rows[-1]["atr"] = {"atr14": 30.}
    inflated = left(screen(rows, pivots))
    evidence = inflated.reversal_evidence
    assert evidence.atr_baseline == normal.reversal_evidence.atr_baseline == 2
    assert evidence.atr_expansion_ratio == 15
    assert evidence.atr_median == median(p["atr"]["atr14"] for p in rows[-21:-1])
    assert left(screen(rows, pivots, config(atr_baseline="median"))).metrics["atr"] == 2
    for result in evidence.distributions:
        h, end = result.sessions, len(rows)-1-result.sessions
        values = [100*(rows[i]["close"]/rows[i-h]["close"]-1) for i in range(max(h, end-251), end+1)]
        assert result.standard_deviation_pct == pytest.approx(stdev(values))
        assert result.sample_count == len(values)
        assert result.sample_end <= date.fromisoformat(rows[-h-1]["time"])
        assert result.current_return_pct == pytest.approx(100*(rows[-1]["close"]/rows[-h-1]["close"]-1))


def test_no_future_pivot_missing_history_and_unknown_calendar():
    rows, pivots = history()
    pivots["pivots"][0]["confirmed_at"] = str(date.fromisoformat(rows[-1]["time"])+timedelta(days=1))
    assert not any(s.family == "reversal" for s in screen(rows, pivots)[0])
    assert screen(rows[:30], {})[1]["reversal"]["status"] == "data_blocked"
    assert screen(rows, {}, event_context={})[1]["reversal"]["status"] == "data_blocked"
    rows[-2]["atr"] = {}
    assert "LEFT_PRIOR_ATR_MISSING" in screen(rows, {})[1]["reversal"]["reasons"]


def test_baseline_excludes_entire_current_window_and_zero_variance_is_not_fake_z():
    rows, _ = history()
    first = return_distributions(rows, config().left_reversal)[-1]
    changed = [dict(p) for p in rows]
    for p in changed[-20:]:
        p["close"] *= 1.1
    second = return_distributions(changed, config().left_reversal)[-1]
    assert second.standard_deviation_pct == first.standard_deviation_pct
    assert second.mean_pct == first.mean_pct
    constant = return_distributions([point(i) for i in range(300)], config().left_reversal)
    assert all(d.z_score is None and d.percentile == .5 for d in constant)


@pytest.mark.parametrize("sign", [1, -1])
def test_same_event_zero_rebound_stalls_then_volume_breaks_without_exit(sign):
    rows, pivots = history(sign=sign)
    for p in rows[-2:]:
        p["high" if sign == 1 else "low"] = p["close"]
    signal = left(screen(rows, pivots), sign)
    initial_age = signal.reversal_evidence.reaction.completed_sessions
    original = signal.model_dump_json()
    for count in range(1, 12):
        close = 95. if sign == 1 else 105.
        row = point(299+count, open=close, close=close, high=close, low=close)
        if count == 11:
            close = 93. if sign == 1 else 107.
            row.update(open=close, close=close, high=close, low=close, volume=400.)
        rows.append(row)
        current = left(screen(rows, pivots, previous=(signal,)), sign)
        reaction = current.reversal_evidence.reaction
        assert current.event_id == signal.event_id
        assert reaction.completed_sessions == count + initial_age
        assert reaction.action == "review_only"
        if count + initial_age in (3, 5, 10):
            assert reaction.checkpoints[str(count + initial_age)] == "stalled"
            assert reaction.mfe_atr == 0
        if count == 11:
            assert reaction.status == "invalidated" and not current.plan_ready
            assert "LEFT_HIGH_VOLUME_STRUCTURE_BREACH" in reaction.reason_codes
    assert signal.model_dump_json() == original
    assert left(screen(rows, pivots, previous=(signal,)), sign).event_id == signal.event_id


def test_candle_mirror_and_no_oscillator_reversal_requirement():
    long_rows, long_pivots = history()
    short_rows, short_pivots = history(sign=-1)
    a = left(screen(long_rows, long_pivots)).reversal_evidence.candle
    b = left(screen(short_rows, short_pivots), -1).reversal_evidence.candle
    assert a["lower_wick_atr"] == b["upper_wick_atr"]
    assert a["clv"] == pytest.approx(-b["clv"])
    assert a["body_atr"] == b["body_atr"]


def price_fixture():
    item, signal, _, _ = setup_fixture()
    policy = config()
    rows, pivots = history()
    evidence = left(screen(rows, pivots)).reversal_evidence
    signal = signal.model_copy(update={"reversal_evidence": evidence, "settings_revision": policy.revision})
    item.price_map.payload["zones"].append({"zone_id": "deep", "lower_bound": 93., "upper_bound": 95.,
        "scanner_eligible": True, "geometry_status": "ready", "side": "downside", "timeframes": ["daily"], "evidence_ids": ["deep"]})
    item.price_map.payload["levels"].append({"evidence_id": "deep", "timeframe": "daily", "evidence_state": "observed", "source_type": "swing_low"})
    return item, signal, policy


def test_true_two_structure_scenarios_independent_risk_and_no_widening():
    from app.research.screening_setup import build_price_research, build_setup
    from app.research.mid_swing import MidSwingRisk
    item, signal, policy = price_fixture()
    result = build_price_research(item, signal, policy)
    a, b = result.scenarios
    assert [a.scenario_id, b.scenario_id] == ["S1", "S2"]
    assert (a.entry, a.stop, b.entry, b.stop) == (99, 96, 95, 91)
    assert a.suggested_shares != b.suggested_shares
    plan = build_setup(item, signal, policy.plan, MidSwingRisk(risk_budget_twd=10000), quality=policy.quality)
    assert plan["prices"][1] == a.stop
    assert plan["management"]["close_invalidation_action"] == "warning_only"
    item.bars.bars[-1].close_price = 92
    assert build_price_research(item, signal, policy).scenarios[0].invalidated
    assert plan["prices"][1] == a.stop


def test_low_rr_one_target_or_unaffordable_lot_retains_price_research():
    from app.research.screening_setup import build_price_research
    item, signal, policy = price_fixture()
    policy = policy.model_copy(update={"plan": policy.plan.model_copy(update={"max_notional_twd": 10.})})
    item.price_map.payload["zones"] = [z for z in item.price_map.payload["zones"] if z["zone_id"] not in {"tp2", "deep"}]
    result = build_price_research(item, signal, policy)
    assert result.status == "available" and len(result.scenarios) == 1
    scenario = result.scenarios[0]
    assert len(scenario.targets) == 1 and scenario.theoretical_weighted_gross_rr is None
    assert scenario.suggested_shares == 0 and scenario.qualification == "watching"
    assert "LEFT_SECOND_STRUCTURE_UNKNOWN" in result.reason_codes
    assert "SCREENING_RISK_BUDGET_TOO_SMALL" in scenario.reason_codes
    item.price_map.payload["levels"] = []
    assert build_price_research(item, signal, policy).status == "data_unknown"


def test_soft_warning_does_not_become_paper_exit_and_old_hash_stays_unchanged():
    from app.research.screening_management import close_invalidated
    version = managed_version(close_invalidation_level=99, close_invalidation_action="warning_only")
    assert not close_invalidated(version.strategy, 98)
    assert close_invalidated(version.strategy, 98, include_warning=True)
    legacy = managed_version(close_invalidation_level=99)
    assert close_invalidated(legacy.strategy, 98)
    assert "close_invalidation_action" not in legacy.strategy.management.model_dump()
    assert MultiStrategySettings().version == 4


def test_other_families_keep_classification_when_left_extension_enabled():
    rows, pivots = history()
    rows[-1]["volume"] = 500.
    base = config().model_copy(update={"reversal": config().reversal.model_copy(update={"enabled": False})})
    old, _ = screen(rows, pivots, base)
    new, _ = screen(rows, pivots)
    project = lambda signals: [s.model_dump(exclude={"settings_revision"}) for s in signals if s.family != "reversal"]
    assert project(old) == project(new)


def test_unknown_session_is_excluded_without_discarding_valid_history():
    rows, _ = history()
    days = [p["time"] for p in rows]
    context = {"sessions": days, "eligible_dates": days, "unknown_dates": [days[100]]}
    values = return_distributions(rows, config().left_reversal, context)
    assert all(v.status == "available" and v.excluded_sample_count > 0 for v in values)
    context["unknown_dates"] = [days[-2]]
    assert all(v.status == "data_unknown" for v in return_distributions(rows, config().left_reversal, context))


def test_price_short_is_exact_mirror_with_true_resistance_sources():
    from app.research.screening_setup import build_price_research
    item, signal, policy = price_fixture()
    long = build_price_research(item, signal, policy)
    for zone in item.price_map.payload["zones"]:
        zone["lower_bound"], zone["upper_bound"] = 200-zone["upper_bound"], 200-zone["lower_bound"]
        zone["side"] = "upside" if zone["side"] == "downside" else "downside"
    signal = signal.model_copy(update={"direction": -1, "metrics": {**signal.metrics, "structure_price": 101.5}})
    short = build_price_research(item, signal, policy)
    for a, b in zip(long.scenarios, short.scenarios):
        assert b.scenario_id == a.scenario_id.replace("S", "R")
        assert b.entry == 200-a.entry and b.stop == 200-a.stop
        assert b.target_gross_rr == pytest.approx(a.target_gross_rr)


def test_watching_sizing_stays_within_budget_when_second_target_is_missing():
    from app.research.screening_setup import build_price_research, build_setup
    from app.research.mid_swing import MidSwingRisk
    item, signal, policy = price_fixture()
    item.price_map.payload["zones"] = [z for z in item.price_map.payload["zones"] if z["zone_id"] != "tp2"]
    for scenario in build_price_research(item, signal, policy).scenarios:
        assert scenario.gross_risk_twd <= policy.plan.risk_budget_twd
        assert scenario.suggested_shares * scenario.entry <= policy.plan.max_notional_twd
        assert scenario.suggested_shares % policy.plan.lot_size == 0
    with pytest.raises(ValueError, match="SCENARIO_INVALID"):
        build_setup(item, signal, policy.plan, MidSwingRisk(risk_budget_twd=10000), quality=policy.quality, scenario_id="R2")


def test_failed_anchor_can_yield_only_to_a_new_confirmed_structure():
    rows, pivots = history()
    original = left(screen(rows, pivots))
    rows.extend(point(i, open=93., close=93., low=92.8, high=93.05) for i in range(300, 304))
    rows[300]["low"] = 92.5
    failed = left(screen(rows, pivots, previous=(original,)))
    assert failed.event_id == original.event_id and failed.state == "invalidated"
    pivots["pivots"].append({"type": "low", "price": 92.5,
        "pivot_time": rows[300]["time"], "confirmed_at": rows[302]["time"]})
    fresh = left(screen(rows, pivots, previous=(failed,)))
    assert fresh.event_id != original.event_id and fresh.anchor_start > original.anchor_start
    assert fresh.state != "invalidated"


def test_observation_monitor_replays_current_completed_bars_with_frozen_settings(monkeypatch):
    import json
    from datetime import datetime, timezone
    from app.market import tw_bar_service, tw_technical_service, technical_parameters, technical_evidence
    from app.research import proposal_monitor, observation_screening
    rows, pivots = history()
    signal = left(screen(rows, pivots))
    for p in rows[-2:]:
        p["high"] = p["close"]
    rows.extend(point(i, open=95., close=95., low=95., high=95.) for i in range(300, 309))
    frozen = {"observation": {"settings": {"screening": config().model_dump(mode="json")}, "technical_parameter_revision": "fixed"}}
    version = SimpleNamespace(symbol="FIXTURE", strategy=SimpleNamespace(screening=signal),
        evidence=SimpleNamespace(items=[SimpleNamespace(snapshot_json=json.dumps(frozen))]))
    before = signal.model_dump_json()
    parameters = SimpleNamespace(**vars(PARAMETERS), revision="fixed")
    monkeypatch.setattr(technical_parameters, "get_technical_analysis_parameters", lambda: parameters)
    # The frozen fixture contains only reversal parameters. Exercise the same
    # seed owner as screening and verify the monitor consumes its exact limit.
    monkeypatch.setattr(technical_evidence, "daily_research_seed_bars", lambda p: 731 if p is parameters else 0)
    def read_bars(self, **kwargs):
        assert kwargs["limit"] == 731 and not kwargs["include_partial"]
        return rows
    monkeypatch.setattr(tw_bar_service.TaiwanBarService, "read_bars", read_bars)
    monkeypatch.setattr(tw_technical_service.TaiwanTechnicalService, "calculate", lambda self, *a, **kw: SimpleNamespace(decision_usable=True))
    monkeypatch.setattr(observation_screening, "_event_points", lambda *a: rows)
    days = [p["time"] for p in rows]
    monkeypatch.setattr(observation_screening, "_event_context", lambda *a: dict(basis_ready=True, atr_usable=True,
        calendar_known=True, sessions=days, eligible_dates=days, unknown_dates=[], reason_codes=[]))
    reaction, _ = proposal_monitor._left_observation_reaction(None, version, datetime.now(timezone.utc))
    assert reaction["completed_sessions"] == 11
    assert reaction["checkpoints"] == {"3": "stalled", "5": "stalled", "10": "stalled"}
    assert reaction["mfe_atr"] == 0 and reaction["action"] == "review_only"
    assert signal.model_dump_json() == before
    parameters.revision = "changed"
    unknown, _ = proposal_monitor._left_observation_reaction(None, version, datetime.now(timezone.utc))
    assert unknown["status"] == "data_unknown" and "LEFT_FROZEN_PARAMETER_REVISION_CHANGED" in unknown["reason_codes"]


def test_journal_preserves_old_head_and_http_current_job_is_separate(engine, monkeypatch, api):
    import json
    from datetime import datetime, time, timezone
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from app.db.models import JobRun
    from app.research import trade_journal as journal, trade_journal_http_service as http
    from app.jobs import tw_program_nomination as jobs
    from app.research.trade_proposal import ObservationStrategy
    from test_research_trade_journal import evidence
    from app.research.screening_setup import build_price_research
    item, _, policy = price_fixture()
    rows, pivots = history()
    signal = left(screen(rows, pivots, policy))
    signal = signal.model_copy(update={"price_research": build_price_research(item, signal, policy)})
    stamp = datetime.combine(signal.basis_date, time(12), timezone.utc)
    monkeypatch.setattr(http, "utc_now", lambda: stamp+timedelta(days=2))
    monkeypatch.setattr(jobs, "utc_now", lambda: stamp+timedelta(days=2))
    JobRun.__table__.create(engine)
    with Session(engine) as db:
        versions = []
        for day in range(2):
            current = signal.model_copy(update={"basis_date": signal.basis_date+timedelta(days=day)})
            frozen = evidence().model_copy(update={"as_of_trade_date": current.basis_date, "cutoff": stamp+timedelta(days=day)})
            versions.append(journal.create_observation(db, symbol="2330", evidence=frozen, creation_id=f"left-{day}",
                now=stamp+timedelta(days=day), strategy=ObservationStrategy(version="tw.research.observation.v2",
                    direction=1, screening=current, thesis="synthetic left research")))
        db.add(JobRun(job_type=jobs.JOB_TYPE, target="left-1", status="success", created_at=stamp,
            result_json=json.dumps({"status": "watching", "price_research": signal.price_research.model_dump(mode="json")})))
        db.commit()
        original = versions[0].model_dump_json()
        db.execute(text("PRAGMA query_only=ON"))
        heads = journal.list_proposal_heads(db, as_of=stamp+timedelta(days=2), limit=20, offset=0, latest_events=True)
        assert len(heads) == 1 and heads[0].creation_id == "left-1"
        from app.research import left_shortlist
        monkeypatch.setattr(left_shortlist, "latest_completed_taiwan_session_date", lambda _: current.basis_date)
        monkeypatch.setattr(left_shortlist, "build_tw_intraday_screening_snapshot", lambda *a, **kw: {"rows": []})
        shortlist = http.read_list(db, view="left_shortlist", ai_scope=True)
        assert shortlist.event_heads == 1 and shortlist.symbol_count == 1
        assert not shortlist.items and sum(shortlist.excluded.values()) == 1
        read = http.read_at(db, "left-1")
        assert read.program_analysis["result"]["price_research"]["version"] == "tw.left_price_research.v1"
        client, _, _ = api
        response = client.get("/api/research/trade-proposals/left-1")
        assert response.status_code == 200
        assert response.body["program_analysis"]["result"]["price_research"] == read.program_analysis["result"]["price_research"]
        assert response.body["proposal"]["evidence_hash"] == versions[1].evidence_hash
        assert http.read_at(db, "left-1", decision_at=stamp+timedelta(days=1)).program_analysis is None
        assert journal.list_versions(db, creation_id="left-0", as_of=stamp+timedelta(days=2))[0].model_dump_json() == original


def test_left_shortlist_deduplicates_before_limit_and_rejects_stale_price(monkeypatch):
    from datetime import datetime, timezone
    from app.research import left_shortlist as module
    now = datetime(2026, 12, 21, 2, tzinfo=timezone.utc)
    def head(symbol, upper):
        zone = SimpleNamespace(scenario_id="S1", lower_bound=95, upper_bound=upper,
            invalidation=94, invalidated=False, qualification="watching", reason_codes=())
        signal = SimpleNamespace(metrics={"close": 99}, state="triggered", event_id="event",
            price_research=SimpleNamespace(status="available", scenarios=[zone]))
        return SimpleNamespace(symbol=symbol, screening=signal, status="proposed", stock_name=symbol,
            recorded_at=now, creation_id=symbol, revision_id=str(upper), reason_codes=())
    heads = [head("A", 95), head("B", 97), head("A", 99), head("C", 100)]
    monkeypatch.setattr(module, "current_left_summaries", lambda *a, **kw: heads)
    def snapshot(db, *, generated_at, parameters):
        assert parameters["universe"]["stock_ids"] == ["A", "B", "C"]
        return {"rows": [dict(stock_id=s, current_price=100, low_price=98, price_as_of=now,
            has_actual_trade=True, short_horizon_usable=s != "C", trade_date=now.date(),
            request_session_phase="regular", price_invariant_status="balanced", previous_close=99,
            lineage={}, last_trade_recency="stale" if s == "C" else "current") for s in "ABC"]}
    monkeypatch.setattr(module, "build_tw_intraday_screening_snapshot", snapshot)
    result = module.read_left_shortlist(None, now=now, limit=1)
    assert result.eligible_count == 2 and not result.execution_ready
    assert result.excluded == {"DUPLICATE_SYMBOL": 1, "TRADE_STALE": 1}
    assert [(item["symbol"], item["distance_pct"]) for item in result.items] == [("A", 1)]


# Reuse the isolated migration fixture; no production engine is opened.
from test_research_trade_journal import engine  # noqa: E402,F401
from test_research_trade_journal_http import api  # noqa: E402,F401
