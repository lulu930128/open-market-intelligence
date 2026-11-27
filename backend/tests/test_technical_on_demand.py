"""Numerical, selection and pagination contracts for the canonical owners."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.market import technical_evidence as evidence, indicator_service
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.technical_read_contract import TechnicalReadError, json_bytes
from app.market.tw_technical_service import TaiwanTechnicalService
from app.market.tw_bar_service import taiwan_bar_read_scope
from app.market.tw_workspace_research import project_technical_snapshot
from test_tw_technical_service import _series
from test_tw_capability_read_execution import db, dependencies  # noqa: F401 -- isolated DB/dependency fixtures


def build(scope=None, *, series=None, budget=65536):
    series = series or _series(count=90)
    bars = Mock(return_value=series)
    with (patch.object(evidence, "TaiwanBarService", return_value=SimpleNamespace(read_bars=bars)),
          patch.object(evidence, "get_technical_analysis_parameters", return_value=get_technical_analysis_parameters(persisted_settings={})),
          patch.object(evidence, "_benchmark_points", side_effect=AssertionError("unrequested benchmark")),
          patch.object(evidence, "build_tw_sector_benchmark", side_effect=AssertionError("unrequested sector"))):
        result = evidence.build_tw_stock_technical_evidence(db=object(), stock_id="2330",
            requested_capabilities={"technical.indicators"}, technical_scope=scope,
            max_response_bytes=budget)
    return result["indicators"], bars


def test_daily_atr_adx_obv_skips_other_periods_methods_and_structures():
    with (patch.object(evidence, "_pvo", side_effect=AssertionError("PVO")),
          patch.object(evidence, "_macd_sma_seed", side_effect=AssertionError("MACD")),
          patch.object(indicator_service, "_mfi_series", side_effect=AssertionError("MFI")),
          patch.object(indicator_service, "_bollinger_series", side_effect=AssertionError("Bollinger"))):
        result, bars = build({"intervals": ["1d"], "indicators": ["atr_dmi_adx", "obv"], "include_partial": False})
    assert [call.kwargs["interval"] for call in bars.call_args_list] == ["1d"]
    assert set(result["methods"]) == {"atr_dmi_adx", "obv"}
    assert set(result["timeframes"]) == {"daily"}
    assert result["read_scope"]["calculation_ranges"]["1d"]["calculation_bar_count"] == 90
    assert result["timeframes"]["daily"]["completed"]["atr"]


def test_series_pages_preserve_full_seed_and_snapshot_values():
    scope = {"intervals": ["1d"], "indicators": ["rsi", "ema_macd", "obv"],
             "include_partial": False, "view": "series", "page_size": 7}
    result, _ = build(scope)
    values = result["read_page"]["items"]
    revision = result["read_page"]["revision"]
    cursor = result["read_page"]["next_cursor"]
    while cursor:
        page, bars = build({"cursor": cursor})
        assert bars.call_count == 1
        assert page["read_page"]["revision"] == revision
        values += page["read_page"]["items"]
        cursor = page["read_page"]["next_cursor"]
    assert len(values) == 90
    assert len({row["point"]["time"] for row in values}) == 90
    assert values[-1]["point"]["rsi"] == result["timeframes"]["daily"]["completed"]["rsi"]
    assert values[-1]["point"]["macd"] == result["timeframes"]["daily"]["completed"]["macd"]
    canonical = TaiwanTechnicalService().calculate(_series(count=90), parameters=get_technical_analysis_parameters(persisted_settings={}))
    assert [row["point"]["rsi"] for row in values] == [point["rsi"] for point in canonical.points]


def test_revision_conflict_and_changed_scope_are_typed():
    first, _ = build({"intervals": ["1d"], "view": "series", "page_size": 2, "include_partial": False})
    cursor = first["read_page"]["next_cursor"]
    changed = _series(count=91)
    with pytest.raises(TechnicalReadError, match="TECHNICAL_VERSION_CONFLICT"):
        build({"cursor": cursor}, series=changed)
    with pytest.raises(TechnicalReadError, match="TECHNICAL_CURSOR_INVALID"):
        build({"cursor": cursor, "indicators": ["obv"]})
    with pytest.raises(TechnicalReadError, match="TECHNICAL_VERSION_CONFLICT"):
        build({"intervals": ["1d"], "include_partial": False,
               "view": "detail", "expected_read_revision": "0" * 64})


def test_detail_is_bounded_and_losslessly_preserves_zero_null_and_unicode():
    from app.market.technical_read_contract import TechnicalReadScope, detail_records, page_records, resolve_scope
    original = {"zero": 0, "negative": -10, "unknown": None, "text": "\u53f0\u80a1\"\\\n" * 30,
                "empty": [], "slash/~key": {"0": "dictionary key"}, "nested": [{"state": "partial"}] * 60}
    records = detail_records(original, path="/quality")
    scope = TechnicalReadScope(view="detail", intervals=["1d"], page_size=9)
    cutoff = datetime.now(timezone.utc)
    state = None
    merged = []
    while True:
        page = page_records(records, scope=scope, instrument_id="2330", cutoff=cutoff,
                            revision="a" * 64, state=state, max_bytes=3000)
        assert len(json_bytes(page)) <= 3000
        merged.extend(page["items"])
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        _, _, state = resolve_scope({"cursor": page["next_cursor"]}, instrument_id="2330", now=cutoff)
    assert merged == records
    assert any(row["path"] == "/quality/slash~1~0key/0" for row in records)
    with pytest.raises(TechnicalReadError, match="RESPONSE_BUDGET_TOO_SMALL"):
        page_records(records, scope=scope, instrument_id="2330", cutoff=cutoff,
                     revision="a" * 64, state=None, max_bytes=10)


def test_matching_calculation_reused_but_mutable_output_isolated():
    bars = _series(count=90)
    service = TaiwanTechnicalService()
    parameters = get_technical_analysis_parameters(persisted_settings={})
    with taiwan_bar_read_scope(), patch("app.market.tw_technical_service.calculate_canonical_indicator_points",
            wraps=evidence.calculate_canonical_indicator_points) as calculate:
        first = service.calculate(bars, parameters=parameters)
        first.input_quality["reason_codes"].append("injected")
        second = service.calculate(bars, parameters=parameters)
        assert calculate.call_count == 1
        assert "injected" not in second.input_quality["reason_codes"]
        assert service.calculate(bars, parameters=parameters, response_limit=3).response_point_count == 3
        assert calculate.call_count == 1  # Display limits do not change the calculation.
        assert service.calculate(bars, parameters=parameters, expected_series_revision=bars.identity.series_revision,
                                 response_limit=5).response_point_count == 5
        assert calculate.call_count == 1
        service.calculate(bars, parameters=parameters, method_ids=frozenset({"obv"}))
        assert calculate.call_count == 2


def test_large_factor_audit_summary_does_not_change_qualification_or_period_values():
    from test_ai_technical_quality_projection import technical_payload
    value = technical_payload(31)
    factors = [{"event_id": str(index), "factor": "0.991", "lineage": {"receipt": "x" * 1000}} for index in range(200)]
    for node in [value, *value["timeframes"].values()]:
        node["corporate_action"]["analysis_basis"] = {"status": "partial", "event_factors": factors,
            "unresolved": [{"reason": "UNKNOWN_TERMS"}], "revision": "b" * 64}
    result = project_technical_snapshot(value)
    assert len(json_bytes(result)) < 65536
    for name, row in result["timeframes"].items():
        assert row["completed"] == value["timeframes"][name]["completed"]
        assert row["decision_usable"] is False
        audit = result["shared_evidence"][row["corporate_action"]["analysis_basis"]["shared_ref"]]
        assert audit["event_factors_summary"]["count"] == 200
        assert audit["unresolved"] == [{"reason": "UNKNOWN_TERMS"}]


def test_public_version_conflict_remains_a_typed_rejection():
    from test_ai_implemented_feature_contracts import response_for, public
    response = response_for(["technical.indicators"])
    response["result"]["data"]["compact"]["technical_indicators"] = {
        "status": "unavailable", "decision_usable": False,
        "read_error": {"code": "TECHNICAL_VERSION_CONFLICT", "stage": "technical_read", "retryable": False},
    }
    result = public(response)
    assert result["request_status"] == "rejected"
    assert result["ok"] is False
    assert result["error"]["code"] == "TECHNICAL_VERSION_CONFLICT"


@pytest.mark.parametrize("bad", [{"intervals": []}, {"indicators": ["unknown"]}, {"intervals": ["1d", "1d"]},
                                  {"calculation_from": "2026-11-10T00:00:00"}, {"sections": ["methods", "methods"]}])
def test_invalid_typed_scopes_rejected_before_any_read(bad):
    from app.ai.capability_contract import normalize_selection
    with pytest.raises(ValueError):
        normalize_selection(selection={"include": ["technical.indicators"], "parameters": {"technical.indicators": bad}},
            output="evidence_only", realtime_policy="cache_only", payload_level="summary", scope_type="stock",
            target_market="TW", question_intent="analysis")


def test_empty_scoped_series_has_a_parseable_terminal_page():
    series = _series(count=1).model_copy(update={"bars": (), "bar_states": ()})
    result, _ = build({"intervals": ["1d"], "view": "series", "include_partial": False}, series=series)
    assert result["read_page"]["items"] == []
    assert result["read_page"]["total_count"] == 0
    assert result["read_page"]["has_more"] is False
    assert result["read_page"]["next_cursor"] is None
    assert result["timeframes"]["daily"]["completed"] is None
    assert result["decision_usable"] is False


def test_selected_volume_method_missing_input_cannot_be_decision_usable():
    bars = _series(count=90)
    bars = bars.model_copy(update={"bars": tuple(row.model_copy(update={"volume": None}) for row in bars.bars)})
    technical = TaiwanTechnicalService().calculate(bars, parameters=get_technical_analysis_parameters(persisted_settings={}),
        method_ids=frozenset({"obv"}))
    assert technical.points[-1]["obv"] is None
    assert technical.decision_usable is False
    assert technical.input_quality["unavailable_methods"] == ["obv"]


def test_workspace_technical_http_bypasses_full_report_and_preserves_numeric_summary():
    import asyncio
    import json
    from unittest.mock import MagicMock
    from fastapi import FastAPI
    from app.db.session import get_db
    from app.routers.tw_market_dashboard import router
    from test_tw_workspace_gates import request
    indicators, _ = build({"intervals": ["1d"], "indicators": ["atr_dmi_adx", "obv"], "include_partial": False})
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(market="TWSE")
    app = FastAPI()
    app.include_router(router, prefix="/workspace")
    app.dependency_overrides[get_db] = lambda: db
    with (patch("app.market.tw_market_dashboard.build_stock_technical_report", side_effect=AssertionError("full report")),
          patch.object(evidence, "build_tw_stock_technical_evidence", return_value={"indicators": indicators}),
          patch("app.market.tw_corporate_events.get_taiwan_stock_event_history", return_value={})):
        status, body = asyncio.run(request(app, "/workspace/stocks/2330/research?timeframe=daily&projection=technical&indicators=atr_dmi_adx,obv"))
        assert status == 200, body
        result = json.loads(body)
        assert result["version"] == "omi.tw_stock_research.technical.v2"
        assert result["technical_summary"]["atr"] == indicators["timeframes"]["daily"]["completed"]["atr"]
        assert result["technical_summary"]["obv"] == indicators["timeframes"]["daily"]["completed"]["obv"]
        assert len(body) <= 65536


def test_historical_cutoff_and_anchor_are_carried_by_the_cursor():
    from datetime import date
    bars = _series(count=90)
    reader = Mock(return_value=bars)
    with patch.object(evidence, "TaiwanBarService", return_value=SimpleNamespace(read_bars=reader)):
        first = evidence.build_tw_stock_technical_evidence(db=object(), stock_id="2330", to_date=date(2026, 8, 21),
            requested_capabilities={"technical.indicators"}, technical_scope={"intervals": ["1d"],
                "indicators": ["obv"], "include_partial": False, "view": "series", "page_size": 2})
        initial = reader.call_args.kwargs
        reader.reset_mock()
        evidence.build_tw_stock_technical_evidence(db=object(), stock_id="2330",
            requested_capabilities={"technical.indicators"}, technical_scope={"cursor": first["indicators"]["read_page"]["next_cursor"]})
        subsequent = reader.call_args.kwargs
        for key in ("to_time", "analysis_anchor", "limit", "requested_at"):
            assert initial[key] == subsequent[key]


def test_snapshot_descriptor_reads_actual_owner_detail_and_all_pages():
    snapshot, _ = build({"intervals": ["1d"], "indicators": ["obv"], "include_partial": False})
    detail, _ = build({**snapshot["detail_read"]["parameters"], "page_size": 13})
    assert detail["read_page"]["revision"] == snapshot["read_scope"]["revision"]
    all_rows = list(detail["read_page"]["items"])
    cursor = detail["read_page"]["next_cursor"]
    while cursor:
        detail, reader = build({"cursor": cursor})
        assert reader.call_count == 1
        all_rows += detail["read_page"]["items"]
        cursor = detail["read_page"]["next_cursor"]
    assert len(all_rows) == detail["read_page"]["total_count"]
    assert len({row["path"] for row in all_rows}) == len(all_rows)
    assert any(row["path"].endswith("/input_quality/decision_usable") for row in all_rows)


def test_structure_weekly_dependency_detail_descriptor_is_readable():
    base = _series(count=90)
    def read(**kwargs):
        return base.model_copy(update={"requested_interval": kwargs["interval"]})
    with (patch.object(evidence, "TaiwanBarService", return_value=SimpleNamespace(read_bars=read)),
          patch.object(evidence, "_benchmark_points", return_value=[]),
          patch.object(evidence, "build_tw_sector_benchmark", return_value={}),
          patch.object(evidence, "get_technical_analysis_parameters", return_value=get_technical_analysis_parameters(persisted_settings={}))):
        result = evidence.build_tw_stock_technical_evidence(db=object(), stock_id="2330",
            requested_capabilities={"technical.structure"}, technical_scope={"intervals": ["1w"], "include_partial": False})
        assert result["indicators"]["read_scope"]["dependency_intervals"] == ["1d"]
        assert set(result["indicators"]["timeframes"]) == {"weekly"}
        detail = evidence.build_tw_stock_technical_evidence(db=object(), stock_id="2330",
            requested_capabilities={"technical.indicators"}, technical_scope=result["indicators"]["detail_read"]["parameters"])
        assert detail["indicators"]["read_page"]["revision"] == result["indicators"]["read_scope"]["revision"]


@pytest.mark.parametrize("price_view", ["analysis", "raw"])
@pytest.mark.parametrize("anchor", [None, "2026-08-20"])
def test_current_partial_read_keeps_the_completed_price_view_and_anchor(price_view, anchor):
    from datetime import date
    scope = {"intervals": ["1d"], "indicators": ["obv"], "include_partial": True,
             "price_view": price_view, **({"analysis_anchor": anchor} if anchor else {})}
    _, reader = build(scope)
    from app.market.trading_calendar import taiwan_presentation_session
    completed = reader.call_args_list[0].kwargs
    presentation = taiwan_presentation_session(completed["requested_at"])["trade_date"]
    expected_anchor = date.fromisoformat(anchor) if anchor else presentation if price_view == "analysis" else None
    assert completed["analysis_anchor"] == expected_anchor
    if price_view == "analysis" and expected_anchor < presentation:
        assert reader.call_count == 1 and not completed["include_partial"]
        return
    assert reader.call_count == 2
    completed, forming = (call.kwargs for call in reader.call_args_list)
    assert completed["include_partial"] is False and forming["include_partial"] is True
    assert completed["price_view"] == forming["price_view"] == price_view
    assert forming["analysis_anchor"] == expected_anchor
    assert completed["requested_at"] == forming["requested_at"]
    assert forming["from_time"].date() == presentation
    assert forming["limit"] == 1 < completed["limit"]


def test_intraday_scope_defaults_to_raw_and_rejects_explicit_analysis_before_io():
    from app.market.technical_read_contract import TechnicalReadScope, technical_read_parameter_schema
    assert TechnicalReadScope(intervals=["5m"]).price_view == "raw"
    assert TechnicalReadScope(intervals=["1d", "5m"]).price_view == "raw"
    assert TechnicalReadScope().price_view == "analysis"
    assert "default" not in technical_read_parameter_schema()["properties"]["price_view"]
    result, reader = build({"intervals": ["5m"], "indicators": ["atr_dmi_adx"], "include_partial": False})
    assert reader.call_args.kwargs["price_view"] == "raw"
    assert set(result["timeframes"]) == {"5m"}
    with patch.object(evidence, "TaiwanBarService", side_effect=AssertionError("invalid scope must fail before IO")):
        with pytest.raises(ValueError, match="Analysis price view requires daily-based bars"):
            evidence.build_tw_stock_technical_evidence(db=object(), stock_id="2330",
                requested_capabilities={"technical.indicators"},
                technical_scope={"intervals": ["5m"], "price_view": "analysis"})


def test_intraday_partial_snapshot_uses_canonical_finalization_and_timestamp():
    from datetime import timedelta
    from app.market.tw_bar_contracts import TaiwanDerivedBucketCoverage, TaiwanSessionResolutionManifest
    from test_tw_technical_service import _series_with_current_partial
    original = _series_with_current_partial()
    start = datetime(2026, 9, 16, 9, tzinfo=original.bars[0].start_at.tzinfo)
    points = tuple(bar.model_copy(update={"interval": "5m", "start_at": start + timedelta(minutes=i * 5),
                   "end_at": start + timedelta(minutes=(i + 1) * 5)}) for i, bar in enumerate(original.bars[-30:]))
    states = tuple(state.model_copy(update={"start_at": points[i].start_at, "source_interval": "1m", "missing_evidence_count": 0})
                   for i, state in enumerate(original.bar_states[-30:]))
    coverage = tuple(TaiwanDerivedBucketCoverage(bucket_start=bar.start_at, bucket_end=bar.end_at, status="complete",
        component_count=3 if i == 29 else 5, expected_component_count=3 if i == 29 else 5,
        observed_trade_count=3 if i == 29 else 5, verified_no_trade_count=0, missing_evidence_count=0,
        not_applicable_count=0) for i, bar in enumerate(points))
    manifest = TaiwanSessionResolutionManifest(trade_date=start.date(), resolution_mode="compose_by_timestamp",
        current_session=True, market_semantics_usable=True, coverage_status="partial")
    bars = original.model_copy(update={"requested_interval": "5m", "base_interval": "1m", "derived": True,
        "bars": points, "bar_states": states, "bucket_coverage": coverage, "session_resolution": (manifest,),
        "history": original.history.model_copy(update={"requested_to": points[-1].start_at + timedelta(minutes=3)})})
    result, reader = build({"intervals": ["5m"], "indicators": ["atr_dmi_adx", "obv"],
                            "include_partial": True}, series=bars)
    canonical = TaiwanTechnicalService().calculate(bars, parameters=get_technical_analysis_parameters(persisted_settings={}),
        method_ids=frozenset({"atr_dmi_adx", "obv"}))
    assert reader.call_count == 1 and reader.call_args.kwargs["include_partial"] is True
    snapshot = result["timeframes"]["5m"]
    assert snapshot["timeframe"] == "5m"
    assert snapshot["completed"]["time"] == canonical.points[-1]["time"]
    assert snapshot["completed"]["atr"] == canonical.points[-1]["atr"]
    assert snapshot["current_partial"]["time"] == canonical.current_partial.point["time"]
    assert snapshot["current_partial"]["atr"] == canonical.current_partial.point["atr"]
    assert snapshot["current_partial"]["obv"] is None
    assert snapshot["current_partial"]["decision_usable"] is False
    assert snapshot["current_partial"]["source_capability"] == "intraday.bars"
    assert snapshot["completed_bars"] == canonical.decision_bar_count
    assert result["source_capability"] == "intraday.bars"

    # A fresh base minute can follow an unqualified aggregate. A missing
    # elapsed bucket must limit that aggregate even if the 1m tail is complete.
    base_coverage = SimpleNamespace(trade_date=start.date(), repair_recommended=True,
                                    missing_ranges=(), snapshot_revision=original.identity.series_revision)
    complete = bars.model_copy(update={"bars": points[:-1], "bar_states": states[:-1],
        "bucket_coverage": coverage[:-1], "current_session_coverage": base_coverage})
    missing = coverage[-1].model_copy(update={"missing_evidence_count": 1, "status": type(coverage[-1].status).PARTIAL})
    with patch.object(evidence, "taiwan_presentation_session", return_value={"trade_date": start.date()}):
        for series, expected in [(complete, True), (complete.model_copy(
                update={"bucket_coverage": (*coverage[:-1], missing)}), False)]:
            info, _ = build({"intervals": ["5m"], "indicators": ["ma"], "include_partial": False}, series=series)
            assert info["timeframes"]["5m"]["freshness"]["is_current"] is expected
    assert result["lineage"]["dataset_id"] == "tw.intraday.1m"
    assert result["freshness"]["finalized_daily_date"] is None


@pytest.mark.parametrize("combined,error_capability", [(False, "technical.structure"), (False, None),
    (True, "technical.structure"), (True, "technical.indicators"), (True, None)])
def test_structure_pipeline_keeps_its_own_revision_and_typed_errors(db, dependencies, error_capability, combined):
    from app.ai import ask as ask_module
    from app.ai.market_context import taiwan_stock
    from app.ai.schemas import AiAskRequest
    from app.db.models import StockMaster
    selected = ["technical.indicators", "technical.structure"] if combined else ["technical.structure"]
    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id="2330", stock_name="Fixture", market="TWSE", instrument_type="stock"))
    db.commit()
    dependencies.stock_service.get_stock.return_value = SimpleNamespace(stock_id="2330", stock_name="Fixture", market="TWSE", instrument_type="stock")
    scopes = {cap: {"intervals": ["1w" if cap == "technical.structure" else "1d"],
                   "indicators": ["obv"], "include_partial": False,
                   **({"expected_read_revision": "0" * 64} if cap == error_capability else {})} for cap in selected}
    def owner(**kwargs):
        scope = kwargs["technical_scope"]
        if scope.get("expected_read_revision") == "0" * 64:
            raise TechnicalReadError("TECHNICAL_VERSION_CONFLICT")
        indicators, _ = build(scope)
        return {"indicators": indicators, "structure_v2": {"kind": "fixture_structure", "status": "partial", "decision_usable": False}}
    dependencies.build_tw_stock_technical_evidence.side_effect = owner
    def read_context(*args, **kwargs):
        return taiwan_stock.read_stock_context(db, "2330", dependencies=dependencies, market_data_params=kwargs["market_data_params"])
    payload = AiAskRequest(contract_version="omi.decision.v4", question="Technical fixture", target={"type": "tw_stock", "id": "2330"},
        selection={"include": selected, "parameters": scopes}, output="evidence_only", payload_level="summary",
        realtime_policy="cache_only", refresh_policy={"mode": "off", "before_answer": False},
        allow_llm=False, allow_write=False, allow_external_fetch=False)
    with patch.object(ask_module.tools, "read_stock_context", side_effect=read_context):
        response = ask_module.ask(db, payload)
    if error_capability:
        assert response["request_status"] == "rejected"
        assert response["error"]["code"] == "TECHNICAL_VERSION_CONFLICT"
        assert response["error"]["capability"] == error_capability
    else:
        assert response["request_status"] == "completed"
    data = response["evidence"]["data"]
    if error_capability != "technical.structure":
        assert "read_error" not in data["technical.structure"]
        assert data["technical.structure"]["read_scope"]["requested"]["intervals"] == ["1w"]
        assert data["technical.structure"]["detail_read"]["parameters"]["expected_read_revision"]
    if combined and error_capability != "technical.indicators":
        assert "read_error" not in data["technical.indicators"]
        assert data["technical.indicators"]["read_scope"]["requested"]["intervals"] == ["1d"]


def test_typed_read_error_keeps_the_http_request_id_in_the_bounded_envelope():
    from app.ai.ask_policy import AiAskServerPolicy, _policy
    from app.ai.schemas import AiAskRequest
    from app.routers.ai import _ai_server_policy
    from starlette.requests import Request
    from test_ai_implemented_feature_contracts import response_for, public
    request_id = "11111111-2222-4333-8444-555555555555"
    http_request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1),
                            "state": {"request_id": request_id}})
    server_policy = _ai_server_policy(http_request)
    assert server_policy.request_id == request_id
    raw = response_for(["technical.indicators"], budget=65536)
    raw["policy"] = _policy(AiAskRequest(question="Technical fixture", target={"type": "tw_stock", "id": "2330"}), server_policy)
    raw["result"]["data"]["compact"]["technical_indicators"] = {
        "read_error": {"code": "TECHNICAL_VERSION_CONFLICT", "stage": "technical_read", "retryable": False}}
    result = public(raw)
    assert result["request_status"] == "rejected"
    assert result["error"]["request_id"] == request_id
    assert result["projection"]["budget_met"]
    assert "request_id" not in _policy(AiAskRequest(question="Fixture"), AiAskServerPolicy())
