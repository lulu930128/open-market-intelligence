"""Post-deployment defects: frozen proposal reuse and canonical bar coverage."""
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import capability_contract, data_quality_contract
from app.ai.market_context.taiwan_bar_projection import project_taiwan_bar_series
from app.ai.market_context.taiwan_projection import _compact_single_intraday_series
from app.market.tw_bar_service import read_taiwan_index_intraday_bars
from app.research import mid_swing, stock_nomination as nomination, trade_journal
from test_mid_swing import engine, inputs, install_nomination, period
from test_tw_requested_intraday_interval import DAY, NOW, _db, seed_index
from test_tw_swing_screening import CUTOFF, REQUESTED_AT


@pytest.mark.parametrize("symbol,direction", [("2330", "long"), ("6147", "short")])
@pytest.mark.parametrize("fault,reason,outcome", [
    ("neutral", "WEEKLY_DIRECTION_NOT_CONFIRMED", "valid_no_setup"),
    ("opposite", "WEEKLY_DIRECTION_NOT_CONFIRMED", "valid_no_setup"),
    ("unknown", "WEEKLY_DIRECTION_SCORE_UNKNOWN", "data_blocked"),
    ("missing", "WEEKLY_SNAPSHOT_MISSING", "data_blocked"),
    ("stop", "WEEKLY_STRUCTURAL_STOP_MISSING", "valid_no_setup"),
    ("daily", "NO_QUALIFIED_DIRECTION_SETUP", "valid_no_setup"),
    ("unchanged", None, "valid_completed"),
])
def test_existing_mid_proposal_rechecks_current_gates_without_journal_mutation(
    engine, inputs, monkeypatch, symbol, direction, fault, reason, outcome,
):
    install_nomination(monkeypatch, inputs)
    request = nomination.StockNomination(
        stock_ids=(symbol,), direction=direction, strategy_profile="mid_swing",
        horizon_sessions=20, risk={"risk_budget_twd": "12000"},
        as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT,
    )
    with Session(engine) as db:
        first = nomination.create_nominations(db, request, automatic=True)["scenarios"][0]
    assert first["decision_usable"] and not first["deduplicated"]
    with Session(engine) as db:
        journal_before = db.execute(select(trade_journal.proposal_versions)).all()

    item = inputs[symbol]
    weekly = period(item).model_copy(deep=True)
    maps = {symbol: {"weekly": weekly}}
    if fault == "neutral":
        weekly.payload["technical"]["score"] = 0
    elif fault == "opposite":
        weekly.payload["technical"]["score"] *= -1
    elif fault == "unknown":
        weekly.payload["technical"]["score"] = None
    elif fault == "missing":
        maps[symbol] = {}
    elif fault == "stop":
        weekly.payload["zones"] = [z for z in weekly.payload["zones"] if z["zone_id"] != "stop"]
    elif fault == "daily":
        screen = nomination.screen_tw_swing_candidates
        monkeypatch.setattr(nomination, "screen_tw_swing_candidates", lambda *args:
            screen(*args).model_copy(update={"candidates": ()}))
    monkeypatch.setattr(mid_swing, "read_period_maps", lambda *args: maps)
    with Session(engine) as db:
        row = nomination.create_nominations(db, request, automatic=True)["scenarios"][0]
    coverage = nomination._mid_swing_research_coverage([row], [symbol], (direction,))
    assert row["deduplicated"] and row["proposal"] == first["proposal"]
    assert row["decision_usable"] is (fault == "unchanged"), row
    assert row["status"] == ("WAITING_PRICE" if fault == "unchanged" else "WAITING_RESEARCH")
    assert row["research_outcome"] == outcome
    assert coverage["stock_outcomes"][symbol] == outcome
    if reason:
        assert reason in row["reason_codes"]
    with Session(engine) as db:
        assert db.execute(select(trade_journal.proposal_versions)).all() == journal_before


@pytest.mark.parametrize("index_id", ["TAIEX", "TPEX"])
@pytest.mark.parametrize("interval", ["1m", "5m", "15m"])
@pytest.mark.parametrize("condition", ["complete", "partial", "missing"])
@pytest.mark.parametrize("fields", [None, ["points"]])
def test_index_coverage_survives_public_selection_and_quality(index_id, interval, condition, fields):
    db, db_engine = _db()
    try:
        if condition != "missing":
            seed_index(db, index_id, omitted=(32,) if condition == "partial" else ())
        series = read_taiwan_index_intraday_bars(db, index_id=index_id, interval=interval, requested_at=NOW)
        raw = project_taiwan_bar_series(series, session_scope="current_session", expected_trade_date=DAY)
        compact = _compact_single_intraday_series(raw_payload=raw, interval=interval,
            include_intraday=True, market_data_params={"intraday_interval": interval, "payload_level": "full"})
        selection = capability_contract.normalize_selection(
            selection={"include": ["intraday.bars"], "limits": {"intraday.bars": 2},
                **({"fields": {"intraday.bars": fields}} if fields else {})},
            output="evidence_only", realtime_policy="cache_only", payload_level="full",
            scope_type="tw_index", question_intent="quote",
        )
        canonical = {"ok": True, "request_status": "completed",
            "target": {"type": "tw_index", "id": index_id, "market": "TW"}, "evidence": {}}
        projected, _ = capability_contract.project_selected_data(response={**canonical,
            "result": {"data": {"compact": {"intraday_bars": compact}}}}, selection=selection)
        bars = projected["intraday.bars"]
        assert bars.get("coverage_status") == raw["coverage_status"]
        assert bars["series_coverage"] == raw["series_coverage"]
        assert len(bars["points"]) <= 2
        assert all(p["volume"] is None for p in bars["points"])
        manifest = capability_contract.build_manifest(canonical=canonical, selection=selection,
            projected_data=projected, now=NOW)
        item = next(r for r in manifest["capabilities"] if r["capability"] == "intraday.bars")
        assert item["fill_state"]["satisfied"] is (condition == "complete")
        assert item["coverage_status"] == raw["coverage_status"]
        quality = data_quality_contract.build_quality_contract(canonical=canonical, selection=selection,
            manifest=manifest, projected_data=projected, realtime_assessments={}, scope_type="tw_index")
        assert quality["capabilities"]["intraday.bars"]["coverage_status"] == condition
        reasons = quality["capabilities"]["intraday.bars"]["reason_codes"]
        assert not {"missing_interval", "interval_mismatch"}.intersection(reasons), reasons
        assert bars["interval"] == bars["effective_interval"] == bars["requested_interval"] == interval
        assert bars["source_interval"] == "1m"
    finally:
        db.close()
        db_engine.dispose()
