"""Calendar uncertainty, numeric availability and research are separate facts."""
from datetime import date, datetime

import pytest

from app.market.tw_daily_day_state import resolve_taiwan_daily_day_state
from app.market.tw_technical_service import TaiwanTechnicalService
from app.market.tw_bar_service import TaiwanBarService
from app.market.trading_calendar import TAIWAN_TZ
from test_tw_technical_service import _series, INSTRUMENT
from test_tw_analysis_price_basis import daily_db


def test_day_state_confirms_expectation_without_reclassifying_unknown():
    unknown = resolve_taiwan_daily_day_state(
        instrument=INSTRUMENT, trade_date=date(2024, 1, 6), market_open=None)
    assert unknown.expected_session  # Existing compatibility field.
    assert not unknown.confirmed_expected_session
    opened = unknown.model_copy(update={"market_open": True})
    assert opened.confirmed_expected_session  # Unknown instrument is not suspended.


def test_bar_owner_keeps_unknown_calendar_out_of_confirmed_missing(daily_db, monkeypatch):
    from app.market import trading_calendar, tw_bar_service
    monkeypatch.setattr(trading_calendar, "has_taiwan_calendar_year", lambda year: False)
    monkeypatch.setattr(tw_bar_service, "has_taiwan_calendar_year", lambda year: False)
    bars = TaiwanBarService(daily_db).read_bars(instrument_id="1309", interval="1d", limit=90,
        requested_at=datetime(2026, 11, 11, 18, tzinfo=TAIWAN_TZ), include_partial=False)
    assert bars.bars
    assert not bars.expected_sessions
    assert bars.history.calendar_unknown_day_count > 0
    assert bars.history.confirmed_missing_session_count == 0
    assert not bars.history.requested_coverage_satisfied
    result = TaiwanTechnicalService().calculate(bars, method_ids=frozenset({"ma"}))
    assert result.input_quality["missing_trading_day_count"] == 0
    assert result.input_quality["history_coverage"]["calendar_unknown_day_count"] > 0
    assert not result.decision_usable
    assert result.availability.numeric_status == "available"


def test_unknown_in_decision_window_is_not_zero_gap_success():
    bars = _series()
    day = bars.bars[-2].start_at.date()
    unknown = resolve_taiwan_daily_day_state(instrument=INSTRUMENT, trade_date=day, market_open=None)
    bars = bars.model_copy(update={"day_states": (unknown,),
        "expected_sessions": tuple(d for d in bars.expected_sessions if d != day)})
    value = TaiwanTechnicalService().calculate(bars, method_ids=frozenset({"ma"}))
    assert value.input_quality["missing_trading_day_count"] == 0
    assert not value.input_quality["decision_window"]["continuous"]
    assert "TW_TECHNICAL_CALENDAR_COVERAGE_UNKNOWN" in value.input_quality["reason_codes"]
    assert not value.decision_usable


def test_empty_price_series_preserves_unknown_calendar_evidence():
    bars = _series()
    unknown = resolve_taiwan_daily_day_state(instrument=INSTRUMENT,
        trade_date=bars.bars[0].start_at.date(), market_open=None)
    bars = bars.model_copy(update={"bars": (), "bar_states": (), "expected_sessions": (), "day_states": (unknown,)})
    value = TaiwanTechnicalService().calculate(bars)
    assert value.input_quality["history_coverage"]["calendar_unknown_day_count"] == 1
    assert value.input_quality["missing_trading_day_count"] == 0
    assert value.availability.numeric_status != "available"
    assert not value.decision_usable


def test_confirmed_missing_price_still_blocks():
    bars = _series()
    bars = bars.model_copy(update={"bars": bars.bars[:-2] + bars.bars[-1:],
        "bar_states": bars.bar_states[:-2] + bars.bar_states[-1:]})
    value = TaiwanTechnicalService().calculate(bars, method_ids=frozenset({"ma"}))
    assert value.input_quality["decision_window"]["missing_trading_day_count"] == 1
    assert not value.decision_usable


def test_missing_leading_sessions_block_full_seed_without_breaking_recent_window():
    bars = _series()
    history = bars.history.model_copy(update={"confirmed_missing_session_count": 179,
                                              "requested_coverage_satisfied": False})
    bars = bars.model_copy(update={"history": history})
    value = TaiwanTechnicalService().calculate(bars, method_ids=frozenset({"volume_ma", "obv"}))
    assert value.input_quality["history_coverage"]["missing_trading_day_count"] == 179
    assert value.input_quality["decision_window"]["missing_trading_day_count"] == 0
    assert value.availability.methods["volume_ma"].research_usable
    assert not value.availability.methods["obv"].research_usable


def test_unresolved_basis_preserves_numbers_and_explains_full_seed_dependency():
    bars = _series()
    raw = TaiwanTechnicalService().calculate(bars, response_limit=5)
    basis = {"status": "partial", "price_basis": "raw_unadjusted", "adjustment_applied": False,
        "anchor_trade_date": bars.bars[-1].start_at.date().isoformat(),
        "coverage_from": "2026-07-01", "coverage_to": "2026-08-19",
        "unresolved": [{"reason": "CORPORATE_ACTION_COVERAGE_INCOMPLETE"}]}
    value = TaiwanTechnicalService().calculate(bars.model_copy(update={"analysis_basis": basis}), response_limit=5)
    assert value.points == raw.points
    assert value.input_quality["status"] == "partial"
    assert not value.decision_usable
    assert value.availability.numeric_status == "available"
    assert value.availability.requested_price_view == "analysis"
    assert value.availability.effective_price_basis == "raw_unadjusted"
    assert value.availability.scopes["display"].bar_count == 5
    assert value.availability.scopes["calculation"].bar_count == 80
    assert value.availability.methods["ema_macd"].dependency == "full_seed"
    assert value.availability.methods["ma"].dependency == "rolling_window"
    assert value.availability.methods["ema_macd"].input_scope.bar_count == 80
    assert value.availability.methods["ma"].input_scope.bar_count == 60
    assert not value.availability.methods["ema_macd"].research_usable


def test_selected_volume_method_does_not_inherit_price_factor_blocker():
    bars = _series().model_copy(update={"analysis_basis": {"status": "partial",
        "price_basis": "raw_unadjusted", "unresolved": [{"reason": "CORPORATE_ACTION_COVERAGE_INCOMPLETE"}]}})
    value = TaiwanTechnicalService().calculate(bars, method_ids=frozenset({"volume_ma"}))
    assert value.availability.methods["volume_ma"].research_usable
    assert value.decision_usable
    assert value.input_quality["analysis_basis"]["status"] == "partial"
    from test_technical_on_demand import build
    from test_ai_technical_quality_projection import project
    from app.ai.data_quality_contract import _canonical_coverage_status
    outward, _ = build({"intervals": ["1d"], "indicators": ["volume_ma"], "include_partial": False}, series=bars)
    assert outward["decision_usable"]
    projected = project(outward, fields=("status",))
    assert projected["coverage_status"] == "complete"
    assert _canonical_coverage_status(capability_id="technical.indicators", manifest_item={},
        payload=projected, payload_included=True, continuity={}) == "complete"
    # Concurrent owner projection interns repeated quality metadata. Resolve
    # its public references before asserting the same preserved basis blocker.
    def resolve(node):
        if isinstance(node,list):
            return [resolve(item) for item in node]
        if not isinstance(node,dict):
            return node
        if "shared_ref" in node:
            node={**projected["shared_evidence"][node["shared_ref"]],
                  **{key:value for key,value in node.items() if key!="shared_ref"}}
        return {key:resolve(value) for key,value in node.items()}
    assert resolve(projected["input_quality"])["availability"]["basis_status"] == "unresolved"


@pytest.mark.parametrize("method", ["ema_macd", "rsi", "kd", "obv"])
def test_recursive_methods_keep_unknown_seed_limitation(method):
    bars = _series()
    unknown = resolve_taiwan_daily_day_state(instrument=INSTRUMENT,
        trade_date=bars.bars[0].start_at.date(), market_open=None)
    bars = bars.model_copy(update={"day_states": (unknown,)})
    value = TaiwanTechnicalService().calculate(bars, method_ids=frozenset({method}))
    assert not value.decision_usable
    assert "TW_TECHNICAL_SEED_COVERAGE_UNKNOWN" in value.input_quality["reason_codes"]
    finite = TaiwanTechnicalService().calculate(bars, method_ids=frozenset({"ma"}))
    assert finite.decision_usable


def test_calendar_unknown_never_dispatches_price_backfill():
    from app.jobs.tw_technical_input_readiness import (
        plan_taiwan_technical_input_repairs, plan_taiwan_technical_evidence_requirements)
    value = {"coverage_status": "partial", "history_coverage": {
        "calendar_unknown_day_count": 40, "calendar_unknown_years": [2024], "missing_trading_day_count": 0},
        "day_state_blockers": [{"trade_date": "2024-06-01", "reasons": ["MARKET_CALENDAR_COVERAGE_UNKNOWN"]}]}
    assert plan_taiwan_technical_input_repairs(value) == ()
    request = plan_taiwan_technical_evidence_requirements(value)[0]
    assert request["dataset"] == "exchange_calendar"
    assert request["status"] == "requires_review" and request["automatic_execution"] is False
    assert request["operation"] == "initialize_taiwan_calendar_history"
    value["history_coverage"]["missing_trading_day_count"] = 1
    assert plan_taiwan_technical_input_repairs(value) == ("daily_backfill",)


def test_availability_survives_workspace_and_mcp_projection():
    from test_ai_technical_quality_projection import technical_payload, project
    from app.market.tw_workspace_research import project_technical_input_quality
    quality = TaiwanTechnicalService().calculate(_series()).input_quality
    original = technical_payload()
    original["input_quality"] = quality
    for value in original["timeframes"].values():
        value["input_quality"] = quality
    projected = project(original, fields=("status",))
    assert projected["input_quality"]["availability"] == quality["availability"]
    assert project_technical_input_quality(quality)["availability"] == quality["availability"]


def test_calendar_year_receipt_is_not_refreshed_by_another_year(tmp_path):
    from datetime import timezone
    from app.market.exchange_calendar_cache import (
        CalendarCacheUpdate, write_exchange_calendar_refresh, market_calendar_cache_metadata)
    path = tmp_path / "calendar.json"
    old = datetime(2024, 1, 1, tzinfo=timezone.utc)
    new = datetime(2026, 11, 11, tzinfo=timezone.utc)
    def write(year, at):
        return write_exchange_calendar_refresh(updates={"tw": CalendarCacheUpdate(
            provider="twse_openapi", source="official", source_url=f"https://example.test/{year}",
            fetched_at=at, holidays={date(year, 1, 1): "New Year"}, verified_years=frozenset({year}))},
            errors={}, attempted_at=at, path=path)
    write(2024, old)
    value = write(2026, new)
    assert value["markets"]["tw"]["year_receipts"]["2024"]["fetched_at"] == old.isoformat()
    metadata = market_calendar_cache_metadata("tw", year=2024, now=new, path=path)
    assert metadata["calendar_cache_status"] == "stale"
    assert metadata["calendar_last_refreshed_at"] == old.isoformat()
    assert metadata["calendar_source_url"].endswith("/2024")
    failed = write_exchange_calendar_refresh(updates={}, errors={"tw": "timeout"}, attempted_at=new, path=path)
    assert failed["markets"]["tw"]["year_receipts"] == value["markets"]["tw"]["year_receipts"]
    assert write(2026, new)["markets"]["tw"]["holidays"] == value["markets"]["tw"]["holidays"]


def test_quality_revision_invalidates_cursor_without_numeric_change(monkeypatch):
    from app.market import tw_technical_service
    from app.market.technical_read_contract import TechnicalReadError
    from test_technical_on_demand import build
    first, _ = build({"intervals": ["1d"], "view": "series", "page_size": 3, "include_partial": False})
    before = TaiwanTechnicalService().calculate(_series())
    monkeypatch.setattr(tw_technical_service, "INPUT_QUALITY_VERSION", "test.next.quality")
    after = TaiwanTechnicalService().calculate(_series())
    assert before.points == after.points
    assert before.technical_revision != after.technical_revision
    with pytest.raises(TechnicalReadError, match="TECHNICAL_VERSION_CONFLICT"):
        build({"cursor": first["read_page"]["next_cursor"]})


def test_missing_volume_is_not_zero_and_price_only_selection_is_independent():
    bars = _series()
    changed = bars.bars[-1].model_copy(update={"volume": None, "volume_status": "missing"})
    bars = bars.model_copy(update={"bars": (*bars.bars[:-1], changed)})
    result = TaiwanTechnicalService().calculate(bars)
    assert result.availability.numeric_status == "partial"
    assert result.availability.methods["obv"].numeric_status == "unavailable"
    assert result.points[-1]["obv"] is None
    assert not result.decision_usable
    assert TaiwanTechnicalService().calculate(bars, method_ids=frozenset({"ma"})).decision_usable


def test_implicit_daily_vwap_does_not_block_other_methods_but_explicit_vwap_does():
    bars = _series()
    methods = frozenset({"ma", "vwap"})
    implicit = TaiwanTechnicalService().calculate(bars, method_ids=methods, strict_method_selection=False)
    explicit = TaiwanTechnicalService().calculate(bars, method_ids=methods)
    assert implicit.decision_usable
    assert not explicit.decision_usable
    assert explicit.input_quality["unavailable_methods"] == ["vwap"]
    assert implicit.technical_revision != explicit.technical_revision


def test_corporate_acquisition_keeps_single_year_source_and_timeout_bounds(monkeypatch, tmp_path):
    from app.market import tw_corporate_events as corporate
    calls = []
    def fetch(**kwargs):
        calls.append(kwargs)
        return []  # Explicit official empty result; other event families stay unknown.
    monkeypatch.setattr(corporate, "fetch_twse_ex_dividend_history", fetch)
    monkeypatch.setattr(corporate, "fetch_tpex_ex_dividend_history", lambda **kwargs: pytest.fail("wrong venue"))
    value = corporate.refresh_taiwan_price_basis_events(instrument=INSTRUMENT,
        start_date=date(2012, 1, 1), end_date=date(2012, 12, 31), cache_path=tmp_path / "events.json")
    assert value["status"] == "partial"
    assert len(calls) == 1 and calls[0]["date_from"] == date(2012, 1, 1)
    assert calls[0]["timeout_seconds"] == 20
    with pytest.raises(ValueError, match="bounded window"):
        corporate.refresh_taiwan_price_basis_events(instrument=INSTRUMENT,
            start_date=date(2012, 1, 1), end_date=date(2026, 1, 1))
    with pytest.raises(ValueError, match="20 seconds"):
        corporate.refresh_taiwan_price_basis_events(instrument=INSTRUMENT,
            start_date=date(2012, 1, 1), end_date=date(2012, 12, 31), timeout_seconds=21)
    assert len(calls) == 1


def test_report_retains_numeric_evidence_and_backend_limitation_message():
    from app.market.technical_report import _with_evidence_passport
    bars = _series().model_copy(update={"analysis_basis": {
        "status": "partial", "price_basis": "raw_unadjusted", "required_from": "2020-01-01",
        "required_to": "2026-08-19", "unresolved": [{"reason": "CORPORATE_ACTION_COVERAGE_INCOMPLETE"}]}})
    value = TaiwanTechnicalService().calculate(bars)
    report = _with_evidence_passport({"stock_id": "2330", "timeframe": "daily", "status": "ready",
        "score": 3, "data": {"daily_indicator": {**value.points[-1], "input_quality": value.input_quality}}})
    assert report["score"] is None and report["decision_usable"] is False
    assert "原始價指標數值可讀" in report["summary"]
    assert "2020-01-01" in report["summary"]
    assert report["data"]["daily_indicator"]["ma"] == value.points[-1]["ma"]


def test_calendar_missing_year_receipt_never_borrows_latest_receipt(tmp_path):
    import json
    from datetime import timezone
    from app.market.exchange_calendar_cache import (
        CalendarCacheUpdate, write_exchange_calendar_refresh, market_calendar_cache_metadata)
    path = tmp_path / "legacy-calendar.json"
    now = datetime(2026, 11, 11, tzinfo=timezone.utc)
    entry = {"fetched_at": now.isoformat(), "verified_years": [2024, 2026], "holidays": {},
        "year_receipts": {"2024": None, "2026": {"fetched_at": now.isoformat()}}}
    path.write_text(json.dumps({"schema_version": 1, "markets": {"tw": entry}}), encoding="utf-8")
    assert market_calendar_cache_metadata("tw", year=2024, now=now, path=path)["calendar_last_refreshed_at"] is None
    update = CalendarCacheUpdate(provider="twse_openapi", source="official", source_url="https://example.test/2026",
        fetched_at=now, holidays={}, verified_years=frozenset({2026}))
    write_exchange_calendar_refresh(updates={"tw": update}, errors={}, attempted_at=now, path=path)
    assert market_calendar_cache_metadata("tw", year=2024, now=now, path=path)["calendar_last_refreshed_at"] is None
