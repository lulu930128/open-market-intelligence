from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.ai import ask_execution, capability_contract, query_plan
from app.ai.capability_resolution_registry import CapabilityReadNode, compile_tw_stock_read_plan
from app.ai.market_context import taiwan_stock
from app.ai.read_execution import ReadExecution
from app.ai.schemas import AiAskRequest
from app.db.models import StockMaster


@pytest.mark.parametrize("budget,capabilities,expected,mode,realtime", [
    ({}, ["technical.relative_strength", "technical.price_map"], 45, "data_only", "cache_only"),
    ({"max_total_seconds": 12}, ["technical.relative_strength", "technical.price_map"], 12, "data_only", "cache_only"),
    ({}, ["technical.price_map"], 45, "data_only", "cache_only"),
    ({"max_total_seconds": 12}, ["technical.price_map"], 12, "data_only", "cache_only"),
    ({}, ["fundamentals.financials", "technical.structure", "quote.snapshot"], 45, "full", "cache_only"),
    ({"max_total_seconds": 12}, ["fundamentals.financials", "technical.structure", "quote.snapshot"], 12, "full", "cache_only"),
    ({}, ["fundamentals.financials", "technical.structure", "quote.snapshot"], 45, "full", "prefer_live"),
    ({"max_total_seconds": 12}, ["fundamentals.financials", "technical.structure", "quote.snapshot"], 12, "full", "prefer_live"),
])
def test_selected_price_map_graph_honors_read_and_caller_budget(db, dependencies, budget, capabilities, expected, mode, realtime):
    from app.ai import ask as ask_module
    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="2328",stock_name="fixture",market="TWSE",instrument_type="stock"))
    db.commit()
    observed = []
    def inspect(**kw):
        observed.append(kw["market_data_params"]["read_budget_seconds"])
        return read(db, dependencies, capabilities)
    request = AiAskRequest(contract_version="omi.decision.v4", question="2328 selected Taiwan research",
        target={"type":"tw_stock","id":"2328"}, mode=mode,
        output="decision_with_evidence" if mode == "full" else "evidence_only",
        selection={"include":capabilities}, tool_budget=budget, realtime_policy=realtime,
        allow_llm=False, allow_external_fetch=False, allow_write=False)
    with patch.object(ask_module.tools, "read_stock_context", side_effect=inspect), \
         patch.object(ask_module.portfolio_service, "get_position_context_for_scope", return_value={}):
        ask_module.ask(db, request)
    assert len(observed) == 1 and expected - 4 < observed[0] <= expected


def test_price_map_sql_failure_preserves_driver_code_without_private_statement(db, dependencies):
    def fail(*, db, **kwargs):
        db.execute(text("select * from PRIVATE_price_map_missing"))
    dependencies = replace(dependencies, build_tw_stock_price_map=fail)
    result = read(db, dependencies, ["technical.price_map"])
    node = next(n for n in result["read_execution"]["nodes"] if n["node"] == "price_map")
    assert node["status"] == "error" and node["sqlite_errorname"] == "SQLITE_ERROR"
    assert "PRIVATE_price_map_missing" not in str(result)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'read.db'}")
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def dependencies():
    now = datetime(2026, 9, 29, 8, tzinfo=timezone.utc)
    stock = SimpleNamespace(stock_id="2328", stock_name="Test", market="TWSE", instrument_type="stock")
    market = Mock()
    market.get_latest_stock_institutional_trade.return_value = SimpleNamespace(trade_date=date(2026, 9, 28), foreign_investor_net=100)
    market.get_latest_stock_margin_trade.return_value = SimpleNamespace(trade_date=date(2026, 9, 28), margin_today_balance=20)
    market.list_stock_monthly_revenue_history.return_value = [SimpleNamespace(period="202608", monthly_revenue=123)]
    market.list_stock_financial_metric_history.return_value = []
    market.list_stock_ohlc_chart_data.return_value = {
        "points": [{"time": "2026-09-28", "close": 12}], "timeframe": "daily",
        "latest_data_date": "2026-09-28", "freshness_status": "current", "requested_bars": 260,
    }
    health = Mock(side_effect=lambda **kw: {"entries": [{"resource": kw["dataset"], "status": "current", "ok": True,
        "latest_data_date": "2026-09-28", "expected_data_date": "2026-09-28", "release_status": "released"}]})
    return taiwan_stock.TaiwanStockDependencies(
        market_service=market, stock_service=SimpleNamespace(get_stock=Mock(return_value=stock)),
        build_stock_technical_report=Mock(return_value={}),
        build_taiwan_calendar_status=Mock(return_value={"date": "2026-09-29", "phase": "closed"}),
        build_taiwan_source_health=health, build_us_overnight_impact_report=Mock(return_value={}),
        get_broker_branch_trade_summary=Mock(return_value={}), read_taiwan_bars=Mock(),
        read_taiwan_quote_evidence=Mock(return_value={}), acquire_taiwan_quote_evidence=Mock(side_effect=AssertionError("acquisition")),
        read_taiwan_latest_daily_evidence=Mock(return_value=None),
        read_taiwan_company_profile=Mock(), get_taiwan_stock_event_history=Mock(return_value={}),
        build_tw_stock_technical_evidence=Mock(return_value={}), now=lambda: now,
    )


def read(db, dependencies, capabilities, **params):
    return taiwan_stock.read_stock_context(db, "2328", dependencies=dependencies, market_data_params={
        "requested_capabilities": ["target.identity", *capabilities, "data.freshness"],
        "realtime_policy": "cache_only", "external_fetch_allowed": False, **params,
    })


def nodes(result):
    return [item["node"] for item in result["read_execution"]["nodes"]]


@pytest.mark.parametrize("chart", [{}, {"points": None}])
def test_exhausted_structure_fallback_keeps_unknown_volatility_and_reader_errors(db, dependencies, chart):
    dependencies.build_tw_stock_technical_evidence.side_effect = TimeoutError("canonical read exhausted")
    dependencies.build_stock_technical_report.side_effect = TimeoutError("report read exhausted")
    dependencies.market_service.list_stock_ohlc_chart_data.return_value = chart
    with patch.object(taiwan_stock, "build_database_financial_contract", return_value={}):
        result = read(db, dependencies, ["technical.structure", "fundamentals.financials", "quote.snapshot"],
                      defer_structure_reports=True)
    assert {"read_node.technical_evidence", "read_node.technical_reports"} <= set(result["missing"])
    assert result["data"]["compact"]["freshness_by_capability"]["technical.structure"]["reason_code"] == "READ_NODE_UNAVAILABLE"
    assert result["data"]["chart"]["points"] == []
    assert result["data"]["decision_evidence"]["recent_volatility"]["label"] == "unknown"


@pytest.mark.parametrize("v2_status,report_fields", [
    ("ready", False), ("partial", False), ("missing_lineage", False), (None, False), ("ready", True),
])
def test_v4_mixed_structure_reads_legacy_reports_only_if_needed(db, dependencies, v2_status, report_fields):
    caps = ["fundamentals.financials", "quote.snapshot", "technical.structure"]
    selection = {"required": caps}
    if report_fields:
        selection["fields"] = {"technical.structure": ["analysis", "reports"]}
    request = AiAskRequest(contract_version="omi.decision.v4", question="3711 財報、報價與技術結構",
        target={"type": "tw_stock", "id": "3711"}, mode="full", output="decision_with_evidence",
        realtime_policy="cache_only", payload_level="standard", selection=selection)
    plan = query_plan.build_query_plan(payload=request, scope_type="stock", target_market="TW",
                                      question_intent="trend_view", effective_mode="full")
    assert ("technical_reports" in plan.required_readers) is report_fields
    params = ask_execution._market_data_params(request, policy={"query_plan": plan.as_dict()})
    if v2_status:
        dependencies.build_tw_stock_technical_evidence.return_value = {"structure_v2": {
            "kind": "tw_technical_current_state_v2", "decision_usable": v2_status == "ready",
            "status": "ready" if v2_status == "ready" else "partial",
            "lineage": {"dataset_id": "tw.daily.ohlcv", "series_revision": "v2-test",
                        "latest_component": {"event_at": "2026-09-28T13:30:00+08:00"}},
        }}
        if v2_status == "missing_lineage":
            dependencies.build_tw_stock_technical_evidence.return_value["structure_v2"].pop("lineage")
    with patch.object(taiwan_stock, "build_database_financial_contract", return_value={}):
        result = taiwan_stock.read_stock_context(db, "3711", dependencies=dependencies, market_data_params=params)
    ran = nodes(result)
    assert {"technical_evidence", "financials", "quote"} <= set(ran)
    if not report_fields:
        assert dependencies.build_tw_stock_technical_evidence.call_args.kwargs["technical_scope"] == {"intervals": ["1d"]}
    fallback = v2_status in {None, "missing_lineage"}
    assert ("technical_reports" in ran) is (report_fields or fallback)
    assert ("daily" in ran) is (report_fields or fallback)
    assert dependencies.build_stock_technical_report.call_count == (3 if report_fields or fallback else 0)
    if fallback:
        assert ran.index("technical_evidence") < ran.index("technical_reports")
    if report_fields or fallback:
        value, _ = capability_contract.project_selected_data(response={
            "target": request.target, "result": result,
        }, selection=plan.selection)
        projected = value["technical.structure"]
        report = result["data"]["compact"]["technical"]
        if report_fields:
            assert projected["reports"] == report["reports"] and projected["analysis"] == report["analysis"]
        if fallback:
            assert projected["quality"]["canonical_structure_independent"] is False
    if v2_status == "partial":
        assert result["data"]["compact"]["freshness_by_capability"]["technical.structure"]["decision_usable"] is False


@pytest.mark.parametrize("requested,scope", [
    (["technical.structure", "technical.indicators"], None),
    (["technical.structure"], {"intervals": ["1w", "1mo"], "calculation_limit": 1800}),
])
def test_v4_projected_structure_preserves_selected_indicator_intervals(db, dependencies, requested, scope):
    read(db, dependencies, requested, defer_structure_reports=True,
         capability_parameters={"technical.structure": scope} if scope else {})
    assert dependencies.build_tw_stock_technical_evidence.call_args.kwargs["technical_scope"] == scope


def test_only_intraday_timeout_override_changes_default_budget():
    from app.ai.capability_resolution_registry import TW_STOCK_READ_NODES

    assert CapabilityReadNode("default").timeout_seconds == 8.0
    assert TW_STOCK_READ_NODES["intraday"].timeout_seconds == 15.0
    assert TW_STOCK_READ_NODES["institutional"].timeout_seconds == 8.0
    assert TW_STOCK_READ_NODES["margin"].timeout_seconds == 8.0


@pytest.mark.parametrize("capabilities,expected", [
    (["chips.institutional", "chips.margin"], {"identity", "institutional", "margin", "selected_freshness"}),
    (["fundamentals.revenue"], {"identity", "revenue", "selected_freshness"}),
    (["daily.ohlcv"], {"identity", "daily", "selected_freshness"}),
])
def test_narrow_scope_does_not_execute_supplemental_readers(db, dependencies, capabilities, expected):
    result = read(db, dependencies, capabilities)
    assert set(nodes(result)) == expected
    assert all(item["status"] == "completed" for item in result["read_execution"]["nodes"])
    dependencies.build_stock_technical_report.assert_not_called()
    dependencies.build_tw_stock_technical_evidence.assert_not_called()
    dependencies.get_broker_branch_trade_summary.assert_not_called()
    dependencies.build_us_overnight_impact_report.assert_not_called()
    dependencies.read_taiwan_quote_evidence.assert_not_called()
    dependencies.read_taiwan_company_profile.assert_not_called()
    dependencies.acquire_taiwan_quote_evidence.assert_not_called()
    dependencies.market_service.list_latest_stock_shareholding_distribution.assert_not_called()
    assert all(call.kwargs.get("dataset") for call in dependencies.build_taiwan_source_health.call_args_list)
    assert "score_model" not in result["data"]["analysis"]


@pytest.mark.parametrize("status,expected", [("current", []), ("stale", ["tw.refresh_daily_price"])])
def test_selected_daily_chart_gap_reaches_command_planner(db, dependencies, status, expected):
    from app.ai.agentic_planning import plan_tw_stock_tools

    dependencies.market_service.list_stock_ohlc_chart_data.return_value["freshness_status"] = status
    result = read(db, dependencies, ["daily.ohlcv"], trade_date="2026-09-29")
    plan, _ = plan_tw_stock_tools(
        question="日 K", stock_id="2328", target={}, gaps=result["freshness"],
        requested_capabilities=("daily.ohlcv",), budget={"max_calls": 1},
        trade_date="2026-09-29", can_call_llm=False,
    )
    assert [step["tool"] for step in plan["tool_plan"]] == expected
    dependencies.acquire_taiwan_quote_evidence.assert_not_called()


def test_wide_request_aggregates_once_and_deduplicates_dependencies(db, dependencies):
    selected = ["daily.ohlcv", "technical.indicators", "technical.swings", "chips.institutional", "chips.margin",
                "fundamentals.revenue", "fundamentals.financials"]
    with patch.object(taiwan_stock, "build_database_financial_contract", return_value={"status": "missing"}):
        result = read(db, dependencies, selected)
    actual = nodes(result)
    assert len(actual) == len(set(actual))
    assert set(actual) == set(compile_tw_stock_read_plan(selected))
    dependencies.stock_service.get_stock.assert_called_once()
    dependencies.market_service.list_stock_ohlc_chart_data.assert_called_once()
    dependencies.build_tw_stock_technical_evidence.assert_called_once()
    dependencies.market_service.list_stock_monthly_revenue_history.assert_called_once()
    dependencies.market_service.list_stock_financial_metric_history.assert_called_once()
    dependencies.get_broker_branch_trade_summary.assert_not_called()
    dependencies.build_us_overnight_impact_report.assert_not_called()
    compact = result["data"]["compact"]
    assert compact["chips"]["institutional"]["foreign_investor_net"] == 100
    assert compact["chips"]["margin"]["margin_today_balance"] == 20
    assert compact["fundamentals"]["latest_revenue"]["monthly_revenue"] == 123


@pytest.mark.parametrize("failure", [TimeoutError("bounded"), ValueError("invalid row")])
def test_capability_failure_preserves_other_evidence(db, dependencies, failure):
    dependencies.market_service.get_latest_stock_margin_trade.side_effect = failure
    result = read(db, dependencies, ["chips.institutional", "chips.margin"])
    assert result["data"]["compact"]["chips"]["institutional"]["foreign_investor_net"] == 100
    assert result["freshness"]["status"] == "partial"
    assert result["data"]["compact"]["freshness_by_capability"]["chips.margin"]["status"] == "missing"
    assert result["data"]["compact"]["freshness_by_capability"]["chips.institutional"]["status"] == "current"
    assert "read_node.margin" in result["missing"]


@pytest.mark.parametrize("usable", [True, False])
@pytest.mark.parametrize("failed_reader", ["technical_reports", "technical_evidence"])
def test_canonical_structure_quality_does_not_borrow_legacy_report_failure(db, dependencies, usable, failed_reader):
    structure = {"kind": "tw_technical_current_state_v2", "status": "ready" if usable else "partial",
        "decision_usable": usable, "as_of": "2026-09-28", "lineage": {
            "dataset_id": "tw.daily.ohlcv", "series_revision": "canonical-revision",
            "latest_component": {"event_at": "2026-09-28T13:30:00+08:00"}},
        "limitations": ["shadow evidence", "daily-bar approximation"]}
    dependencies.build_tw_stock_technical_evidence.return_value = {"structure_v2": structure}
    getattr(dependencies, "build_stock_technical_report" if failed_reader == "technical_reports"
            else "build_tw_stock_technical_evidence").side_effect = TimeoutError("node deadline")
    result = read(db, dependencies, ["technical.structure"])
    compact = result["data"]["compact"]
    status = compact["freshness_by_capability"]["technical.structure"]
    assert f"read_node.{failed_reader}" in result["missing"]
    assert any(row["node"] == failed_reader and row["status"] == "timeout"
               for row in result["read_execution"]["nodes"])
    if failed_reader == "technical_reports":
        assert compact["technical_advanced"]["structure_v2"]["decision_usable"] is usable
        assert status["status"] == ("current" if usable else "partial")
        assert status["decision_usable"] is usable
        assert status["coverage_status"] == ("complete" if usable else "partial")
        assert structure["limitations"] == ["shadow evidence", "daily-bar approximation"]
    else:
        assert status["status"] == "missing" and status["reason_code"] == "READ_NODE_UNAVAILABLE"
    # Exercise the shared outward canonicalizer, not just the context helper.
    from app.ai import ask as ask_module
    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="2328", stock_name="Test", market="TWSE", instrument_type="stock"))
    db.commit()
    request = AiAskRequest(contract_version="omi.decision.v4", question="2328 structure",
        target={"type":"tw_stock","id":"2328","market":"TW"}, mode="data_only", output="evidence_only",
        selection={"include":["technical.structure"],"max_response_bytes":100000},
        realtime_policy="cache_only",allow_llm=False,allow_external_fetch=False,allow_write=False)
    with patch.object(ask_module.tools,"read_stock_context",return_value=result):
        response = ask_module.ask(db, request)
    outer = response["evidence"]["capability_status"]["technical.structure"]
    assert outer["decision_usable"] is (usable and failed_reader=="technical_reports")
    if failed_reader=="technical_reports" and usable:
        assert outer["freshness_status"]=="current" and outer["coverage_status"]=="complete"


def test_structure_without_canonical_lineage_keeps_failed_report_blocker(db, dependencies):
    dependencies.build_stock_technical_report.side_effect = TimeoutError("node deadline")
    dependencies.build_tw_stock_technical_evidence.return_value = {"structure_v2": {
        "kind": "tw_technical_current_state_v2", "status": "ready", "decision_usable": True}}
    result = read(db, dependencies, ["technical.structure"])
    assert result["data"]["compact"]["freshness_by_capability"]["technical.structure"]["status"] == "missing"


@pytest.mark.parametrize("same_scope", [True,False])
def test_combined_technical_read_reuses_identical_intent_but_not_different_scope(db,dependencies,same_scope):
    scope={"intervals":["1d","1w","1mo"],"calculation_limit":1800,"price_view":"analysis"}
    structure_scope=dict(scope) if same_scope else {**scope,"intervals":["1w"]}
    read(db,dependencies,["technical.indicators","technical.structure"],capability_parameters={
        "technical.indicators":scope,"technical.structure":structure_scope})
    assert dependencies.build_tw_stock_technical_evidence.call_count==(1 if same_scope else 2)
    for call in dependencies.build_tw_stock_technical_evidence.call_args_list:
        assert call.kwargs["technical_scope"]["calculation_limit"]==1800


@pytest.mark.parametrize("explicit_indicators", [False, True])
def test_price_map_inputs_are_scoped_to_their_own_read_node(db, dependencies, explicit_indicators):
    selected = ["technical.relative_strength", "technical.price_map", "chips.institutional"]
    if explicit_indicators:
        selected.append("technical.indicators")
    with patch.object(taiwan_stock, "_requested_price_map", return_value=({}, None)) as price_map:
        result = read(db, dependencies, selected)
    assert {"technical_evidence", "price_map"} <= set(nodes(result))
    price_map.assert_called_once()
    technical = dependencies.build_tw_stock_technical_evidence.call_args.kwargs["requested_capabilities"]
    assert {"technical.relative_strength", "market.indices", "daily.ohlcv"} <= technical
    assert "technical.price_map" not in technical
    assert ("technical.indicators" in technical) is explicit_indicators


def test_sql_deadline_is_enforced_and_next_node_has_clean_read_session(db):
    execution = ReadExecution(db, (CapabilityReadNode("slow", timeout_seconds=0.02), CapabilityReadNode("fast")))
    assert execution.run("slow", lambda session: session.execute(text(
        "WITH RECURSIVE x(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM x WHERE n<100000000) SELECT sum(n) FROM x"
    )).scalar()) is None
    assert execution.run("fast", lambda session: session.execute(text("SELECT 42")).scalar()) == 42
    assert execution.runs[0]["status"] == "timeout"
    assert execution.runs[0]["duration_ms"] < 2000
    assert execution.runs[1]["status"] == "completed"
    assert db.execute(text("PRAGMA query_only")).scalar() == 0


def test_read_session_forbids_writes_and_dedupes_success(db):
    execution = ReadExecution(db, (CapabilityReadNode("write"), CapabilityReadNode("read")))
    execution.run("write", lambda session: session.execute(text("CREATE TABLE forbidden (n INTEGER)")))
    assert execution.runs[0]["status"] == "error"
    call = Mock(return_value={"ok": True})
    assert execution.run("read", call) == execution.run("read", call)
    call.assert_called_once()
    assert db.execute(text("SELECT name FROM sqlite_master WHERE name='forbidden'")).first() is None


@pytest.mark.parametrize("mode", ["data_only", "brief", "full"])
@pytest.mark.parametrize("level", ["compact", "standard", "full"])
def test_modes_and_projection_share_one_graph_and_dispatch(db, mode, level):
    payload = AiAskRequest(question="2328", target={"type": "tw_stock", "id": "2328"}, mode=mode,
        payload_level=level, selection={"include": ["chips.institutional", "fundamentals.revenue"]},
        realtime_policy="cache_only", allow_llm=False, allow_external_fetch=False, allow_write=False)
    plan = query_plan.build_query_plan(payload=payload, scope_type="stock", question_intent="general", effective_mode=mode)
    assert plan.reader_profile == "capability_graph"
    assert set(plan.required_readers) == {"identity", "institutional", "revenue", "selected_freshness"}
    policy = {"query_plan": plan.as_dict(), "can_external_fetch": False}
    dispatch = {"data_only": ask_execution._read_data_only, "brief": ask_execution._build_brief, "full": ask_execution._generate_report}[mode]
    with patch.object(ask_execution.tools, "read_stock_context", return_value={}) as reader, \
            patch.object(ask_execution.orchestrator, "generate_stock_llm_report", return_value={}) as report:
        dispatch(db, payload, "stock", policy=policy)
    if mode == "full":
        assert report.call_args.kwargs["read_context"] == {}
    reader.assert_called_once()
    assert reader.call_args.kwargs["market_data_params"]["external_fetch_allowed"] is False


def test_read_ownership_never_derives_acquisition_from_fill_operations():
    assert capability_contract.CAPABILITY_RESOLUTION_REGISTRY[("stock", "chips.margin")].operation == "tw.refresh_margin"
    assert set(compile_tw_stock_read_plan(["chips.margin"])) == {"identity", "margin", "selected_freshness"}
    assert "source_health" not in compile_tw_stock_read_plan(["data.freshness"])


def test_registry_order_is_topological_and_executed_once(db, dependencies):
    from app.ai.capability_resolution_registry import TW_STOCK_READ_NODES

    for node_id in TW_STOCK_READ_NODES:
        for dependency in TW_STOCK_READ_NODES[node_id].depends_on:
            assert list(TW_STOCK_READ_NODES).index(dependency) < list(TW_STOCK_READ_NODES).index(node_id)
    result = read(db, dependencies, ["technical.structure", "chips.institutional"])
    assert nodes(result) == result["read_execution"]["planned_nodes"]
    assert "quote" not in nodes(result)
    assert "intraday" not in nodes(result)


def test_canonical_bar_reads_share_only_identical_request_inputs(db):
    from app.market.tw_bar_service import TaiwanBarService, taiwan_bar_read_scope

    result = Mock()
    result.model_copy.return_value = result
    with patch.object(TaiwanBarService, "_read_daily_bars", return_value=result) as reader:
        with taiwan_bar_read_scope():
            with Session(db.get_bind()) as other:
                TaiwanBarService(db).read_bars(instrument_id="2328", interval="1d", limit=260, include_partial=False)
                TaiwanBarService(db).read_bars(instrument_id="2328", interval="1d", limit=260, include_partial=False)
                assert reader.call_count == 1
                TaiwanBarService(other).read_bars(instrument_id="2328", interval="1d", limit=260, include_partial=False)
                assert reader.call_count == 2
                TaiwanBarService(db).read_bars(instrument_id="2328", interval="1d", limit=260, include_partial=True)
                assert reader.call_count == 3
                TaiwanBarService(db).read_bars(instrument_id="2328", interval="1d", limit=120, include_partial=False)
                assert reader.call_count == 4
        TaiwanBarService(db).read_bars(instrument_id="2328", interval="1d", limit=260, include_partial=False)
        assert reader.call_count == 5


@pytest.mark.parametrize("mode", ["data_only", "brief", "full"])
def test_public_v4_preserves_partial_evidence_in_one_read_graph(db, dependencies, mode):
    from app.ai import ask as ask_module

    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="2328", stock_name="Test", market="TWSE", instrument_type="stock"))
    db.commit()
    dependencies.market_service.get_latest_stock_margin_trade.side_effect = TimeoutError("bounded")
    payload = AiAskRequest(contract_version="omi.decision.v4", question="2328 selected evidence",
        target={"type": "tw_stock", "id": "2328", "market": "TW"}, mode=mode,
        output="evidence_only", selection={"include": ["chips.institutional", "chips.margin"], "max_response_bytes": 100000},
        diagnostics_level="debug", realtime_policy="cache_only", allow_llm=False, allow_external_fetch=False, allow_write=False)
    with patch.object(ask_module.tools, "read_stock_context", side_effect=lambda **kwargs: read(
        db, dependencies, ["chips.institutional", "chips.margin"],
    )) as reader, patch.object(ask_module.agentic_tools, "run_tw_stock_tool_session", side_effect=AssertionError("no acquisition")), \
            patch.object(ask_module.portfolio_service, "get_position_context_for_scope", return_value=None):
        response = ask_module.ask(db, payload)
    reader.assert_called_once()
    assert response["contract_version"] == "omi.decision.v4"
    assert response["ok"] is True
    assert response["evidence"]["data"]["chips.institutional"]["foreign_investor_net"] == 100
    # A missing required capability keeps the existing blocked quality gate;
    # fail-soft preserves the independent usable facts without upgrading it.
    assert response["evidence"]["quality"]["status"] == "blocked"
    assert response["evidence"]["quality"]["capabilities"]["chips.institutional"]["facts_usable"] is True
    assert response["evidence"]["quality"]["capabilities"]["chips.margin"]["facts_usable"] is False
    assert response["execution"]["tool_runs"] == []
    assert any(row["status"] == "timeout" for row in response["execution"]["query_plan"]["read_execution"]["nodes"])


def test_advanced_indicator_selection_does_not_derive_other_capabilities():
    from app.market import tw_technical_service as technical
    from app.market.technical_parameters import get_technical_analysis_parameters

    with patch.object(technical, "build_swing_evidence", side_effect=AssertionError("unselected swings")), \
            patch.object(technical, "build_relative_strength", side_effect=AssertionError("unselected benchmark")), \
            patch.object(technical, "build_breakout_evidence", side_effect=AssertionError("unselected breakout")):
        result = technical.TaiwanTechnicalService().calculate_advanced(
            points=[], canonical_points=[], benchmark_points=[], parameters=get_technical_analysis_parameters(),
            requested_capabilities={"technical.indicators", "daily.ohlcv"},
        )
    assert result["swings"] == {}
    assert result["relative_strength"] == {}


@pytest.mark.parametrize("overrides,trusted", [
    ({"realtime_policy": "cache_only"}, True),
    ({"allow_external_fetch": False}, True),
    ({}, False),
    ({"tool_budget": {"max_calls": 0}}, True),
    ({"tool_budget": {"max_external_fetches": 0}}, True),
    ({"refresh_policy": {"mode": "off"}}, True),
    ({"refresh_policy": {"before_answer": False}}, True),
    ({"selection": {"required": ["daily.ohlcv"]}}, True),
])
def test_graph_quote_acquisition_respects_request_authority_and_budget(db, overrides, trusted):
    from app.ai import ask as ask_module

    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="2328", stock_name="Test", market="TWSE", instrument_type="stock"))
    db.commit()
    args = {
        "contract_version": "omi.decision.v4", "question": "2328 selected evidence",
        "target": {"type": "tw_stock", "id": "2328", "market": "TW"},
        "mode": "data_only", "output": "evidence_only",
        "selection": {"required": ["quote.auction"]},
        "allow_external_fetch": True, "realtime_policy": "prefer_live", **overrides,
    }

    class ReadStarted(BaseException):
        pass

    with patch.object(ask_module.tools, "acquire_taiwan_quote_evidence_projection") as acquire, \
            patch.object(ask_module.portfolio_service, "get_position_context_for_scope", return_value=None), \
            patch.object(ask_module, "_read_data_only", side_effect=ReadStarted):
        with pytest.raises(ReadStarted):
            ask_module.ask(db, AiAskRequest(**args), server_policy=ask_module.AiAskServerPolicy(
                can_external_fetch=trusted,
            ))
    acquire.assert_not_called()


@pytest.mark.parametrize("overrides,expected", [
    ({}, True), ({"realtime_policy": "prefer_live"}, False),
    ({"realtime_policy": "cache_only"}, False), ({"allow_external_fetch": False}, False),
    ({"refresh_policy": {"mode": "off"}}, False),
    ({"tool_budget": {"max_external_fetches": 0}}, False),
    ({"market_data_params": {"trade_date": "2026-10-15"}}, False),
])
def test_default_stock_context_only_acquires_required_strict_live_snapshot(db, overrides, expected):
    from app.ai import ask as ask_module

    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="2002", stock_name="Test", market="TWSE", instrument_type="stock"))
    db.commit()
    args = dict(contract_version="omi.decision.v4", caller_profile="omi_search",
        question="Read tw stock context 2002", target={"type": "tw_stock", "id": "2002"},
        mode="data_only", allow_external_fetch=True, realtime_policy="require_live",
        market_data_params={"include_intraday": True, "intraday_interval": "1m"})
    args.update(overrides)

    class ReadStarted(BaseException):
        pass

    with patch.object(ask_module.tools, "acquire_taiwan_quote_evidence_projection", return_value={}) as acquire, \
            patch.object(ask_module.portfolio_service, "get_position_context_for_scope", return_value=None), \
            patch.object(ask_module, "_read_data_only", side_effect=ReadStarted):
        with pytest.raises(ReadStarted):
            ask_module.ask(db, AiAskRequest(**args),
                server_policy=ask_module.AiAskServerPolicy(can_external_fetch=True))
    if expected:
        acquire.assert_called_once()
        assert acquire.call_args.kwargs["requested_capabilities"] == ("quote.snapshot",)
        assert acquire.call_args.kwargs["max_external_calls"] == 1
    else:
        acquire.assert_not_called()


@pytest.mark.parametrize("failure", [None, TimeoutError("bounded")])
@pytest.mark.parametrize("capabilities", [
    ["quote.auction"],
    ["quote.snapshot", "technical.relative_strength", "technical.price_map"],
])
def test_graph_quote_attempt_consumes_command_budget_before_other_fills(db, failure, capabilities):
    from app.ai import ask as ask_module

    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="2328", stock_name="Test", market="TWSE", instrument_type="stock"))
    db.commit()
    payload = AiAskRequest(
        contract_version="omi.decision.v4", question="2328 auction",
        target={"type": "tw_stock", "id": "2328", "market": "TW"},
        mode="data_only", output="evidence_only", allow_external_fetch=True,
        selection={"required": capabilities}, realtime_policy="prefer_live",
        tool_budget={"max_calls": 1, "max_external_fetches": 1},
    )
    before = payload.model_dump()

    class ToolStageReached(BaseException):
        pass

    with patch.object(ask_module.portfolio_service, "get_position_context_for_scope", return_value=None), \
            patch.object(ask_module.tools, "acquire_taiwan_quote_evidence_projection", side_effect=failure) as acquire, \
            patch.object(ask_module, "_read_data_only", return_value=("omi.read_stock_context", {"freshness": {"is_current": True}})) as reader, \
            patch.object(ask_module.ask_stages, "execute_tool_stages", side_effect=ToolStageReached) as stage:
        with pytest.raises(ToolStageReached):
            ask_module.ask(db, payload, server_policy=ask_module.AiAskServerPolicy(can_external_fetch=True))
    acquire.assert_called_once()
    assert 0 < acquire.call_args.kwargs["timeout_seconds"] <= 25
    reader.assert_called_once()
    assert stage.call_args.kwargs["payload"].tool_budget["max_calls"] == 0
    assert stage.call_args.kwargs["payload"].tool_budget["max_external_fetches"] == 0
    assert payload.model_dump() == before


@pytest.mark.parametrize("explicit_seconds", [None, 22])
def test_live_minute_fill_plans_with_bars_then_reads_full_technical_seed_once(db, explicit_seconds):
    from types import SimpleNamespace
    from app.ai import ask as ask_module

    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="2328", stock_name="Test", market="TWSE", instrument_type="stock"))
    db.commit()
    payload = AiAskRequest(contract_version="omi.decision.v4", question="2328 minute indicators",
        target={"type": "tw_stock", "id": "2328", "market": "TW"}, mode="data_only",
        selection={"required": ["intraday.bars", "technical.indicators"],
                   "parameters": {"technical.indicators": {"intervals": ["1m", "5m"]}}},
        allow_external_fetch=True, realtime_policy="prefer_live",
        tool_budget={"max_total_seconds": explicit_seconds} if explicit_seconds else {})
    seen = []
    deadlines = []
    clock = [100.0]
    class FinishedPlanning(BaseException):
        pass

    def read_once(*args, policy, **kwargs):
        seen.append(policy["query_plan"]["selected_capabilities"])
        deadlines.append(policy["request_deadline_monotonic"])
        clock[0] = 118.0
        if len(seen) == 2:
            raise FinishedPlanning()
        return "omi.read_stock_context", {"freshness": {"is_current": False, "refresh_recommended": True}}
    stage = SimpleNamespace(tool_plan={}, tool_runs=[], freshness_result={}, warnings=[])
    with patch.object(ask_module, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(ask_module.portfolio_service, "get_position_context_for_scope", return_value=None), \
            patch.object(ask_module, "_read_data_only", side_effect=read_once), \
            patch.object(ask_module.ask_stages, "execute_tool_stages", return_value=stage):
        with pytest.raises(FinishedPlanning):
            ask_module.ask(db, payload, server_policy=ask_module.AiAskServerPolicy(can_external_fetch=True))
    assert "intraday.bars" in seen[0] and "technical.indicators" not in seen[0]
    assert {"intraday.bars", "technical.indicators"} <= set(seen[1])
    from app.ai.capability_resolution_registry import TW_STOCK_READ_NODES
    read_seconds = TW_STOCK_READ_NODES["technical_evidence"].timeout_seconds
    assert deadlines == ([122, 122] if explicit_seconds else [100 + read_seconds, 118 + read_seconds])


@pytest.mark.parametrize("calls_left", [0, 1])
def test_mixed_minute_daily_quantity_uses_only_remaining_authorized_budget(db, calls_left):
    from types import SimpleNamespace
    from app.ai import ask as ask_module

    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="3105", stock_name="fixture", market="TPEX", instrument_type="stock"))
    db.commit()
    payload = AiAskRequest(contract_version="omi.decision.v4", question="3105 PVO",
        target={"type": "tw_stock", "id": "3105", "market": "TW"}, mode="data_only",
        selection={"required": ["intraday.bars", "technical.indicators"],
                   "parameters": {"technical.indicators": {"intervals": ["1m", "1d"]}}},
        allow_external_fetch=True, realtime_policy="prefer_live",
        tool_budget={"max_total_seconds": 25, "max_calls": 1 + calls_left, "max_external_fetches": 1 + calls_left})
    gap = {"from_date": "2024-05-01", "to_date": "2024-05-31"}
    first = {"is_current": False, "refresh_recommended": True}
    last = {**first, "daily_quantity_gap": gap}
    stage = SimpleNamespace(tool_plan={"budget_used": {"calls": 1, "external_fetches": 1}},
        tool_runs=[{"tool": "tw.refresh_intraday_bars", "status": "background_running"}], freshness_result=first, warnings=[])
    class AfterReads(Exception):
        pass
    with patch.object(ask_module.portfolio_service, "get_position_context_for_scope", return_value=None), \
            patch.object(ask_module, "_read_data_only", side_effect=[("stock", {"freshness": first}), ("stock", {"freshness": last})]) as graph, \
            patch.object(ask_module.ask_stages, "execute_tool_stages", return_value=stage), \
            patch.object(ask_module.agentic_tools, "run_tw_stock_tool_session", return_value={
                "tool_runs": [], "tool_plan": {"tool_plan": []}, "warnings": []}) as late, \
            patch.object(ask_module.ask_stages, "apply_freshness_guard", side_effect=AfterReads):
        with pytest.raises(AfterReads):
            ask_module.ask(db, payload, server_policy=ask_module.AiAskServerPolicy(can_external_fetch=True))
    assert graph.call_count == 2
    assert late.call_count == calls_left
    if calls_left:
        args = late.call_args.kwargs
        assert args["requested_capabilities"] == ("technical.indicators",)
        assert args["existing_freshness"]["daily_quantity_gap"] == gap
        assert args["raw_budget"]["max_calls"] == args["raw_budget"]["max_external_fetches"] == 1


def test_scoped_minute_fill_keeps_canonical_observation_until_data_is_reread(db):
    from app.ai import agentic_tools

    gaps = {"is_current": False, "refresh_recommended": True}
    with patch.object(agentic_tools, "scan_us_overnight_impact_gaps", side_effect=AssertionError("unrequested")), \
            patch.object(agentic_tools.freshness, "check_stock_data_freshness", side_effect=AssertionError("unscoped")), \
            patch.object(agentic_tools, "plan_tw_stock_tools", return_value=({"tool_plan": []}, [])), \
            patch.object(agentic_tools, "execute_tool_plan", return_value=([{"status": "pending"}], [])):
        result = agentic_tools.run_tw_stock_tool_session(db=db, stock_id="2330", question="minute",
            target={"type": "tw_stock", "id": "2330"}, existing_freshness=gaps,
            policy={"query_plan": {"reader_profile": "capability_graph"}}, raw_budget=None,
            requested_capabilities=("intraday.bars",))
    assert result["freshness"] == gaps
    assert result["tool_runs"][0]["status"] == "pending"


def test_compact_multiperiod_refresh_keeps_receipt_and_both_read_phases():
    from app.ai.decision_envelope_v4 import _compact_to_required_core
    from app.market.tw_workspace_research import summarize_technical_snapshot

    period = {"input_quality": {"decision_window": {"eligible": False, "missing_trading_day_count": 0}},
              "completed": {"close": 100, "volume_unit": "share"}}
    snapshot = summarize_technical_snapshot({"read_scope": {"requested": {"view": "snapshot"}, "revision": "r"},
        "timeframes": {"1m": period, "5m": period}}, values_only=True)
    assert snapshot["decision_window_defaults"] == {"missing_trading_day_count": 0}
    assert all(frame["completed"] == {"close": 100, "volume_unit": "share"} for frame in snapshot["timeframes"].values())
    receipt = {"attempted": True, "persistence": {"committed": True, "raw_result_ids": [42]}}
    envelope = {"evidence": {}, "execution": {"refresh_reconciliation": {"attempted": True, "refresh_requested": True,
        "capabilities": {"quote.snapshot": {"primary_reader_acquisition": receipt},
                         "technical.indicators": {"attempted": False, "remaining_fill_action": "fill_1"}}},
        "query_plan": {"read_execution": {"nodes": [{"node": "technical_evidence", "status": "completed"}],
                                         "before_fill": {"nodes": [{"node": "current_bars", "status": "completed"}]}}}}}
    core = {"technical.indicators": snapshot, "quote.snapshot": {"price": 100}}
    _compact_to_required_core(envelope, required_core=core, required=list(core), max_bytes=32768)
    execution = envelope["execution"]
    caps = execution["refresh_reconciliation"]["capabilities"]
    assert caps["quote.snapshot"]["primary_reader_acquisition"] == receipt
    assert caps["technical.indicators"] == {"attempted": False, "remaining_fill_action": "fill_1"}
    trace = execution["query_plan"]["read_execution"]
    assert trace["nodes"][0]["node"] == "technical_evidence"
    assert trace["before_fill"]["nodes"][0]["node"] == "current_bars"

    # Even an explicitly undersized response must identify accepted side effects.
    from app.ai.decision_envelope_v4 import _apply_response_budget_error
    envelope["continuation"] = {"fill_plan": {"jobs": [{"job_id": 71, "status": "running"}]}}
    _apply_response_budget_error(envelope, projection={}, minimum_required_bytes=20000, max_bytes=4096)
    receipts = envelope["execution"]["refresh_receipts"]
    assert receipts["jobs"] == [{"job_id": 71, "status": "running"}]
    assert receipts["provider_acquisitions"]["quote.snapshot"]["persistence"]["raw_result_ids"] == [42]


def test_historical_session_bounds_quote_and_chips(db, dependencies):
    dependencies.read_taiwan_quote_evidence.return_value = {"trade_date": "2026-09-29", "last_price": 100}
    result = read(db, dependencies, ["quote.snapshot", "chips.institutional", "chips.margin"],
                  requested_session_date="2026-09-24")
    kwargs = dependencies.read_taiwan_quote_evidence.call_args.kwargs
    assert kwargs["requested_at"].date() == date(2026, 9, 24)
    assert dependencies.market_service.get_latest_stock_institutional_trade.call_args.kwargs["to_date"] == date(2026, 9, 24)
    assert dependencies.market_service.get_latest_stock_margin_trade.call_args.kwargs["to_date"] == date(2026, 9, 24)
    assert result["data"]["compact"]["quote"]["latest_price"] is None
