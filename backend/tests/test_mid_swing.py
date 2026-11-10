"""Mid-Swing source acceptance: actual F01/ATR owner, isolated Journal, offline IO."""
from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.market import price_map_snapshot_repository as repository
from app.market.stock_price_map_schemas import METHODOLOGY_VERSION
from app.market.tw_swing_prefilter import SwingDiscoveryRequest
from app.market.tw_swing_screening import SwingPriceMapEvidence, SwingReason
from app.market.tw_trade_eligibility import EligibilityEvidence
from app.research import mid_swing, stock_nomination as nomination, trade_journal
from app.research.paper_outcome import calculate_paper_outcomes
from app.research.trade_proposal import MidSwingWindow, PaperTarget, ProposalVersion
from test_research_trade_journal import bar, create, engine, strategy
from test_research_trade_journal_http import api, PREFIX, assert_read_only
from test_tw_swing_screening import CUTOFF, REQUESTED_AT, _evidence


@pytest.fixture(scope="module")
def inputs():
    # Real TaiwanTechnicalService.calculate output, including the actual flat
    # parameter_contract. Never hand-build the ATR contract under test.
    return {symbol: _evidence(symbol, falling=falling) for symbol, falling in (("2330", False), ("6147", True))}


def zone(identity, low, high, side, frame="weekly"):
    return dict(zone_id=identity, lower_bound=low, upper_bound=high, side=side,
                scanner_eligible=True, geometry_status="ready", timeframes=[frame], evidence_ids=[identity])


def period(item, frame="weekly", score=None):
    short = item.stock_id == "6147"
    payload = {"version": "tw.stock.price_map.v4", "stock_id": item.stock_id, "status": "ready",
        "structure_timeframe": frame, "structure_input_usable": True, "decision_usable": True,
        "evidence_timeframes": [frame], "basis_revision": frame + ":" + item.stock_id,
        "generated_at": (REQUESTED_AT - timedelta(minutes=30)).isoformat(),
        "reference": {"trade_date": CUTOFF.isoformat(), "price": 100, "finalization": "completed_session",
                      "official_final": True, "release_status": "released"},
        "parameter_contract": item.technical.parameter_contract,
        "corporate_action": {"coverage_status": "complete", "affected_dates": []},
        "technical": {"score": score if score is not None else -3 if short else 3},
        "zones": ([zone("stop", 108, 110, "upside", frame), zone("tp1", 90, 92, "downside", frame),
                   zone("tp2", 80, 82, "downside", frame)] if short else
                  [zone("stop", 90, 94, "downside", frame), zone("tp1", 110, 112, "upside", frame),
                   zone("tp2", 120, 122, "upside", frame)])}
    payload["levels"] = [{"evidence_id": z["zone_id"], "timeframe": frame,
        "confirmation": f"completed_{frame}_indicator", "evidence_state": "derived",
        "source_type": "support_resistance"} for z in payload["zones"]]
    return SwingPriceMapEvidence(status="ready", published_at=REQUESTED_AT - timedelta(minutes=20), payload=payload)


def setup(item, *, risk=None, maps=None):
    return mid_swing.build_setup(item, "short" if item.stock_id == "6147" else "long",
        maps if maps is not None else {"weekly": period(item)},
        risk or mid_swing.MidSwingRisk(risk_budget_twd="12000"), CUTOFF, REQUESTED_AT)


@pytest.mark.parametrize("symbol,sign,edge", [("2330", 1, 90), ("6147", -1, 110)])
def test_real_atr_contract_structural_tick_stop_and_one_lot_split(inputs, symbol, sign, edge):
    item = inputs[symbol]
    assert item.technical.parameter_contract["schema_version"] == "tw.technical.parameters.v1"
    assert item.technical.parameter_contract["atr_period"] == 14
    assert "defaults" not in item.technical.parameter_contract
    result = setup(item)
    entry, stop, tp1, tp2 = result["prices"]
    assert sign * (edge - stop) >= result["atr"]["value"]
    assert sign * (entry - stop) > 0 and sign * (tp1 - entry) > 0 and sign * (tp2 - tp1) > 0
    assert abs(entry - stop) / entry > 0.005
    assert result["shares"] == 1000  # one entry lot is sufficient
    assert result["risk"]["exit_shares"] == [500, 500]
    assert result["risk"]["exit_lots"] == ["Odd", "Odd"]
    assert Decimal(result["risk"]["gross_stop_risk_twd"]) <= 12000
    assert result["target_timeframes"] == ["weekly", "weekly"]
    assert result["atr"]["technical_revision"] == item.technical.technical_revision
    assert result["price_maps"]["weekly"]["payload"]["basis_revision"] == "weekly:" + symbol


def test_real_technical_report_negative_score_drives_short_setup(inputs, monkeypatch):
    from app.market import technical_report as report
    from app.market.technical_parameters import get_technical_analysis_parameters
    monkeypatch.setattr(report, "_daily_context", lambda **kw: {"institutional": None, "margin": None})
    monkeypatch.setattr(report, "_stock_market", lambda **kw: "TWSE")
    actual = report._build_indicator_report(db=object(), stock_id="6147", timeframe="weekly",
        parameters=get_technical_analysis_parameters(persisted_settings={}), point_count=80,
        indicator={"time": CUTOFF, "close": 100, "ma": {"ma5": 102, "ma20": 105, "ma60": 110}})
    assert actual["score"] == -3
    result = setup(inputs["6147"], maps={"weekly": period(inputs["6147"], score=actual["score"])})
    assert result["weekly_direction_score"] == -3 and result["prices"][1] > result["prices"][0]


@pytest.mark.parametrize("value", [None, True, float("nan"), float("inf"), -2.5, "malformed"])
def test_signed_score_rejects_invalid_scores(value):
    assert mid_swing._signed_score(value) is None


def test_odd_integer_exits_and_notional_cap(inputs):
    result = setup(inputs["2330"], risk=mid_swing.MidSwingRisk(risk_budget_twd="35", lot_size=1))
    assert result["shares"] == 3 and result["risk"]["exit_shares"] == [1, 2]
    capped = setup(inputs["2330"], risk=mid_swing.MidSwingRisk(risk_budget_twd="50000", max_notional_twd="100000"))
    assert capped["shares"] == 1000
    with pytest.raises(ValueError, match="TWO_EXIT_SHARES"):
        setup(inputs["2330"], risk=mid_swing.MidSwingRisk(risk_budget_twd="20", lot_size=1))


@pytest.mark.parametrize("fault,reason", [("missing", "WEEKLY_SNAPSHOT_MISSING"),
    ("partial", "WEEKLY_SNAPSHOT_NOT_USABLE"), ("stale", "WEEKLY_SNAPSHOT_REVISION_STALE"),
    ("late", "WEEKLY_SOURCE_AFTER_CUTOFF"), ("identity", "WEEKLY_SNAPSHOT_BASIS_MISMATCH"),
    ("corporate", "WEEKLY_CORPORATE_ACTION_NOT_USABLE"), ("neutral", "WEEKLY_DIRECTION_NOT_CONFIRMED")])
def test_weekly_quality_never_falls_back_to_daily(inputs, fault, reason):
    pm = period(inputs["2330"])
    data = deepcopy(pm.payload)
    if fault == "partial":
        data["decision_usable"] = False
    elif fault == "late":
        data["generated_at"] = (REQUESTED_AT + timedelta(seconds=1)).isoformat()
    elif fault == "identity":
        data["structure_timeframe"] = "daily"
    elif fault == "corporate":
        data["corporate_action"]["coverage_status"] = "partial"
    elif fault == "neutral":
        data["technical"]["score"] = 0
    pm = pm.model_copy(update={"payload": data, "reason_codes": (SwingReason.SNAPSHOT_REVISION_STALE,) if fault == "stale" else ()})
    with pytest.raises(ValueError, match=reason):
        setup(inputs["2330"], maps={} if fault == "missing" else {"weekly": pm})


def test_monthly_partial_is_visible_and_completed_monthly_can_converge(inputs):
    item = inputs["2330"]
    monthly = period(item, "monthly")
    partial = monthly.model_copy(update={"status": "partial"})
    limited = setup(item, maps={"weekly": period(item), "monthly": partial})
    assert limited["decision_usable"] and "MONTHLY_SNAPSHOT_NOT_USABLE" in limited["limitations"]
    assert limited["price_maps"]["monthly"] is None
    data = deepcopy(monthly.payload)
    data["zones"] = [zone("month-support", 88, 92, "downside", "monthly"),
                     zone("month-target", 130, 132, "upside", "monthly")]
    data["levels"].append({"evidence_id": "month-support", "timeframe": "monthly",
        "source_type": "support_resistance", "evidence_state": "derived", "confirmation": "completed_monthly_indicator"})
    weekly_data = deepcopy(period(item).payload)
    weekly_data["zones"] = weekly_data["zones"][:2]
    result = setup(item, risk=mid_swing.MidSwingRisk(risk_budget_twd="20000"), maps={"weekly": period(item).model_copy(update={"payload": weekly_data}),
        "monthly": monthly.model_copy(update={"payload": data})})
    assert result["target_timeframes"] == ["weekly", "monthly"]
    assert result["prices"][1] < limited["prices"][1]
    assert any(z["timeframe"] == "monthly" for z in result["stop_zones"])
    with pytest.raises(ValueError, match="TWO_DISTINCT_HIGHER_TIMEFRAME_TARGETS_MISSING"):
        setup(item, maps={"weekly": period(item).model_copy(update={"payload": weekly_data})})


def install_nomination(monkeypatch, inputs):
    monkeypatch.setattr(nomination, "utc_now", lambda: REQUESTED_AT)
    monkeypatch.setattr(nomination, "read_tw_swing_evidence", lambda db, request: tuple(inputs[s] for s in request.stock_ids))
    monkeypatch.setattr(mid_swing, "read_period_maps", lambda db, request, items: {i.stock_id: {"weekly": period(i)} for i in items})
    monkeypatch.setattr(nomination, "read_tw_trade_eligibility_evidence", lambda request, db:
        EligibilityEvidence(stock_id=request.stock_id, market=request.market))


def nomination_body(horizon=20, **changes):
    return dict(stock_ids=["2330", "6147"], direction="both", as_of_trade_date=CUTOFF.isoformat(),
        requested_at=REQUESTED_AT.isoformat(), strategy_profile="mid_swing", horizon_sessions=horizon,
        risk={"risk_budget_twd": "12000"}, **changes)


@pytest.mark.parametrize("horizon", [20, 40])
def test_nomination_http_journal_preserves_frozen_sources_and_blocks_promotion(api, inputs, monkeypatch, horizon):
    install_nomination(monkeypatch, inputs)
    client, clock, statements = api
    clock["now"] = REQUESTED_AT
    result = client.post(PREFIX + "/nominations", nomination_body(horizon))
    assert result.status_code == 201, result.body
    saved = [r for r in result.body["scenarios"] if r["proposal"]]
    assert {(r["stock_id"], r["direction"]) for r in saved} == {("2330", "long"), ("6147", "short")}
    for row in saved:
        read, proposal = row["proposal"], row["proposal"]["proposal"]
        assert read["promotion_supported"] is False and row["decision_usable"] is True
        assert proposal["mid_swing"]["holding_sessions"] == horizon
        assert len(proposal["planned_trade_dates"]) == horizon + 4
        assert read["valid_until_date"] == proposal["planned_trade_dates"][4]
        assert proposal["strategy"]["shares"] == 1000
        snap = json.loads(proposal["evidence"]["items"][0]["snapshot_json"])
        assert snap["mid_swing"]["price_maps"]["weekly"]["payload"]["structure_timeframe"] == "weekly"
        assert snap["mid_swing"]["risk"]["exit_shares"] == [500, 500]
        if row["direction"] == "short":
            assert snap["eligibility"]["borrow_available"] == "unknown"
        statements.clear()
        blocked = client.post(f"{PREFIX}/{proposal['creation_id']}/promote", {
            "expected_revision_id": proposal["revision_id"], "owner_id": "user"})
        assert blocked.body["status"] == "DATA_BLOCKED" and blocked.body["candidate"] is None
        stage = client.post(f"{PREFIX}/{proposal['creation_id']}/stage", {
            "expected_revision_id": proposal["revision_id"], "client_intent_id": "mid-test"})
        assert stage.status_code == 422 and stage.body["detail"]["code"] == "MID_SWING_RESEARCH_ONLY"
        assert_read_only(statements)
    clock["readonly"] = False


def test_missing_weekly_saved_nothing(api, inputs, monkeypatch):
    install_nomination(monkeypatch, inputs)
    monkeypatch.setattr(mid_swing, "read_period_maps", lambda *args: {})
    result = api[0].post(PREFIX + "/nominations", nomination_body())
    assert result.body["status"] == "DATA_BLOCKED"
    assert all(r["proposal"] is None and not r["decision_usable"] for r in result.body["scenarios"])
    assert any("WEEKLY_SNAPSHOT_MISSING" in r["reason_codes"] for r in result.body["scenarios"])


def test_period_repository_read_is_bounded_revision_checked_and_query_only(engine, inputs, monkeypatch):
    from app.db.models import TaiwanPriceMapSnapshot, TaiwanTechnicalInputRevision
    for table in (TaiwanPriceMapSnapshot.__table__, TaiwanTechnicalInputRevision.__table__):
        table.create(engine)
    item = inputs["2330"]
    with Session(engine) as db, db.begin():
        db.add(TaiwanTechnicalInputRevision(stock_id="2330", generation=7))
        for frame in ("weekly", "monthly"):
            db.add(TaiwanPriceMapSnapshot(stock_id="2330", timeframe=frame, claim_token="fixture",
                input_revision=7, parameter_revision=item.technical.parameter_contract["parameter_revision"],
                corporate_revision="external", methodology_version=METHODOLOGY_VERSION, status="ready",
                basis_date=CUTOFF, claimed_at=REQUESTED_AT, published_at=REQUESTED_AT,
                payload_json=json.dumps(period(item, frame).payload)))
    monkeypatch.setattr(repository, "snapshot_storage_available", lambda db: True)
    monkeypatch.setattr(repository, "read_price_map_external_revision", lambda: "external")
    calls = Mock(wraps=repository.read_price_map_snapshots)
    monkeypatch.setattr(repository, "read_price_map_snapshots", calls)
    with Session(engine) as db:
        db.execute(text("PRAGMA query_only=ON"))
        maps = mid_swing.read_period_maps(db, nomination.StockNomination(**nomination_body()), (item,))
        assert set(maps["2330"]) == {"weekly", "monthly"}
        assert not maps["2330"]["weekly"].reason_codes
        assert maps["2330"]["weekly"].payload["structure_timeframe"] == "weekly"
        assert maps["2330"]["weekly"].snapshot_header["input_revision"] == 7
    assert [(call.args[1], call.args[2]) for call in calls.call_args_list] == [(["2330"], "weekly"), (["2330"], "monthly")]


def make_version(db, horizon=20, **strategy_changes):
    return create(db, horizon_sessions=horizon, mid_swing=MidSwingWindow(holding_sessions=horizon),
        strategy=strategy(version=mid_swing.STRATEGY_VERSION, entry_rule="at_or_below", entry_price=100,
            stop_price=90, targets=(PaperTarget(price=120, fraction=0.5), PaperTarget(price=130, fraction=0.5)),
            **strategy_changes))


def replay(version, bars):
    cutoff = datetime.combine(version.planned_trade_dates[-1], time(12), timezone.utc)
    return calculate_paper_outcomes(version=version, decision_at=version.effective_at,
        outcome_as_of=cutoff, bars=bars)


@pytest.mark.parametrize("horizon", [20, 40])
def test_holding_from_late_fill_not_proposal_and_frozen_calendar(engine, horizon):
    with Session(engine) as db, db.begin():
        version = make_version(db, horizon)
    dates = version.planned_trade_dates
    bars = [bar(d, open_price=105, high_price=106, low_price=104, close_price=105) for d in dates[:4]]
    bars += [bar(d, open_price=100, high_price=104, low_price=98, close_price=102) for d in dates[4:]]
    outcome = replay(version, bars)["outcomes"][0]
    assert outcome["horizon_sessions"] == horizon and outcome["holding_sessions_observed"] == horizon
    assert outcome["paper"]["entry_trade_date"] == dates[4].isoformat()
    assert outcome["horizon_end_trade_date"] == dates[4 + horizon - 1].isoformat()
    assert outcome["paper"]["exits"][0]["held_sessions"] == horizon
    assert outcome["paper"]["state"] == "expired"
    assert ProposalVersion.model_validate_json(version.model_dump_json()) == version
    limited = replay(version, bars[:-4])["outcomes"][0]
    assert limited["paper"]["state"] == "open" and limited["paper"]["gross_pnl"] is None


def test_entry_expiry_gaps_ambiguity_and_missing_prefix(engine):
    with Session(engine) as db, db.begin():
        version = make_version(db)
    dates = version.planned_trade_dates
    unfilled = [bar(d, open_price=105, high_price=106, low_price=104, close_price=105) for d in dates[:5]]
    result = replay(version, unfilled + [bar(d) for d in dates[5:]])["outcomes"][0]
    assert result["paper"]["fill_assessment"] == "unfilled" and result["horizon_end_trade_date"] is None
    bars = [bar(d) for d in dates]
    bars[0] = bar(dates[0], open_price=89, low_price=88, high_price=101, close_price=95)
    assert "entry_gap_outside_strategy_bracket" in replay(version, bars)["outcomes"][0]["limitations"]
    bars[0] = bar(dates[0], open_price=105, low_price=99, high_price=121, close_price=101)
    assert replay(version, bars)["outcomes"][0]["paper"]["fill_assessment"] == "ambiguous"
    bars = [bar(d) for d in dates]
    bars[1] = bar(dates[1], open_price=88, low_price=87, high_price=91, close_price=89)
    result = replay(version, bars)["outcomes"][0]
    assert result["paper"]["exits"][0]["price"] == 88
    missing = replay(version, bars[1:])["outcomes"][0]
    assert missing["paper"]["entry_price"] is None and missing["coverage"] == "partial"


def test_two_stage_target_then_holding_expiry(engine):
    with Session(engine) as db, db.begin():
        version = make_version(db)
    bars = [bar(d) for d in version.planned_trade_dates]
    bars[1] = bar(version.planned_trade_dates[1], open_price=110, high_price=121, low_price=109, close_price=118)
    result = replay(version, bars)["outcomes"][0]
    assert [(e["kind"], e["fraction"]) for e in result["paper"]["exits"]] == [("target", 0.5), ("expiry", 0.5)]


def test_legacy_serialization_and_daily_profile_regression(engine):
    with Session(engine) as db, db.begin():
        version = create(db)
    assert "mid_swing" not in version.model_dump(mode="json")
    assert [o["horizon_sessions"] for o in replay(version, [bar(d) for d in version.planned_trade_dates])["outcomes"]] == [10, 15]
    legacy = nomination.StockNomination(stock_ids=("2330",), as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT)
    assert "strategy_profile" not in legacy.model_dump(mode="json") and "risk" not in legacy.model_dump(mode="json")
    for horizon in (10, 15):
        assert SwingDiscoveryRequest(as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT, horizon_sessions=horizon).detail_request(("2330",)).horizon_sessions == horizon
    with pytest.raises(ValueError, match="Outcome horizon"):
        calculate_paper_outcomes(version=version, decision_at=version.effective_at,
            outcome_as_of=version.effective_at, bars=[], horizon_sessions=40)


@pytest.mark.parametrize("horizon", [20, 40])
def test_bounded_omi_screen_discovery_resume_dedupe_and_profile_identity(api, engine, inputs, monkeypatch, horizon):
    from test_tw_swing_prefilter import _install
    calls, _ = _install(monkeypatch, inputs)
    install_nomination(monkeypatch, inputs)
    request = SwingDiscoveryRequest(as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT,
        strategy_profile="mid_swing", horizon_sessions=horizon, risk={"risk_budget_twd": "12000"},
        batch_size=1, top_n=2, detail_batch_size=1, max_detail_batches=1)
    api[1]["now"] = REQUESTED_AT
    command = {"request": request.model_dump(mode="json")}
    first = api[0].post(PREFIX + "/discovery", command)
    assert first.status_code == 201, first.body
    assert first.body["status"] == "in_progress" and first.body["created"] == 0
    second = api[0].post(PREFIX + "/discovery", {**command, "checkpoint": first.body["checkpoint"]})
    final = api[0].post(PREFIX + "/discovery", {**command, "checkpoint": second.body["checkpoint"]})
    assert final.status_code == 201, final.body
    assert final.body["nomination_origin"] == "OMI_SCREEN"
    assert final.body["strategy_profile"] == "mid_swing" and final.body["holding_horizon_sessions"] == horizon
    assert final.body["mid_swing_coverage"]["qualified"] == 2, final.body["candidates"]
    proposals = [r["proposal"]["proposal"] for r in final.body["candidates"] if r["proposal"]]
    assert len(proposals) == 2
    assert all(json.loads(p["evidence"]["items"][0]["snapshot_json"])["discovery"]["snapshot_id"] for p in proposals)
    repeated = api[0].post(PREFIX + "/discovery", {**command, "checkpoint": final.body["checkpoint"]})
    assert repeated.body["created"] == 0 and repeated.body["deduplicated"] == 2
    assert all(len(call["symbols"]) == 1 and len(call["trade_dates"]) == horizon for call in calls["canonical"])
    assert all(call.horizon_sessions == 10 for call in calls["detail"])  # daily timing, not holding duration
    other = request.model_copy(update={"horizon_sessions": 40 if horizon == 20 else 20})
    mismatch = api[0].post(PREFIX + "/discovery", {"request": other.model_dump(mode="json"), "checkpoint": final.body["checkpoint"]})
    assert mismatch.status_code == 422
    fresh = api[0].post(PREFIX + "/discovery", {"request": other.model_copy(update={"batch_size": 2,
        "max_detail_batches": 2}).model_dump(mode="json")})
    new_ids = {r["proposal"]["proposal"]["creation_id"] for r in fresh.body["candidates"] if r["proposal"]}
    assert new_ids.isdisjoint({p["creation_id"] for p in proposals})
    with Session(engine) as db:
        assert len(db.execute(select(trade_journal.proposal_versions)).all()) == 4


def test_auto_discovery_weekly_unknown_coverage_is_separate_from_daily_detail(api, inputs, monkeypatch):
    from test_tw_swing_prefilter import _install
    _install(monkeypatch, inputs)
    install_nomination(monkeypatch, inputs)
    monkeypatch.setattr(mid_swing, "read_period_maps", lambda db, request, items: {})
    request = SwingDiscoveryRequest(as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT,
        strategy_profile="mid_swing", horizon_sessions=20, risk={"risk_budget_twd": "12000"},
        batch_size=2, top_n=2, detail_batch_size=2)
    result = api[0].post(PREFIX + "/discovery", {"request": request.model_dump(mode="json")})
    assert result.status_code == 201, result.body
    assert result.body["coverage"]["detail_qualified"] == 2
    assert result.body["mid_swing_coverage"]["qualified"] == 0
    coverage = result.body["mid_swing_coverage"]
    assert coverage["data_unknown"] == coverage["considered"] == 4
    assert coverage["stock_considered"] == coverage["stock_data_blocked"] == 2
    assert coverage["stock_valid_completed"] == 0


def test_distinct_stock_completion_requires_all_directions_and_keeps_no_setup():
    rows = [
        {"stock_id": "1309", "direction": "long", "decision_usable": True, "reason_codes": ["MONTHLY_SNAPSHOT_MISSING"]},
        {"stock_id": "1309", "direction": "short", "research_outcome": "valid_no_setup", "reason_codes": ["NO_SETUP"]},
        {"stock_id": "1310", "direction": "long", "decision_usable": True, "reason_codes": []},
        {"stock_id": "1310", "direction": "short", "reason_codes": ["WEEKLY_SNAPSHOT_MISSING"]},
        {"stock_id": "2330", "direction": "long", "research_outcome": "valid_no_setup", "reason_codes": ["NO_SETUP"]},
        {"stock_id": "2330", "direction": "short", "research_outcome": "valid_no_setup", "reason_codes": ["SHORT_PRICE_CAP"]},
    ]
    result = nomination._mid_swing_research_coverage(rows, ["1309", "1310", "2330", "6147"])
    assert result["considered"] == 6 and result["stock_considered"] == 4
    assert result["stock_valid_completed"] == 2 and result["stock_valid_no_setup"] == 1
    assert result["valid_no_setup"] == 3 and result["blocked"] == result["data_unknown"] == 1
    assert result["stock_data_unknown"] == result["stock_data_blocked"] == 2
    assert result["stock_outcomes"] == {"1309": "valid_completed", "1310": "data_blocked",
                                        "2330": "valid_no_setup", "6147": "data_blocked"}
    assert not result["complete"]


@pytest.mark.parametrize("weekly_ready", [True, False])
def test_real_no_setup_requires_weekly_and_is_not_data_blocked(api, inputs, monkeypatch, weekly_ready):
    from test_tw_swing_prefilter import _install
    _install(monkeypatch, inputs)
    install_nomination(monkeypatch, inputs)
    original_screen = nomination.screen_tw_swing_candidates
    def no_setup(request, evidence):
        result = original_screen(request, evidence)
        return result.model_copy(update={"candidates": ()})
    monkeypatch.setattr(nomination, "screen_tw_swing_candidates", no_setup)
    if not weekly_ready:
        monkeypatch.setattr(mid_swing, "read_period_maps", lambda *a: {})
    request = SwingDiscoveryRequest(as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT,
        strategy_profile="mid_swing", horizon_sessions=20, risk={"risk_budget_twd": "12000"},
        batch_size=2, top_n=2, detail_batch_size=2)
    result = api[0].post(PREFIX + "/discovery", {"request": request.model_dump(mode="json")})
    assert result.status_code == 201, result.body
    coverage = result.body["mid_swing_coverage"]
    assert coverage["stock_valid_completed"] == (2 if weekly_ready else 0)
    assert coverage["stock_valid_no_setup"] == (2 if weekly_ready else 0)
    assert result.body["data_blocked"] == (0 if weekly_ready else 4)
    assert result.body["created"] == 0
    assert result.body["created"] == 0 and result.body["status"] == "partial"


def test_monitor_uses_completed_daily_stop_evidence_and_entry_ttl(api, inputs, monkeypatch):
    from app.research import proposal_monitor as monitor
    from app.research.candidate_evidence import MarketEvidence
    from app.research.conditional_candidate import Evidence, Metric
    from app.market.trading_calendar import TAIWAN_TZ
    install_nomination(monkeypatch, inputs)
    api[1]["now"] = REQUESTED_AT
    saved = api[0].post(PREFIX + "/nominations",
        {**nomination_body(), "stock_ids": ["2330"], "direction": "long"}).body["scenarios"][0]["proposal"]["proposal"]
    day = datetime.fromisoformat(saved["planned_trade_dates"][0]).date()
    now = datetime.combine(day, time(10), TAIWAN_TZ)
    api[1]["now"] = now
    monkeypatch.setattr(monitor, "utc_now", lambda: api[1]["now"])
    active = {"item": inputs["2330"], "weekly": True, "price": Decimal("85")}
    monkeypatch.setattr(monitor, "read_tw_swing_evidence", lambda db, request: (active["item"],))
    monkeypatch.setattr(mid_swing, "read_period_maps", lambda db, request, items:
        {"2330": {"weekly": period(items[0])}} if active["weekly"] else {})

    def price_evidence(db, symbol, stamp):
        price = Evidence(value=active["price"], source="actual_trade", source_at=stamp, received_at=stamp,
            available_at=stamp, valid_until=stamp + timedelta(seconds=30), revision="quote-v1", timeframe="snapshot", quality="usable")
        return MarketEvidence(values={Metric(kind="price", field="last_trade", timeframe="snapshot").key: price},
            price_evidence={"market": "TWSE", "trade_date": day.isoformat(), "source": "actual_trade"})

    monkeypatch.setattr(monitor, "read_research_price_evidence", price_evidence)
    monkeypatch.setattr(monitor, "read_tw_trade_eligibility_evidence", lambda request, db:
        EligibilityEvidence(stock_id=request.stock_id, market=request.market))
    api[1]["readonly"] = True
    api[2].clear()
    def observe():
        response = api[0].get(f"{PREFIX}/{saved['creation_id']}/monitor")
        assert response.status_code == 200, response.body
        return response.body
    intraday = observe()
    assert intraday["status"] == "DATA_UNKNOWN"
    assert intraday["reason_codes"] == ["INTRADAY_STOP_OBSERVATION_ENTRY_BRACKET_UNUSABLE"]
    active["price"] = Decimal("99")
    ready = observe()
    assert ready["status"] == "REVIEWABLE", ready
    assert ready["confirmation_evidence"]["weekly_basis_revision"] == "weekly:2330"
    assert ready["eligibility"]["event_coverage_complete"] is False and not ready["execution_ready"]
    active["weekly"] = False
    assert observe()["reason_codes"] == ["WEEKLY_SNAPSHOT_MISSING"]
    active["weekly"] = True
    original = active["item"]
    last = original.bars.bars[-1].model_copy(update={"low_price": Decimal("85")})
    active["item"] = original.model_copy(update={"bars": original.bars.model_copy(update={"bars": (*original.bars.bars[:-1], last)})})
    assert observe()["reason_codes"] == ["COMPLETED_DAILY_STRUCTURAL_STOP_TOUCHED"]
    api[1]["now"] = datetime.combine(datetime.fromisoformat(saved["planned_trade_dates"][5]).date(), time(10), TAIWAN_TZ)
    assert observe()["status"] == "EXPIRED"  # entry expiry, not 20-day holding expiry
    assert_read_only(api[2])


@pytest.mark.parametrize("fault,code", [("atr", "COMPLETED_DAILY_ATR14_MISSING"),
    ("period", "COMPLETED_PERIOD_PROVENANCE_MISSING"), ("volatility_only", "WEEKLY_STRUCTURAL_STOP_MISSING")])
def test_missing_atr_period_provenance_and_structural_stop(inputs, fault, code):
    item = inputs["2330"]
    weekly = period(item)
    if fault == "atr":
        points = (*item.technical.points[:-1], {**item.technical.points[-1], "atr": {}})
        item = item.model_copy(update={"technical": item.technical.model_copy(update={"points": points})})
    else:
        payload = deepcopy(weekly.payload)
        for level in payload["levels"]:
            if fault == "period":
                level["confirmation"] = "current_partial"
            else:
                level["source_type"] = "bollinger"
        weekly = weekly.model_copy(update={"payload": payload})
    with pytest.raises(ValueError, match=code):
        setup(item, maps={"weekly": weekly})


def test_mid_replay_http_roundtrip_and_supplied_bar_limit(api, engine, inputs, monkeypatch):
    install_nomination(monkeypatch, inputs)
    api[1]["now"] = REQUESTED_AT
    saved = api[0].post(PREFIX + "/nominations", {**nomination_body(40), "stock_ids": ["2330"], "direction": "long"}).body["scenarios"][0]["proposal"]["proposal"]
    version = ProposalVersion.model_validate(saved)
    bars = [bar(d, open_price=99, high_price=103, low_price=98, close_price=100, price_basis=version.evidence.price_basis)
            for d in version.planned_trade_dates]
    cutoff = datetime.combine(version.planned_trade_dates[-1], time(12), timezone.utc)
    api[1].update(now=cutoff, readonly=True)
    api[2].clear()
    body = {"decision_at": saved["effective_at"], "outcome_as_of": cutoff.isoformat(),
        "horizon_sessions": 40, "bars": [b.model_dump(mode="json") for b in bars]}
    response = api[0].post(f"{PREFIX}/{saved['creation_id']}/paper-outcome", body)
    assert response.status_code == 200, response.body
    assert response.body["evaluation"]["outcomes"][0]["holding_sessions_observed"] == 40
    repeated = api[0].post(f"{PREFIX}/{saved['creation_id']}/paper-outcome", response.body["replay_request"])
    assert repeated.body["evaluation"] == response.body["evaluation"]
    assert_read_only(api[2])


@pytest.mark.parametrize("changes", [{"horizon_sessions": 10}, {"risk": None}, {"market": "US"},
    {"quantity": 1000}, {"strategy_profile": "daily"}, {"risk": {"risk_budget_twd": 0}}])
def test_profile_configuration_is_explicit(changes):
    with pytest.raises(ValidationError):
        nomination.StockNomination.model_validate({**nomination_body(), **changes})
