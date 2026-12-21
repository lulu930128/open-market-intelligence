"""December 1 AI consumer regressions, with no network or production writes."""
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess

import pytest

from app.ai import answer_composer, ask_policy, capability_contract, decision_envelope_v4
from app.ai import query_plan, refresh_status, scope_resolution, tool_catalog
from app.ai.schemas import AiAskRequest


@pytest.mark.parametrize("require_missing_quote", [False, True])
def test_selected_financial_and_technical_facts_survive_limited_v4_text(require_missing_quote):
    caps = ["fundamentals.financials", "technical.structure"]
    if require_missing_quote:
        caps.append("quote.snapshot")
    selection = capability_contract.normalize_selection(
        selection={"required": caps}, output="decision_with_evidence", realtime_policy="cache_only",
        payload_level="standard", scope_type="stock", target_market="TW", question_intent="trend_view",
    )
    filing = {"period": "2026Q3", "reported_basic_eps": [
        {"period_scope": scope, "unit": "TWD_per_share", "value": value,
         "period_start": start, "period_end": "2026-09-30"}
        for scope, value, start in (("discrete_3m", "6.130000", "2026-07-01"), ("ytd_9m", "14.170000", "2026-01-01"))
    ]}
    compact = {
        "fundamentals": {"status": "ready", "financial_contract": {
            "as_reported": {"official_filing": filing}, "derived": {"ttm_eps_status": "blocked", "ttm_eps": None}}},
        "technical": {"status": "partial", "trend_state": "bullish_stack", "as_of": "2026-12-01",
                      "price_basis": "raw_unadjusted", "decision_usable": False},
    }
    result = decision_envelope_v4.build({
        "kind": "ai_ask", "ok": True, "request_status": "completed",
        "target": {"type": "tw_stock", "id": "3711", "market": "TW"},
        "mode": {"response": "analysis", "payload_level": "standard"},
        "analysis": {"question_intent": "trend_view", "human_answer": {"style": "context_status_summary"}},
        "result": {"data": {"compact": compact}}, "query_plan": {"target_type": "stock", "selection": selection},
    })
    text = result["answer"]["text"]
    if require_missing_quote:
        assert result["quality_status"] == "blocked"
    assert all(value in text for value in ("6.13", "14.17", "近四季", "多頭排列"))
    assert "? / ?" not in text


def test_registry_action_fields_satisfy_public_unique_items_contract():
    for spec in capability_contract.CAPABILITY_SPECS:
        for fields in (spec.fields, spec.default_fields):
            assert len(fields) == len(set(fields)), spec.capability_id


@pytest.mark.parametrize("technical_status", ["partial", "unavailable", "breakout_ready", "breakout_warming", None])
def test_required_financial_quote_and_failed_technical_surface_in_final_answer_text(technical_status):
    required = ["fundamentals.financials", "quote.snapshot"]
    if technical_status is not None:
        required.append("technical.structure")
    selection = capability_contract.normalize_selection(
        selection={"required": required},
        output="decision_with_evidence", realtime_policy="cache_only", payload_level="standard",
        scope_type="stock", target_market="TW", question_intent="trend_view",
    )
    observed = "2026-12-02T13:30:00+08:00"
    reasons = ["INSUFFICIENT_MAJOR_INDICATORS", "READ_NODE_UNAVAILABLE"]
    compact = {
        "fundamentals": {"status": "ready", "financial_contract": {
            "as_reported": {"official_filing": {"period": "2026Q3", "reported_basic_eps": [{
                "period_scope": "discrete_3m", "unit": "TWD_per_share", "value": "6.13",
                "period_start": "2026-07-01", "period_end": "2026-09-30"}]}},
            "derived": {"ttm_eps_status": "ready", "ttm_eps": "17.55",
                        "ttm_periods": ["2025Q4", "2026Q1", "2026Q2", "2026Q3"],
                        "ttm_input_sources": ["MOPS Official Filing iXBRL"],
                        "single_quarter_eps": [{"period": "2025Q4", "status": "ready", "value": "3.3800",
                                                "calculation_method": "annual_minus_nine_months"}]},
            "quality": {"ttm_basis_reviews": [{"rationale": "另一發行版本 Q4 3.37，Q1 3.23。"}]}}},
        "quote": {"price": 564, "event_time": observed, "status": "stale", "price_available": True,
                  "provider": "twse_rwd", "source": "fixture_official_close",
                  "current_price": {"value": 564, "semantics": "official_close", "event_time": observed}},
        "technical": {"status": technical_status, "decision_usable": False,
                      "analysis": {"selected_summary": "核心指標不足", "sufficiency": {"reason_codes": reasons}},
                      "quality": {"status": technical_status, "reason_codes": reasons}},
    }
    if technical_status == "unavailable":
        compact["technical"].pop("analysis")
    if technical_status in {"breakout_ready", "breakout_warming"}:
        ready = technical_status == "breakout_ready"
        compact["technical"] = {
            "kind": "tw_technical_current_state_v2", "status": "ready", "decision_usable": True,
            "as_of": "2026-12-02", "decision_snapshot": "completed",
            "momentum_confirmation": {"state": "positive", "rsi": 49.3558, "macd_histogram": 8.984, "pvo": 4.8672},
            "breakout_context": {"status": "ready" if ready else "warming_up", "state": "failed",
                                 "breakout_level": 758, "level": 758, "research_usable": ready,
                                 "input_qualified": ready, "last_evaluated_at": "2026-12-02"},
            "counter_evidence": [{"type": "breakout", "evidence": "failed", "level": 758}] if ready else [],
            "levels": {"support": 451, "resistance": 641},
            "limitations": [
                "This v2 structure is shadow evidence and does not change the active Radar or legacy technical score.",
                "Volume Profile and anchored VWAP are daily-bar approximations, not official intraday trade-by-price measures.",
            ],
        }
    if technical_status is None:
        compact.pop("technical")
    payload = {
        "kind": "ai_ask", "ok": True, "request_status": "completed",
        "target": {"type": "tw_stock", "id": "3711", "market": "TW"},
        "mode": {"response": "analysis", "payload_level": "standard"},
        "analysis": {"question_intent": "trend_view", "human_answer": {"style": "stock_analysis"}},
        "result": {"data": {"compact": compact}}, "query_plan": {"target_type": "stock", "selection": selection},
    }
    unverified = deepcopy(payload)
    unverified["result"]["data"]["compact"]["quote"].pop("source")
    assert "quote.snapshot" not in decision_envelope_v4.build(unverified)["answer"]["source_capabilities"]
    result = decision_envelope_v4.build(payload)
    answer = result["answer"]
    assert set(answer["source_capabilities"]) == set(required)
    assert all(term in answer["text"] for term in (
        "6.13", "近四季資料計算", "17.55", "2025Q4 – 2026Q3", "3.38", "全年減前九個月",
        "MOPS Official Filing", "Q4 3.37", "Q1 3.23", "正式收盤", "564", observed,
    )), answer
    assert all((reason in answer["text"]) == (technical_status in {"partial", "unavailable"}) for reason in reasons), answer["text"]
    if technical_status in {"breakout_ready", "breakout_warming"}:
        text = answer["text"]
        assert "已選資料缺少趨勢" not in text and "{'type'" not in text
        assert all(value in text for value in ("49.3558", "8.984", "4.8672", "動能偏正", "Radar", "日線近似"))
        if technical_status == "breakout_ready":
            assert "突破失敗" in text and "758" in text and "反證" in text
        else:
            assert "暖機" in text and "突破失敗" not in text


def test_basis_reviews_use_only_ttm_inputs_and_keep_reviewed_provenance_once():
    from app.market.financial_contract import _ttm_basis_reviews

    review = {
        "package_hash": "valid", "review_status": "approved",
        "share_basis_assessment": {"rationale": "A separate issuer version.", "evidence_document_ids": ["release"]},
        "evidence_documents": [{"document_id": ref, "url": "https://example.org/" + ref,
                                "content_hash_status": "verified_source_bytes"} for ref in ["release", "other"]],
    }
    out = _ttm_basis_reviews(["a", "b", "pending", "missing"], {
        "a": review, "b": review, "pending": {**review, "review_status": "pending"},
        "out_of_scope": {**review, "package_hash": "other"},
    })
    assert len(out) == 1
    assert out[0]["input_fact_ids"] == ["a", "b"]
    assert [doc["document_id"] for doc in out[0]["documents"]] == ["release"]
    assert out[0]["rationale"] == review["share_basis_assessment"]["rationale"]


@pytest.mark.parametrize("data_shortage", [False, True])
def test_technical_read_timeout_keeps_observed_counts_and_actual_cause_through_report_projection(data_shortage):
    from app.ai.technical_analysis import apply_technical_sufficiency_gate
    from app.ai.market_context.taiwan_projection import _compact_technical_evidence

    codes = ["READ_NODE_UNAVAILABLE"]
    if data_shortage:
        codes.append("INSUFFICIENT_DAILY_BARS")
    sufficiency = {
        "decision_usable": False, "status": "partial", "reason_codes": codes,
        "daily_bar_count": 12 if data_shortage else 120, "required_daily_bar_count": 20,
        "major_indicators": dict.fromkeys(("ma", "rsi", "macd", "kd"), True),
        "available_factor_count": 4, "required_factor_count": 2, "continuity_ok": True,
        "read_error": {"node": "technical_evidence", "status": "timeout", "reason_code": "READ_NODE_UNAVAILABLE",
                       "phase": "weekly_bars"},
    }
    analysis = apply_technical_sufficiency_gate({"selected_score": 5}, sufficiency=sufficiency)
    projected = _compact_technical_evidence(analysis=analysis, technical_levels={}, technical_reports={"daily": {}})
    assert not projected["decision_usable"]
    assert projected["analysis"]["selected_score"] is None
    assert projected["analysis"]["sufficiency"] == sufficiency
    for summary in (projected["analysis"]["selected_summary"], projected["reports"]["daily"]["summary"]):
        assert "讀取逾時" in summary and "weekly_bars" in summary
        assert "核心指標不足" not in summary and "連續性不足" not in summary
        assert ("日線根數不足" in summary) == data_shortage
    for facts_usable in (False, True):
        answer = answer_composer.build_selected_technical_consumer_answer(
            target={"id": "3711", "market": "TW"}, projected_data={
                "technical.structure": projected, "fundamentals.financials": {},
            }, quality={"capabilities": {"technical.structure": {
                "facts_usable": facts_usable, "decision_usable": False, "reason_codes": codes,
            }}}, response_preferences=None,
        )
        assert "weekly_bars" in answer["text"] and "讀取逾時" in answer["text"]
        assert "核心指標不足" not in answer["text"]


def test_tw_questions_resolve_entities_before_market_and_select_requested_facts():
    for question, scope_type, identity in (
        ("今天台股怎麼看？", "market", "TW"),
        ("臺灣股市怎麼看？", "market", "TW"),
        ("今天台股量能與市場廣度如何？", "market", "TW"),
        ("今天台股 2330 怎麼看？", "stock", "2330"),
        ("台股這檔股票怎麼看？", "stock", None),
    ):
        request = AiAskRequest(question=question, contract_version="omi.decision.v4")
        scope = scope_resolution._resolve_scope(None, request)
        assert (scope.selected_scope_type, scope.selected_scope_id) == (scope_type, identity)
        assert scope.clarification_required == (identity is None)
    for question, required in (
        ("今天台股量能與市場廣度如何？", {"market.volume_state", "market.breadth"}),
        ("台股指數貢獻、法人及融資融券如何？", {"market.index_contributions", "market.institutional_flow", "market.margin_short"}),
        ("台股類股分布如何？", {"market.sectors"}),
    ):
        plan = query_plan.build_query_plan(
            payload=AiAskRequest(question=question, contract_version="omi.decision.v4"),
            scope_type="market", target_market="TW", effective_mode="brief", question_intent="general",
        )
        assert required <= set(plan.selected_capabilities)
        assert "screening.ranking" not in plan.selected_capabilities


def test_market_overview_synonyms_and_explicit_index_question():
    def selected(question):
        return set(query_plan.build_query_plan(
            payload=AiAskRequest(question=question, contract_version="omi.decision.v4"),
            scope_type="market", target_market="TW", effective_mode="brief", question_intent="general",
        ).selected_capabilities)

    overview = selected("今天台股怎麼看？")
    assert {"market.indices", "market.breadth", "market.volume_state"} <= overview
    assert selected("今天大盤怎麼看？") == overview
    assert selected("今天台股大盤怎麼看？") == overview
    assert selected("只看大盤指數") - {"target.identity", "data.freshness"} == {"market.indices"}


def test_answer_projects_qualified_same_minute_pace_and_separate_breadth_limits():
    volume = {
        "status": "ready", "comparison_minute": "11:40", "currency": "TWD",
        "included_markets": ["TWSE", "TPEX"], "current_cumulative_trade_value": 884507923350,
        "trade_value_complete": True, "as_of": "2026-12-01T11:40:55+08:00",
        "same_time_baseline_5d": {"decision_usable": True, "pace_ratio": 1.3363374833,
                                  "median_cumulative_trade_value": 661889630730},
        "same_time_baseline_20d": {"decision_usable": False, "qualified_sample_days": 15,
                                   "readiness_status": "warming_up", "pace_ratio": 7.0},
    }
    answer = answer_composer.build_selected_market_consumer_answer(
        target={"type": "market", "market": "TW"}, response_preferences=None,
        projected_data={"market.volume_state": volume, "market.breadth": {
            "advance_count": 1182, "decline_count": 501, "unchanged_count": 130,
            "decision_usable": False, "status": "partial",
        }}, quality={"status": "partial"},
    )
    assert set(answer["source_capabilities"]) == {"market.volume_state", "market.breadth"}
    text = " ".join(answer["summary"])
    assert all(value in text for value in ("1.336", "5 個交易日同分鐘", "11:40", "661,889,630,730"))
    assert "warming_up (15/20)" in " ".join(answer["data_limits"])
    assert "7.000" not in text


def test_selected_breadth_describes_published_venue_while_combined_counts_are_pending():
    result = answer_composer.build_selected_market_consumer_answer(
        target={"type": "market", "market": "TW"}, response_preferences=None,
        projected_data={
            "market.volume_state": {"current_cumulative_trade_value": 1000, "currency": "TWD"},
            "market.breadth": {"status": "partial", "decision_usable": False, "pending_markets": ["TPEX"],
                "markets": {
                    "TWSE": {"status": "partial", "advance_count": 207, "decline_count": 819,
                             "unchanged_count": 56, "as_of": "2026-12-02T13:30:00+08:00"},
                    "TPEX": {"status": "pending", "advance_count": None, "decline_count": None},
                }},
        }, quality={"status": "partial"},
    )
    assert set(result["source_capabilities"]) == {"market.volume_state", "market.breadth"}
    text = " ".join(result["summary"])
    assert all(value in text for value in ("TWSE", "上漲 207", "下跌 819", "持平 56", "13:30", "兩市合計", "TPEX pending"))


def test_today_row_shows_trade_time_and_retains_covered_opening(monkeypatch):
    from app.market import technical_report
    from test_technical_report import TAIPEI_TZ, add_stock, make_session

    db = make_session()
    try:
        add_stock(db, "3105")
        monkeypatch.setattr(technical_report, "_now", lambda: datetime(2026, 12, 1, 11, 33, tzinfo=TAIPEI_TZ))
        points = [
            {"time": f"2026-12-01T{time}:00+08:00", "price": 523 + i, "open": 523 + i,
             "high": 523 + i, "low": 523 + i, "volume": 1000}
            for i, time in enumerate(("09:00", "09:01", "09:02", "09:03", "11:14"))
        ]
        report = technical_report._build_today_report(
            db=db, stock_id="3105", include_intraday=True, include_volume_pace=False,
            intraday_override={"source": "fixture", "previous_close": 520, "points": points,
                               "series_coverage": {"status": "partial", "opening_covered": True,
                                                   "current_window_complete": False,
                                                   "current_cumulative_volume_complete": False}},
        )
        assert report["data"]["intraday"]["stats"]["open"] == 523
        row = next(row for row in report["rows"] if row["key"] == "live_price")
        assert row["label"] == "最近盤中價格" and "11:14" in row["description"]
        warnings = " ".join(report["warnings"])
        assert "cumulative volume" in warnings and "opening price" not in warnings
        assert report["data"]["intraday"]["score_eligible"] is False
    finally:
        engine = db.get_bind()
        db.close()
        engine.dispose()


def _generated_fill_and_resume():
    target = {"type": "tw_stock", "id": "2330", "market": "TW"}
    capabilities = ["fundamentals.revenue", "chips.institutional"]
    selection = capability_contract.normalize_selection(
        selection={"include": capabilities}, realtime_policy="prefer_live",
        scope_type="stock", question_intent="general", output="evidence_only", payload_level="compact",
    )
    canonical = {"ok": True, "request_status": "completed", "target": target}
    manifest = capability_contract.build_manifest(canonical=canonical, selection=selection, projected_data={})
    plan = capability_contract.build_fill_plan(canonical=canonical, selection=selection, manifest=manifest, scope_type="stock")
    resume = refresh_status.taiwan_intraday_resume(
        target=target, trade_date="2026-12-01", requested_interval="5m",
    )
    return target, capabilities, selection, plan, resume


def test_compact_fill_preserves_full_order_selected_subset_and_job_resume():
    target, capabilities, selection, plan, resume = _generated_fill_and_resume()
    ids = [action["action_id"] for action in plan["actions"]]
    assert len(ids) == 2
    request = AiAskRequest(**resume["arguments"])
    assert request.realtime_policy == "cache_only" and not request.allow_external_fetch
    assert not (request.allow_write or request.allow_llm)
    assert not {"allow_write", "allow_llm", "allow_external_fetch"}.intersection(resume["arguments"])
    plan["jobs"] = [{"job_id": 42, "resume": resume}]
    continuation = {"fill_plan": deepcopy(plan)}
    decision_envelope_v4._compact_continuation(continuation)
    compact = continuation["fill_plan"]
    assert compact["jobs"][0]["resume"] == resume
    envelope = {"continuation": deepcopy(continuation)}
    decision_envelope_v4._compact_to_required_core(
        envelope, required_core={}, required=capabilities, max_bytes=1,
    )
    minimal = envelope["continuation"]["fill_plan"]
    assert [a["invoke"] for a in minimal["actions"]] == [a["invoke"] for a in compact["actions"]]
    assert minimal["jobs"][0]["resume"] == resume
    for compact_envelope in (
        decision_envelope_v4._emergency_compact_envelope,
        lambda e: decision_envelope_v4._hard_cap_envelope(e, max_bytes=16_384),
        lambda e: decision_envelope_v4._fit_budget(e, selection=selection),
    ):
        envelope = {"continuation": {"fill_plan": deepcopy(plan)}, "execution": {"diagnostics": {"padding": "x" * 70_000}}}
        compact_envelope(envelope)
        result = envelope["continuation"]["fill_plan"]
        assert [a["invoke"] for a in result["actions"]] == [a["invoke"] for a in compact["actions"]]
        assert result["jobs"][0]["resume"] == resume
    for action in compact["actions"]:
        args = action["invoke"]["arguments"]
        assert args["refresh_if_missing"] is True
        assert "allow_external_fetch" not in args
        request = AiAskRequest(**args)
        ask_policy._validate_request(request)
        assert request.allow_external_fetch
        binding = {"plan_id": plan["plan_id"], "plan_action_ids": ids, "selected_action_ids": [action["action_id"]]}
        assert request.continuation == binding
        assert capability_contract.selected_fill_capabilities(
            continuation=binding, selection=selection, target=target, scope_type="stock",
        ) == (action["capability"],)
        with pytest.raises(ValueError, match="plan_id"):
            capability_contract.selected_fill_capabilities(
                continuation={**binding, "plan_action_ids": ids[::-1]},
                selection=selection, target=target, scope_type="stock",
            )
    catalog = next(t for t in tool_catalog.list_ai_tools()["tools"] if t["name"] == "omi.ask")
    schema = catalog["input_schema"]["properties"]["continuation"]
    assert set(schema["anyOf"][1]["required"]) == set(binding)
    for key in binding:
        invalid = {k: v for k, v in binding.items() if k != key}
        with pytest.raises(ValueError, match="Continuation"):
            ask_policy._validate_request(AiAskRequest(question="resume", contract_version="omi.decision.v4", continuation=invalid))
    fresh = AiAskRequest(question="new", contract_version="omi.decision.v4", continuation={})
    ask_policy._validate_request(fresh)
    assert not fresh.allow_external_fetch
    for invalid_ids in ([], [ids[0], ids[0]], ["fill_unrelated"], "fill_bad"):
        invalid = AiAskRequest(
            question="bad", contract_version="omi.decision.v4",
            continuation={**binding, "selected_action_ids": invalid_ids},
        )
        with pytest.raises(ValueError):
            ask_policy._validate_request(invalid)


def test_real_standalone_adapter_accepts_generated_templates_without_rewriting():
    checkout = os.getenv("OMI_SEARCH_CHECKOUT")
    if not checkout:
        pytest.skip("Set OMI_SEARCH_CHECKOUT to run the standalone adapter cross-repository contract test.")
    _, _, _, plan, resume = _generated_fill_and_resume()
    continuation = {"fill_plan": plan}
    decision_envelope_v4._compact_continuation(continuation)
    args = [action["invoke"]["arguments"] for action in continuation["fill_plan"]["actions"]]
    args.append(resume["arguments"])
    interpreter = Path(checkout) / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    probe = """
import json
import sys
from jsonschema import Draft202012Validator
import server

validator = Draft202012Validator(server._adapter_ask_schema(server._fallback_ask_source()["input_schema"]))
for args in json.load(sys.stdin):
    validator.validate(args)
    forwarded = server._search_payload(args)
    assert forwarded["allow_external_fetch"] is args["refresh_if_missing"]
    assert not forwarded["allow_llm"] and not forwarded["allow_write"]
    for key in ("realtime_policy", "target", "selection", "continuation", "market_data_params"):
        assert forwarded.get(key) == args.get(key)
"""
    subprocess.run(
        [str(interpreter.resolve()), "-B", "-c", probe], cwd=checkout,
        input=json.dumps(args, ensure_ascii=True), text=True, check=True,
    )
