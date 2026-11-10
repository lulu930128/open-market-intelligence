"""Regression evidence for the 2026-11-09 session analysis defects."""
from copy import deepcopy
from datetime import timedelta
import json

import pytest
from sqlalchemy import text

from app.ai import capability_contract
from app.db.models import TaiwanIntradayStockState
from test_ai_implemented_feature_contracts import public, response_for
from test_tw_price_map_screening import NOW, sessions, seed, publish, observation, scan


@pytest.mark.parametrize("count,zones", [(1, True), (2, True), (1, False), (2, False)])
@pytest.mark.parametrize("eligible", [True, False])
def test_scanner_coverage_and_research_axes_survive_public_envelope(sessions, count, zones, eligible):
    with sessions() as db:
        seed(db, count)
        publish(db, zones=zones)
        observation(db, age=0 if eligible else 120)
        db.execute(text("PRAGMA query_only=ON"))
        payload = scan(db)
    response = response_for(["screening.price_map"])
    response["scope"] = {"type": "market", "market": "TW"}
    response["query_plan"]["selection"] = capability_contract.normalize_selection(
        selection={"include": ["screening.price_map"]}, output="evidence_only",
        realtime_policy="cache_only", payload_level="compact", scope_type="market",
        target_market="TW", question_intent="analysis")
    response["result"]["data"]["compact"]["screening"] = {"price_map": payload}
    result = public(response)
    assert result["ok"]
    evidence = result["evidence"]
    outward = evidence["capability_status"]["screening.price_map"]
    assert outward["coverage_status"] == ("complete" if payload["coverage"]["complete"] else "partial")
    assert outward["intraday_research_usable"] is (zones and eligible)
    assert outward["decision_usable"] is (count == 1 and eligible)
    if not eligible:
        assert not outward["facts_usable"]
    assert not outward["execution_grade_usable"]
    assert evidence["data"]["screening.price_map"]["coverage"] == payload["coverage"]


@pytest.mark.parametrize("receipt_age,eligible", [(5, True), (95, False), (-1, False)])
def test_scanner_uses_receipt_lineage_without_retiming_trade(sessions, receipt_age, eligible):
    with sessions() as db:
        seed(db)
        publish(db)
        observation(db, age=30)
        state = db.query(TaiwanIntradayStockState).one()
        state.snapshot_as_of = NOW - timedelta(minutes=10)
        receipt = NOW - timedelta(seconds=receipt_age)
        state.component_sources_json = json.dumps([{"received_at": receipt.isoformat()}])
        db.commit()
        db.execute(text("PRAGMA query_only=ON"))
        result = scan(db)
        assert result["coverage"]["eligible_symbols"] == int(eligible)
        if eligible:
            row = result["rows"][0]["observation"]
            assert row["received_at"] == receipt
            assert row["event_time"] == NOW - timedelta(seconds=30)


def test_compact_required_evidence_can_adapt_above_64k_without_overriding_explicit_budget():
    response = response_for(["quote.snapshot", "technical.structure"])
    compact = response["result"]["data"]["compact"]
    compact["quote"] = {"price": 100, "quote_time": "2026-11-09T10:00:00+08:00", "provider": "fixture"}
    compact["technical"] = {"latest_price": 100, "trend": "bullish"}
    # Metadata-heavy required evidence, as in mixed technical/price-map reads.
    # Required limitations must survive; increasing density cannot remove them.
    response["warnings"] = ["required-evidence-limit-" + "x" * 60_000]
    selection = {"include": ["quote.snapshot", "technical.structure"]}
    response["query_plan"]["selection"] = capability_contract.normalize_selection(
        selection=selection, output="evidence_only", realtime_policy="cache_only",
        payload_level="compact", scope_type="stock", question_intent="analysis")
    adaptive = public(response)
    assert adaptive["ok"]
    projection = adaptive["projection"]
    assert 65_536 < projection["minimum_required_envelope_bytes"] <= 131_072
    assert projection["required_payload_preserved"]
    assert projection["budget_met"]
    assert projection["effective_max_response_bytes"] <= 131_072
    assert projection["actual_response_bytes"] == len(json.dumps(
        adaptive, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    explicit_response = deepcopy(response)
    explicit_response["query_plan"]["selection"] = capability_contract.normalize_selection(
        selection={**selection, "max_response_bytes": 65_536}, output="evidence_only",
        realtime_policy="cache_only", payload_level="compact", scope_type="stock",
        question_intent="analysis")
    explicit = public(explicit_response)
    assert not explicit["ok"]
    assert explicit["error"]["code"] == "RESPONSE_BUDGET_TOO_SMALL"
    assert explicit["projection"]["effective_max_response_bytes"] == 65_536
