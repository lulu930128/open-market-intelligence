from __future__ import annotations

import unittest
import pytest

from types import SimpleNamespace

from app.ai import ask as ai_ask
from app.ai import ask_finalizer
from app.ai import ask_policy, ask_response_support, scope_resolution
from app.ai.schemas import AiAskRequest


class AiAskRefactorModuleTests(unittest.TestCase):
    def test_scope_resolution_resolves_explicit_futures_target(self) -> None:
        payload = AiAskRequest(
            question="台指期現在怎麼看？",
            target={"type": "tw_futures", "id": "txf"},
        )

        resolution = scope_resolution._resolve_scope(db=None, payload=payload)

        self.assertEqual(resolution.selected_scope_type, "tw_futures")
        self.assertEqual(resolution.selected_scope_id, "TXF")
        self.assertEqual(
            scope_resolution._resolution_target(resolution),
            {"type": "tw_futures", "id": "TXF", "label": None, "market": "TW"},
        )

    def test_scope_resolution_resolves_explicit_jp_targets(self) -> None:
        stock_payload = AiAskRequest(
            question="Toyota Japan context",
            target={"type": "jp_stock", "id": "7203", "label": "Toyota"},
        )
        index_payload = AiAskRequest(
            question="Nikkei context",
            target={"type": "jp_index", "id": "^N225", "label": "Nikkei 225"},
        )

        stock_resolution = scope_resolution._resolve_scope(db=None, payload=stock_payload)
        index_resolution = scope_resolution._resolve_scope(db=None, payload=index_payload)

        self.assertEqual(stock_resolution.selected_scope_type, "jp_stock")
        self.assertEqual(stock_resolution.selected_scope_id, "7203.T")
        self.assertEqual(
            scope_resolution._resolution_target(stock_resolution),
            {"type": "jp_stock", "id": "7203.T", "label": "Toyota", "market": "JP"},
        )
        self.assertEqual(index_resolution.selected_scope_type, "jp_index")
        self.assertEqual(index_resolution.selected_scope_id, "^N225")
        self.assertEqual(
            scope_resolution._resolution_target(index_resolution),
            {"type": "jp_index", "id": "^N225", "label": "Nikkei 225", "market": "JP"},
        )

    def test_scope_resolution_does_not_treat_jp_year_as_symbol(self) -> None:
        payload = AiAskRequest(question="Japan 2026 market outlook")

        resolution = scope_resolution._resolve_scope(db=None, payload=payload)

        self.assertNotEqual(resolution.selected_scope_type, "jp_stock")
        self.assertNotEqual(resolution.selected_scope_id, "2026.T")

    def test_policy_validation_and_trust_gating(self) -> None:
        payload = AiAskRequest(
            question="2330 目前可以買嗎？",
            target={"type": "tw_stock", "id": "2330"},
            allow_llm=True,
            allow_write=True,
            allow_external_fetch=True,
        )

        ask_policy._validate_request(payload)
        policy = ask_policy._policy(
            payload,
            ask_policy.AiAskServerPolicy(
                can_call_llm=True,
                can_write=False,
                can_external_fetch=True,
                trust_source="server",
            ),
        )

        self.assertTrue(policy["can_call_llm"])
        self.assertFalse(policy["can_write"])
        self.assertFalse(policy["can_generate_report"])
        self.assertTrue(policy["can_external_fetch"])

        with self.assertRaisesRegex(ValueError, "target.type"):
            ask_policy._validate_request(
                AiAskRequest(question="test", target={"type": "unsupported"})
            )

    def test_policy_keeps_jp_analysis_data_context_only(self) -> None:
        warnings: list[str] = []

        mode = ask_policy._effective_mode(
            "analysis",
            "jp_stock",
            {"can_generate_analysis": True, "can_generate_report": False},
            warnings,
        )

        self.assertEqual(mode, "data_only")
        self.assertIn("no dedicated AI analysis/report path", warnings[0])

    def test_clarification_response_contract_uses_evidence_passport(self) -> None:
        payload = AiAskRequest(question="這檔現在怎麼看？")
        resolution = scope_resolution._clarify_scope(
            "stock",
            payload.question,
            "Question looks like a stock request but no target was resolved.",
        )

        response = ask_response_support._clarification_response(
            payload=payload,
            resolution=resolution,
            requested_mode="brief",
            policy={"can_generate_report": False},
        )

        self.assertEqual(response["contract_version"], "omi.ai.ask.v2")
        self.assertEqual(response["action"], "omi.ask.clarify")
        self.assertTrue(response["clarification"]["required"])
        self.assertEqual(response["next_actions"][0]["type"], "ask_clarification")
        self.assertIn("target_scope", response["evidence_passport"]["missing"])

    def test_ask_keeps_compatibility_aliases(self) -> None:
        self.assertIs(ai_ask._resolve_scope, scope_resolution._resolve_scope)
        self.assertIs(ai_ask._validate_request, ask_policy._validate_request)
        self.assertIs(ai_ask._report_level, ask_response_support._report_level)

    def test_finalizer_builds_response_and_progress_contract(self) -> None:
        events: list[dict[str, object]] = []
        progress = SimpleNamespace(
            evidence_passport=lambda passport: events.append(
                {"stage": "evidence_passport", "trust_level": passport.get("trust_level")}
            ),
            answer_ready=lambda **kwargs: events.append({"stage": "answer_ready", **kwargs}),
        )
        payload = AiAskRequest(
            question="2330 現在可以買嗎？",
            target={"type": "tw_stock", "id": "2330"},
        )
        resolution = scope_resolution.ScopeResolution(
            selected_scope_type="stock",
            selected_scope_id="2330",
            display_name="台積電",
            confidence="high",
            source="test",
        )
        assembled = SimpleNamespace(
            analysis_digest={
                "selected_score": 3,
                "source": "test",
                "price_level_validation": {
                    "status": "unavailable",
                    "decision_ready": False,
                },
            },
            result_source_refs=[{"type": "table", "name": "market_daily_price"}],
            combined_missing=[],
            combined_warnings=[],
            answer_ready=True,
            clarification={"required": False},
            next_actions=[],
            response_analysis={
                "human_answer": {"text": "結論：觀察。"},
                "price_level_validation": {
                    "status": "unavailable",
                    "decision_ready": False,
                },
            },
            reasoning_steps=[{"stage": "decision_synthesis", "message": "已組合回答。"}],
        )

        response = ask_finalizer.finalize_ask_response(
            payload=payload,
            resolution=resolution,
            requested_mode="auto",
            effective_mode="brief",
            action="omi.generate_stock_brief",
            result={"kind": "stock_context", "as_of": "2026-06-12"},
            response_target={"type": "tw_stock", "id": "2330", "label": "台積電"},
            assembled=assembled,
            policy={"can_call_llm": False},
            tool_plan={},
            tool_runs=[],
            freshness_result={"is_current": True, "missing": [], "warnings": []},
            progress=progress,
        )

        self.assertEqual(response["contract_version"], "omi.ai.ask.v2")
        self.assertTrue(response["answer_ready"])
        self.assertEqual(response["report_level"], "brief")
        self.assertEqual(response["target"]["id"], "2330")
        self.assertEqual(
            response["analysis"]["price_level_validation"]["status"],
            "unavailable",
        )
        self.assertIn("evidence_passport", response)
        self.assertEqual(events[0]["stage"], "evidence_passport")
        self.assertEqual(events[1]["stage"], "answer_ready")


@pytest.mark.parametrize("policy,fallback,count,status", [
    ("prefer_live", True, 2, "completed"),
    ("prefer_live", True, 0, "background_in_progress"),
    ("prefer_live", False, 2, "background_in_progress"),
    ("require_live", True, 2, "background_in_progress"),
])
@pytest.mark.parametrize("tool", ["tw.refresh_intraday_bars", "tw.refresh_daily_price"])
def test_tw_partial_answer_does_not_wait_for_background_repair(policy, fallback, count, status, tool):
    assembled = SimpleNamespace(
        analysis_digest={}, result_source_refs=[{"type": "table", "name": "market_intraday_bar"}],
        combined_missing=["intraday_missing_minutes"], combined_warnings=["partial evidence"],
        answer_ready=True, clarification={"required": False}, next_actions=[],
        response_analysis={}, reasoning_steps=[],
    )
    job = {"job_id": 123, "status": "running", "poll_url": "/api/ai/refresh-status/123"}
    run = {"tool": tool, "status": "background_running",
           "request_status": "background_in_progress", "operation_status": "pending", "job": job}
    result = {"kind": "stock_context", "data": {"compact": {"intraday_bars": {
        "enabled": True, "series": {"1m": {"interval": "1m", "points": [{"close": 100}] * count,
        "returned_point_count": count, "is_partial": True, "freshness_status": "partial",
        "current_session_coverage": {"status": "partial_prefix", "repair_recommended": True}}},
    }}}}
    freshness = {"is_current": False, "missing": [], "warnings": []}
    if tool == "tw.refresh_daily_price":
        freshness["daily_quantity_gap"] = {"from_date": "2024-05-01", "to_date": "2024-05-31"}
        result["data"] = {"compact": {"technical_indicators": {"timeframes": {"weekly": {
            "completed": {"time": "2024-05-06", "close": 100} if count else None}}}}}
    response = ask_finalizer.finalize_ask_response(
        payload=AiAskRequest(question="2330 intraday", target={"type": "tw_stock", "id": "2330"},
                             realtime_policy=policy, refresh_policy={"fallback_to_cached": fallback}),
        resolution=scope_resolution.ScopeResolution(selected_scope_type="stock", selected_scope_id="2330",
            display_name="TSMC", confidence="high", source="test"),
        requested_mode="data_only", effective_mode="data_only", action="omi.ask",
        result=result, response_target={"type": "tw_stock", "id": "2330"}, assembled=assembled,
        policy={}, tool_plan={}, tool_runs=[run], freshness_result=freshness,
        progress=SimpleNamespace(evidence_passport=lambda _: None, answer_ready=lambda **_: None),
    )
    assert response["request_status"] == status
    assert run["operation_status"] == "pending"
    assert run["job"] == job
    if tool == "tw.refresh_intraday_bars":
        assert result["data"]["compact"]["intraday_bars"]["series"]["1m"]["is_partial"]
    if status == "completed":
        assert response["fallback_used"]
        assert response["cached_data_returned"]


if __name__ == "__main__":
    unittest.main()
