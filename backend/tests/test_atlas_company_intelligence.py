from unittest.mock import Mock

import pytest
import requests

from app.ai.market_context import atlas_intelligence as atlas


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(atlas.settings, "omi_atlas_shadow_enabled", True)
    monkeypatch.setattr(atlas.settings, "omi_atlas_news_enabled", True)


def test_scope_planner_and_explicit_selection():
    selection = atlas.plan({}, "SEC 10-Q 財測與公告異動", "us_stock", "US")
    assert set(selection["required"]) == {"company.filings", "company.disclosure_changes", "company.intelligence"}
    assert atlas.plan({"include": ["events.window"]}, "法說", "stock", "TW") == {"include": ["events.window"]}
    assert atlas.plan({"exclude": ["company.intelligence"]}, "SEC 法說", "stock", "TW") == {"exclude": ["company.intelligence"]}


@pytest.mark.parametrize(("scope", "symbol", "exchange"), [("stock", "2330", "TWSE"), ("us_stock", "MSFT", "NASDAQ")])
def test_stock_windows_fail_closed(monkeypatch, scope, symbol, exchange):
    lookup = Mock(return_value=exchange)
    monkeypatch.setattr(atlas, "stock_exchange", lookup)
    request = Mock(side_effect=requests.Timeout)
    monkeypatch.setattr(atlas.atlas_endpoint, "request_json", request)
    target = {"type": scope, "id": symbol}
    selection = {"required": ["events.window", "news.changes", "company.disclosures"]}
    result = {}
    atlas.attach(result, selection, target=target, db=object())
    lookup.assert_called_once()
    assert request.call_count == 3
    for call in request.call_args_list:
        assert call.args[1]["symbol"] == symbol and call.args[1]["exchange"] == exchange
        assert call.kwargs["total_timeout"] == atlas.settings.omi_atlas_stock_timeout_seconds
    assert result["data"]["atlas_window"]["missing"] == ["atlas_timeout"]
    request.reset_mock()
    atlas.attach(result, {"required": ["events.window"], "parameters": {"events.window": {"symbol": "OTHER"}}},
                 target=target, db=object())
    assert result["data"]["atlas_window"]["missing"] == ["atlas_listing_conflict"]
    lookup.return_value = None
    atlas.attach(result, selection, target=target, db=object())
    assert result["data"]["atlas_changes"]["missing"] == ["atlas_listing_unresolved"]
    request.assert_not_called()


def test_filing_evidence_identity_and_view(monkeypatch):
    params = {"exchange": "NYSE", "symbol": "ABC"}
    stock = {**params, "company_id": "issuer", "security_id": "listing"}
    row = {"id": "d", "source_id": "sec", "canonical_url": "https://www.sec.gov/example",
           "companies": [{"id": "issuer", "securities": [{"id": "listing"}]}], "filing": {"accession": "id"}}
    body = {"profile": "company_disclosures_v1", "contract_version": "1.2",
            "coverage": {"view": "filings", "stock": stock}, "data": [row]}
    request = Mock(return_value=(200, body))
    monkeypatch.setattr(atlas.atlas_endpoint, "request_json", request)
    result = atlas.read("company.filings", params, 100)
    assert result["source_refs"] == [row["canonical_url"]] and not result["decision_usable"]
    assert request.call_args.args[1] == {**params, "view": "filings", "limit": 50}
    assert atlas.read("company.disclosure_changes", params, 2)["status"] == "incompatible"
    stock["security_id"] = "other"
    assert atlas.read("company.filings", params, 2)["items"] == []
    stock["symbol"] = "other"
    assert atlas.read("company.filings", params, 2)["missing"] == ["atlas_stock_scope_mismatch"]


def test_brief_requires_complete_sections_and_news_permission(monkeypatch):
    params = {"exchange": "TWSE", "symbol": "2330"}
    sections = [{"section": name, "items": []} for name in
                ("reports", "guidance", "calendar", "review_notices", "relationships", "news_groups")]
    body = {"profile": "company_intelligence_v1", "contract_version": "1.2", "data": sections,
            "coverage": {"stock": {**params, "company_id": "issuer", "security_id": "listing"}}}
    request = Mock(return_value=(200, body))
    monkeypatch.setattr(atlas.atlas_endpoint, "request_json", request)
    assert atlas.read("company.intelligence", params, 2)["status"] == "ready_empty"
    sections.pop()
    assert atlas.read("company.intelligence", params, 2)["status"] == "incompatible"
    monkeypatch.setattr(atlas.settings, "omi_atlas_news_enabled", False)
    assert atlas.read("company.intelligence", params, 2)["status"] == "disabled"
    assert request.call_count == 2
