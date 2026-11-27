from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.exc import OperationalError

from app.ai import agentic_execution, ask_tool_stage, query_plan
from app.ai.decision_envelope_v4 import _resolve_requested_tw_close
from app.ai.market_date_request import requested_tw_close_date, requested_tw_session_date
from app.ai.schemas import AiAskV4Request


@pytest.mark.parametrize("day,official,final_only,role,volume", [
    ("2026-11-18", True, False, "official_daily", 12802730),
    ("2026-11-18", False, False, "regular_research", 12719000),
    ("2026-11-18", False, True, "unavailable", None),
    ("2026-11-17", True, False, "unavailable", None),
])
def test_close_role_uses_only_qualified_same_day(day, official, final_only, role, volume):
    point = {"time": day, "close": 81.5, "volume": 12802730 if official else 12719000,
             "trading_scope": "official_daily" if official else "regular_session",
             "release_status": "released" if official else "regular_research", "official_final": official}
    data = {"daily.ohlcv": {"points": [point], "research_usable": True},
            "quote.session_close": {"trade_date": day, "available": False, "price": None}}
    selection = {"close_trade_date": "2026-11-18", "official_close_required": final_only,
                 "required": list(data), "optional": []}
    fact = _resolve_requested_tw_close(data, selection, [])
    assert fact["role"] == role
    assert fact.get("volume_shares") == volume
    assert selection["required"] == ["daily.ohlcv"]


def test_weekend_today_and_explicit_selection():
    weekend = datetime(2026, 11, 21, 12, tzinfo=ZoneInfo("Asia/Taipei"))
    assert requested_tw_close_date("今天收盤", now=weekend).isoformat() == "2026-11-21"
    request = AiAskV4Request(question="3702 今天收盤", selection={"required": ["quote.session_close"]})
    plan = query_plan.build_query_plan(payload=request, scope_type="stock", target_market="TW",
                                       question_intent="quote", effective_mode="data_only")
    assert "close_trade_date" not in plan.selection
    assert "daily.ohlcv" not in plan.selection["required"]


def test_explicit_daily_close_cannot_be_satisfied_by_session_or_yesterday():
    request = AiAskV4Request(question="3702 2026-11-18 收盤", selection={"required": ["daily.ohlcv"]})
    plan = query_plan.build_query_plan(payload=request, scope_type="stock", target_market="TW",
                                       question_intent="quote", effective_mode="data_only")
    assert plan.selection["close_trade_date"] == "2026-11-18"
    data = {"daily.ohlcv": {"points": [{"time": "2026-11-17", "close": 81.5}]},
            "quote.session_close": {"trade_date": "2026-11-18", "price": 82.0,
                                    "facts_usable": True, "available": True}}
    fact = _resolve_requested_tw_close(data, plan.selection, [])
    assert fact["role"] == "unavailable"
    assert "daily.ohlcv" not in data
    assert "daily.ohlcv" in plan.selection["required"]


@pytest.mark.parametrize("policy,allowed,requested,expected", [
    ("prefer_live", True, True, 1), ("cache_only", True, True, 0),
    ("prefer_live", False, True, 0), ("prefer_live", True, False, 0),
])
def test_data_only_explicit_daily_command(policy, allowed, requested, expected):
    run = Mock(return_value={"tool_plan": {}, "tool_runs": []})
    payload = AiAskV4Request(question="3702 今天收盤", allow_external_fetch=allowed,
                             market_data_params={"trade_date": "2026-11-20"})
    ask_tool_stage.execute_tool_stages(
        scope_type="stock", payload=payload, resolution=None, policy={"can_external_fetch": allowed},
        query_plan={"reader_profile": "capability_graph", "external_refresh_allowed": False,
                    "selected_capabilities": ["daily.ohlcv"], "realtime_policy": policy},
        freshness_result={"refresh_recommended": True, "missing": ["market_daily_price"]},
        progress=SimpleNamespace(run_tool_session=lambda **kw: kw["operation"]()), progress_callback=None,
        resolution_target=lambda _: {}, require_scope_id=lambda *_: "3702", require_group_id=Mock(),
        refresh_before_answer_enabled=lambda _: requested, run_tw_stock_tool_session=run,
        run_tw_watchlist_tool_session=Mock(), run_us_stock_tool_session=Mock(),
    )
    assert run.call_count == expected
    if expected:
        assert run.call_args.kwargs["requested_capabilities"] == ("daily.ohlcv",)
        assert run.call_args.kwargs["trade_date"] == "2026-11-20"


def test_priority_insert_busy_returns_no_provider_dispatch(monkeypatch):
    db = Mock()
    monkeypatch.setattr(agentic_execution.settings, "enable_market_refresh_priority", True)
    monkeypatch.setattr(agentic_execution, "request_market_refresh_priority",
                        Mock(side_effect=OperationalError("insert", {}, Exception("database is locked"))))
    dispatch = Mock()
    monkeypatch.setattr(agentic_execution, "_execute_tool_with_deadline", dispatch)
    runs, _ = agentic_execution.execute_tool_plan(
        db=db, plan={"tool_plan": [{"tool": "tw.refresh_daily_price", "args": {"stock_id": "3702"}}]},
        budget={"max_calls": 1, "max_external_fetches": 1, "max_total_seconds": 10}, can_external_fetch=True,
    )
    assert runs[0]["operation_status"] == "blocked"
    assert runs[0]["error"] == "LOCAL_WRITER_BUSY_BEFORE_PROVIDER_DISPATCH"
    db.rollback.assert_called_once()
    dispatch.assert_not_called()


def test_current_and_calendar_requests_do_not_require_finalized_daily():
    monday = datetime(2026, 11, 23, 9, 10, tzinfo=ZoneInfo("Asia/Taipei"))
    assert requested_tw_session_date("昨天的指數", now=monday).isoformat() == "2026-11-22"
    assert requested_tw_session_date("上一個交易日的指數", now=monday).isoformat() == "2026-11-20"
    request = AiAskV4Request(question="2026-11-24 盤中指數", selection={"include": ["market.indices"]})
    plan = query_plan.build_query_plan(payload=request, scope_type="market", target_market="TW",
                                       question_intent="market", effective_mode="data_only")
    assert plan.selection["requested_session_date"] == "2026-11-24"
    assert "close_trade_date" not in plan.selection
