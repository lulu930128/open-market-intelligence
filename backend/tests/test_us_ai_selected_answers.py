import pytest

from app.ai import capability_contract, decision_envelope_v4


def test_finra_stale_latest_and_row_clock_are_visible_when_facts_not_usable():
    from app.ai.answer_composer import build_selected_us_consumer_answer
    cap = "market.short_volume"
    rows = [
        {"trade_date": trade_day, "short_volume":"10.25", "total_volume":"20.50", "short_ratio":0.5,
         "volume_unit":"shares", "freshness":{"status":status, "as_of":receipt,
                                              "expected_trade_date":"2026-12-01"}}
        for trade_day, status, receipt in [
            ("2026-11-27","stale","2026-11-28T00:01:00Z"),
            ("2026-11-25","historical","2026-11-26T00:01:00Z")]]
    quality={"capabilities":{cap:{"status":"stale","freshness_status":"stale","trade_date":"2026-11-27",
                                   "facts_usable":False,"decision_usable":False,"reason_codes":["FINRA_FILE_LATE"]}}}
    answer=build_selected_us_consumer_answer(target={"id":"AAPL","market":"US"},projected_data={cap:rows},
                                              quality=quality,response_preferences=None,technical_answer={})
    for expected in ("2026-12-01","2026-11-27","stale","historical","2026-11-28T00:01:00Z",
                     "2026-11-26T00:01:00Z","facts_usable=false","FINRA_FILE_LATE","50.00%"):
        assert expected in answer["text"]


def test_first_fiscal_quarter_clock_and_decision_blockers_preserve_direct_sec_values():
    old = {"period_end":"2025-12-31","period_scope":"annual_12m","status":"ready","filed_date":"2026-02-20","value":"100","unit":"USD"}
    q1 = {"period_end":"2026-03-31","period_scope":"ytd_3m","status":"ready","filed_date":"2026-05-02","value":"29","unit":"USD"}
    financial = {"contract_version":"omi.financial.v1","target":{"market":"US","symbol":"NVDA"},
                 "as_reported":{"status":"available","facts":[old,q1]},
                 "normalized":{"status":"ready","facts":[old,q1],"metrics":{"revenue":[old,q1]}},
                 "quality":{"semantic_validity":"disputed","decision_usable":False,"issues":["period_mismatch"],
                            "decision_blocking_issues":["required_metric_disputed"]},
                 "source_refs":[{"type":"sec_filing_fact","provider":"sec_edgar"}]}
    out = _answer("us_stock","NVDA",["fundamentals.financials"],{"fundamentals":{"financial_contract":financial}})
    state=out["evidence"]["capability_status"]["fundamentals.financials"]
    assert (state["as_of"],state["release_at"]) == ("2026-03-31","2026-05-02")
    assert state["facts_usable"] and not state["decision_usable"]
    assert "required_metric_disputed" in state["reason_codes"]
    assert all(s in out["answer"]["text"] for s in ("單季","29","required_metric_disputed"))


def test_us_selected_disclosures_answer_each_requested_scope_and_finra_day():
    from app.ai.answer_composer import build_selected_us_consumer_answer
    days = ["2026-12-01","2026-11-30","2026-11-27","2026-11-25","2026-11-24"]
    finra = [{"trade_date":d,"short_volume":"5730659.633545","total_volume":"11120985.348045",
              "short_ratio":0.515301428,"volume_unit":"shares","provider":"finra"} for d in days]
    data={"market.short_volume":finra,
          "ownership.distribution":{"contract_version":"omi.sec.13f.v1","quarters":[{
              "report_quarter":"2026Q1","reporting_manager_count":6037,"reported_long_shares":"9356512110",
              "mapping_version":"openfigi.v3","mapping_row_coverage":0.74260586,"source_release_id":2}],
              "coverage":{"missing_quarters":["2026Q3"],"expected_quarters":["2026Q1","2026Q3"]}},
          "ownership.insider_transactions":{"status":"current","as_of":"2026-12-02T14:11Z",
              "transactions":[{"transaction_date":"2026-11-27","filing_date":"2026-11-30",
                  "shares":"55000","price_per_share":"356.26","transaction_code":"S",
                  "category":"open_market_sale","accession_number":"0001140361-26-046128","owners":[{"name":"Khan Sabih"}]}]},
          "events.upcoming":{"status":"partial","as_of":"2026-12-02","days":30,"result_count":0,"events":[],
                             "missing":["alphavantage_actions"]}}
    answer=build_selected_us_consumer_answer(target={"id":"AAPL","market":"US"},projected_data=data,
              quality={},response_preferences=None,technical_answer={})
    text=answer["text"]
    assert all(k in answer["source_capabilities"] for k in data)
    assert all(v in text for v in [*days,"FINRA","5730659.633545","51.53%","6037","openfigi.v3","2026Q3",
                                   "SEC Form 4","Khan Sabih","55000","356.26","0001140361-26-046128",
                                   "2026-12-02","30","partial","alphavantage_actions"])


def _answer(target_type, target_id, required, compact, *, policy="cache_only"):
    scope = "market" if target_type == "market" else target_type
    selection = capability_contract.normalize_selection(
        selection={"required":required}, output="decision_with_evidence", realtime_policy=policy,
        payload_level="standard", scope_type=scope, target_market="US", question_intent="trend_view",
    )
    return decision_envelope_v4.build({
        "kind":"ai_ask","ok":True,"request_status":"completed","target":{"type":target_type,"id":target_id,"market":"US"},
        "mode":{"response":"analysis","payload_level":"standard","realtime_policy":policy},
        "analysis":{"question_intent":"trend_view","human_answer":{"style":"context_status_summary"}},
        "result":{"data":{"compact":compact}},"query_plan":{"target_type":scope,"selection":selection},
    })


@pytest.mark.parametrize(("status", "rows", "freshness", "coverage", "reason", "usable"), [
    ("ready_empty", [], "stale", "partial", None, True),
    ("ready_empty", [], "current", "full", None, True),
    ("available", [{"sequence": 50296}], "stale", "partial", None, True),
    ("unavailable", [], "missing", "missing", "atlas_timeout", False),
    ("incompatible", [], "missing", "missing", "atlas_change_scope_mismatch", False),
    ("ready_empty", [], "missing", "missing", None, False),
])
def test_atlas_change_page_keeps_query_result_and_source_qualification_separate(
    status, rows, freshness, coverage, reason, usable,
):
    cap = "news.changes"
    page = {"schema_version": "omi.atlas.intelligence.v1", "profile": "change_feed_v1",
            "status": status, "items": rows, "returned_count": len(rows), "decision_usable": False,
            "missing": [reason] if reason else [], "coverage": {"status": coverage},
            "freshness": {"status": freshness}, "query": {"order": "forward", "cursor": "origin"},
            "warnings": ["SOURCE_STALE"] if freshness == "stale" else [],
            "pagination": {"count": len(rows), "head_cursor": "head", "has_more": False} if not reason else {}}
    out = _answer("us_stock", "NVDA", [cap], {"atlas_changes": page})
    evidence = out["evidence"]
    quality = evidence["quality"]["capabilities"][cap]
    assert quality["facts_usable"] is usable
    assert quality["decision_usable"] is False
    assert quality["freshness_status"] == freshness
    assert quality["coverage_status"] == {"full": "complete"}.get(coverage, coverage)
    assert (f"capability:{cap}" in out["limitations"]["missing"]) is not usable
    if usable:
        assert quality["availability_status"] == "available"
        assert evidence["data"][cap]["pagination"]["head_cursor"] == "head"
        if freshness == "stale":
            assert evidence["quality"]["status"] == "partial"
            assert "SOURCE_STALE" in evidence["data"][cap]["warnings"]
            assert "freshness_stale" in quality["reason_codes"]
    elif reason:
        assert reason in evidence["data"][cap]["missing"]


def test_daily_breadth_and_indices_use_the_selected_us_counts():
    out=_answer("market","US",["market.breadth","market.indices"],{
        "breadth":{"market":"US","status":"ready","expected_trade_date":"2026-12-01","decision_usable":False,
                   "counts":{"up":2978,"down":2576,"flat":153,"comparable":5707,"universe":5870}},
        "market":{"indices":{"status":"ready","items":[{"label":"S&P 500","value":"7404.20","trade_date":"2026-12-01"}]}}
    })
    assert all(v in out["answer"]["text"] for v in ("2978/2576/153","5707/5870","S&P 500","7404.20","2026-12-01"))


def test_overview_answers_with_selected_provider_stock_volume_and_its_coverage():
    volume = {"status": "partial", "as_of": "2026-12-01", "unit": "shares",
              "observed_volume_shares": 14003999441, "covered_count": 5869, "universe_count": 5870,
              "source_totals": {"alpaca": {"shares": 14003999441, "symbols": 5869}}}
    answer = _answer("market", "US", ["market.volume_state", "market.breadth"], {
        "volume_state": volume,
        "breadth": {"market": "US", "counts": {"up": 2, "down": 1, "flat": 0, "comparable": 3, "universe": 3}},
    })["answer"]
    assert set(answer["source_capabilities"]) >= {"market.volume_state", "market.breadth"}
    assert all(s in answer["text"] for s in ("14,003,999,441", "股", "5869/5870", "2026-12-01", "alpaca"))


def test_watchlist_directory_answer_names_ids_and_next_page_without_implying_ranking():
    answer = _answer("us_watchlist", None, ["watchlist.groups"], {"watchlist_groups": {
        "status": "ready", "total_groups": 151, "matched_count": 151,
        "groups": [{"group_id": 9, "name": "半導體"}, {"group_id": 5, "name": "產業指標"}],
        "pagination": {"offset": 0, "returned": 2, "next_offset": 2},
    }})["answer"]
    assert "watchlist.groups" in answer["source_capabilities"]
    assert all(s in answer["text"] for s in ("半導體", "ID 9", "產業指標", "151", "offset=2", "排行"))
    assert "需處理: 無" not in answer["text"]


def test_group_median_and_named_member_do_not_promote_an_outlier_to_general_strength():
    group={"group_id":"[opaque,serial,id]","dimension":"industry","industry":"Retail-Apparel", "counts":{"comparable":9,"universe":9},
           "avg_return_pct":72.6725,"median_return_pct":-.247,"members":[{"symbol":"JEM","return_pct":658.2}]}
    out=_answer("market","US",["market.sectors","market.hot_groups"],{
        "market":{"sectors":{"market":"US","status":"partial","expected_trade_date":"2026-12-01",
                             "items":[{**group,"dimension":"sector","sector":"SIC 56xx"}]}},
        "screening":{"hot_groups":{"market":"US","status":"partial","expected_trade_date":"2026-12-01","groups":[group]}}
    })
    text=out["answer"]["text"]
    assert all(v in text for v in ("Retail-Apparel", "SIC 56xx", "+72.67%", "-0.25%", "9/9", "JEM", "中位數未上漲"))
    assert "opaque" not in text and "?/?" not in text


def test_selected_screening_ranking_and_coverage_answer_identifies_period_and_denominator():
    basis = {"status":"partial", "as_of":"2026-12-01", "metric":"price_return_pct", "unit":"percent",
             "window":{"trade_sessions":1,"reference_trade_date":"2026-11-30"}, "universe":"us_eod_universe",
             "warnings":["RAW_PRICE_RETURN_NOT_TOTAL_RETURN"]}
    answer = _answer("market","US",["screening.ranking","screening.coverage"],{"screening":{
        "ranking":{**basis,"rows":[{"symbol":"ABC","value":2.35,"source":"alpaca"}]},
        "coverage":{**basis,"covered_count":5707,"universe_count":5870,"missing_count":163},
    }})["answer"]
    assert set(answer["source_capabilities"]) >= {"screening.ranking","screening.coverage"}
    assert all(v in answer["text"] for v in ("ABC","+2.35%","5707/5870","us_eod_universe","2026-11-30","2026-12-01"))


def test_selected_watchlist_uses_ranked_returns_and_radar_results_separately():
    answer = _answer("us_watchlist", "9", ["watchlist.ranking","watchlist.coverage","watchlist.radar"],{
        "ranking":{"trade_date":"2026-12-01","rank_by":"change_pct","results":[{"symbol":"AMD","change_pct":3.14}]},
        "resources":{"requested_symbol_count":27,"ranked_count":27,"radar_result_count":25},
        "radar":{"trade_date":"2026-12-01","data_limitations":["daily_close_only"],
                 "results":[{"stock_id":"MPWR","bucket":"watch","priority_score":24}]},
    })["answer"]
    assert set(answer["source_capabilities"]) >= {"watchlist.ranking","watchlist.coverage","watchlist.radar"}
    assert all(v in answer["text"] for v in ("AMD","+3.14%","27/27","25","MPWR","watch","24","2026-12-01","daily_close_only"))


def test_us_advanced_full_answer_reads_method_facts_and_qualifications():
    caps=["technical.breakout","technical.relative_strength","technical.anchored_vwap"]
    evidence={"breakout":{"status":"ready","state":"failed","level":360,"bar_time":"2026-12-01"},
              "relative_strength":{"status":"ready","benchmark":"SPY","horizons":{"20d":{"status":"ready",
                  "from_date":"2026-11-02","to_date":"2026-12-01","excess_return_pct":5.6181}}},
              "anchored_vwap":{"status":"ready","value":354.2078,"anchor_time":"2026-11-10",
                  "method":"daily_typical_price_volume_weighted_from_confirmed_swing", "used_bars":14,
                  "limitations":["Daily-bar typical price is used; this is not an official intraday VWAP."]}}
    answer=_answer("us_stock","AAPL",caps,{"technical_advanced":evidence})["answer"]
    assert set(caps) <= set(answer["source_capabilities"])
    assert all(x in answer["text"] for x in ("突破失敗","SPY","20d","+5.6181","百分點","2026-11-02","354.2078","2026-11-10","日線"))


def test_mixed_financial_quote_has_periods_primary_source_separate_price_and_stale_limit():
    period={"period_end":"2026-07-26","period_scope":"discrete_3m","status":"ready","filed_date":"2026-08-26"}
    rev={**period,"value":"96000000000","unit":"USD"}
    eps={**period,"value":"2.44","unit":"USD/shares"}
    financial={"contract_version":"omi.financial.v1","target":{"market":"US","symbol":"NVDA"},
        "normalized":{"status":"ready","facts":[rev,eps],"metrics":{"revenue":[rev],"eps_diluted":[eps]}},
        "derived":{"quarterly":{"revenue":[rev],"eps_diluted":[eps]},"ttm":{"eps_diluted":{**eps,"value":"7.91"}}},
        "valuation":{"status":"ready","price_provider":"alpaca","price":"170","price_as_of":"2026-12-01","pe_ttm":"21.49"},
        "source_refs":[{"type":"sec_filing_fact","provider":"sec_edgar"},
                       {"type":"daily_price","provider":"alpaca","source":"alpaca.daily","trade_date":"2026-12-01"}]}
    out=_answer("us_stock","NVDA",["fundamentals.financials","quote.snapshot","technical.structure"],{
        "fundamentals":{"financial_contract":financial},
        "quote":{"status":"stale","facts_usable":True,"research_usable":False,"selected_source":"yahoo.chart.1m",
                 "selected_event_at":"2026-12-02T11:09:26Z",
                 "quote":{"last_trade_price":"171.1234","currency":"USD","state":"disputed"}},
        "technical":{"status":"ready","latest_price":170,"trend_state":"below_ma20","decision_usable":True},
    })
    text=out["answer"]["text"]
    assert all(v in text for v in ("96000000000","2.44","7.91","sec_edgar","2026-07-26","alpaca","21.49",
                                    "171.1234","2026-12-02T11:09:26Z","stale","disputed","MA20"))
    quality=out["evidence"]["quality"]["capabilities"]["fundamentals.financials"]
    assert quality["selected_provider"]=="sec_edgar" and quality["selected_source"]=="sec_filing_fact"
    assert quality["as_of"]=="2026-07-26" and quality["trade_date"] is None and quality["release_at"]=="2026-08-26"


def test_official_releases_and_news_only_do_not_request_stock_price_or_fred():
    official=_answer("us_macro","CPIAUCSL",["macro.official_releases"],{
        "atlas_releases":{"status":"available","provider":"Open Intel Atlas","returned_count":10,
            "items":[{"id":"US_CPI_2026-11","release_group":"US CPI","status":"scheduled","scheduled_at":"2026-12-10T13:30:00Z"}]}
    })
    text=official["answer"]["text"]
    assert "US CPI" in text and "2026-12-10T13:30:00Z" in text and "10" in text and "FRED" not in text
    news=_answer("us_stock","NVDA",["news.company_documents","news.events"],{
        "company_news":{"status":"available","provider":"Open Intel Atlas","returned_count":20,
                        "items":[{"title":"Published company document","published_at":"2026-12-02T01:19:00Z"}]},
        "atlas_context":{"status":"available","provider":"Open Intel Atlas","returned_count":5,
                        "events":[{"title":"Published event","occurred_at":"2026-12-01T20:00:00Z"}]}
    })
    assert all(v in news["answer"]["text"] for v in ("20","5","Published company document","Published event","2026-12-02"))
    assert "quote.snapshot" not in news["answer"]["source_capabilities"]


def test_corporate_actions_historical_coverage_dates_and_no_future_claim():
    out=_answer("us_stock","AAPL",["corporate.actions"],{"corporate_actions":{
        "schema_version":"us.corporate.actions.v1","status":"complete","facts_usable":True,"decision_usable":False,
        "coverage_status":"complete","coverage_start":"2026-07-27","coverage_end":"2026-12-01","provider":"alpaca",
        "result_count":2,"total_count":2,"actions":[{"kind":"dividend","ex_date":date,"rate":"0.27"} for date in ("2026-11-12","2026-08-10")]}})
    assert all(v in out["answer"]["text"] for v in ("2026-07-27","2026-12-01","歷史公司行動 2","2026-08-10","2026-11-12","0.27"))


def test_require_live_report_shows_delayed_value_event_and_failed_policy():
    from app.ai.answer_composer import build_selected_us_consumer_answer
    result=build_selected_us_consumer_answer(target={"id":"AAPL","market":"US"},projected_data={
        "quote.snapshot":{"status":"delayed","selected_source":"stored.test","selected_event_at":"2026-12-02T13:30:01Z",
                          "quote":{"last_trade_price":"353.9147","currency":"USD"}},
    },quality={"capabilities":{"quote.snapshot":{"facts_usable":True,"policy_satisfied":False,"freshness_status":"delayed"}}},
        response_preferences=None,technical_answer={})
    assert all(term in result["text"] for term in ("353.9147","13:30:01Z","delayed","policy_satisfied=false"))


def test_multi_series_consumes_named_observations_and_their_own_periods():
    from app.ai.answer_composer import build_selected_us_consumer_answer
    result=build_selected_us_consumer_answer(target={"id":"US","market":"US"},projected_data={"macro.series":{
        "by_series":{
            id_:{"latest":{"value":value,"unit":unit,"observation_date":period},"freshness":{"status":status}}
            for id_,value,unit,period,status in [
                ("CPIAUCSL","337.476","Index","2026-10-01","stale"),("UNRATE","4.1","Percent","2026-10-01","stale"),
                ("FEDFUNDS","3.88","Percent","2026-11-01","ready")
            ]}}},quality={},response_preferences=None,technical_answer={})
    assert all(term in result["text"] for term in ("337.476 Index","4.1 Percent","3.88 Percent","2026-11-01","stale"))
