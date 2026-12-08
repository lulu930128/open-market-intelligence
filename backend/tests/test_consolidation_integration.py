"""New consolidation contract through existing detector, geometry and Journal."""
from datetime import datetime, time, timedelta, timezone
from copy import deepcopy

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.research.multi_strategy import evaluate_screens
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal
from app.research.screening_setup import build_price_research, build_setup, plan_identity_parts
from app.market.tw_swing_screening import SwingRiskBudget
from app.research import observation_screening as observation, trade_journal
from app.research.trade_proposal import ObservationStrategy
from test_screening_directions import box, mirror, PARAMETERS
from test_screening_quality import point, setup_fixture
from test_research_trade_journal import engine, evidence
from test_research_trade_journal_http import api, PREFIX, assert_read_only

CONFIG = MultiStrategySettings(quality={}, directions={}, consolidation={}, plan={"lot_size": 1})


def evaluate(rows, config=CONFIG, **kwargs):
    return evaluate_screens(symbol="TEST", points=rows, parameters=PARAMETERS, settings=config, swings={}, **kwargs)


def get(rows, **kwargs):
    return next(s for s in evaluate(rows, **kwargs)[0] if s.family == "range")


def breakout(sign=1):
    rows = box()
    if sign == -1:
        rows = mirror(rows)
    initial = get(rows)
    current = point(30, open=103., close=105., high=106., low=102., volume=140.)
    rows.append(current if sign == 1 else mirror([current])[0])
    return rows, get(rows, previous_range=initial), initial


@pytest.mark.parametrize("sign", [1, -1])
def test_first_breakout_without_right_ma_and_same_c3_event(sign):
    rows, signal, initial = breakout(sign)
    assert "range_entry_mode" not in CONFIG.quality.model_dump()
    assert signal.plan_ready and signal.metrics["entry_mode"] == "breakout"
    assert signal.consolidation.phase == "BREAKOUT_CONFIRMED"
    assert signal.event_id == initial.event_id and initial.direction == 0 and not initial.plan_ready
    assert not any(s.family == "trend" for s in evaluate(rows)[0])
    assert signal.research_category == ("CONSOLIDATION_LONG" if sign == 1 else "CONSOLIDATION_SHORT")
    assert ScreeningSignal.model_validate_json(signal.model_dump_json()) == signal
    retest = point(31, open=104., close=104., high=105., low=102.8)
    rows.append(retest if sign == 1 else mirror([retest])[0])
    held = get(rows, previous_range=signal)
    assert held.event_id == signal.event_id and held.metrics["entry_mode"] == "retest"
    assert plan_identity_parts(signal) == ["breakout"] and plan_identity_parts(held) == ["retest"]


def geometry_fixture():
    item = setup_fixture()[0]
    item.bars.bars[-1].close_price = 105.
    for z in item.price_map.payload["zones"]:
        if z["zone_id"] == "entry":
            z.update(lower_bound=102., upper_bound=103.)
        elif z["zone_id"] == "tp1":
            z.update(lower_bound=115., upper_bound=116.)
        else:
            z.update(lower_bound=120., upper_bound=121.)
    return item


def test_independent_price_modes_and_real_plan_gates():
    _, signal, neutral = breakout()
    item = geometry_fixture()
    risk = SwingRiskBudget(risk_budget_twd=10000, lot_size=1, max_notional_twd=1000000)
    price = build_price_research(item, signal, CONFIG)
    assert price.version == "tw.consolidation_price_research.v1"
    assert {s.entry_mode for s in price.scenarios} == {"breakout", "retest"}
    assert price.scenarios[0].qualification == "qualified_geometry"
    assert price.scenarios[1].qualification == "watching"
    formal = build_setup(item, signal, CONFIG.plan, risk, quality=CONFIG.quality, directions=CONFIG.directions)
    assert formal["prices"] == [105., 100., 115., 120.]
    assert float(formal["weighted_gross_rr"]) >= 1.5
    assert not build_price_research(item, neutral, CONFIG).scenarios
    item.price_map.payload["levels"] = []
    assert build_price_research(item, signal, CONFIG).status == "data_unknown"
    with pytest.raises(ValueError, match="STRUCTURE_ZONE_MISSING"):
        build_setup(item, signal, CONFIG.plan, risk, quality=CONFIG.quality, directions=CONFIG.directions)
    item = geometry_fixture(); item.price_map.payload["zones"][1].update(lower_bound=106., upper_bound=107.)
    with pytest.raises(ValueError, match="NEAR_OBSTACLE"):
        build_setup(item, signal, CONFIG.plan, risk, quality=CONFIG.quality, directions=CONFIG.directions)
    assert all(s.qualification != "qualified_geometry" for s in build_price_research(item, signal, CONFIG).scenarios)


def test_right_and_range_share_market_episode_without_merging_candidates():
    rows = box()
    for i, row in enumerate(rows):
        row["ma"] = {"ma5": 100., "ma20": 98.+i/100, "ma60": 95.}
    signals, _ = evaluate(rows)
    consolidation, right = [next(s for s in signals if s.family == family) for family in ("range", "trend")]
    assert consolidation.event_id != right.event_id
    assert consolidation.market_structure.sample_group_id == right.market_structure.sample_group_id
    assert right.event_id in consolidation.market_structure.related_event_ids
    assert consolidation.event_id in right.market_structure.related_event_ids


def test_missing_or_malformed_input_never_fabricates_a_confirmation():
    for change in ({"volume": None}, {"volume": float("nan")}):
        rows, signal, old = breakout()
        rows[-1].update(change)
        limited = get(rows, previous_range=old)
        assert limited.consolidation.phase == "BREAKOUT_ATTEMPT" and not limited.plan_ready
    rows = box(); rows[-1]["close"] = float("nan")
    signals, assessment = evaluate(rows)
    assert not signals and assessment["range"]["reasons"] == ["OHLC_INVALID"]
    rows = box(); rows[-1]["time"] = rows[-2]["time"]
    with pytest.raises(ValueError, match="UNIQUE_AND_ORDERED"):
        evaluate(rows)


def test_consolidation_observation_is_separate_from_formal_short_price_filter():
    _, short, _ = breakout(-1)
    assessment = {"signals": [short.model_dump(mode="json")], "qualified_directions": ["short"]}
    allowed = observation.observation_directions(assessment, ("long",))
    assert "short" in allowed and assessment["qualified_directions"] == ["short"]
    assert assessment["signals"][0]["research_category"] == "CONSOLIDATION_SHORT"


@pytest.mark.parametrize("sign", [1, -1])
def test_formal_nomination_keeps_event_modes_distinct_and_reruns_idempotent(engine, monkeypatch, sign):
    from unittest.mock import Mock
    from app.market import price_map_snapshot_repository as snapshots
    from app.research import stock_nomination as nomination, mid_swing
    from app.research.trade_proposal import EvidenceItem, ProposalEvidence, canonical_json
    from test_mid_swing import install_nomination, zone
    from test_tw_swing_screening import _evidence, REQUESTED_AT, CUTOFF
    symbol = "2330" if sign == 1 else "6147"
    item = _evidence(symbol, falling=sign == -1)
    payload = dict(item.price_map.payload)
    payload["zones"] = ([zone("entry", 97.5, 98.5, "downside", "daily"), zone("tp1", 110, 112, "upside", "daily"), zone("tp2", 120, 122, "upside", "daily")]
        if sign == 1 else [zone("entry", 101.5, 102.5, "upside", "daily"), zone("tp1", 88, 90, "downside", "daily"), zone("tp2", 78, 80, "downside", "daily")])
    payload["levels"] = [{"evidence_id": name, "timeframe": "daily", "evidence_state": "derived", "source_type": "support_resistance"} for name in ("entry", "tp1", "tp2")]
    item = item.model_copy(update={"price_map": item.price_map.model_copy(update={"payload": payload})})
    install_nomination(monkeypatch, {symbol: item})
    monkeypatch.setattr(mid_swing, "read_period_maps", Mock(side_effect=AssertionError("No RIGHT/weekly gate")))
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *a: {symbol: 7})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    real_screen = nomination.screen_tw_swing_candidates
    monkeypatch.setattr(nomination, "screen_tw_swing_candidates", lambda *a: real_screen(*a).model_copy(update={"candidates": ()}))
    rows = box()+[point(30, open=103., close=105., high=106., low=102., volume=140.)]
    for i, row in enumerate(rows):
        row["time"] = str(CUTOFF-timedelta(days=30-i))
        for key in ("open", "high", "low", "close"):
            row[key] -= 5
    if sign == -1:
        rows = mirror(rows)
    signal = get(rows, previous_range=get(rows[:-1]))
    policy = observation.TaiwanObservationSettings(screening=CONFIG)
    snapshot = {"observation": {"settings": policy.model_dump(mode="json"), "input_revision": 7,
        "external_revision": "ext", "technical_parameter_revision": "test"}}
    frozen = ProposalEvidence(as_of_trade_date=CUTOFF, cutoff=REQUESTED_AT, price_basis="analysis", items=(EvidenceItem(
        source_ref="research.stock_nomination.v1", source_available_at=REQUESTED_AT, received_at=REQUESTED_AT,
        data_revision="test", snapshot_json=canonical_json(snapshot)),))
    request = nomination.StockNomination(stock_ids=(symbol,), direction="long" if sign == 1 else "short",
        strategy_profile="multi_strategy", horizon_sessions=20, as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT,
        risk=mid_swing.MidSwingRisk(risk_budget_twd=10000, lot_size=1, max_notional_twd=1000000))
    identities = {}
    with Session(engine) as db:
        for mode in ("breakout", "retest"):
            current = signal if mode == "breakout" else signal.model_copy(update={"state": "retest_held",
                "metrics": {**signal.metrics, "entry_mode": "retest"}, "consolidation": signal.consolidation.model_copy(
                    update={"phase": "RETEST_HELD", "research_entry_modes": ("retest",)})})
            for run in range(2):
                source = trade_journal.create_observation(db, symbol=symbol, evidence=frozen, now=REQUESTED_AT,
                    creation_id=f"{mode}-{run}", strategy=ObservationStrategy(version="tw.research.observation.v2",
                        direction=sign, screening=current, thesis=current.label))
                db.commit()
                result = nomination.create_nominations(db, request, automatic=True,
                    observation_source={"creation_id": source.creation_id, "evidence_hash": source.evidence_hash})
                row = result["scenarios"][0]
                assert row["decision_usable"], result
                identity = row["proposal"]["proposal"]["creation_id"]
                assert row["deduplicated"] is bool(run)
                assert not row["proposal"]["promotion_supported"]
                assert identity == identities.setdefault(mode, identity)
                if run == 0:
                    if sign == 1 and mode == "breakout":
                        import json
                        from app.research.screening_contract import current_screening_observation
                        replayed_at = REQUESTED_AT + timedelta(days=40)
                        replay_map = item.price_map.model_copy(update={"published_at": None,
                            "knowledge_cutoff": REQUESTED_AT, "computed_at": replayed_at})
                        prepared = nomination.PreparedObservationInputs(source.creation_id, "", 7, "ext", replay_map)
                        with monkeypatch.context() as reconstruction:
                            reconstruction.setattr(nomination, "utc_now", lambda: replayed_at)
                            reconstruction.setattr(nomination, "read_tw_swing_evidence",
                                lambda db, request, include_published_map: (item,) if not include_published_map else ())
                            for attempt in range(2):
                                replay = nomination.create_nominations(db, request, automatic=True,
                                    prepared_inputs=prepared,
                                    observation_source={"creation_id": source.creation_id, "evidence_hash": source.evidence_hash})
                                scenario = replay["scenarios"][0]
                                assert scenario["status"] == "HISTORICAL_RESEARCH" and scenario["proposal"] is None
                                assert scenario["deduplicated"] is bool(attempt)
                                ref = scenario["historical_ref"]
                                historical = trade_journal.list_versions(db, creation_id=ref["creation_id"], as_of=replayed_at)
                                assert len(historical) == 1 and historical[0].evidence.as_of_trade_date == CUTOFF
                                assert not historical[0].planned_trade_dates and not current_screening_observation(historical[0])
                                saved = json.loads(historical[0].evidence.items[0].snapshot_json)
                                assert saved["price_map"]["payload"]["basis_revision"] == payload["basis_revision"]
                                assert saved["historical_research"]["entry_trade_date"] < replayed_at.date().isoformat()
                                assert not saved["historical_research"]["execution_ready"] and saved["selected_zones"]
                                db.rollback()
                    # Same owner transition as 6901: re-evaluation must retain
                    # the adopted head and the original PROGRAM_NOMINATION.
                    trade_journal.move_proposal(db, creation_id=identity,
                        expected_revision_id=row["proposal"]["proposal"]["revision_id"],
                        origin="AI_NOMINATION", now=REQUESTED_AT)
                    db.commit()
                else:
                    assert row["proposal"]["proposal"]["workflow_origin"] == "AI_NOMINATION"
                    versions = trade_journal.list_versions(db, creation_id=identity, as_of=REQUESTED_AT)
                    assert len(versions) == 2 and versions[0].workflow_origin == "PROGRAM_NOMINATION"
                    db.rollback()
        assert identities["breakout"] != identities["retest"]


def test_original_journal_summary_detail_ai_and_readonly_same_evidence(engine, api, monkeypatch):
    from app.market import price_map_snapshot_repository as snapshots
    client, clock, statements = api
    rows, signal, neutral = breakout()
    policy = observation.TaiwanObservationSettings(screening=CONFIG)
    now = datetime.combine(signal.basis_date, time(12), timezone.utc)
    clock["now"] = now
    monkeypatch.setattr(observation, "utc_now", lambda: now)
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(snapshots, "read_input_revisions", lambda *a: {"TEST": 1})
    monkeypatch.setattr(snapshots, "read_price_map_external_revision", lambda: "ext")
    signal = signal.model_copy(update={"price_research": build_price_research(geometry_fixture(), signal, CONFIG)})
    assessment = {"policy": "tw.screening.research_directions.v3", "decision_usable": True,
        "settings_revision": policy.revision, "settings": policy.model_dump(mode="json"),
        "technical_parameter_revision": "parameters", "technical_revisions": {"daily": "bars"},
        "input_revision": 1, "external_revision": "ext", "signals": [signal.model_dump(mode="json")]}
    with Session(engine) as db:
        first = observation.save_observation(db, stock_id="TEST", basis=signal.basis_date, cutoff=now, assessment=assessment)
        second = observation.save_observation(db, stock_id="TEST", basis=signal.basis_date, cutoff=now, assessment=assessment)
        assert first["created"] == 1 and second["created"] == 0 and second["deduplicated"] == 1
        db.commit()
    identity = first["candidates"][0]["proposal"]["proposal"]["creation_id"]
    clock["readonly"] = True; statements.clear()
    for prefix in (PREFIX, PREFIX+"/ai"):
        summary = client.get(prefix, screening_family="range", latest_events=True, view="summary")
        assert summary.status_code == 200
        assert summary.body["items"][0]["screening"]["consolidation"] == signal.consolidation.model_dump(mode="json")
        detail = client.get(prefix+"/"+identity)
        assert detail.status_code == 200
        value = detail.body["proposal"]["strategy"]["screening"]
        assert value["market_structure"] == signal.market_structure.model_dump(mode="json")
        assert value["price_research"] == signal.price_research.model_dump(mode="json")
    assert_read_only(statements)
