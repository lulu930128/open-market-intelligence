"""Method qualification, bounded seed and reference adjustment across the real owners."""
from datetime import date, datetime, time, timedelta, timezone
from dataclasses import replace
from decimal import Decimal
import json
from types import SimpleNamespace
import pytest

from app.market import tw_corporate_events as events
from app.market.providers import tw_corporate_events as provider
from app.market.technical_evidence import (
    _qualify_map_capabilities, _series_points, build_corporate_action_contract, build_volume_profile,
    daily_research_seed_bars, fixed_research_method_ids, period_research_input_requirement,
)
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_bar_service import TaiwanBarService, taiwan_bar_read_scope
from app.market.tw_technical_service import TaiwanTechnicalService
from test_next_session_plan import add_daily_history, add_stock, make_session
from test_tw_technical_service import _series


@pytest.mark.parametrize("interval,limit,listed,expected", [
    ("1mo", 120, None, date(2018, 5, 1)),
    ("1mo", 5000, None, date(2018, 5, 1)),
    ("1w", 180, None, date(2018, 5, 21)),
    ("1mo", 120, date(2018, 5, 22), date(2018, 5, 22)),
])
def test_implicit_period_history_keeps_the_first_components(interval, limit, listed, expected, tmp_path, monkeypatch):
    from app.db.models import StockProfile
    from app.market.trading_calendar import is_taiwan_trading_day
    from app.sources.defaults import TWSE_RWD_DAILY_TRADING_SOURCE_NAME
    from test_tw_daily_candidate_repository import _materialized_daily_row, _source_and_raw

    monkeypatch.setattr(events.settings, "tw_corporate_event_cache_path", tmp_path / "events.json")
    first, end = date(2018, 5, 22), date(2018, 5, 31)
    with make_session() as db:
        add_stock(db, stock_id="2408")
        source, raw = _source_and_raw(db, source_name=TWSE_RWD_DAILY_TRADING_SOURCE_NAME,
                                      parser_type="twse_daily", priority=10)
        for offset in range((end - first).days + 1):
            day = first + timedelta(days=offset)
            if is_taiwan_trading_day(day):
                db.add(_materialized_daily_row(source=source, raw=raw, stock_id="2408", trade_date=day))
        if listed:
            db.add(StockProfile(stock_id="2408", market="TWSE", source_id=source.id,
                                raw_result_id=raw.id, listed_date=listed))
        db.commit()
        series = TaiwanBarService(db).read_bars(
            instrument_id="2408", interval=interval, limit=limit, include_partial=False,
            to_time=datetime.combine(end, time.max, TAIWAN_TZ),
            requested_at=datetime(2026, 11, 27, 16, tzinfo=TAIWAN_TZ), price_view="analysis",
        )
        assert series.history.requested_from.date() == expected
        assert series.bars[0].start_at.date() == first
        actual = {state.trade_date for state in series.day_states
                  if state.trade_date < first and state.confirmed_expected_session}
        missing = {expected + timedelta(days=i) for i in range((first - expected).days)
                   if is_taiwan_trading_day(expected + timedelta(days=i))}
        assert actual == missing
        assert series.bar_states[0].component_missing_trading_day_count == len(missing)
        assert all(state.trade_date >= expected for state in series.day_states)


def test_opt_in_methods_do_not_extend_implicit_research_seed():
    usual = get_technical_analysis_parameters(persisted_settings={})
    large = replace(usual, keltner_period=980, williams_r_period=950)
    for interval in ("1d", "1w", "1mo"):
        methods = fixed_research_method_ids(large, interval)
        assert {"atr_dmi_adx", "ma", "ema_macd", "rsi"} <= methods
        assert not {"keltner", "williams_r", "vwap"} & methods
    assert daily_research_seed_bars(large) == daily_research_seed_bars(usual)
    assert period_research_input_requirement(large) == period_research_input_requirement(usual)


def test_old_nonfinal_break_only_the_methods_that_use_it():
    series = _series(count=90)
    states = list(series.bar_states)
    states[10] = states[10].model_copy(update={"technical_eligible": False})
    broken = series.model_copy(update={"bar_states": tuple(states)})
    names = frozenset({"ma", "donchian_bollinger", "atr_dmi_adx"})
    owner = TaiwanTechnicalService()
    original = owner.calculate(series, method_ids=names)
    result = owner.calculate(broken, method_ids=names, response_limit=1)
    for method, output in (("ma", "ma"), ("donchian_bollinger", "donchian")):
        assert result.availability.methods[method].research_usable
        assert result.points[-1][output] == original.points[-1][output]
    atr = result.availability.methods["atr_dmi_adx"]
    assert not atr.research_usable and atr.input_scope.from_time == series.bars[0].start_at.isoformat()
    assert "TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE" in atr.reason_codes
    assert not result.points[-1].get("atr")


def test_quantity_gap_blocks_only_consumers_of_the_missing_measurement():
    base = _series(count=90)
    for quantity in (None, Decimal(0)):
        bars = list(base.bars)
        original = bars[-4]
        volume = original.volume.model_copy(update={"value": quantity}) if quantity is not None else None
        bars[-4] = original.model_copy(update={"volume": volume,
                                                "volume_status": "missing" if volume is None else "observed"})
        series = base.model_copy(update={"bars": tuple(bars)})
        technical = TaiwanTechnicalService().calculate(series,
            method_ids=frozenset({"ma", "atr_dmi_adx", "pvo", "volume_ma"}))
        methods = technical.availability.methods
        assert methods["ma"].research_usable and methods["atr_dmi_adx"].research_usable
        assert methods["volume_ma"].research_usable == (quantity is not None)
        assert methods["pvo"].research_usable == (quantity is not None)
        profile = build_volume_profile(_series_points(series))
        contracts = {"volume_profile": {"analysis_basis": {"status": "ready"},
            "coverage_status": "complete", "relevant_analysis_start": series.bars[-60].start_at.date()}}
        _qualify_map_capabilities({"volume_profile": profile}, contracts, series, technical)
        assert profile["input_scope"]["bar_count"] == 60 and "volume" in profile["required_fields"]
        assert profile["research_usable"] == (quantity is not None)
        assert ("TW_TECHNICAL_WINDOW_VOLUME_MISSING" in profile["reason_codes"]) == (quantity is None)


def _annual_reports(monkeypatch, path, *, end, par_rows=()):
    def http(url, *, params, **kwargs):
        payload = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"], "data": []}
        if "TWT49U" in url:
            payload.update(title="除權除息計算結果表", fields=["資料日期", "股票代號", "股票名稱"])
        else:
            payload.update(params=params, fields=["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價"])
            if "TWTB8U" in url:
                payload["data"] = list(par_rows)
        return SimpleNamespace(url=url, text=json.dumps(payload, ensure_ascii=False), json=lambda: payload,
                               raise_for_status=lambda: None)

    monkeypatch.setattr(provider, "get", http)
    for family in ("capital_reduction", "par_change", "ex_dividend"):
        result = events.refresh_taiwan_annual_basis_report(
            venue="TWSE", family=family, end=end, timeout_seconds=8, cache_path=path)
        assert result["status"] == "success", result


def test_143_bar_wilder_seed_does_not_repair_unselected_prefix_but_repairs_interior_gap(tmp_path, monkeypatch):
    from app.db.models import MarketDailyPrice
    from app.jobs.tw_technical_input_readiness import plan_taiwan_historical_input_repair, read_taiwan_historical_repair_input
    end = date(2026, 11, 27)
    path = tmp_path / "events.json"
    monkeypatch.setattr(events.settings, "tw_corporate_event_cache_path", path)
    _annual_reports(monkeypatch, path, end=end)
    with make_session() as db:
        add_stock(db, stock_id="6136")
        add_daily_history(db, stock_id="6136", count=143, end=end)
        cutoff = datetime.now(timezone.utc)
        previous = end - timedelta(days=1)
        owner = TaiwanBarService(db)
        bounded = owner.read_bars(instrument_id="6136", interval="1d", requested_at=cutoff,
            include_partial=False, price_view="analysis", analysis_anchor=previous, limit=3,
            to_time=datetime.combine(end, time.min, TAIWAN_TZ))
        assert len(bounded.bars) == 3 and bounded.bars[-1].start_at.date() == previous
        empty = owner.read_bars(instrument_id="6136", interval="1d", requested_at=cutoff,
            include_partial=False, price_view="analysis", analysis_anchor=previous,
            from_time=datetime.combine(end, time.min, TAIWAN_TZ), to_time=datetime.combine(end, time.max, TAIWAN_TZ))
        assert not empty.bars and not empty.expected_sessions
        def plan():
            value = read_taiwan_historical_repair_input(db, stock_id="6136", to_date=end, repair_scope="screening_daily")
            return value, plan_taiwan_historical_input_repair(value, to_date=end)
        value, complete = plan()
        method = value["input_receipt"]["intervals"]["1d"]["methods"]["atr_dmi_adx"]
        assert method["input_scope"]["bar_count"] == 143 and method["research_usable"]
        assert complete["decision_usable"] and complete["dates"] == {}
        # Outside MA60, inside the actual Wilder seed.
        victim = db.query(MarketDailyPrice).filter_by(stock_id="6136").order_by(MarketDailyPrice.trade_date).offset(10).first()
        missing = str(victim.trade_date)
        db.delete(victim)
        db.commit()
        value, broken = plan()
        methods = value["input_receipt"]["intervals"]["1d"]["methods"]
        assert not broken["decision_usable"] and set(broken["dates"]) == {missing}
        assert "daily_backfill" in broken["dates"][missing]
        assert "TW_TECHNICAL_SEED_GAP" in methods["atr_dmi_adx"]["reason_codes"]
        assert methods["ma"]["research_usable"]


def test_zero_activity_event_reference_bar_is_read_derived(tmp_path, monkeypatch):
    from hashlib import sha256
    from sqlalchemy import text
    from app.db.models import MarketDailyPrice
    from app.market.daily_price_repository import _daily_report_url
    from app.market.providers.tw_official_daily import TPEX_DATED_DAILY_RESOURCE_ID, parser_version_for_resource
    from app.sources.defaults import TPEX_DATED_DAILY_QUOTES_SOURCE_NAME
    from test_tw_daily_candidate_repository import _source_and_raw

    day = date(2026, 8, 21)
    path = tmp_path / "events.json"
    monkeypatch.setattr(events.settings, "tw_corporate_event_cache_path", path)
    reference = {"stat": "ok", "date": "20260821~20260821", "tables": [{"totalCount": 1,
        "fields": ["恢復買賣日期", "證券代號", "最後交易日之收盤價格", "恢復買賣開始參考價"],
        "data": [["115/08/21", "3105", "73.00", "36.50"]]}]}
    at = datetime(2026, 8, 24, tzinfo=TAIWAN_TZ)
    family_url, _ = provider.PRICE_REFERENCE_REPORTS["TPEX", "par_change"]
    report = provider.parse_price_reference_history(venue="TPEX", family="par_change", date_from=day, date_to=day,
        raw=json.dumps(reference, ensure_ascii=False), url=family_url, fetched_at=at)
    events._write_refresh(updates={"tpex_instrument_history": {**report, "merge_instrument_evidence": True}},
                          errors={}, attempted_at=at, path=path)
    with make_session() as db:
        add_stock(db, stock_id="3105", market="TPEX")
        _, raw = _source_and_raw(db, source_name=TPEX_DATED_DAILY_QUOTES_SOURCE_NAME, parser_type="tpex_daily_quotes", priority=1)
        raw.raw_text = json.dumps({"stat": "ok", "date": "20260821", "tables": [{"date": "20260821",
            "fields": ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數", "成交金額(元)", "成交筆數"],
            "data": [["3105", "fixture", "--", "--", "--", "--", "--", "--", 0, 0, 0]]}]}, ensure_ascii=False)
        raw.content_hash = sha256(raw.raw_text.encode()).hexdigest()
        raw.url = _daily_report_url(TPEX_DATED_DAILY_RESOURCE_ID, day)
        raw.parser_version = parser_version_for_resource(TPEX_DATED_DAILY_RESOURCE_ID)
        raw.status_code = 200
        db.commit()
        db.execute(text("PRAGMA query_only=ON"))
        series = TaiwanBarService(db).read_bars(instrument_id="3105", interval="1d", include_partial=False,
            from_time=datetime.combine(day, time.min, TAIWAN_TZ), to_time=datetime.combine(day, time.max, TAIWAN_TZ),
            requested_at=datetime(2026, 8, 26, tzinfo=timezone.utc))
        assert len(series.bars) == 1 and db.query(MarketDailyPrice).count() == 0
        bar, state = series.bars[0], series.bar_states[0]
        assert bar.close_price == Decimal("36.50") and bar.derivation_kind == "official_zero_trade_event_reference"
        assert bar.lineage.raw_receipt_id == f"raw_fetch_result:{raw.id}" and bar.volume.value == 0
        assert state.authority.value == "derived" and not state.official and not state.persisted


def test_real_annual_writer_supplies_recent_factor_for_rolling_window(tmp_path, monkeypatch):
    # Only HTTP transport and the storage location are substituted. Report
    # parsing, receipt persistence, lineage validation, bars and methods are real.
    db = make_session()
    end = date(2026, 11, 10)
    try:
        add_stock(db, stock_id="1309")
        add_daily_history(db, stock_id="1309", end=end, count=300)
        path = tmp_path / "corporate-events.json"
        monkeypatch.setattr(events.settings, "tw_corporate_event_cache_path", path)
        bar_owner = TaiwanBarService(db)
        bounds = dict(instrument_id="1309", interval="1d", limit=300, include_partial=False,
                      to_time=datetime.combine(end + timedelta(days=1), time.min, TAIWAN_TZ))
        raw = bar_owner.read_bars(**bounds, requested_at=datetime.now(timezone.utc))
        prior = raw.bars[-2].close_price
        ref = prior / 2

        _annual_reports(monkeypatch, path, end=end, par_rows=[["115/11/10", "1309", str(prior), str(ref)]])
        series = bar_owner.read_bars(**bounds, requested_at=datetime.now(timezone.utc), price_view="analysis")
        assert raw.bars[0].start_at.year == 2025 and raw.bars[-1].start_at.date() == end
        assert series.analysis_basis["status"] == "partial"  # The 2025 reports were never fetched.
        assert series.analysis_basis["qualified_suffix"]["status"] == "ready"
        assert series.bars[-2].close_price == ref and raw.bars[-2].close_price == prior
        assert series.bars[0].close_price == raw.bars[0].close_price
        with taiwan_bar_read_scope():
            owner = TaiwanTechnicalService()
            methods = frozenset({"ma", "atr_dmi_adx", "volume_ma"})
            calculated = owner.calculate(series, method_ids=methods)
            page = owner.calculate(series, method_ids=methods, response_limit=1)
        assert page.points == calculated.points[-1:] and page.technical_revision == calculated.technical_revision
        assert page.availability.methods == calculated.availability.methods
        assert page.availability.scopes["display"].bar_count == 1
        assert page.input_quality["availability"]["scopes"]["display"]["bar_count"] == 1
        assert page.availability.scopes["calculation"].bar_count == 300
        ma = page.availability.methods["ma"]
        assert ma.research_usable and ma.required_fields == ("close",)
        assert ma.analysis_basis_revision == series.analysis_basis["qualified_suffix"]["revision"]
        expected = sum(b.close_price * Decimal("0.5") for b in raw.bars[-60:-1]) + raw.bars[-1].close_price
        assert page.points[0]["ma"]["ma60"] == round(float(expected / 60), 4)
        assert page.availability.methods["volume_ma"].research_usable
        atr = page.availability.methods["atr_dmi_adx"]
        assert atr.seed_policy == "full_seed" and not atr.research_usable
        assert "TW_ANALYSIS_PRICE_BASIS_UNRESOLVED" in atr.reason_codes
        recent = build_corporate_action_contract({"analysis_basis": series.analysis_basis},
            analysis_start=raw.bars[-60].start_at.date(), analysis_end=end)
        assert recent["analysis_basis"]["status"] == "ready" and recent["adjustment_applied"]
        # The same event is applied to daily components before aggregating a
        # weekly candle. An earlier uncovered year still blocks weekly Wilder.
        period_bounds = {**bounds, "interval": "1w", "limit": 60, "requested_at": datetime.now(timezone.utc)}
        original_weeks = bar_owner.read_bars(**period_bounds)
        adjusted_weeks = bar_owner.read_bars(**period_bounds, price_view="analysis", analysis_anchor=end)
        assert adjusted_weeks.bars[-2].high_price == original_weeks.bars[-2].high_price * Decimal("0.5")
        period = owner.calculate(adjusted_weeks, method_ids=frozenset({"donchian_bollinger", "atr_dmi_adx"}))
        assert period.availability.methods["donchian_bollinger"].research_usable
        assert not period.availability.methods["atr_dmi_adx"].research_usable
    finally:
        db.close()
        db.bind.dispose()
