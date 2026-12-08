"""Private position projection through the public decision builder, with isolated evidence."""
from datetime import date
import json
from unittest.mock import Mock

import pytest

from app.ai import agentic_tools, ask, decision_engine, scope_resolution
from app.ai.ask_question_stage import _merge_position_context
from app.ai.schemas import AiAskRequest
from app.db.models import StockMaster, USStockMaster
from app.market_data.valuation import ValuationPriceEvidence
from app.portfolio.schemas import PortfolioHoldingCreate
from test_tw_public_quote_platform import db


def position(side="short", cost=None):
    return dict(id=1 if side == "short" else 2, market="tw", symbol="2330", side=side,
                position_type="short_selling" if side == "short" else "cash", account_ref="opaque",
                quantity=1000, quantity_unit="SHARES", currency="TWD", cost_amount=cost,
                average_cost=cost / 1000 if cost else None, source="manual",
                reconciliation_status="confirmed", observed_at="2026-12-03T11:00:00+08:00",
                revision=7, note="private-note")


def request(**kwargs):
    return AiAskRequest(contract_version="omi.decision.v4", mode="data_only",
                        output="decision_with_evidence", realtime_policy="cache_only",
                        allow_external_fetch=False, allow_llm=False, allow_write=False, **kwargs)


def test_typed_market_scope_preserves_private_rows_and_distinct_exposures(db, monkeypatch):
    rows = [position(), position("long", 90000)]
    rows[0]["reconciliation_status"] = "last_known"
    read = Mock(return_value=dict(holdings=rows, revision=7, unconfirmed_positions=[1], holding_count=2))
    monkeypatch.setattr(ask.portfolio_service, "holdings_summary", read, raising=False)
    price = Mock(return_value=ValuationPriceEvidence(
        market="TW", symbol="2330", price=80, currency="TWD", source_kind="fixture",
        as_of=date.today(), facts_usable=True, research_usable=True, resolved_status="ready"))
    monkeypatch.setattr(agentic_tools, "read_portfolio_market_valuation", price)
    payload = request(question="我的台股持倉", target={"type": "portfolio", "market": "tw"},
                      selection={"required": ["portfolio.summary", "portfolio.holdings", "portfolio.valuation"]})
    result = ask.ask(db, payload, server_policy=ask.AiAskServerPolicy(trust_source="local"))
    assert read.call_args.kwargs["market"] == "tw"
    assert price.call_count == 1
    data = result["evidence"]["data"]
    assert data["portfolio.summary"]["revision"] == 7
    assert data["portfolio.summary"]["unconfirmed_positions"] == [1]
    short, long = data["portfolio.holdings"]
    assert short["quantity_unit"] == "SHARES" and short["side"] == "short"
    assert short["unrealized_pnl"] is None and short["gross_exposure"] == 80000
    assert short["signed_exposure"] == -80000 and long["unrealized_pnl"] == -10000
    valuation = data["portfolio.valuation"]
    assert valuation["signed_exposure_by_currency"] == {"TWD": 0}
    assert valuation["gross_exposure_by_currency"] == {"TWD": 160000}
    assert not valuation["unrealized_pnl_by_currency"].get("TWD")
    text = result["answer"]["text"]
    assert "依紀錄成本估算損益" in text and "未扣費息" not in text
    assert all(token in text for token in ("2330", "融券", "成本未知", "待確認", "現股"))
    assert "private-note" not in str(result)


def test_multi_position_math_is_per_leg_with_no_scalar_cost_or_side():
    context = _merge_position_context({"position_side": "long"}, {
        "has_position_context": True, "positions": [position("long", 120000), position("short", 100000)],
        "revision": 7, "source": "portfolio_holding",
    })
    assert context["has_entry_price"] is False and context["position_side"] != "long"
    result = {"data": {"compact": {"quote": {"decision_price": {"value": 80, "decision_usable": True}}}}}
    math = decision_engine.build_position_math(position_context=context, result=result, target={"type": "tw_stock"})
    assert math["unrealized_return_pct"] is None
    assert [p["unrealized_return_pct"] for p in math["positions"]] == [-33.3333, 20]
    assert [p["unrealized_pnl"] for p in math["positions"]] == [-40000, 20000]


@pytest.mark.parametrize("question, intents, trusted", [
    ("我的2330持倉成本是多少", [], False),
    ("假設成本1500，計算停損風險", ["position_risk_decision"], True),
])
def test_untrusted_and_hypothetical_do_not_read_saved_position(db, monkeypatch, question, intents, trusted):
    lookup = Mock(return_value={})
    monkeypatch.setattr(ask.portfolio_service, "get_position_context_for_scope", lookup)
    ask.ask(db, request(question=question, intents=intents, target={"type": "tw_stock", "id": "2330"},
                        selection={"required": ["quote.snapshot"]}),
            server_policy=ask.AiAskServerPolicy(trust_source="local" if trusted else "untrusted"))
    lookup.assert_not_called()


def test_saved_unknown_cost_short_reaches_stock_answer(db, monkeypatch):
    row = position()
    context = {**row, "source": "portfolio_holding", "positions": [row], "has_position_context": True}
    monkeypatch.setattr(ask.portfolio_service, "get_position_context_for_scope", Mock(return_value=context))
    result = ask.ask(db, request(question="我的2330持倉", target={"type": "tw_stock", "id": "2330"},
                                selection={"required": ["quote.snapshot"]}),
                     server_policy=ask.AiAskServerPolicy(trust_source="local"))
    assert "融券" in result["answer"]["text"] and "成本未知" in result["answer"]["text"]
    assert "private-note" not in str(result)
    ctx = result["decision"]["context"]["position_context"]
    assert ctx["has_position_context"] and not ctx["has_entry_price"]
    assert ctx["position_side"] == "short" and ctx["revision"] == 7


def test_inferred_portfolio_keeps_taiwan_market():
    resolved = scope_resolution._resolve_scope(db=None, payload=request(question="請給我台股持倉總覽"))
    assert (resolved.selected_scope_type, resolved.selected_market) == ("portfolio", "TW")


def test_no_matching_position_does_not_infer_long_or_emit_a_hold_plan(db):
    result = ask.ask(db, request(question="我的3711持倉是否該停損？", target={"type": "tw_stock", "id": "3711"},
                                selection={"required": ["quote.snapshot"]}),
                     server_policy=ask.AiAskServerPolicy(trust_source="local_allowlist"))
    context = result["decision"]["context"]["position_context"]
    assert context["has_position_context"] is False and context["position_side"] is None
    assert "查無符合條件的研究持倉" in result["answer"]["text"]
    assert not result["decision"].get("action_plan") and not result["decision"].get("scenarios")


def test_untrusted_portfolio_is_blocked_without_inventing_empty_accounts(db, monkeypatch):
    read = Mock(side_effect=AssertionError("untrusted read"))
    monkeypatch.setattr(ask.portfolio_service, "holdings_summary", read)
    result = ask.ask(db, request(question="我的台股持倉有哪些？"), server_policy=ask.AiAskServerPolicy())
    assert "可信任" in result["answer"]["text"]
    assert "共 0 筆" not in result["answer"]["text"]
    read.assert_not_called()


def test_actual_portfolio_owner_filters_and_revision_reach_ask(db, monkeypatch):
    db.add_all([StockMaster(stock_id="2303", stock_name="聯電", market="TWSE", instrument_type="stock"),
                USStockMaster(symbol="SSO", security_name="Synthetic control")])
    db.commit()
    owner = ask.portfolio_service
    short = owner.create_holding(db, PortfolioHoldingCreate(
        market="tw", symbol="2303", quantity=1000, account_ref="first", side="short",
        position_type="short_selling", note="private-note"))
    owner.create_holding(db, PortfolioHoldingCreate(
        market="tw", symbol="2303", quantity=1000, account_ref="other", cost_amount=110000))
    owner.create_holding(db, PortfolioHoldingCreate(market="us", symbol="SSO", quantity=1))
    holding = owner.get_holding(db, short["id"])
    holding.reconciliation_status = "conflict"
    holding.evidence_json = json.dumps({"broker_observation": {"quantity": 1, "reason_codes": ["UNIT_UNRESOLVED"]}})
    db.commit()
    revision = owner.holdings_summary(db, market="tw")["revision"]
    price = Mock(return_value=ValuationPriceEvidence(
        market="TW", symbol="2303", price=80, currency="TWD", source_kind="fixture",
        as_of=date.today(), facts_usable=True, research_usable=True, resolved_status="ready"))
    monkeypatch.setattr(agentic_tools, "read_portfolio_market_valuation", price)
    policy = ask.AiAskServerPolicy(trust_source="local_allowlist")
    result = ask.ask(db, request(question="台股持倉總覽", target={"type": "portfolio", "market": "tw"}),
                     server_policy=policy)
    data = result["evidence"]["data"]
    assert data["portfolio.summary"]["revision"] == revision
    assert len(data["portfolio.holdings"]) == 2 and "SSO" not in str(result)
    assert "private-note" not in str(result)
    assert "1,000 股" in result["answer"]["text"] and "券商觀測 1 股" in result["answer"]["text"]
    assert "衝突" in result["answer"]["text"] and "人工" in result["answer"]["text"]
    status = result["evidence"]["capability_status"]["portfolio.holdings"]
    assert status["decision_usable"] is False and status["facts_usable"] is True
    for target, caps in [({"type": "portfolio", "market": "tw"}, ["portfolio.holdings"]),
                         ({"type": "tw_stock", "id": "2303"}, ["quote.snapshot"])]:
        payload = request(question="我的2303持倉", target=target, selection={"required": caps},
                          market_data_params={"account_ref": "first", "position_type": "short_selling"})
        result = ask.ask(db, payload.model_copy(update={"output": "evidence_only"}), server_policy=policy)
        evidence = result["evidence"]
        rows = (evidence["data"]["portfolio.holdings"] if target["type"] == "portfolio"
                else evidence["position_context"]["positions"])
        assert len(rows) == 1 and rows[0]["side"] == "short" and rows[0]["quantity"] == 1000
        assert rows[0]["broker_observation"]["quantity"] == 1 and rows[0]["has_entry_price"] is False
