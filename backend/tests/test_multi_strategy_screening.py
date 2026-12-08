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

PARAMETERS = SimpleNamespace(atr_period=14, ma_medium_key="ma20", ma_short_key="ma5")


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
    from test_screening_directions import box
    rows = box(); rows[-2]["volume"] = bad
    signals, families = evaluate(rows)
    assert families["volume"]["status"] == "data_blocked"
    assert any(s.family == "range" for s in signals)


@pytest.mark.parametrize("config", [{"volume": {"lookback": 0}}, {"range": {"minimum_width_atr": 12}},
    {"range": {"lookback": 10, "minimum_touches": 5, "touch_spacing": 5}},
    {"plan": {"minimum_weighted_gross_rr": float("nan")}}])
def test_invalid_settings_fail_explicitly(config):
    with pytest.raises(ValidationError):
        MultiStrategySettings.model_validate(config)


def frozen_signal(family="volume", direction=0):
    return ScreeningSignal(family=family, research_category=__import__("app.research.screening_contract", fromlist=["RESEARCH_CATEGORIES"]).RESEARCH_CATEGORIES.get((family, direction)), settings_revision=MultiStrategySettings().revision, event_id="event-"+family,
        direction=direction, state="triggered", label="爆量方向未明", basis_date=DECISION.date(),
        anchor_start=DECISION.date(), anchor_end=DECISION.date(), rank_value=2,
        metrics={"rvol": 2}, reason_codes=("VOLUME_ANOMALY",), counter_evidence=())


def test_neutral_journal_classification_filter_and_retired_strategy_rejection(engine):
    with pytest.raises(ValidationError):
        ObservationStrategy(version="tw.research.observation.v1", direction=1, thesis="retired")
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
    frozen = evidence()
    item = frozen.items[0].model_copy(update={"snapshot_json": json.dumps({"observation": {
        "settings": TaiwanObservationSettings().model_dump(mode="json")}})})
    frozen = frozen.model_copy(update={"items": (item,)})
    with Session(engine) as db:
        source = trade_journal.create_observation(db, symbol="2330", evidence=frozen, creation_id="neutral", now=DECISION,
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
    assessment = {"policy": "tw.screening.research_directions.v3", "decision_usable": True,
        "settings_revision": policy.revision, "technical_parameter_revision": "parameters",
        "technical_revisions": {"daily": "bars-1"}, "input_revision": 7, "external_revision": "ext",
        "settings": policy.model_dump(mode="json"),
        "qualified_directions": ["neutral"], "signals": [frozen_signal(f).model_dump(mode="json") for f in ("volume", "range")]}
    with Session(engine) as db:
        result = observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)
        assert result["created"] == 2
        source = trade_journal.list_proposal_heads(db, as_of=DECISION, limit=20, offset=0)[0]
        assert http._proposal_read(source, DECISION).program_analysis_supported is True
        assert observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)["deduplicated"] == 2
        db.commit()
        trade_journal.delete_proposal(db, creation_id=source.creation_id, expected_revision_id=source.revision_id, now=DECISION)
        db.commit()
        repeated = observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)
        assert repeated["created"] == 0 and repeated["deduplicated"] == 1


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


def test_read_service_uses_completed_canonical_daily_and_independent_method_quality(engine, monkeypatch):
    from unittest.mock import Mock
    from app.db.models import StockMaster
    from app.market import price_map_snapshot_repository as snapshots
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.tw_technical_service import TaiwanTechnicalService
    from test_tw_swing_screening import _evidence, REQUESTED_AT, CUTOFF
    StockMaster.__table__.create(engine)
    series = _evidence("2330").bars.model_copy(update={"analysis_basis": {
        "status": "ready", "price_basis": "adjusted", "revision": "qualified-fixture"}})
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
    assert result["families"]["reversal"]["status"] != "data_blocked"
    assert result["families"]["trend"]["status"] == "data_blocked"
    assert result["families"]["volume"]["status"] == "no_match"
    assert result["families"]["range"]["status"] != "data_blocked"
    assert reader.call_args.kwargs["interval"] == "1d" and reader.call_args.kwargs["include_partial"] is False
    assert reader.call_args.kwargs["price_view"] == "analysis" and reader.call_args.kwargs["analysis_anchor"] == CUTOFF


def test_volume_only_demand_preserves_actual_atr_for_new_and_continuing_event(engine, monkeypatch):
    from decimal import Decimal
    from app.db.models import StockMaster
    from app.market.technical_parameters import get_technical_analysis_parameters
    from test_tw_swing_screening import _evidence, REQUESTED_AT, CUTOFF

    StockMaster.__table__.create(engine)
    policy = TaiwanObservationSettings(screening={"reversal": {"enabled": False}, "range": {"enabled": False},
                                                 "directions": {"trend_enabled": False}, "accumulation": None})
    assert observation.screening_method_ids(policy.screening) == {"atr_dmi_adx"}
    series = _evidence("2330").bars.model_copy(update={"analysis_basis": {
        "status": "ready", "price_basis": "adjusted", "revision": "fixture"}})
    bars = list(series.bars)
    previous = []
    def heads(db, **filters):
        return previous if filters.get("screening_family") == "volume" else []
    monkeypatch.setattr(trade_journal, "list_proposal_heads", heads)
    monkeypatch.setattr("app.market.price_map_snapshot_repository.read_input_revisions", lambda *a: {})
    monkeypatch.setattr(observation, "TaiwanBarService", lambda db: SimpleNamespace(read_bars=lambda **kw: series))
    def assess(db, day):
        return observation._evaluate_screening(db, stock_id="2330", basis=day, cutoff=REQUESTED_AT,
                parameters=get_technical_analysis_parameters(persisted_settings={}), policy=policy)
    with Session(engine) as db:
        assert assess(db, CUTOFF)["families"]["volume"]["status"] == "no_match"
        anchor = bars[-2]
        bars[-2] = anchor.model_copy(update={"volume": anchor.volume.model_copy(update={"value": Decimal(4000000)})})
        series = series.model_copy(update={"bars": tuple(bars[:-1]), "bar_states": series.bar_states[:-1],
                                           "expected_sessions": series.expected_sessions[:-1]})
        start = assess(db, anchor.start_at.date())
        assert start["families"]["volume"]["status"] == "matched"
        event = ScreeningSignal.model_validate(start["signals"][0])
        assert event.metrics["atr"] > 0
        previous.append(SimpleNamespace(strategy=SimpleNamespace(screening=event)))
        complete = _evidence("2330").bars
        series = series.model_copy(update={"bars": tuple(bars), "bar_states": complete.bar_states,
                                           "expected_sessions": complete.expected_sessions})
        continued = assess(db, CUTOFF)
        assert continued["families"]["volume"]["status"] == "matched"
        assert continued["signals"][0]["event_id"] == event.event_id
        assert continued["signals"][0]["metrics"]["event_age_sessions"] == 1


def test_triggered_history_receipt_rechecks_only_consumed_extended_window(engine, monkeypatch):
    from datetime import datetime, time
    from decimal import Decimal
    from app.db.models import StockMaster
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.trading_calendar import TAIWAN_TZ
    from app.market.tw_bar_aggregation import observed_trade_coverage
    from app.market.tw_bar_identity import build_taiwan_bar_series_identity
    from test_screening_accumulation import history
    from test_tw_swing_screening import _evidence

    StockMaster.__table__.create(engine)
    example = _evidence("2330").bars
    rows = history(17)
    basis = date.fromisoformat(rows[-1]["time"])
    cutoff = datetime.combine(basis, time(18), TAIWAN_TZ)
    policy = TaiwanObservationSettings(screening={"range": {"enabled": False}, "reversal": {"enabled": False},
        "directions": {"trend_enabled": False}, "accumulation": {"history_sessions": 800, "minimum_samples": 2}})
    parameters = get_technical_analysis_parameters(persisted_settings={})
    limits = []

    def read_bars(**scope):
        limit = scope["limit"]
        limits.append(limit)
        bars, states = [], []
        for row in rows[-limit:]:
            day = date.fromisoformat(row["time"])
            start = datetime.combine(day, time(9), TAIWAN_TZ)
            end = datetime.combine(day, time(13, 30), TAIWAN_TZ)
            bar = example.bars[0]
            bars.append(bar.model_copy(update={"start_at": start, "end_at": end,
                "lineage": bar.lineage.model_copy(update={"received_at": end, "event_at": end,
                                                          "content_hash": observation.content_hash(row)}),
                **{key + "_price": Decimal(str(row[key])) for key in ("open", "close", "high", "low")},
                "volume": bar.volume.model_copy(update={"value": Decimal(str(row["volume"]))})}))
            states.append(example.bar_states[0].model_copy(update={"start_at": start}))
        coverage = observed_trade_coverage(tuple(bars), trading_policy_version="tw.trading_policy.daily.v1")
        identity = build_taiwan_bar_series_identity(instrument=example.instrument, requested_interval="1d",
            base_interval="1d", bars=tuple(bars), coverage=coverage, aggregation_version=None, state={})
        return example.model_copy(update={"bars": tuple(bars), "identity": identity, "bucket_coverage": coverage,
            "bar_states": tuple(states), "expected_sessions": tuple(b.start_at.date() for b in bars),
            "analysis_basis": {"price_basis": "adjusted", "status": "ready", "revision": "test"}})

    monkeypatch.setattr(observation, "TaiwanBarService", lambda db: SimpleNamespace(read_bars=read_bars))
    monkeypatch.setattr(observation, "get_technical_analysis_parameters", lambda: parameters)
    monkeypatch.setattr("app.market.price_map_snapshot_repository.read_input_revisions", lambda *args: {})
    monkeypatch.setattr("app.market.price_map_snapshot_repository.read_price_map_external_revision", lambda: "calendar")
    with Session(engine) as db:
        args = dict(stock_id="2330", basis=basis, cutoff=cutoff)
        assess = lambda: observation._evaluate_screening(db, **args, parameters=parameters, policy=policy)
        original = assess()
        def study(assessment):
            return next(s["event_history"] for s in assessment["signals"] if s.get("event_subtype"))
        assert original["extended_history_input"]["sessions"] == 800
        assert study(original) and limits == [400, 800]
        assert observation.reusable_observation_assessment(db, **args, assessment=original, frozen_policy=policy)
        # Remove a past launch that falls outside the seed but inside the historical study.
        rows[-501].update(close=100.5, high=102., volume=100.)
        assert observation.reusable_observation_assessment(db, **args, assessment=original, frozen_policy=policy) is None
        assert study(assess()) != study(original)
        rows[-1].update(close=100.5, high=102., volume=100.)
        limits.clear()
        quiet = assess()
        assert not quiet["extended_history_input"] and limits == [400]
        assert observation.reusable_observation_assessment(db, **args, assessment=quiet, frozen_policy=policy)
        assert limits == [400, 400]


@pytest.mark.parametrize("directions", [False, True])
def test_scheduler_rechecks_excluded_stocks_after_policy_change_and_keeps_neutral(harness, monkeypatch, directions):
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
    policy[0] = TaiwanObservationSettings(screening={"quality": {}, "directions": {}}) if directions else TaiwanObservationSettings()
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
    assert legacy.status_code == 422
    body["screening"]["range"].update(minimum_width_atr=8, maximum_width_atr=2)
    assert client.request("PUT", "/api/settings/observation-screening", body=body).status_code == 422
    clock["readonly"] = True
    statements.clear()
    assert client.get("/api/settings/observation-screening").body["settings"]["screening"]["volume"]["minimum_rvol"] == 3
    assert_read_only(statements)
