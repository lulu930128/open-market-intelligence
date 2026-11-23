"""Synthetic causal math, independent events, owner qualification and frozen readers."""
from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.research.multi_strategy import evaluate_screens
from app.research.screening_accumulation import research_history
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal
from app.research import trade_journal, observation_screening as observation
from app.research.trade_proposal import ObservationStrategy
from test_research_trade_journal import engine, evidence, DECISION
from test_research_trade_journal_http import api, PREFIX, assert_read_only

PARAMETERS = SimpleNamespace(atr_period=14, ma_short_key="ma5", ma_medium_key="ma20")
CONFIG = MultiStrategySettings(quality={}, directions={}, accumulation={"minimum_samples": 2})


def history(cycles=4):
    rows = []
    for i in range((cycles-1)*50+21):
        offset = i % 50
        row = {"time": str(date(2025, 1, 1)+timedelta(days=i)), "open": 100., "close": 100.5,
            "high": 102., "low": 98., "volume": 100., "atr": {"atr14": 2.}, "ma": {"ma5": 100., "ma20": 100.}}
        if 10 <= offset < 20:
            row.update(high=101., low=99., volume=50.)
        if offset == 20:
            row.update(open=100.5, close=104., high=105., low=100., volume=240.)
        if offset == 21:
            row.update(open=103., close=102., high=106., low=101.)
        if offset == 22:
            row.update(open=101., close=99., high=102., low=97.)
        rows.append(row)
    return rows


def context(rows):
    return {"basis_ready": True, "calendar_known": True, "atr_usable": True, "price_basis": "analysis",
        "basis_revision": "synthetic", "technical_revision": "synthetic", "reason_codes": [],
        "sessions": [p["time"] for p in rows], "eligible_dates": {p["time"] for p in rows}}


def screen(rows, config=CONFIG, **kwargs):
    return evaluate_screens(symbol="TEST", points=rows, swings={}, parameters=PARAMETERS, settings=config,
        event_context=kwargs.pop("event_context", context(rows)), **kwargs)


def special(rows, **kwargs):
    return next(s for s in screen(rows, **kwargs)[0] if s.event_subtype)


def study(rows, signal=None, owner=None):
    return research_history(signal=signal or special(rows), points=rows, parameters=PARAMETERS,
        config=CONFIG.accumulation, context=owner or context(rows))


def test_first_launch_without_breakout_and_generic_anomaly_coexist():
    rows = history(1)
    rows[-1].update(open=100., close=101.9, high=102.1, low=100.)
    signal = special(rows)
    assert signal.state == "triggered" and signal.trigger_date == date.fromisoformat(rows[-1]["time"])
    assert signal.metrics["preparation_score"] >= 2 and not signal.metrics["breakout"]
    assert signal.research_category is None and not signal.plan_ready
    assert any(s.family == "volume" and s.event_subtype is None for s in screen(rows)[0])
    generic = [{**p, "volume": 100., "high": 105., "low": 95., "open": 100., "close": 100.} for p in rows]
    generic[-1].update(volume=400., close=104., high=105.)
    assert any(s.family == "volume" for s in screen(generic)[0])
    assert not any(s.event_subtype for s in screen(generic)[0])


def test_watching_to_first_launch_and_followup_identity_rebase_and_invalidation():
    rows = history(1)
    watching = deepcopy(rows)
    watching[-1].update(open=100., close=100.5, high=101., low=99., volume=50.)
    old = special(watching)
    assert old.state == "watching" and old.direction == 0
    launch = {**rows[-1], "time": str(date.fromisoformat(rows[-1]["time"])+timedelta(days=1))}
    event = special([*watching, launch], previous_accumulation=old)
    assert event.event_id == old.event_id and event.state == "confirmed"
    after = {**launch, "time": str(date.fromisoformat(launch["time"])+timedelta(days=1)), "volume": 300.}
    followup = special([*watching, launch, after], previous_accumulation=event)
    assert followup.event_id == event.event_id and followup.trigger_date == event.trigger_date
    after.update(open=99., close=99., high=100., low=98.)
    rebased = [{**p, **{k: p[k]/2 for k in ("open", "high", "low", "close")}, "atr": {"atr14": 1.}} for p in [*watching, launch, after]]
    failed = special(rebased, previous_accumulation=event)
    assert failed.state == "invalidated" and failed.event_id == event.event_id
    assert failed.metrics["breakout_level"] == event.metrics["breakout_level"]/2
    assert old.state == "watching" and event.state == "confirmed"


def test_upper_wick_and_flexible_thresholds():
    rows = history(1)
    rows[-1].update(close=101., high=106.)
    assert special(rows).metrics["phase"] == "upper_wick_rejection"
    config = CONFIG.model_copy(update={"accumulation": CONFIG.accumulation.model_copy(update={"maximum_width_pct": 1})})
    assert not any(s.event_subtype for s in screen(rows, config)[0])
    with pytest.raises(ValidationError):
        MultiStrategySettings(accumulation={"minimum_rvol": 0})


def test_skipped_visit_preserves_first_trigger_and_terminal_watch_break():
    rows = history(1)
    watching = deepcopy(rows)
    watching[-1].update(open=100., close=100.5, high=101., low=99., volume=50.)
    old = special(watching)
    launch = {**rows[-1], "time": str(old.basis_date+timedelta(days=1))}
    following = {**launch, "time": str(old.basis_date+timedelta(days=2)), "volume": 50.}
    event = special([*watching, launch, following], previous_accumulation=old)
    assert event.trigger_date == old.basis_date+timedelta(days=1)
    assert event.event_id == old.event_id
    broken = {**launch, "open": 95., "close": 94., "high": 96., "low": 93.}
    rebound = special([*watching, broken, following], previous_accumulation=old)
    assert rebound.state == "invalidated" and rebound.trigger_date is None
    missing_anchor = [p for p in watching if p["time"] != str(old.anchor_end)]
    blocked = screen([*missing_anchor, launch], previous_accumulation=old)
    assert blocked[1]["accumulation_launch"]["reasons"] == ["ACCUMULATION_ANCHOR_HISTORY_MISSING"]


def test_consecutive_spikes_are_one_historical_episode():
    rows = history()
    rows[21] = {**rows[20], "time": rows[21]["time"], "close": 105., "high": 106., "volume": 350.}
    result = study(rows)
    assert result.matching_count == 3 and result.excluded_overlap_count >= 1
    assert date.fromisoformat(rows[21]["time"]) not in {e.event_date for e in result.events}


def test_math_all_horizons_returns_excursions_and_risk_never_rejects():
    rows = history()
    result = study(rows)
    assert result.matching_count == 3 and result.status == "available"
    first = result.events[0]
    assert first.event_date == date(2025, 1, 21)
    assert first.similarity == pytest.approx(1)
    one = first.outcomes[0]
    assert one.close_return_pct == pytest.approx((102/104-1)*100)
    assert one.mfe_pct == pytest.approx((106/104-1)*100)
    assert one.mae_pct == pytest.approx((101/104-1)*100)
    assert one.giveback and not one.below_breakout
    for outcome in first.outcomes[1:]:
        assert outcome.mfe_pct == pytest.approx((106/104-1)*100)
        assert outcome.mae_pct == pytest.approx((97/104-1)*100)
        assert outcome.below_breakout and outcome.below_launch and outcome.giveback
    assert [h.sessions for h in result.horizons] == [1, 3, 5, 10, 20]
    assert all(h.giveback_rate == 1 and h.sample_count == 3 for h in result.horizons)
    assert "HISTORICAL_GIVEBACK_RISK_20D" in result.warnings
    assert special(rows).state == "confirmed" and not special(rows).plan_ready


def test_missing_expected_day_does_not_shift_horizon_or_pollute_denominator():
    rows = history()
    owner = context(rows)
    del rows[21]
    result = study(rows, owner=owner)
    assert result.matching_count == 3
    assert all(h.sample_count == 2 and h.missing_count == 1 for h in result.horizons)
    assert result.events[0].outcomes[0].status == "missing"


def test_recent_samples_are_immature_and_no_zero_probabilities():
    rows = history(2)
    # Historical event 20 is retained even when outcomes haven't matured;
    # use an explicit target at day 30 with its own prepared prefix.
    rows = rows[:31]
    rows[-1].update(open=100.5, close=104., high=105., low=100., volume=240.)
    signal = special(history(1)).model_copy(update={"basis_date": date.fromisoformat(rows[-1]["time"]),
        "trigger_date": date.fromisoformat(rows[-1]["time"])})
    result = study(rows, signal)
    assert result.status == "insufficient_samples" and result.matching_count == 1
    assert result.horizons[-1].sample_count == 0 and result.horizons[-1].immature_count == 1
    assert result.horizons[-1].giveback_rate is None


@pytest.mark.parametrize("key", ["basis_ready", "calendar_known", "atr_usable"])
def test_history_owner_failure_keeps_candidate_but_no_probability(key):
    rows = history()
    signal = special(rows)
    owner = context(rows); owner[key] = False
    result = study(rows, signal, owner)
    assert result.status == "data_blocked" and not result.horizons
    assert signal.state == "confirmed"


def test_raw_volume_company_action_window_is_excluded_without_blocking_new_event():
    rows = history()
    owner = context(rows)
    owner["action_dates"] = [rows[10]["time"]]
    result = study(rows, owner=owner)
    assert result.matching_count == 2 and result.excluded_input_count > 0
    assert "RAW_VOLUME_ACTION_WINDOWS_EXCLUDED" in result.warnings
    assert special(rows, event_context=owner).state == "confirmed"
    early = screen(rows[:21], event_context=owner)
    assert early[1]["accumulation_launch"]["reasons"] == ["ACCUMULATION_RAW_VOLUME_ACTION_WINDOW"]


def test_no_future_selection_and_uniform_price_rebase():
    rows = history()
    original = study(rows)
    changed = deepcopy(rows)
    changed[22].update(open=101., close=101., low=100., high=120.)
    rerun = study(changed)
    assert [(e.event_date, e.features) for e in rerun.events] == [(e.event_date, e.features) for e in original.events]
    rebased = [{**p, **{k: p[k]*0.5 for k in ("open", "high", "low", "close")}, "atr": {"atr14": 1.}} for p in rows]
    adjusted = study(rebased)
    prices = {"reference_close", "end_close", "maximum_high", "minimum_low"}
    assert [[o.model_dump(exclude=prices) for o in e.outcomes] for e in adjusted.events] == [
        [o.model_dump(exclude=prices) for o in e.outcomes] for e in original.events]
    assert adjusted.events[0].outcomes[0].reference_close == original.events[0].outcomes[0].reference_close/2


def test_old_payload_hash_and_no_eighth_direction():
    from app.research.screening_contract import RESEARCH_CATEGORIES
    assert MultiStrategySettings().version == 4
    signal = special(history())
    with pytest.raises(ValidationError):
        ScreeningSignal.model_validate({**signal.model_dump(), "plan_ready": True})
    assert signal.research_category not in RESEARCH_CATEGORIES.values()
    assert "accumulation" not in MultiStrategySettings().model_dump()


def test_f05_writer_risk_retention_dedupe_http_and_read_only(api, engine, monkeypatch):
    from app.market import price_map_snapshot_repository as snapshots
    from app.jobs.tw_program_nomination import analyze
    rows = history()
    event = special(rows).model_copy(update={"basis_date": DECISION.date(), "event_history": study(rows)})
    policy = observation.TaiwanObservationSettings(screening=CONFIG)
    monkeypatch.setattr(observation, "utc_now", lambda: DECISION)
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *args: {"2330": 1})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    assessment = {"policy": "tw.screening.research_directions.v3", "decision_usable": True, "settings_revision": policy.revision,
        "settings": policy.model_dump(mode="json"), "technical_parameter_revision": "parameters", "technical_revisions": {"daily": "fixture"},
        "input_revision": 1, "external_revision": "ext", "qualified_directions": ["long"], "signals": [event.model_dump(mode="json")]}
    with Session(engine) as db:
        first = observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)
        assert first["created"] == 1
        assert observation.save_observation(db, stock_id="2330", basis=DECISION.date(), cutoff=DECISION, assessment=assessment)["deduplicated"] == 1
        identifier = first["candidates"][0]["proposal"]["proposal"]["creation_id"]
        old = event.model_copy(update={"event_subtype": None, "event_history": None, "event_id": "old"})
        trade_journal.create_observation(db, symbol="2330", evidence=evidence(), now=DECISION, creation_id="old-volume",
            strategy=ObservationStrategy(version="tw.research.observation.v2", direction=1, thesis="old volume", screening=old))
        db.commit()
        saved = trade_journal.list_versions(db, creation_id=identifier, as_of=DECISION)[-1]
        assert analyze(db, {"creation_id": identifier, "evidence_hash": saved.evidence_hash})["status"] == "watching"
    client, clock, statements = api
    clock["readonly"] = True
    statements.clear()
    for prefix in (PREFIX, PREFIX+"/ai"):
        response = client.get(prefix, event_subtype="accumulation_launch", latest_events=True, view="summary", limit=1)
        assert response.status_code == 200 and [i["creation_id"] for i in response.body["items"]] == [identifier]
        assert response.body["event_subtype_filter_supported"] is True
        brief = response.body["items"][0]["screening"]["event_history"]
        assert brief["matching_count"] == 3 and not brief["events_included"] and brief["events"] == []
        detail = client.get(prefix+"/"+identifier)
        assert len(detail.body["proposal"]["strategy"]["screening"]["event_history"]["events"]) == 3
        assert not detail.body["promotion_supported"]
        legacy = client.get(prefix, event_subtype="volume_anomaly", view="summary")
        assert legacy.body["items"][0]["creation_id"] == "old-volume"
        assert client.get(prefix, event_subtype="unknown").status_code == 422
    assert_read_only(statements)
