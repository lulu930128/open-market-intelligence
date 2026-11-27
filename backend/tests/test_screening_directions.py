"""Representative synthetic completed histories, persistence and negative contracts."""
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.research.multi_strategy import evaluate_screens
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal, DIRECTION_POLICY, RESEARCH_CATEGORIES
from app.research import trade_journal, observation_screening as observation
from app.research.trade_proposal import ObservationStrategy
from test_screening_quality import point
from test_research_trade_journal import engine, evidence, DECISION
from test_research_trade_journal_http import api, PREFIX, assert_read_only

PARAMETERS = SimpleNamespace(atr_period=14, ma_short_key="ma5", ma_medium_key="ma20")
CONFIG = MultiStrategySettings(quality={}, directions={})


def evaluate(rows, config=CONFIG, **kwargs):
    return evaluate_screens(symbol="TEST", points=rows, parameters=PARAMETERS, settings=config,
        swings=kwargs.pop("swings", {}), **kwargs)


def get(result, family):
    return next(s for s in result[0] if s.family == family)


def box():
    rows = [point(i, high=101., low=99.) for i in range(30)]
    for i in [9, 17, 25]:
        rows[i].update(open=102., close=102., high=103., low=101.)
    for i in [13, 21, 28]:
        rows[i].update(open=98., close=98., high=99., low=97.)
    return rows


def mirror(rows):
    return [{**p, "open": 200-p["open"], "close": 200-p["close"], "high": 200-p["low"], "low": 200-p["high"],
        "ma": {k: 200-v for k, v in p["ma"].items()}} for p in rows]




@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("mode", ["breakout", "retest", "continuation"])
def test_right_directions_without_anomaly(sign, mode):
    rows = [point(i, ma={"ma5": 99., "ma20": 98.+i/100}) for i in range(30)]
    if mode == "breakout":
        rows[-1].update(open=103., close=105., high=106., low=102.)
    elif mode == "retest":
        rows[-1].update(open=99., close=101., high=102., low=98.5)
    else:
        rows[-2].update(open=100., close=100., high=100.5, low=99.)
        rows[-1].update(open=100., close=102., high=103., low=100.)
    if sign == -1:
        rows = mirror(rows)
    pivot = {"type": "low" if sign == 1 else "high", "price": 98. if sign == 1 else 102.,
        "pivot_time": rows[-10]["time"], "confirmed_at": rows[-8]["time"]}
    signal = get(evaluate(rows, swings={"pivots": [pivot]}), "trend")
    assert signal.research_category == ("RIGHT_LONG" if sign == 1 else "RIGHT_SHORT")
    # V2 no longer promotes a lone candle or a low-volume close. Existing
    # fixtures lack a confirmed impulse and cannot claim a local resumption.
    assert not signal.plan_ready
    assert signal.right_trend is not None
    if mode == "breakout":
        assert signal.right_trend.phase == "PRICE_BREAKOUT_VOLUME_UNCONFIRMED"
    assert all(s.family != "volume" for s in evaluate(rows)[0])
    assert ScreeningSignal.model_validate_json(signal.model_dump_json()) == signal


@pytest.mark.parametrize("sign", [1, -1])
def test_consolidation_requires_own_volume_and_retains_trigger_through_retest(sign):
    rows = box()
    event = get(evaluate(rows), "range")
    assert event.research_category == "CONSOLIDATION_UNDECIDED" and not event.plan_ready
    breakout = point(30, open=103., close=105., high=106., low=102., volume=140.)
    retest = point(31, open=104., close=104., high=105., low=102.8, volume=100.)
    if sign == -1:
        rows, (breakout, retest) = mirror(rows), mirror([breakout, retest])
        event = get(evaluate(rows), "range")
    weak = get(evaluate([*rows, {**breakout, "volume": 100.}], previous_range=event), "range")
    assert weak.direction == 0 and weak.state == "watching" and not weak.plan_ready
    assert "CONSOLIDATION_VOLUME_NOT_CONFIRMED" in weak.reason_codes
    missing = get(evaluate([*rows, {**breakout, "volume": None}], previous_range=event), "range")
    assert missing.direction == 0 and "CONSOLIDATION_VOLUME_UNKNOWN" in missing.reason_codes
    confirmed = get(evaluate([*rows, breakout], previous_range=event), "range")
    assert confirmed.research_category == ("CONSOLIDATION_LONG" if sign == 1 else "CONSOLIDATION_SHORT")
    assert confirmed.state == "confirmed" and confirmed.plan_ready  # First breakout can enter independent plan research.
    assert confirmed.metrics["consolidation_trigger_rvol"] == 1.4
    held = get(evaluate([*rows, breakout, retest], previous_range=confirmed), "range")
    assert held.event_id == event.event_id and held.plan_ready and held.state == "retest_held"
    assert event.direction == 0 and event.state == "watching"
    broken = point(32, open=100., close=100., high=101., low=99.)
    failed = get(evaluate([*rows, breakout, retest, broken], previous_range=held), "range")
    assert failed.state == "invalidated" and not failed.plan_ready




def test_v3_volume_anomaly_continues_on_normal_volume_independently():
    rows = [point(i) for i in range(30)]
    rows[-1].update(close=102.5, high=103., low=99., volume=300.)
    event = get(evaluate(rows), "volume")
    rows.append(point(30, open=103., close=105., high=106., low=102., volume=100.))
    followup = get(evaluate(rows, previous_volume=event), "volume")
    assert followup.event_id == event.event_id and followup.state == "confirmed" and followup.plan_ready
    assert followup.research_category is None and followup.metrics["rvol"] == 3


def test_seven_category_observation_writer_is_idempotent(engine, monkeypatch):
    from app.market import price_map_snapshot_repository as snapshots
    policy = observation.TaiwanObservationSettings(screening=CONFIG)
    monkeypatch.setattr(observation, "utc_now", lambda: DECISION)
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *a: {"2330": 7})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    assessment = {"policy": "tw.screening.research_directions.v3", "decision_usable": True,
        "settings_revision": policy.revision, "settings": policy.model_dump(mode="json"),
        "technical_parameter_revision": "parameters", "technical_revisions": {"daily": "bars-1"},
        "input_revision": 7, "external_revision": "ext", "qualified_directions": ["long", "short", "neutral"],
        "signals": [frozen(family, sign).model_dump(mode="json") for family, sign in RESEARCH_CATEGORIES]}
    with Session(engine) as db:
        first = observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)
        second = observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)
        assert first["created"] == len(RESEARCH_CATEGORIES) and second["created"] == 0
        assert second["deduplicated"] == len(RESEARCH_CATEGORIES)
        categories = {row["proposal"]["proposal"]["strategy"]["screening"]["research_category"] for row in first["candidates"]}
        assert categories == set(RESEARCH_CATEGORIES.values())


def frozen(family, sign):
    return ScreeningSignal(policy=DIRECTION_POLICY, family=family, research_category=RESEARCH_CATEGORIES[(family, sign)],
        settings_revision=CONFIG.revision, event_id=f"event-{family}-{sign}", direction=sign,
        state="triggered" if sign else "watching", label="synthetic research", basis_date=DECISION.date(),
        anchor_start=DECISION.date(), anchor_end=DECISION.date(), rank_value=1, metrics={}, reason_codes=(), counter_evidence=())


def test_seven_categories_journal_http_filters_before_pagination_and_no_trade(api, engine):
    from app.jobs.tw_program_nomination import analyze
    client, clock, statements = api
    with Session(engine) as db:
        for (family, sign), category in RESEARCH_CATEGORIES.items():
            signal = frozen(family, sign)
            trade_journal.create_observation(db, symbol="2330", evidence=evidence(), now=DECISION, creation_id=category,
                strategy=ObservationStrategy(version="tw.research.observation.v2", screening=signal, direction=sign, thesis=signal.label))
        db.commit()
        unknown = trade_journal.list_versions(db, creation_id="CONSOLIDATION_UNDECIDED", as_of=DECISION)[-1]
        result = analyze(db, {"creation_id": unknown.creation_id, "evidence_hash": unknown.evidence_hash})
        assert result["status"] == "retired" and result["provider_calls"] == 0 and not result["proposal_refs"]
    clock["readonly"] = True
    statements.clear()
    for path in (PREFIX, PREFIX + "/ai"):
        for category in RESEARCH_CATEGORIES.values():
            response = client.get(path, research_category=category, latest_events=True, limit=1, view="summary")
            assert response.status_code == 200, response.body
            assert [r["creation_id"] for r in response.body["items"]] == [category]
            assert response.body["items"][0]["screening"]["research_category"] == category
            assert not response.body["has_more"]
            detail = client.get(path + "/" + category)
            assert detail.status_code == 200 and not detail.body["promotion_supported"]
    assert_read_only(statements)
