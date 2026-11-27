"""Reference-scale analysis is numeric, derived, bounded and read-only."""
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from app.market import tw_corporate_events as corporate
from app.market.tw_bar_service import TaiwanBarService
from app.market.tw_bar_aggregation import aggregate_daily_1d
from app.market.tw_bar_contracts import TaiwanBarSeriesRead
from app.market.trading_calendar import TAIWAN_TZ
from app.market_data.contracts import AuthorityClass
from test_tw_swing_screening import _evidence


@pytest.fixture(scope="module")
def raw_template():
    return _evidence("1309").bars.bars[0]


def bar(template, day, close="100"):
    close = Decimal(close)
    start, end = datetime.combine(day, time(9), TAIWAN_TZ), datetime.combine(day, time(13, 30), TAIWAN_TZ)
    return template.model_copy(update={"start_at": start, "end_at": end,
        "open_price": close, "high_price": close+1, "low_price": close-1, "close_price": close,
        "lineage": template.lineage.model_copy(update={"event_at": end, "content_hash": str(day)})})


def history(*events):
    return {"cache_status": "current", "coverage_evidence_status": "current",
        "coverage_start": "2025-01-01", "coverage_end": "2026-12-31",
        "result_complete": True, "results": list(events)}


def cash(day="2026-07-23", value="10", **extra):
    return {"event_type": "ex_dividend", "event_id": "official-"+day, "start_date": day,
        "title": "除息", "cash_dividend": value, "stock_dividend_ratio": None, **extra}


def adjust(bars, *events, anchor=date(2026, 7, 24)):
    return corporate.adjust_taiwan_daily_analysis_prices(tuple(bars), history=history(*events), anchor=anchor)


def test_identity_cash_raw_immutability_and_latest_execution_scale(raw_template):
    bars = (bar(raw_template,date(2026,7,22)),bar(raw_template,date(2026,7,23),"90"))
    saved = [b.model_dump(mode="json") for b in bars]
    identity, basis = adjust(bars)
    assert identity == bars and basis["adjustment_status"] == "not_required"
    assert basis["price_basis"] == "raw_unadjusted" and not basis["adjustment_needed"]
    values, basis = adjust(bars, cash())
    assert values[0].close_price == values[-1].close_price == 90
    assert values[-1] is bars[-1] and values[-1].price_basis == "raw"
    assert values[0].price_basis == "adjusted" and values[0].lineage.authority == AuthorityClass.DERIVED
    assert values[0].lineage.raw_receipt_id == bars[0].lineage.raw_receipt_id
    assert values[0].volume == bars[0].volume and values[0].turnover_value == bars[0].turnover_value
    assert basis["adjustment_applied"] and basis["adjustment_status"] == "applied"
    assert [b.model_dump(mode="json") for b in bars] == saved
    repeated, failed = adjust(values, cash())
    assert repeated == values and failed["status"] == "partial"
    assert failed["price_basis"] == "mixed_input"


@pytest.mark.parametrize("cash_value,bonus,rights,subscription,expected", [
    ("0","0.1","0",None,Decimal(100)/Decimal("1.1")),
    ("2","0.1","0.2","50",Decimal(108)/Decimal("1.3")),
])
def test_proven_stock_and_combined_terms(raw_template,cash_value,bonus,rights,subscription,expected):
    bars = (bar(raw_template,date(2026,7,22)),bar(raw_template,date(2026,7,23),"80"))
    item = cash(value=cash_value,title="除權息",stock_dividend_ratio=bonus,
        adjustment_inputs={"rights_ratio":rights,"subscription_price":subscription})
    values, basis = adjust(bars,item)
    assert values[0].close_price == expected and basis["status"] == "ready"


def test_official_reference_pair_and_compound_multiple_events(raw_template):
    bars = (bar(raw_template,date(2026,7,22)),bar(raw_template,date(2026,7,23),"90"),
        bar(raw_template,date(2026,7,24),"90"),bar(raw_template,date(2026,7,27),"81"))
    values, basis = adjust(bars,cash(),cash("2026-07-27","9"),anchor=date(2026,7,27))
    assert all(value.close_price == 81 for value in values) and len(basis["event_factors"]) == 2
    official = cash(title="除權息",cash_dividend=None,adjustment_inputs={"preclose":"100","reference_price":"80"})
    values, basis = adjust(bars[:2],official)
    assert values[0].close_price == 80 and basis["status"] == "ready"


def test_midweek_daily_adjustment_precedes_aggregation_and_new_week_anchor(raw_template):
    days = [date(2026,7,20)+timedelta(days=i) for i in range(5)]
    bars = tuple(bar(raw_template,day,"100" if day<date(2026,7,23) else "90") for day in days)
    values, basis = adjust(bars,cash())
    weekly = aggregate_daily_1d(values,target_interval="1w")[0]
    assert weekly.high_price == 91 and weekly.low_price == 89 and weekly.close_price == 90
    assert weekly.price_basis == "adjusted"
    # An event on the next Monday rebases even the already-completed prior week.
    next_day = bar(raw_template,date(2026,7,27),"81")
    values, basis = adjust((*bars,next_day),cash(),cash("2026-07-27","9"),anchor=date(2026,7,27))
    weekly = aggregate_daily_1d(values,target_interval="1w")[0]
    assert weekly.end_at.date() == date(2026,7,24) and weekly.close_price == 81
    assert basis["anchor_trade_date"] == "2026-07-27"
    before, basis_before = adjust(bars,cash("2026-07-27","9"))
    assert before == bars and basis_before["adjustment_status"] == "not_required"


@pytest.mark.parametrize("events,reason", [
    ([cash(title="除權息",stock_dividend_ratio=None)],"EVENT_ADJUSTMENT_INPUTS_MISSING"),
    ([cash(value="101")],"INVALID_ADJUSTMENT_REFERENCE"),
    ([cash(value=True)],"EVENT_ADJUSTMENT_INPUTS_MISSING"),
    ([cash(),cash(value="2")],"CONFLICTING_EVENT_FACTORS"),
    ([cash(event_type="capital_reduction")],"EVENT_ADJUSTMENT_INPUTS_MISSING"),
    ([cash(adjustment_inputs={"preclose":"101","reference_price":"90"})],"OFFICIAL_PRECLOSE_CONFLICT"),
])
def test_unresolved_never_claims_adjusted_prices(raw_template,events,reason):
    bars = (bar(raw_template,date(2026,7,22)),bar(raw_template,date(2026,7,23),"90"))
    values, basis = adjust(bars,*events)
    assert values == bars and basis["status"] == "partial" and not basis["adjustment_applied"]
    assert basis["price_basis"] == "raw_unadjusted"
    assert reason in {item["reason"] for item in basis["unresolved"]}


def test_required_factor_range_reports_the_uncovered_difference(raw_template):
    bars = (bar(raw_template, date(2024, 12, 30)), bar(raw_template, date(2025, 1, 2)))
    values, basis = corporate.adjust_taiwan_daily_analysis_prices(
        bars, history=history(), anchor=date(2025, 1, 2))
    assert values == bars and basis["status"] == "partial"
    assert basis["required_from"] == "2024-12-30"
    assert basis["coverage_gaps"] == [{"from_date": "2024-12-30", "to_date": "2024-12-31"}]
    assert basis["coverage_start"] == "2025-01-01"


def test_semantic_event_match_does_not_borrow_old_lineage(monkeypatch,raw_template):
    cutoff = datetime(2026,7,24,12,tzinfo=TAIWAN_TZ)
    old = {**cash(value="1"),"lineage":raw_template.lineage}
    amended = cash(value="2")
    monkeypatch.setattr(corporate,"get_taiwan_stock_event_history",lambda *a,**k: history(amended))
    monkeypatch.setattr(corporate,"read_taiwan_instrument_event_evidence",lambda **k:{"events":[old]})
    value = corporate.taiwan_analysis_event_history(instrument=raw_template.instrument,start=date(2026,7,20),
        anchor=date(2026,7,24),available_at=cutoff)
    assert not value["result_complete"] and not value["results"]


def test_empty_archive_coverage_receipt_must_be_visible(monkeypatch,raw_template):
    cutoff = datetime(2026,7,24,12,tzinfo=TAIWAN_TZ)
    future = cutoff + timedelta(minutes=1)
    value = {**history(),"sources":{"history":{"fetched_at":future,"coverage_fetched_at":future}}}
    monkeypatch.setattr(corporate,"get_taiwan_stock_event_history",lambda *a,**k: deepcopy(value))
    windows = []
    monkeypatch.setattr(corporate,"read_taiwan_instrument_event_evidence",lambda **k:{"events":[], "windows":windows})
    bars = (bar(raw_template,date(2026,7,22)),bar(raw_template,date(2026,7,23)))
    def read(at):
        hist = corporate.taiwan_analysis_event_history(instrument=raw_template.instrument,start=date(2026,7,22),
            anchor=date(2026,7,24),available_at=at)
        return corporate.adjust_taiwan_daily_analysis_prices(bars,history=hist,anchor=date(2026,7,24))[1]
    assert read(cutoff)["status"] == "partial"
    dividend_only = read(future+timedelta(seconds=1))
    assert dividend_only["status"] == dividend_only["coverage_status"] == "partial"
    assert dividend_only["unresolved"] == [{"reason": "PRICE_BASIS_EVENT_COVERAGE_MISSING",
                                           "event_types": ["capital_reduction", "price_basis_change"]}]
    windows.append({"complete": True, "start_date": date(2026,7,22), "end_date": date(2026,7,24),
                    "event_types": ["capital_reduction", "price_basis_change"]})
    assert read(future+timedelta(seconds=1))["adjustment_status"] == "not_required"


@pytest.fixture
def daily_db(monkeypatch, tmp_path):
    from test_next_session_plan import make_session,add_stock,add_daily_history
    db=make_session(); add_stock(db,stock_id="1309")
    add_daily_history(db,stock_id="1309",end=date(2026,11,10),count=300)
    monkeypatch.setattr(corporate, "_resolved_path", lambda path: path or tmp_path / "corporate-events.json")
    monkeypatch.setattr(corporate,"taiwan_analysis_event_history",lambda **k:history(cash("2026-11-10","2")))
    try: yield db
    finally: db.close(); db.bind.dispose()


@pytest.mark.parametrize("evidence", ["qualified","missing","unqualified","future","older_listing"])
def test_ipo_month_uses_only_verified_listing_boundary_without_dropping_post_listing_gaps(daily_db,monkeypatch,evidence):
    from app.market import tw_company_profile
    now=datetime(2026,11,10,18,tzinfo=TAIWAN_TZ)
    service=TaiwanBarService(daily_db)
    kwargs=dict(instrument_id="1309",interval="1mo",limit=100,to_time=now,requested_at=now,include_partial=False)
    before=service.read_bars(**kwargs)
    first=before.bars[0].start_at.date()
    missing=before.bar_states[0].component_missing_trading_day_count
    assert missing>0
    profile=SimpleNamespace(lineage_complete=evidence!="unqualified",listed_date=(first-timedelta(days=90) if evidence=="older_listing" else first),
        fetched_at=now+timedelta(seconds=1) if evidence=="future" else now-timedelta(seconds=1),raw_result_id=42)
    monkeypatch.setattr(tw_company_profile,"read_taiwan_company_profile",lambda *a:None if evidence=="missing" else profile)
    after=service.read_bars(**kwargs)
    assert after.bars==before.bars
    assert after.bar_states[0].component_missing_trading_day_count==(0 if evidence=="qualified" else missing)
    if evidence=="qualified":
        assert any("VERIFIED_LISTING" in reason for reason in after.limitations)
        assert after.identity.series_revision!=before.identity.series_revision
        from app.market.tw_technical_service import TaiwanTechnicalService
        assert not TaiwanTechnicalService().calculate(after).decision_usable  # Natural <60-month history remains insufficient.


def test_exclusive_midnight_bound_does_not_apply_next_day_event(daily_db):
    to=datetime(2026,11,10,tzinfo=TAIWAN_TZ)
    now=to.replace(hour=18)
    service=TaiwanBarService(daily_db)
    raw=service.read_bars(instrument_id="1309",interval="1d",to_time=to,requested_at=now,include_partial=False,limit=100)
    analysis=service.read_bars(instrument_id="1309",interval="1d",to_time=to,requested_at=now,
        include_partial=False,limit=100,price_view="analysis")
    assert analysis.analysis_basis["anchor_trade_date"] == "2026-11-09"
    assert analysis.expected_sessions[-1] == date(2026,11,9)
    assert analysis.history.requested_coverage_satisfied
    assert not analysis.analysis_basis["event_factors"]
    assert analysis.bars[-1].close_price == raw.bars[-1].close_price
    with pytest.raises(ValueError,match="anchor exceeds"):
        service.read_bars(instrument_id="1309",interval="1d",to_time=to,requested_at=now,
            include_partial=False,limit=100,price_view="analysis",analysis_anchor=date(2026,11,10))


def test_real_bar_view_states_raw_unchanged_and_revision_correction(daily_db,monkeypatch):
    now=datetime(2026,11,10,18,tzinfo=TAIWAN_TZ); end=now.replace(hour=23)
    service=TaiwanBarService(daily_db)
    writes=[]
    def capture(conn,cursor,stmt,*args):
        if stmt.lstrip().split()[0].upper() in {"INSERT","UPDATE","DELETE"}: writes.append(stmt)
    event.listen(daily_db.bind,"before_cursor_execute",capture)
    kwargs=dict(instrument_id="1309",interval="1d",to_time=end,requested_at=now,include_partial=False,limit=100)
    raw=service.read_bars(**kwargs)
    values=service.read_bars(**kwargs,price_view="analysis",analysis_anchor=date(2026,11,10))
    validated=TaiwanBarSeriesRead.model_validate(values.model_dump())
    assert values.bars[-1].close_price == raw.bars[-1].close_price and values.bars[-1].price_basis == "raw"
    assert values.bars[0].close_price < raw.bars[0].close_price
    assert validated.bar_states[0].authority == AuthorityClass.DERIVED
    assert not validated.bar_states[0].official and not validated.bar_states[0].persisted
    assert values.identity.series_revision == service.read_bars(**kwargs,price_view="analysis").identity.series_revision
    monkeypatch.setattr(corporate,"taiwan_analysis_event_history",lambda **k:history(cash("2026-11-10","3")))
    assert values.identity.series_revision != service.read_bars(**kwargs,price_view="analysis").identity.series_revision
    assert raw.model_dump() == service.read_bars(**kwargs).model_dump()
    assert not writes
    event.remove(daily_db.bind,"before_cursor_execute",capture)
    from app.market.next_session_plan import build_tw_stock_next_session_plan
    from app.db.models import MarketDailyPrice
    plan=build_tw_stock_next_session_plan(db=daily_db,stock_id="1309",now=now,as_of_date=date(2026,11,10))
    expected_ids={row[0] for row in daily_db.query(MarketDailyPrice.source_id).filter_by(stock_id="1309").all()}
    assert set(plan["history"]["source_ids"]) == expected_ids and expected_ids


def test_unused_overread_period_does_not_require_an_unrelated_factor(daily_db,monkeypatch):
    monkeypatch.setattr(corporate,"taiwan_analysis_event_history",lambda **k:history(
        cash("2026-10-12",event_type="capital_reduction")))
    value=TaiwanBarService(daily_db).read_bars(instrument_id="1309",interval="1w",limit=4,
        to_time=datetime(2026,11,10,23,tzinfo=TAIWAN_TZ),requested_at=datetime(2026,11,10,18,tzinfo=TAIWAN_TZ),
        include_partial=False,price_view="analysis",analysis_anchor=date(2026,11,10))
    assert value.bars[0].start_at.date()>date(2026,10,12)
    assert value.analysis_basis["status"]=="ready" and not value.analysis_basis["unresolved"]


@pytest.mark.parametrize("status",["ready","partial"])
def test_standalone_next_plan_basis_controls_readiness(monkeypatch,status):
    from test_next_session_plan import make_session,add_stock,pure_history
    from app.market import next_session_plan
    db=make_session(); add_stock(db)
    basis={"status":status,"price_basis":"completed_reference_adjusted" if status=="ready" else "raw_unadjusted",
        "adjustment_status":"applied" if status=="ready" else "unresolved"}
    rows=[{**row,"analysis_basis":basis} for row in pure_history(80)]
    monkeypatch.setattr(next_session_plan,"_list_daily_history",lambda **k:rows)
    try:
        result=next_session_plan.build_tw_stock_next_session_plan(db=db,stock_id="2330",now=datetime(2026,8,8,12,tzinfo=TAIWAN_TZ))
        assert result["methodology"]["price_series"] == basis["price_basis"]
        assert result["corporate_action_adjustment"]["status"] == basis["adjustment_status"]
        assert result["readiness"]["research_usable"] == (status=="ready")
        assert result["readiness"]["decision_usable"] == (status=="ready")
    finally: db.close(); db.bind.dispose()


def test_applied_event_audit_is_retained_without_raw_suppression(raw_template):
    from app.market.technical_evidence import build_corporate_action_contract,build_breakout_evidence
    raw=(bar(raw_template,date(2026,7,22)),bar(raw_template,date(2026,7,23),"90"))
    values,basis=adjust(raw,cash(),anchor=date(2026,7,23))
    original=build_corporate_action_contract(history(cash()),analysis_start=date(2026,7,22),analysis_end=date(2026,7,23))
    contract=build_corporate_action_contract({**history(cash()),"analysis_basis":basis},
        analysis_start=date(2026,7,22),analysis_end=date(2026,7,23))
    assert original["affected_dates"] and not original["adjustment_applied"]  # old raw gate blocks
    assert values[0].close_price == 90 and contract["adjustment_applied"]
    assert contract["affected_dates"] == ["2026-07-23"] and not contract["suppression_dates"]
    points=[{"time":b.start_at.date(),"open":float(b.open_price),"high":float(b.high_price),
        "low":float(b.low_price),"close":float(b.close_price),"volume":100} for b in values]
    result=build_breakout_evidence(points,canonical_points=points,corporate_action_contract=contract,level=None)
    assert result["state"] != "suppressed_corporate_action_window"


def test_bounded_prefilter_reuses_frozen_factors_without_technical_work(monkeypatch):
    import json
    from app.market import tw_swing_prefilter as prefilter
    from app.market.technical_evidence import build_corporate_action_contract
    from test_tw_swing_prefilter import _install,_request
    from test_tw_swing_screening import CUTOFF,REQUESTED_AT
    item=_evidence("2330")
    day=item.bars.expected_sessions[-5]
    event=cash(str(day),"10")
    _,basis=adjust(item.bars.bars,event,anchor=CUTOFF)
    payload=deepcopy(item.price_map.payload)
    payload["parameter_contract"]={"parameter_revision":"fixed-params"}
    payload["corporate_action"]=build_corporate_action_contract({**history(event),"analysis_basis":basis},
        analysis_start=item.bars.expected_sessions[0],analysis_end=CUTOFF)
    _install(monkeypatch,{"2330":item})  # makes any technical calculation fail
    monkeypatch.setattr(prefilter,"snapshot_storage_available",lambda db:True)
    monkeypatch.setattr(prefilter,"read_input_revisions",lambda *a:{"2330":1})
    monkeypatch.setattr(prefilter,"snapshot_matches",lambda *a,**k:True)
    row=SimpleNamespace(status="ready",payload_json=json.dumps(payload,default=str),published_at=REQUESTED_AT-timedelta(hours=1))
    monkeypatch.setattr(prefilter,"read_price_map_snapshots",lambda *a:{"2330":row})
    result=prefilter.build_tw_swing_discovery_snapshot(object(),request=_request(),with_detail=False)
    observed=result.checkpoint.rows[0]
    short=corporate.apply_taiwan_analysis_factors(item.bars.bars[-10:],basis=basis)
    expected=round((float(short[-1].close_price/short[0].close_price)-1)*100,6)
    raw_momentum=round((float(item.bars.bars[-1].close_price/item.bars.bars[-10].close_price)-1)*100,6)
    assert observed.corporate_quality=="complete" and observed.window_return_pct==expected
    assert expected!=raw_momentum


def test_methodology_and_algorithm_invalidate_old_snapshot_without_read_churn(monkeypatch):
    from app.market.price_map_snapshot_repository import snapshot_matches,read_price_map_external_revision
    from app.market.stock_price_map_schemas import METHODOLOGY_VERSION
    from app.market import exchange_calendar_cache
    row=SimpleNamespace(input_revision=1,parameter_revision="p",corporate_revision="c",
        basis_date=date(2026,11,9),methodology_version="3.0.1")
    args=dict(input_revision=1,parameter_revision="p",corporate_revision="c",basis_date=date(2026,11,9))
    assert not snapshot_matches(row,**args)
    row.methodology_version=METHODOLOGY_VERSION
    assert snapshot_matches(row,**args)
    monkeypatch.setattr(corporate,"taiwan_corporate_event_semantic_revision",lambda **k:"same-evidence")
    monkeypatch.setattr(exchange_calendar_cache,"exchange_calendar_semantic_revision",lambda *a:"same-calendar")
    before=read_price_map_external_revision()
    assert read_price_map_external_revision()==before
    monkeypatch.setattr(corporate,"ANALYSIS_PRICE_ALGORITHM","changed-price-algorithm")
    assert read_price_map_external_revision()!=before
