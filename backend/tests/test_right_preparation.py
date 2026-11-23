"""Causal pre-breakout research, price-first geometry and frozen daily consumers."""
from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.research import observation_screening as observation, trade_journal as journal
from app.research.multi_strategy import evaluate_screens
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal
from app.research.screening_setup import build_price_research, align_right_price_map, build_setup
from app.research.trade_proposal import ObservationStrategy
from test_screening_quality import point
from test_screening_directions import mirror
from test_left_reversal import price_fixture
from test_research_trade_journal import engine, evidence
from test_research_trade_journal_http import api, PREFIX, assert_read_only
from test_taiwan_mid_swing_scheduler import harness

REAL_SAVE_OBSERVATION = observation.save_observation

PARAMETERS = SimpleNamespace(atr_period=14, ma_short_key="ma5", ma_medium_key="ma20")
CONFIG = MultiStrategySettings(quality={}, directions={})


def history(sign=1, close=103., volume=100.):
    rows = [point(i, open=101., close=101., low=98., high=104., volume=100.,
        ma={"ma5": 101., "ma20": 99.+i/100, "ma60": 97.},
        adx={"adx14": 22., "plus_di14": 30., "minus_di14": 14.}) for i in range(60)]
    rows[-1].update(open=102., close=close, high=max(104., close+0.1), low=101., volume=volume)
    if sign == -1:
        rows = mirror(rows)
        for row in rows:
            row["adx"] = {"adx14": 22., "plus_di14": 14., "minus_di14": 30.}
    return rows


def evaluate(rows, *, swings=None, context=None, config=CONFIG, previous=()):
    return evaluate_screens(symbol="TEST", points=rows, swings=swings or {}, parameters=PARAMETERS,
        settings=config, event_context=context, previous_trends=previous)


def trend(rows, **kwargs):
    return next(s for s in evaluate(rows, **kwargs)[0] if s.family == "trend")


def context(rows):
    days = [p["time"] for p in rows]
    return dict(basis_ready=True, calendar_known=True, sessions=days, eligible_dates=days,
        unknown_dates=[], action_dates=[], price_basis="adjusted", basis_revision="basis-1", technical_revision="tech-1")


def pivots(rows, sign=1):
    return {"pivots": [{"type": kind if sign == 1 else {"high": "low", "low": "high"}[kind],
        "price": price if sign == 1 else 200-price, "pivot_time": rows[index]["time"],
        "confirmed_at": rows[index+2]["time"], "status": "confirmed"} for kind, price, index in
        [("low", 96., 25), ("high", 103., 31), ("low", 98., 37), ("high", 104., 46)]]}


@pytest.mark.parametrize("sign", [1, -1])
def test_prebreakout_direction_near_width_priority_and_unknown_swing(sign):
    rows = history(sign)
    signal = trend(rows)
    assert signal.research_category == ("RIGHT_LONG" if sign == 1 else "RIGHT_SHORT")
    assert signal.state == "near_trigger" and not signal.plan_ready and signal.trigger_date is None
    assert signal.right_trend.proximity_fraction == pytest.approx(1/6)
    assert signal.right_trend.conditions["swing_high_sequence"] == "unknown"
    assert signal.right_trend.conditions["adx_strength"] == "fail"  # Not a hard AND gate.
    assert signal.right_trend.fibonacci.status == "data_unknown"
    assert signal.rank_value == pytest.approx(1/6)
    assert ScreeningSignal.model_validate_json(signal.model_dump_json()) == signal
    farther = trend(history(sign, close=101.))
    assert farther.state == "watching" and farther.rank_value > signal.rank_value


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("volume,phase,ready", [(100., "PRICE_BREAKOUT_VOLUME_UNCONFIRMED", False),
    (None, "VOLUME_UNKNOWN", False), (130., "CLOSE_CONFIRMED", True)])
def test_breakout_requires_prior_twenty_volume_clv_and_completed_close(sign, volume, phase, ready):
    rows = history(sign, close=105., volume=volume)
    signal = trend(rows)
    assert signal.right_trend.phase == phase and signal.plan_ready is ready
    assert signal.right_trend.measurements["volume_baseline20"] == 100.
    if ready:
        assert signal.right_trend.measurements["rvol20"] == 1.3
        assert signal.state == "confirmed"
    assert signal.right_trend.proximity_fraction is None
    assert signal.right_trend.proximity_status == "outside_range"


@pytest.mark.parametrize("sign", [1, -1])
def test_wicks_clv_and_narrow_ranges_never_promote(sign):
    rows = history(sign, close=103., volume=200.)
    rows[-1]["high" if sign == 1 else "low"] = 110. if sign == 1 else 90.
    signal = trend(rows)
    assert not signal.plan_ready and "INTRABAR_CROSS_NOT_CLOSE_CONFIRMED" in signal.reason_codes
    rows = history(sign, close=105., volume=130.)
    rows[-1]["high" if sign == 1 else "low"] = 110. if sign == 1 else 90.
    assert trend(rows).right_trend.phase == "CLOSE_LOCATION_UNCONFIRMED"
    rows = history(sign)
    for row in rows:
        row.update(open=103., close=103., high=103.1, low=102.9)
    if sign == -1:
        # Restore mirrored MA alignment after replacing OHLC.
        rows = history(1)
        for row in rows:
            row.update(open=103., close=103., high=103.1, low=102.9)
        rows = mirror(rows)
    signal = trend(rows)
    assert signal.right_trend.phase == "DATA_UNKNOWN" and signal.right_trend.proximity_fraction is None
    assert not signal.plan_ready


def test_missing_calendar_bar_action_volume_and_methods():
    rows = history(close=105., volume=130.)
    ctx = context(rows)
    missing = deepcopy(ctx); missing["eligible_dates"] = ctx["eligible_dates"][:-1]
    assert evaluate(rows, context=missing)[1]["trend"]["status"] == "data_blocked"
    assert evaluate(rows[:-2]+rows[-1:], context=ctx)[1]["trend"]["status"] == "data_blocked"
    action = deepcopy(ctx); action["action_dates"] = [rows[-5]["time"]]
    assert trend(rows, context=action).right_trend.phase == "VOLUME_UNKNOWN"
    for key in ("ma", "atr"):
        bad = deepcopy(rows); bad[-1][key] = {}
        assert evaluate(bad)[1]["trend"]["status"] == "data_blocked"
    rows[-1]["adx"] = {}
    assert trend(rows).right_trend.conditions["dmi_direction"] == "unknown"
    assert trend(rows).plan_ready


@pytest.mark.parametrize("sign", [1, -1])
def test_fibonacci_causal_mirror_recomputable_with_basis_and_direction_evidence(sign):
    rows = history(sign)
    swings = pivots(rows, sign)
    original = trend(rows, swings=swings, context=context(rows))
    fib = original.right_trend.fibonacci
    assert fib.status == "available"
    start, end = (fib.low.price, fib.high.price) if sign == 1 else (fib.high.price, fib.low.price)
    width = fib.high.price-fib.low.price
    for ratio, value in fib.retracements.items():
        assert value == pytest.approx(end-sign*float(ratio)*width)
    for ratio, value in fib.extensions.items():
        assert value == pytest.approx(start+sign*float(ratio)*width)
    assert original.right_trend.technical_revision == "tech-1"
    assert original.right_trend.conditions["swing_high_sequence"] == "pass"
    future = {"type": "high", "price": 999., "pivot_time": rows[-1]["time"], "confirmed_at": "2030-01-01"}
    provisional = {**future, "confirmed_at": rows[-1]["time"], "status": "provisional"}
    swings["pivots"].extend([future, provisional])
    assert trend(rows, swings=swings, context=context(rows)).right_trend.fibonacci == fib
    scaled = deepcopy(rows)
    for row in scaled:
        for key in ("open", "high", "low", "close"):
            row[key] *= 0.5
        row["ma"] = {k: v*0.5 for k, v in row["ma"].items()}
        row["atr"] = {k: v*0.5 for k, v in row["atr"].items()}
    ps = pivots(rows, sign)
    for pivot in ps["pivots"]:
        pivot["price"] *= 0.5
    rebased = trend(scaled, swings=ps, context={**context(rows), "basis_revision": "basis-2"})
    assert rebased.right_trend.fibonacci.retracements["0.5"] == fib.retracements["0.5"]*0.5
    assert rebased.right_trend.proximity_fraction == original.right_trend.proximity_fraction


def test_flag_and_nonflag_generic_research_and_config_sensitivity():
    rows = history()
    assert "rectangle_envelope" in trend(rows).right_trend.structure_labels
    for i in range(47, 59):
        value = 103.-(i-47)*0.12
        rows[i].update(open=value, close=value, high=value+0.3, low=value-0.3, volume=70.)
    rows[-1].update(open=102., close=103., high=103.2, low=101., volume=80.)
    signal = trend(rows, swings=pivots(rows))
    assert "pullback" in signal.right_trend.structure_labels
    assert "flag_like" in signal.right_trend.structure_labels
    assert signal.metrics["entry_mode"] in {"retest", "continuation"}
    assert not signal.plan_ready
    for fraction, state in ((0.1, "watching"), (0.2, "near_trigger"), (0.3, "near_trigger")):
        config = MultiStrategySettings(quality={}, directions={"preparation": {"near_fraction": fraction}})
        assert trend(history(), config=config).state == state


@pytest.mark.parametrize("sign", [1, -1])
def test_local_resumption_with_volume_does_not_replace_twenty_day_confirmation(sign):
    rows = history()
    for i in range(47, 59):
        value = 102.5-(i-47)*0.1
        rows[i].update(open=value, close=value, high=value+0.2, low=value-0.2)
    rows[-1].update(open=102., close=103.5, high=103.6, low=102., volume=200.)
    if sign == -1:
        rows = mirror(rows)
    signal = trend(rows, swings=pivots(rows, sign))
    ev = signal.right_trend
    assert ev.range_method == "confirmed_swing_pullback_envelope"
    assert ev.conditions["local_resumption"] == "pass"
    assert ev.conditions["price_confirmation"] == "fail"
    assert ev.conditions["volume_confirmation"] == "pass" and ev.conditions["close_location"] == "pass"
    assert ev.proximity_fraction is None and not signal.plan_ready
    assert "LOCAL_RESUMPTION_WAITING_WINDOW_CONFIRMATION" in signal.reason_codes
    assert signal.trigger_date is None and ev.phase == "WATCHING"


def test_price_first_shared_owner_no_fib_stops_and_low_budget():
    item, _, _ = price_fixture()
    rows = history()
    signal = trend(rows, swings=pivots(rows))
    config = MultiStrategySettings(quality={}, directions={}, plan={"max_notional_twd": 10.})
    result = build_price_research(item, signal, config)
    assert result.version == "tw.right_price_research.v1" and result.status == "available"
    assert {s.entry_mode for s in result.scenarios} == {"breakout", "retest", "continuation"}
    assert all(s.suggested_shares == 0 for s in result.scenarios)
    assert all(not s.qualification == "qualified_geometry" for s in result.scenarios)
    assert len({s.stop for s in result.scenarios}) == 2
    assert signal.right_trend.fibonacci.alignment_status == "unconfirmed"
    aligned = align_right_price_map(item, signal)
    assert aligned.right_trend.fibonacci.aligned_zone_ids
    item.price_map.payload["levels"] = []
    assert build_price_research(item, signal, config).status == "data_unknown"
    ready = trend(history(close=105., volume=130.))
    from app.market.tw_swing_screening import SwingRiskBudget
    with pytest.raises(ValueError, match="STRUCTURE_ZONE_MISSING"):
        build_setup(item, ready, CONFIG.plan, SwingRiskBudget(risk_budget_twd=10000), quality=CONFIG.quality, directions=CONFIG.directions)


def test_daily_journal_active_sort_adoption_history_and_idempotence(engine, monkeypatch, api):
    from app.market import price_map_snapshot_repository as snapshots, trading_calendar as calendar
    from app.research import trade_journal_http_service as http, proposal_retention
    rows = history()
    signal = trend(rows)
    day = signal.basis_date
    stamp = datetime.combine(day, time(12), timezone.utc)
    clock = [stamp]
    policy = observation.TaiwanObservationSettings(screening=CONFIG)
    monkeypatch.setattr(observation, "utc_now", lambda: clock[0])
    monkeypatch.setattr(http, "utc_now", lambda: clock[0])
    monkeypatch.setattr(calendar, "has_taiwan_calendar_year", lambda year: True)
    monkeypatch.setattr(calendar, "latest_completed_taiwan_session_date", lambda now: now.date())
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *a: {"TEST": 1})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    def save(db, current):
        assessment = {"policy": "tw.screening.research_directions.v3", "decision_usable": True,
            "settings_revision": policy.revision, "settings": policy.model_dump(mode="json"),
            "technical_parameter_revision": "parameters", "technical_revisions": {"daily": str(current.basis_date)},
            "input_revision": 1, "external_revision": "ext", "signals": [current.model_dump(mode="json")]}
        return observation.save_observation(db, stock_id="TEST", basis=current.basis_date, cutoff=clock[0], assessment=assessment)
    with Session(engine) as db:
        first = save(db, signal)
        assert first["created"] == 1 and save(db, signal)["deduplicated"] == 1
        first_id = first["candidates"][0]["proposal"]["proposal"]["creation_id"]
        original = journal.list_versions(db, creation_id=first_id, as_of=clock[0])[0]
        frozen = original.model_dump_json()
        assert proposal_retention.assess_retention(db, original, as_of=stamp)["status"] == "scheduled"
        clock[0] += timedelta(days=1)
        assert not journal.list_proposal_heads(db, as_of=clock[0], limit=20, offset=0, latest_events=True)
        fresh = signal.model_copy(update={"basis_date": day+timedelta(days=1)})
        new = save(db, fresh)
        assert new["created"] == 1
        # Explicit workflow adoption retains the original frozen evidence.
        adopted = journal.move_proposal(db, creation_id=first_id, expected_revision_id=original.revision_id,
            origin="AI_NOMINATION", now=clock[0])
        db.commit()
        assert adopted.evidence_hash == original.evidence_hash
        listed = http.read_list(db, view="summary", latest_events=True)
        assert len(listed.items) == 2 and listed.items[0].screening.right_trend.proximity_fraction == pytest.approx(1/6)
        assert len(journal.list_versions(db, creation_id=first_id, as_of=clock[0])) == 2
        assert journal.list_versions(db, creation_id=first_id, as_of=clock[0])[0].model_dump_json() == frozen
    client, api_clock, statements = api
    api_clock["readonly"] = True
    statements.clear()
    for path in (PREFIX, PREFIX+"/ai"):
        response = client.get(path, latest_events=True, view="summary", research_category="RIGHT_LONG")
        assert response.status_code == 200 and len(response.body["items"]) == 2
        assert all(item["screening"]["right_trend"]["phase"] == "NEAR_TRIGGER" for item in response.body["items"])
    assert_read_only(statements)


def test_direction_loss_records_invalidation_without_mutating_old_evidence():
    rows = history()
    old = trend(rows)
    frozen = old.model_dump_json()
    rows.append(point(60, open=99., close=99., low=98., high=100., ma={"ma5": 99., "ma20": 99.}))
    result = trend(rows, previous=(old,))
    assert result.state == "invalidated" and not result.plan_ready
    assert "TREND_ALIGNMENT_LOST" in result.right_trend.invalidation_reasons
    assert old.model_dump_json() == frozen


def test_active_proximity_sort_before_pagination_never_prefers_unknown_or_breakout(engine, monkeypatch):
    from app.market import trading_calendar as calendar
    signals = [trend(history(close=105., volume=130.)), trend(history(close=101.)), trend(history(close=103.))]
    stamp = datetime.combine(signals[0].basis_date, time(12), timezone.utc)
    monkeypatch.setattr(calendar, "has_taiwan_calendar_year", lambda year: True)
    monkeypatch.setattr(calendar, "latest_completed_taiwan_session_date", lambda now: now.date())
    with Session(engine) as db:
        for index, signal in enumerate(signals):
            journal.create_observation(db, symbol=str(index), evidence=evidence().model_copy(update={"as_of_trade_date": signal.basis_date, "cutoff": stamp}),
                creation_id=str(index), now=stamp, strategy=ObservationStrategy(version="tw.research.observation.v2",
                    direction=signal.direction, screening=signal, thesis=signal.label))
        db.commit()
        result = [journal.list_proposal_heads(db, as_of=stamp, latest_events=True, limit=1, offset=i)[0].symbol for i in range(3)]
        assert result == ["2", "1", "0"]
        for offset, symbol in enumerate(result):
            ((representative,),), has_more = journal.list_stock_proposal_heads(
                db, as_of=stamp, latest_events=True, limit=1, offset=offset,
            )
            assert representative.symbol == symbol
            assert has_more == (offset < 2)


def test_scheduler_full_universe_cursor_writes_unconfirmed_slow_trends(engine, harness, monkeypatch):
    from app.jobs import scheduler
    from app.market import price_map_snapshot_repository as snapshots, tw_swing_prefilter as prefilter
    from app.db.models import JobRun
    JobRun.__table__.create(engine)
    policy = observation.TaiwanObservationSettings(automatic_analysis=False, screening=CONFIG)
    harness.symbols = [str(1000+i) for i in range(65)]
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(observation, "save_observation", REAL_SAVE_OBSERVATION)
    monkeypatch.setattr(observation, "utc_now", lambda: harness.now)
    monkeypatch.setattr(scheduler, "SessionLocal", lambda: Session(engine))
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda db, ids: {s: 1 for s in ids})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    cheap_owner = prefilter.build_tw_swing_discovery_snapshot
    def cheap(db, **kwargs):
        response = cheap_owner(db, **kwargs)
        # Only a single explosive name is in cheap top-N. All other slow names
        # must still be detailed by the original full-universe cursor.
        response.top_stock_ids = tuple(harness.symbols[:1])
        for row in response.checkpoint.rows:
            row.allowed_directions = ("long",)
            row.reference_close = 300.
            row.excluded_directions = {"short": (prefilter.SwingReason.SHORT_PRICE_CAP,)}
        return response
    monkeypatch.setattr(prefilter, "build_tw_swing_discovery_snapshot", cheap)
    def score(db, stock_id, basis, cutoff):
        raw = history(-1)
        delta = basis - datetime.fromisoformat(raw[-1]["time"]).date()
        for row in raw:
            row["time"] = str(datetime.fromisoformat(row["time"]).date()+delta)
            for field in ("open", "high", "low", "close"):
                row[field] += 200
            row["ma"] = {k: v+200 for k, v in row["ma"].items()}
        signal = trend(raw)
        return {"policy": "tw.screening.research_directions.v3", "decision_usable": True, "missing": [],
            "settings_revision": policy.revision, "settings": policy.model_dump(mode="json"),
            "technical_parameter_revision": "parameters", "technical_revisions": {"daily": str(basis)},
            "input_revision": 1, "external_revision": "ext", "qualified_directions": ["short"],
            "signals": [signal.model_dump(mode="json")]}
    harness.score.side_effect = score
    results = []
    for _ in range(3):
        results.append(harness.run())
        harness.now += timedelta(minutes=5)
    with Session(engine) as db:
        heads = journal.list_proposal_heads(db, as_of=harness.now, limit=100, offset=0)
    assert len(heads) == 65
    assert all(v.strategy.screening.state == "near_trigger" and not v.strategy.screening.plan_ready for v in heads)
    assert all(v.strategy.screening.research_category == "RIGHT_SHORT" for v in heads)
    assert sum(r["created"] for r in results) == 65
    assert not harness.publications  # No parallel Price Map producer for prep.
