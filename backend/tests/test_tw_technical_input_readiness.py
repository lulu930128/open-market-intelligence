from datetime import date
from unittest.mock import Mock

import pytest

from app.jobs import tw_technical_input_readiness as readiness
from app.market_data.contracts import InstrumentKey

DAY = date(2026, 8, 31)
START = date(2026, 8, 3)


def value(*blockers, ready=False):
    return {"coverage_status": "complete", "technical_decision_usable": ready,
        "from_date": START, "to_date": DAY, "day_state_blockers": [
            {"trade_date": "2026-08-10", "state": "fixture", "reasons": list(blockers)}]}


@pytest.mark.parametrize("blocker,operation", [
    ("OFFICIAL_DAILY_EVIDENCE_REQUIRED", "daily_backfill"),
    ("HISTORICAL_INSTRUMENT_STATUS_UNKNOWN", "instrument_event_refresh"),
    ("PRICE_BASIS_EVENT_COVERAGE_REQUIRED", "corporate_event_refresh"),
    ("ALTERNATE_OFFICIAL_PRICE_REQUIRED", "alternate_official_price"),
    ("OFFICIAL_EVIDENCE_CONFLICT", None), ("PRICE_BASIS_CHANGED", None),
])
def test_blocker_dispatch(blocker, operation):
    assert readiness.plan_taiwan_technical_input_repairs(value(blocker)) == ((operation,) if operation else ())


@pytest.mark.parametrize("repaired", [False, True])
def test_common_readiness_dispatch_and_real_postcondition(monkeypatch, repaired):
    reader = Mock(side_effect=[value("HISTORICAL_INSTRUMENT_STATUS_UNKNOWN"), value(ready=repaired), value(ready=True)])
    refresh = Mock(return_value={"status": "success"})
    monkeypatch.setattr(readiness, "read_taiwan_technical_input", reader)
    monkeypatch.setattr(readiness, "refresh_taiwan_instrument_event_history", refresh)
    monkeypatch.setattr(readiness, "resolve_taiwan_instrument", lambda *a: InstrumentKey(
        market="TW", venue="TWSE", symbol="9998", instrument_type="stock"))
    result = readiness.prepare_taiwan_technical_inputs(Mock(), stock_ids=["9998", "9999"], to_date=DAY)
    assert result["attempted"] == ["9998"]
    assert result["unresolved"] == ([] if repaired else ["9998"])
    assert result["results"][1]["status"] == "ready"
    refresh.assert_called_once()
    assert reader.call_count == 3


def test_alternate_official_price_seam_fails_closed():
    result = readiness.resolve_alternate_taiwan_official_price(Mock(), instrument=object(), start_date=START, end_date=DAY)
    assert result["reason"] == "ALTERNATE_OFFICIAL_PRICE_ACQUISITION_UNAVAILABLE"


def test_mid_reader_matches_full_screen_window_without_relaxing_daily_gate(monkeypatch):
    monkeypatch.setattr("app.market.tw_company_profile.read_taiwan_company_profile", lambda *a, **kw: None)
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_daily_day_state import resolve_taiwan_daily_day_state
    from app.market.tw_swing_screening import DAILY_RESEARCH_INPUT_BARS, SwingReason, _daily_reasons
    from test_tw_swing_screening import _evidence, _request, CUTOFF
    item = _evidence("1309")
    bars = item.bars
    missing_day = bars.expected_sessions[5]  # outside the technical MA60 window
    state = resolve_taiwan_daily_day_state(instrument=bars.instrument, trade_date=missing_day, market_open=True)
    broken = bars.model_copy(update={"bars": bars.bars[:5] + bars.bars[6:],
        "bar_states": bars.bar_states[:5] + bars.bar_states[6:], "day_states": (state,),
        "history": bars.history.model_copy(update={"requested_coverage_satisfied": False})})
    from test_tw_price_map_periods import period_series
    weekly = period_series("weekly")
    reader = Mock(side_effect=lambda **kwargs: weekly if kwargs["interval"] == "1w" else broken)
    monkeypatch.setattr(TaiwanBarService, "read_bars", reader)
    value = readiness.read_taiwan_historical_repair_input(Mock(), stock_id="1309", to_date=CUTOFF,
                                                         repair_scope="mid_swing")
    plan = readiness.plan_taiwan_historical_input_repair(value, to_date=CUTOFF)
    from app.market.technical_indicator_gateway import DAILY_INDICATOR_INPUT_BARS
    assert reader.call_args_list[0].kwargs["limit"] == DAILY_INDICATOR_INPUT_BARS > DAILY_RESEARCH_INPUT_BARS
    assert reader.call_args_list[0].kwargs["price_view"] == "analysis"
    assert reader.call_args_list[0].kwargs["to_time"].date() == CUTOFF
    dates_reads = [call.kwargs for call in reader.call_args_list if call.kwargs.get("from_time")]
    assert dates_reads[0]["from_time"].date() <= weekly.bars[0].start_at.date()
    assert any(call.kwargs["interval"] == "1w" for call in reader.call_args_list)
    assert value["technical_decision_usable"] is False
    assert "TW_TECHNICAL_SEED_GAP" in value["technical_reasons"]
    assert plan["dates"] == {str(missing_day): ["instrument_event_refresh", "daily_backfill"]}
    assert SwingReason.DAILY_HISTORY_GAP in _daily_reasons(_request(("1309",)), item.model_copy(update={"bars": broken}))


def test_discord_preparation_has_no_market_semantics():
    import ast
    import inspect
    from app.jobs import market_report_history
    tree = ast.parse(inspect.getsource(market_report_history))
    imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imports.update(name.name for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names)
    assert "app.jobs.tw_technical_input_readiness" in imports
    assert imports <= {"datetime", "dataclasses", "zoneinfo", "app.dispatch.discord_market_report",
        "app.dispatch.market_report_research", "app.dispatch.market_research_text",
        "app.jobs.tw_technical_input_readiness", "app.jobs.scheduler",
        "app.jobs.taiwan_price_map_snapshot_scheduler", "app.jobs.tw_program_nomination",
        "app.research.trade_journal_http_service"}
    source = inspect.getsource(market_report_history)
    # A report section identifier is not a venue or provider selection rule.
    source = source.replace('"index.TPEX"', '""')
    assert not any(token in source for token in ("TWSE", "TPEX", "suspension", "price_basis", "MarketDailyPrice"))


def test_1102_older_blockers_are_rechecked_when_recent_day_states_omit_gaps(monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_daily_day_state import resolve_taiwan_daily_day_state
    from app.market.trading_calendar import TAIWAN_TZ
    instrument = InstrumentKey(market="TW", venue="TWSE", symbol="1102", instrument_type="stock")
    monkeypatch.setattr(readiness, "resolve_taiwan_instrument", lambda *a: instrument)
    older = resolve_taiwan_daily_day_state(instrument=instrument, trade_date=date(2026, 8, 20), market_open=True)
    recent = [{"trade_date": "2026-10-30", "state": "TRADED_WITH_PRICE", "blockers": []},
              {"trade_date": "2026-10-31", "state": "MARKET_CLOSED", "blockers": []}]
    raw = {**value(*older.blockers), "day_states": recent, "earliest_available_trade_date": "2026-05-12",
           "technical_reasons": ["TW_TECHNICAL_INSUFFICIENT_BARS", "TW_TECHNICAL_DECISION_WINDOW_GAP"],
           "day_state_blockers": [{"trade_date": "2026-08-20", "state": "MISSING_EVIDENCE", "reasons": list(older.blockers)}]}
    monkeypatch.setattr(readiness, "read_taiwan_technical_input", lambda *a, **k: raw)
    read = Mock(return_value=SimpleNamespace(day_states=(older,)))
    monkeypatch.setattr(TaiwanBarService, "read_bars", read)
    basis = date(2026, 10, 30)
    checked = readiness.read_taiwan_historical_repair_input(Mock(), stock_id="1102", to_date=basis)
    plan = readiness.plan_taiwan_historical_input_repair(checked, to_date=basis)
    assert plan["dates"] == {"2026-08-20": ["instrument_event_refresh", "daily_backfill"]}
    assert read.call_args.kwargs["from_time"] == datetime(2026, 8, 20, tzinfo=TAIWAN_TZ)
    assert checked["day_states"][-1]["instrument_status"] == "unknown"
    # The same outward blocker cannot override a canonical calendar unknown.
    read.return_value = SimpleNamespace(day_states=(older.model_copy(update={"market_open": None}),))
    checked = readiness.read_taiwan_historical_repair_input(Mock(), stock_id="1102", to_date=basis)
    assert not readiness.plan_taiwan_historical_input_repair(checked, to_date=basis)["dates"]


@pytest.mark.parametrize("venue,owner_name", [("TWSE", "backfill_twse_stock_day"), ("TPEX", "backfill_tpex_trading_stock")])
def test_single_stock_step_calls_only_existing_month_owner(monkeypatch, venue, owner_name):
    monkeypatch.setattr("app.market.tw_company_profile.read_taiwan_company_profile", lambda *a, **kw: None)
    monkeypatch.setattr(readiness, "resolve_taiwan_instrument", lambda *a: InstrumentKey(
        market="TW", venue=venue, symbol="1102", instrument_type="stock"))
    owner = Mock(return_value={"status": "success"})
    monkeypatch.setattr(readiness, owner_name, owner)
    db = Mock()
    readiness.execute_taiwan_historical_input_step(db, stock_id="1102", basis=date(2026, 10, 30),
        operation="daily_backfill", days=["2026-08-20", "2026-08-03"], timeout_seconds=8)
    assert db.rollback.call_count == 1
    assert owner.call_args.kwargs == dict(db=db, stock_id="1102", start_date=date(2026, 8, 3),
        end_date=date(2026, 8, 20), skip_existing_months=False, sleep_seconds=0, timeout_seconds=8,
        repair_dates=(date(2026, 8, 3), date(2026, 8, 20)))
    with pytest.raises(ValueError):
        readiness.execute_taiwan_historical_input_step(db, stock_id="1102", basis=DAY,
            operation="daily_backfill", days=["2026-07-31", "2026-08-03"])


def test_large_day_states_are_opt_in_and_do_not_expand_existing_preparation_receipts(monkeypatch):
    monkeypatch.setattr(readiness, "list_stock_ohlc_chart_data", lambda **kw: {"coverage_status": "complete"})
    monkeypatch.setattr(readiness, "build_stock_technical_report", lambda **kw: {
        "status": "ready", "data": {"input_quality": {"decision_usable": True,
            "day_states": [{"lineage": "large fixture"}] * 400}}})
    assert "day_states" not in readiness.read_taiwan_technical_input(Mock(), stock_id="1102", to_date=DAY)
    assert len(readiness.read_taiwan_technical_input(Mock(), stock_id="1102", to_date=DAY,
        include_historical_states=True)["day_states"]) == 400


def test_required_window_tracks_catalog_and_rejects_unknown_calendar(monkeypatch):
    from app.market import technical_evidence, trading_calendar
    basis = date(2026, 11, 9)
    ordinary = readiness.mid_swing_history_requirement(basis)
    assert ordinary["required_weekly_bars"] == 60
    assert (basis - ordinary["from_date"]).days > 366
    catalog = technical_evidence.indicator_method_catalog
    def wider_ma(parameters):
        original = catalog(parameters)
        return {**original, "ma": {**original["ma"], "warmup_bars": 100}}
    monkeypatch.setattr(technical_evidence, "indicator_method_catalog", wider_ma)
    larger = readiness.mid_swing_history_requirement(basis)
    assert larger["required_weekly_bars"] == 100 and larger["from_date"] < ordinary["from_date"]
    monkeypatch.setattr(trading_calendar, "has_taiwan_calendar_year", lambda year: year == 2026)
    blocked = readiness.mid_swing_history_requirement(basis)
    assert blocked["blocked_reason"] == "MARKET_CALENDAR_COVERAGE_UNKNOWN"
    assert blocked["unknown_calendar_year"] == 2025 and blocked["from_date"].year == 2026


def test_mid_executor_and_planner_share_leading_lower_bound(monkeypatch):
    monkeypatch.setattr("app.market.tw_company_profile.read_taiwan_company_profile", lambda *a, **kw: None)
    basis = date(2026, 11, 9)
    start = readiness.mid_swing_history_requirement(basis)["from_date"]
    monkeypatch.setattr(readiness, "resolve_taiwan_instrument", lambda *a: InstrumentKey(
        market="TW", venue="TWSE", symbol="1309", instrument_type="stock"))
    owner = Mock(return_value={"status": "success"})
    monkeypatch.setattr(readiness, "backfill_twse_stock_day", owner)
    readiness.execute_taiwan_historical_input_step(Mock(), stock_id="1309", basis=basis,
        operation="daily_backfill", days=[str(start)], repair_scope="mid_swing")
    assert owner.call_args.kwargs["start_date"] == start
    from datetime import timedelta
    with pytest.raises(ValueError):
        readiness.execute_taiwan_historical_input_step(Mock(), stock_id="1309", basis=basis,
            operation="daily_backfill", days=[str(start - timedelta(days=1))], repair_scope="mid_swing")
    readiness.execute_taiwan_historical_input_step(Mock(), stock_id="1309", basis=basis,
        operation="daily_backfill", days=[str(start)])  # Daily can fill observed older seed gaps.
    with pytest.raises(ValueError):
        readiness.execute_taiwan_historical_input_step(Mock(), stock_id="1309", basis=basis,
            operation="daily_backfill", days=[str(basis - timedelta(days=5001))])
