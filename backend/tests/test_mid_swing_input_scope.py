"""Research input scope and progress semantics regressions; all inputs are local fixtures."""
from copy import deepcopy
from datetime import date, datetime
from unittest.mock import patch

import pytest

from app.jobs import scheduler
from app.market import technical_report as report_owner
from app.market.technical_evidence import (
    MAP_INDICATOR_METHOD_IDS, PERIOD_SCORE_METHOD_IDS, build_tw_stock_period_price_map_evidence,
)
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.stock_price_map import build_tw_stock_price_map
from app.market.stock_price_map_schemas import StockPriceMapRead
from app.market.trading_calendar import TAIWAN_TZ
from test_tw_price_map_periods import period_series


@pytest.mark.parametrize("timeframe", ["weekly", "monthly"])
@pytest.mark.parametrize("missing_inside_window", [False, True])
def test_research_score_matches_structure_window_and_preserves_basis_failure(timeframe, missing_inside_window):
    from app.market.tw_daily_day_state import TaiwanDailyDayState, TaiwanDailyState

    series = period_series(timeframe)
    state = TaiwanDailyDayState(instrument=series.instrument, trade_date=series.bars[-1].start_at.date(),
                               state=TaiwanDailyState.TRADED_WITH_PRICE, market_open=True, expected_session=True)
    series = series.model_copy(update={"day_states": (state,)})
    calls = []
    def read(**kwargs):
        calls.append(kwargs)
        limit = kwargs["limit"]
        # Legacy long display history contains an unresolved old action. The
        # research range is complete unless the missing action is inside it.
        blocked = limit > 65 or missing_inside_window
        return series.model_copy(update={
            "bars": series.bars[-limit:], "bar_states": series.bar_states[-limit:],
            "analysis_basis": {"status": "partial" if blocked else "ready",
                               "revision": "fixture", "price_basis": "analysis_adjusted",
                               "coverage_status": "complete", "adjustment_applied": not blocked},
        })
    history = {"cache_status": "current", "coverage_start": "2010-01-01",
               "coverage_end": "2030-12-31", "results": []}
    with patch("app.market.technical_evidence.TaiwanBarService") as evidence_service, patch.object(report_owner, "TaiwanBarService") as report_service:
        evidence_service.return_value.read_bars.side_effect = read
        report_service.return_value.read_bars.side_effect = read
        basis = date(2026, 11, 10)
        cutoff = datetime(2026, 11, 10, 19, tzinfo=TAIWAN_TZ)
        kwargs = dict(db=object(), stock_id="2330", timeframe=timeframe, to_date=basis, requested_at=cutoff,
                      parameters=get_technical_analysis_parameters())
        evidence = build_tw_stock_period_price_map_evidence(**kwargs, corporate_event_history=history)
        indicator, chart = report_owner._aggregated_indicator(**kwargs, period_input_scope="research")
        legacy, _ = report_owner._aggregated_indicator(**kwargs)
        compact, _ = report_owner._aggregated_indicator(**kwargs, period_input_scope="research",
                                                         include_day_state_details=False)
    assert indicator["input_quality"]["day_states"] == [state.model_dump(mode="json")]
    assert compact == {**indicator, "input_quality": {**indicator["input_quality"], "day_states": []}}
    assert evidence["indicators"]["input_quality"]["day_states"] == [state.model_dump(mode="json")]
    assert calls[0] == calls[1]
    assert calls[0]["to_time"].date() == basis
    assert calls[0]["requested_at"] == cutoff
    assert calls[1]["include_partial"] is False
    assert calls[2]["include_partial"] is True
    assert legacy["decision_usable"] is False
    assert indicator["decision_usable"] is (not missing_inside_window)
    assert set(indicator["input_quality"]["score_method_ids"]) == PERIOD_SCORE_METHOD_IDS
    snapshot = evidence["indicators"]["timeframes"][timeframe]
    assert snapshot["research_usable"] is (not missing_inside_window)
    assert set(snapshot["input_quality"]["availability"]["methods"]) == MAP_INDICATOR_METHOD_IDS
    assert indicator["time"] == snapshot["completed"]["time"]
    for key in ("donchian", "bollinger"):
        assert indicator[key] == snapshot["completed"][key]
    assert chart["research_input_requirement"]["required_bars"] == 60
    if missing_inside_window:
        assert "TW_ANALYSIS_PRICE_BASIS_UNRESOLVED" in indicator["input_quality"]["reason_codes"]


@pytest.mark.parametrize("score,quality,usable", [(None, True, False), (0, True, True), (-2, True, True),
                                                (3, False, False), (float("nan"), True, False), (True, True, False)])
def test_period_map_cannot_publish_ready_without_usable_direction(score, quality, usable):
    from app.market import stock_price_map as owner
    series = period_series("weekly")
    plan = {"status": "ready", "as_of_close": 100, "as_of_trade_date": "2026-11-10",
            "official_final": True, "readiness": {"decision_usable": True}}
    history = {"cache_status": "current", "coverage_start": "2010-01-01",
               "coverage_end": "2030-12-31", "results": []}
    report = {"score": score, "data": {"input_quality": {"decision_usable": quality},
              "period_input_scope": "research", "research_input_requirement": {"required_bars": 60, "read_limit": 65}}}
    with (patch.object(owner, "build_tw_stock_next_session_plan", return_value=plan),
          patch.object(owner, "build_stock_technical_report", return_value=report) as report_call,
          patch.object(owner, "get_taiwan_stock_event_history", return_value=history),
          patch("app.market.technical_evidence.TaiwanBarService") as service):
        service.return_value.read_bars.return_value = series
        result = build_tw_stock_price_map(db=object(), stock_id="2330", timeframe="weekly",
                    now=datetime(2026, 11, 11, 9, tzinfo=TAIWAN_TZ))
    assert result["decision_usable"] is usable
    assert result["status"] == ("ready" if usable else "partial")
    assert result["structure_input_usable"] is True
    assert report_call.call_args.kwargs["to_date"] == date(2026, 11, 10)
    assert report_call.call_args.kwargs["period_input_scope"] == "research"
    assert report_call.call_args.kwargs["include_period_day_state_details"] is False
    assert StockPriceMapRead.model_validate(result).technical.period_input_scope == "research"


def test_progress_separates_legacy_preparation_failure_stale_research_and_old_daily_jobs():
    completed = dict(reason="NO_SETUP", research_attempts=1, research_evaluated=True,
                     detail_outcome="valid_no_setup", quality_status="complete", eod_qualified=True)
    records = {
        "current": dict(completed),
        "stale": dict(completed, source_change_pending=True, quality_status="unknown", eod_qualified=None),
        "limit": dict(completed, research_attempts=2, source_change_pending=False, quality_status="unknown", eod_qualified=None),
        "blocked": dict(reason="DATA_BLOCKED", research_attempts=1, research_evaluated=True,
                        detail_outcome="data_blocked", detail_data_unknown=True),
        "prep": dict(reason="JobAdmissionClosed:fixture", research_attempts=0, research_evaluated=False,
                     detail_outcome="data_blocked", detail_data_unknown=True, lifecycle_pending=True),
        "pending": dict(reason="TICK_TIME_BUDGET", research_attempts=0, detail_pending=True),
    }
    jobs = [
        {"repair_scope": "mid_swing", "observed_at": "2026-11-11T20:00:00+08:00", "domain_observation_status": "observed",
         "requirement_identity": "demand", "dependency_fingerprint": "inputs",
         "input_receipt": {"basis": "2026-11-10", "requirement_identity": "demand", "dependency_fingerprint": "inputs"}},
        {"repair_scope": "daily", "observed_at": "2026-11-10T20:00:00+08:00", "domain_observation_status": "observed"},
        {"repair_scope": "mid_swing", "observed_at": "2026-11-09T20:00:00+08:00", "domain_observation_status": "observed"},
        {},
    ]
    for item, job in zip(records.values(), jobs):
        item["repair"] = {"latest_job": dict(job, repair_status="repaired")}
    original = deepcopy(records)
    state = dict(strategy_profile="mid_swing", basis_trade_date="2026-11-10", universe_stock_ids=list(records),
                 deferred=records, cursor=len(records), checked_symbols=list(records))
    scheduler._project_taiwan_swing_progress(state, datetime(2026, 11, 10, 23, tzinfo=TAIWAN_TZ))
    progress = state["progress"]
    assert progress["valid_completed"] == 3
    assert progress["valid_completed_current"] == progress["valid_no_setup_current"] == 1
    assert progress["valid_completed_pending_recheck"] == 2
    assert progress["data_blocked"] == progress["data_unknown"] == progress["preparation_blocked"] == 1
    assert progress["detail_not_attempted"] == 2
    assert progress["repair_repaired"] == 1
    assert progress["repair_repaired_unverified"] == 3
    assert records == original  # projection never rewrites attempts or source evidence


def test_old_methodology_snapshot_is_rejected_without_changing_frozen_payload():
    from types import SimpleNamespace
    from app.market.price_map_snapshot_repository import snapshot_matches
    from app.market.stock_price_map_schemas import METHODOLOGY_VERSION
    pins = dict(input_revision=1, parameter_revision="parameters", corporate_revision="events", basis_date=date(2026, 11, 10))
    frozen = {"score": None, "methodology": "3.1.0"}
    row = SimpleNamespace(**pins, methodology_version="3.1.0", payload=frozen)
    assert not snapshot_matches(row, **pins)
    assert row.payload == frozen
    row.methodology_version = METHODOLOGY_VERSION
    assert snapshot_matches(row, **pins)
