"""Causal three-family screening, frozen identity, and legacy Journal boundaries."""
from datetime import date, timedelta
from types import SimpleNamespace
import json

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.research.multi_strategy import evaluate_screens
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal
from app.research.observation_screening import TaiwanObservationSettings
from app.research import observation_screening as observation, trade_journal, trade_journal_http_service as http
from app.research.trade_proposal import ObservationStrategy, PaperStrategy, ProposalVersion
from test_research_trade_journal import engine, evidence, DECISION
from test_taiwan_mid_swing_scheduler import harness
from test_research_trade_journal_http import api, PREFIX, assert_read_only

PARAMETERS = SimpleNamespace(atr_period=14, ma_medium_key="ma20")


def points(count=30):
    return [{"time": str(date(2026, 9, 1) + timedelta(days=i)), "open": 100., "close": 100.,
             "high": 103., "low": 97., "volume": 100., "ma": {"ma20": 100.}, "atr": {"atr14": 2.}}
            for i in range(count)]


def evaluate(rows, *, config=None, previous=None, swings=None):
    return evaluate_screens(symbol="2330", points=rows, swings=swings or {}, parameters=PARAMETERS,
        settings=config or MultiStrategySettings(), previous_range=previous)


def by_family(signals):
    return {signal.family: signal for signal in signals}


def test_volume_excludes_candidate_and_zero_range_is_neutral():
    rows = points()
    rows[-1].update(volume=200., high=100., low=100.)
    signals, _ = evaluate(rows)
    signal = next(s for s in signals if s.family == "volume")
    assert signal.metrics["rvol"] == 2
    assert signal.metrics["baseline_volume"] == 100
    assert signal.direction == 0 and signal.metrics["close_fraction"] is None and not signal.plan_ready


@pytest.mark.parametrize("bad", [None, float("nan"), -1])
def test_missing_volume_is_unknown_without_blocking_range(bad):
    rows = points(); rows[-2]["volume"] = bad
    signals, families = evaluate(rows)
    assert families["volume"]["status"] == "data_blocked"
    assert any(s.family == "range" for s in signals)


@pytest.mark.parametrize("direction", [1, -1])
def test_left_reversal_does_not_require_positive_trend(direction):
    rows = points()
    close = 80 if direction == 1 else 120
    rows[-1].update(open=close, close=close, high=close+1, low=close-1)
    pivot = {"type": "low" if direction == 1 else "high", "price": close-direction,
             "pivot_time": rows[-10]["time"], "confirmed_at": rows[-8]["time"]}
    signals, _ = evaluate(rows, swings={"pivots": [pivot]})
    signal = next(s for s in signals if s.family == "reversal")
    assert signal.direction == direction and signal.plan_ready
    pivot["confirmed_at"] = str(date.fromisoformat(rows[-1]["time"]) + timedelta(days=1))
    assert not any(s.family == "reversal" for s in evaluate(rows, swings={"pivots": [pivot]})[0])


def test_range_and_volume_overlap_and_follow_same_frozen_range():
    rows = points()
    old = next(s for s in evaluate(rows)[0] if s.family == "range")
    breakout = {**rows[-1], "time": str(old.basis_date + timedelta(days=1)),
                "open": 103., "close": 105., "high": 106., "low": 102.5, "volume": 300.}
    signals, _ = evaluate([*rows, breakout], previous=old)
    assert {s.family for s in signals} >= {"volume", "range"}
    event = next(s for s in signals if s.family == "range")
    assert event.event_id == old.event_id and event.state == "confirmed" and event.direction == 1
    retest = {**breakout, "time": str(old.basis_date + timedelta(days=2)), "close": 104., "low": 102.8}
    held = next(s for s in evaluate([*rows, breakout, retest], previous=event)[0] if s.family == "range")
    assert held.state == "retest_held" and held.event_id == old.event_id
    fail = {**retest, "time": str(old.basis_date + timedelta(days=3)), "open": 102., "close": 102., "low": 101.}
    failed = next(s for s in evaluate([*rows, breakout, retest, fail], previous=held)[0] if s.family == "range")
    assert failed.state == "invalidated" and not failed.plan_ready
    assert old.state == "watching"  # Appending future bars cannot rewrite a frozen prior observation.


def test_range_touch_spacing_and_broad_box_without_squeeze():
    rows = points()
    assert next(s for s in evaluate(rows)[0] if s.family == "range").state == "watching"
    for row in rows[:-1]:
        row.update(high=101., low=99.)
    rows[-2].update(high=106., low=94.)
    assert not any(s.family == "range" for s in evaluate(rows)[0])


def test_parameters_disable_and_change_results_and_revision():
    rows = points(); rows[-1]["volume"] = 200
    initial = MultiStrategySettings()
    raised = MultiStrategySettings(volume={"minimum_rvol": 2.5})
    assert initial.revision != raised.revision
    assert any(s.family == "volume" for s in evaluate(rows, config=initial)[0])
    assert not any(s.family == "volume" for s in evaluate(rows, config=raised)[0])
    disabled = MultiStrategySettings(reversal={"enabled": False}, volume={"enabled": False}, range={"enabled": False})
    signals, families = evaluate(rows, config=disabled)
    assert signals == [] and all(row["status"] == "disabled" for row in families.values())


@pytest.mark.parametrize("config", [{"volume": {"lookback": 0}}, {"range": {"minimum_width_atr": 12}},
    {"range": {"lookback": 10, "minimum_touches": 5, "touch_spacing": 5}},
    {"plan": {"minimum_weighted_gross_rr": float("nan")}}])
def test_invalid_settings_fail_explicitly(config):
    with pytest.raises(ValidationError):
        MultiStrategySettings.model_validate(config)


def frozen_signal(family="volume", direction=0):
    return ScreeningSignal(family=family, settings_revision=MultiStrategySettings().revision, event_id="event-"+family,
        direction=direction, state="triggered", label="爆量方向未明", basis_date=DECISION.date(),
        anchor_start=DECISION.date(), anchor_end=DECISION.date(), rank_value=2,
        metrics={"rvol": 2}, reason_codes=("VOLUME_ANOMALY",), counter_evidence=())


def test_neutral_journal_classification_filter_and_legacy_hash(engine):
    original = ObservationStrategy(direction=1, thesis="legacy")
    assert "screening" not in original.model_dump(mode="json")
    with pytest.raises(ValidationError):
        ObservationStrategy(direction=0, thesis="legacy")
    with Session(engine) as db:
        for family in ("volume", "range"):
            signal = frozen_signal(family)
            trade_journal.create_observation(db, symbol="2330", evidence=evidence(), creation_id=family, now=DECISION,
                strategy=ObservationStrategy(version="tw.research.observation.v2", direction=0, thesis=signal.label, screening=signal))
        db.commit()
        rows = trade_journal.list_proposal_heads(db, as_of=DECISION, limit=1, offset=0,
            direction="neutral", screening_family="volume")
        assert len(rows) == 1 and rows[0].creation_id == "volume"
        assert http._proposal_summary(rows[0], DECISION).direction == "neutral"
        assert not http._proposal_read(rows[0], DECISION).promotion_supported
        assert ProposalVersion.model_validate_json(rows[0].model_dump_json()) == rows[0]


def test_neutral_program_analysis_stays_observation(engine):
    from app.jobs.tw_program_nomination import analyze
    with Session(engine) as db:
        source = trade_journal.create_observation(db, symbol="2330", evidence=evidence(), creation_id="neutral", now=DECISION,
            strategy=ObservationStrategy(version="tw.research.observation.v2", direction=0, thesis="volume", screening=frozen_signal()))
        db.commit()
        result = analyze(db, {"creation_id": source.creation_id, "evidence_hash": source.evidence_hash})
        assert result["status"] == "watching" and result["proposal_refs"] == [] and result["provider_calls"] == 0


def test_multi_save_is_idempotent_and_does_not_merge_families(engine, monkeypatch):
    from app.market import price_map_snapshot_repository as snapshots
    policy = TaiwanObservationSettings()
    monkeypatch.setattr(observation, "utc_now", lambda: DECISION)
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *a: {"2330": 7})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    assessment = {"policy": "tw.screening.three_families.v1", "decision_usable": True,
        "settings_revision": policy.revision, "technical_parameter_revision": "parameters",
        "technical_revisions": {"daily": "bars-1"}, "input_revision": 7, "external_revision": "ext",
        "qualified_directions": ["neutral"], "signals": [frozen_signal(f).model_dump(mode="json") for f in ("volume", "range")]}
    with Session(engine) as db:
        result = observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)
        assert result["created"] == 2
        assert observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)["deduplicated"] == 2


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("family", ["reversal", "volume", "range"])
@pytest.mark.parametrize("quality", [False, True])
def test_family_plan_uses_own_geometry_and_deduplicates_without_weekly_gate(engine, monkeypatch, family, sign, quality):
    from unittest.mock import Mock
    from app.market import price_map_snapshot_repository as snapshots
    from app.research import stock_nomination as nomination, mid_swing
    from app.research.trade_proposal import EvidenceItem, ProposalEvidence, canonical_json
    from test_mid_swing import install_nomination, zone
    from test_tw_swing_screening import _evidence, REQUESTED_AT, CUTOFF
    symbol = "2330" if sign == 1 else "6147"
    item = _evidence(symbol, falling=sign == -1)
    payload = dict(item.price_map.payload)
    payload["zones"] = ([zone("entry", 98, 99.5, "downside", "daily"), zone("tp1", 110, 112, "upside", "daily"),
        zone("tp2", 120, 122, "upside", "daily")] if sign == 1 else
        [zone("entry", 100.5, 102, "upside", "daily"), zone("tp1", 88, 90, "downside", "daily"), zone("tp2", 78, 80, "downside", "daily")])
    payload["levels"] = [{"evidence_id": name, "timeframe": "daily", "evidence_state": "derived",
        "source_type": "support_resistance"} for name in ("entry", "tp1", "tp2")]
    item = item.model_copy(update={"price_map": item.price_map.model_copy(update={"payload": payload})})
    install_nomination(monkeypatch, {symbol: item})
    monkeypatch.setattr(mid_swing, "read_period_maps", Mock(side_effect=AssertionError("No weekly gate")))
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *args: {symbol: 7})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    # Preserve real canonical/quality qualification but remove every F01 setup.
    real_screen = nomination.screen_tw_swing_candidates
    monkeypatch.setattr(nomination, "screen_tw_swing_candidates", lambda *a: real_screen(*a).model_copy(update={"candidates": ()}))
    config = TaiwanObservationSettings(screening={"quality": {} if quality else None,
        "plan": {"risk_budget_twd": 12000, "lot_size": 1}})
    signal = frozen_signal(family, sign).model_copy(update={"settings_revision": config.screening.revision,
        "plan_ready": True, "metrics": {"atr": 2., "structure_price": 99. if sign == 1 else 101.,
            "low": 99., "high": 101., "lower": 93. if sign == 1 else 101., "upper": 99. if sign == 1 else 107.}})
    if quality:
        signal = signal.model_copy(update={"policy": "tw.screening.three_families.v2", "metrics": {
            **signal.metrics, "entry_mode": "structure_probe" if family == "reversal" else "retest",
            "breakout_level": 99. if sign == 1 else 101.}})
    snapshot = {"observation": {"settings": config.model_dump(mode="json"), "input_revision": 7,
        "external_revision": "ext", "technical_parameter_revision": "test"}}
    frozen = ProposalEvidence(as_of_trade_date=CUTOFF, cutoff=REQUESTED_AT, price_basis="analysis",
        items=(EvidenceItem(source_ref="research.stock_nomination.v1", source_available_at=REQUESTED_AT,
            received_at=REQUESTED_AT, data_revision="test", snapshot_json=canonical_json(snapshot)),))
    request = nomination.StockNomination(stock_ids=(symbol,), direction="long" if sign == 1 else "short",
        strategy_profile="multi_strategy", horizon_sessions=20, as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT,
        risk=mid_swing.MidSwingRisk(risk_budget_twd=12000, lot_size=1, max_notional_twd=1000000))
    plan_ids = []
    with Session(engine) as db:
        for index in range(2):
            observation_row = trade_journal.create_observation(db, symbol=symbol, evidence=frozen, now=REQUESTED_AT,
                creation_id=f"observation-{index}", strategy=ObservationStrategy(version="tw.research.observation.v2",
                    direction=sign, screening=signal, thesis=signal.label))
            db.commit()
            result = nomination.create_nominations(db, request, automatic=True,
                observation_source={"creation_id": observation_row.creation_id, "evidence_hash": observation_row.evidence_hash})
            row = result["scenarios"][0]
            assert row["decision_usable"], result
            proposal = row["proposal"]["proposal"]
            plan_ids.append(proposal["creation_id"])
            assert proposal["strategy"]["screening"]["family"] == family
            assert not row["proposal"]["promotion_supported"]
            assert row["deduplicated"] is bool(index)
        assert plan_ids[0] == plan_ids[1]
        assert len(trade_journal.list_versions(db, creation_id=plan_ids[0], as_of=REQUESTED_AT)) == 1
        from datetime import datetime, time
        from decimal import Decimal
        from sqlalchemy import text
        from app.market.trading_calendar import TAIWAN_TZ
        from app.market.tw_trade_eligibility import EligibilityEvidence
        from app.research import proposal_monitor as monitor
        from app.research.candidate_evidence import MarketEvidence
        from app.research.conditional_candidate import Evidence, Metric
        version = trade_journal.list_versions(db, creation_id=plan_ids[0], as_of=REQUESTED_AT)[-1]
        assert (version.strategy.management is not None) == quality
        if quality:
            from app.research import proposal_retention
            expiry = proposal_retention.assess_retention(db, version, as_of=REQUESTED_AT)
            assert expiry["policy"] == "tw.research.program.observation_window.v2"
            assert expiry["expires_at"][:10] > str(version.planned_trade_dates[-1])
        monitor_now = datetime.combine(version.planned_trade_dates[0], time(10), TAIWAN_TZ)
        monkeypatch.setattr(monitor, "utc_now", lambda: monitor_now)
        monkeypatch.setattr(monitor, "read_tw_swing_evidence", lambda *a, **kw: (item,))
        monkeypatch.setattr(monitor, "read_tw_trade_eligibility_evidence", lambda request, db:
            EligibilityEvidence(stock_id=request.stock_id, market=request.market))
        def quote(db, symbol, stamp):
            price = Evidence(value=Decimal(str(version.strategy.entry_price)), source="actual_trade", source_at=stamp,
                received_at=stamp, available_at=stamp, valid_until=stamp + timedelta(seconds=30),
                revision="test-quote", timeframe="snapshot", quality="usable")
            return MarketEvidence(values={Metric(kind="price", field="last_trade", timeframe="snapshot").key: price},
                price_evidence={"market": "TWSE", "trade_date": stamp.date().isoformat(), "source": "actual_trade"})
        monkeypatch.setattr(monitor, "read_research_price_evidence", quote)
        db.rollback()
        db.execute(text("PRAGMA query_only=ON"))
        monitored = monitor.read_proposal_monitor(db, version.creation_id)
        assert monitored["status"] == "REVIEWABLE", monitored
        assert monitored["confirmation_basis"] == "frozen_screening_structure_and_current_price"


def test_rr_rejection_does_not_move_structural_stop():
    from app.research.screening_setup import build_setup
    from app.research.mid_swing import MidSwingRisk
    from test_mid_swing import zone
    item = SimpleNamespace(stock_id="2330", price_map=SimpleNamespace(payload={"zones": [zone("t1", 111, 112, "upside", "daily"),
        zone("t2", 113, 114, "upside", "daily")]}), bars=SimpleNamespace(bars=[SimpleNamespace(close_price=110)]))
    signal = frozen_signal("range", 1).model_copy(update={"plan_ready": True, "metrics": {"atr": 2., "upper": 105., "lower": 95.}})
    risk = MidSwingRisk(risk_budget_twd=10000, lot_size=1)
    permissive = MultiStrategySettings(plan={"minimum_weighted_gross_rr": 0}).plan
    assert build_setup(item, signal, permissive, risk)["prices"][1] == 94
    with pytest.raises(ValueError, match="SCREENING_WEIGHTED_RR_BELOW_MINIMUM"):
        build_setup(item, signal, MultiStrategySettings().plan, risk)


def test_unknown_other_cost_cannot_publish_net_staged_rr():
    from test_research_trade_journal import strategy
    from app.research.trade_proposal import PaperCosts, PaperTarget
    plan = strategy(version="tw.nomination.mid_swing.v1",
        targets=(PaperTarget(price=110, fraction=0.5), PaperTarget(price=120, fraction=0.5)))
    costs = PaperCosts(version="test", commission_rate=0, minimum_commission=0, sell_tax_rate=0,
        slippage_per_share=0, short_borrow_per_share_session=0, other_cost=None)
    result = http.evaluate_strategy("2330", DECISION.date(), plan, costs)
    assert result["staged_target_scenario"]["net_rr"] is None
    assert result["staged_target_scenario"]["net_pnl"] is None


def test_range_price_rebase_keeps_anchor_event_and_missing_anchor_is_blocked():
    rows = points()
    prior = by_family(evaluate(rows)[0])["range"]
    rebased = [{**p, **{k: p[k] / 2 for k in ("open", "high", "low", "close")}, "atr": {"atr14": 1.}}
        for p in points(31)]
    result = by_family(evaluate(rebased, previous=prior)[0])["range"]
    assert result.event_id == prior.event_id and result.metrics["upper"] == prior.metrics["upper"] / 2
    signals, assessments = evaluate(rebased[12:], previous=prior)
    assert "range" not in by_family(signals)
    assert assessments["range"]["status"] == "data_blocked"


def test_read_service_uses_completed_canonical_daily_and_independent_method_quality(engine, monkeypatch):
    from unittest.mock import Mock
    from app.db.models import StockMaster
    from app.market import price_map_snapshot_repository as snapshots
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.tw_technical_service import TaiwanTechnicalService
    from test_tw_swing_screening import _evidence, REQUESTED_AT, CUTOFF
    StockMaster.__table__.create(engine)
    series = _evidence("2330").bars
    # Eighty valid sessions cannot warm MA240. Range ATR should still be usable.
    parameters = get_technical_analysis_parameters(persisted_settings={"ma_windows": "5,20,240"})
    reader = Mock(return_value=series)
    monkeypatch.setattr(observation, "TaiwanBarService", lambda db: SimpleNamespace(read_bars=reader))
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *args: {"2330": 7})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    assert not TaiwanTechnicalService().calculate(series, parameters=parameters, method_ids=frozenset({"ma", "atr_dmi_adx"})).decision_usable
    with Session(engine) as db:
        result = observation._evaluate_screening(db, stock_id="2330", basis=CUTOFF, cutoff=REQUESTED_AT,
            parameters=parameters, policy=TaiwanObservationSettings())
    assert result["decision_usable"], result
    assert result["families"]["reversal"]["status"] == "data_blocked"
    assert result["families"]["volume"]["status"] == "no_match"
    assert result["families"]["range"]["status"] != "data_blocked"
    assert reader.call_args.kwargs["interval"] == "1d" and reader.call_args.kwargs["include_partial"] is False
    assert reader.call_args.kwargs["price_view"] == "analysis" and reader.call_args.kwargs["analysis_anchor"] == CUTOFF


def test_settings_legacy_write_preserves_family_parameters_and_us_is_separate(engine):
    from app.db.models import AppSetting
    AppSetting.__table__.create(engine)
    with Session(engine) as db:
        updated = TaiwanObservationSettings(screening={"volume": {"minimum_rvol": 4}, "reversal": {"enabled": False}})
        observation.update_settings(db, updated)
        observation.update_settings(db, observation.ObservationSettings(minimum_score=60))
        current = observation.read_settings(db)
        assert current.screening == updated.screening
        us = observation.USObservationSettings(minimum_score=70)
        observation.update_settings(db, us, market="US")
        assert observation.read_settings(db, market="US") == us
        assert observation.read_settings(db) == current


def test_scheduler_rechecks_excluded_stocks_after_policy_change_and_keeps_neutral(harness, monkeypatch):
    from unittest.mock import Mock
    state = harness
    policy = [TaiwanObservationSettings(screening={"minimum_turnover_twd": 20000000})]
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy[0])
    state.score.return_value = {"decision_usable": True, "qualified_directions": ["neutral"], "missing": []}
    saved = Mock(return_value={"created": 1, "deduplicated": 0, "data_blocked": 0,
        "candidates": [{"proposal": {"proposal": {"creation_id": "neutral-event", "revision_id": "v1"}}}]})
    monkeypatch.setattr(observation, "save_observation", saved)
    state.run()
    assert state.read()["deferred"]["2330"]["reason"] == "PREFILTER_EXCLUDED"
    saved.assert_not_called()
    policy[0] = TaiwanObservationSettings()
    state.now += timedelta(minutes=5)
    state.run()
    assert saved.call_count == 1
    assert saved.call_args.kwargs["assessment"]["qualified_directions"] == ["neutral"]
    assert state.requests[-1].minimum_turnover_twd == 5000000
    state.repair.assert_not_called()  # completed daily screens need no weekly history


def test_neutral_and_family_http_filters_are_read_only_and_before_pagination(api, engine):
    client, clock, statements = api
    with Session(engine) as db:
        for family in ("range", "volume"):
            signal = frozen_signal(family)
            trade_journal.create_observation(db, symbol="2330", evidence=evidence(), now=DECISION, creation_id=family,
                strategy=ObservationStrategy(version="tw.research.observation.v2", screening=signal, direction=0, thesis="test"))
        db.commit()
    clock["readonly"] = True
    statements.clear()
    for path in (PREFIX, PREFIX + "/ai"):
        response = client.get(path, screening_family="volume", direction="neutral", limit=1, view="summary")
        assert response.status_code == 200, response.body
        assert [item["creation_id"] for item in response.body["items"]] == ["volume"]
        assert response.body["items"][0]["direction"] == "neutral"
        assert response.body["has_more"] is False
    assert_read_only(statements)


def test_settings_http_roundtrip_and_invalid_cross_field_bounds(api, engine):
    from app.db.models import AppSetting
    from app.routers.settings import router
    AppSetting.__table__.create(engine)
    client, clock, statements = api
    client.app.include_router(router, prefix="/api/settings")
    body = TaiwanObservationSettings(screening={"volume": {"minimum_rvol": 3}}).model_dump(mode="json")
    response = client.request("PUT", "/api/settings/observation-screening", body=body)
    assert response.status_code == 200, response.body
    assert response.body["settings"]["screening"]["volume"]["minimum_rvol"] == 3
    legacy = client.request("PUT", "/api/settings/observation-screening", body={"minimum_score": 60})
    assert legacy.status_code == 200 and legacy.body["settings"]["screening"]["volume"]["minimum_rvol"] == 3
    body["screening"]["range"].update(minimum_width_atr=8, maximum_width_atr=2)
    assert client.request("PUT", "/api/settings/observation-screening", body=body).status_code == 422
    clock["readonly"] = True
    statements.clear()
    assert client.get("/api/settings/observation-screening").body["settings"]["screening"]["volume"]["minimum_rvol"] == 3
    assert_read_only(statements)


def test_legacy_observation_analysis_explicitly_keeps_score_evaluator(engine, monkeypatch):
    from unittest.mock import Mock
    from app.jobs import tw_program_nomination as program
    from test_observation_screening import create_observation
    evaluate = Mock(return_value={"decision_usable": False, "qualified_directions": [], "missing": ["DATA_MISSING"]})
    monkeypatch.setattr(observation, "evaluate_observation", evaluate)
    monkeypatch.setattr(program, "utc_now", lambda: DECISION)
    with Session(engine) as db:
        version = create_observation(db)
        db.commit()
        assert program.analyze(db, {"creation_id": version.creation_id, "evidence_hash": version.evidence_hash})["status"] == "data_blocked"
    assert evaluate.call_args.kwargs["legacy_score"] is True
