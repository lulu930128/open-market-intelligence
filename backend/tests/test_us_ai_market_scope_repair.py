import pytest

from app.ai import decision_core, query_plan, scope_resolution
from app.ai.market_context import atlas_intelligence
from app.ai.schemas import AiAskRequest


GROUPS = "美股熱門族群有哪些？請列最新已完成交易日的強勢產業與類股排行，並說明分類覆蓋。"


@pytest.mark.parametrize("target", [{}, {"type": "market", "id": "US", "market": "US"}])
def test_us_group_question_keeps_market_and_groups(target):
    payload = AiAskRequest(question=GROUPS, target=target, mode="full", realtime_policy="cache_only")
    scope = scope_resolution._resolve_scope(None, payload)
    assert (scope.selected_scope_type, scope.selected_market) == ("market", "US")
    plan = query_plan.build_query_plan(payload=payload, scope_type="market", target_market=scope.selected_market,
                                       question_intent="general", effective_mode="full")
    assert {"market.hot_groups", "market.sectors"} <= set(plan.selection["required"])
    assert "market.cross_market" not in plan.selection["required"]


def test_us_watchlist_question_without_id_keeps_market():
    question = "請查看我的美股自選股追蹤清單，依漲跌幅由高到低列出前十名與資料覆蓋狀況。"
    scope = scope_resolution._resolve_scope(None, AiAskRequest(question=question))
    assert (scope.selected_scope_type, scope.selected_market, scope.selected_scope_id) == ("us_watchlist", "US", None)
    assert not scope.clarification_required


def test_required_us_group_ranking_without_id_needs_group(monkeypatch):
    from types import SimpleNamespace
    from app.us_market import watchlist_store
    monkeypatch.setattr(watchlist_store, "list_us_watchlist_groups", lambda db, is_active: [SimpleNamespace(id=9, group_name="Growth")])
    caps = ["watchlist.ranking", "watchlist.coverage", "watchlist.radar"]
    payload = AiAskRequest(question="美股追蹤清單有哪些強勢或待研究標的？請按漲跌幅排序，並列覆蓋、雷達資料日期與缺口。",
                           target={"type": "us_watchlist", "market": "US"}, selection={"required": caps, "include": caps})
    scope = scope_resolution._resolve_scope(object(), payload)
    assert scope.clarification_required and scope.selected_market == "US"
    assert scope.candidates[0]["target"]["id"] == "9"


@pytest.mark.parametrize("question,personal", [
    ("AAPL 最近四季 SEC 13F 機構持股分布與持股變化，可用資料有哪些？", False),
    ("AAPL 最近 5 個交易日 FINRA short volume 與占比是多少？這是否代表全部市場的空頭部位？", False),
    ("我的 AAPL 持股需要停損嗎？請參考最近的 SEC 13F。", True),
    ("我的空頭部位風險如何？", True),
    ("機構持股對我的多頭部位有何影響？", True),
    ("Show AAPL institutional holdings in SEC 13F filings.", False),
    ("Does FINRA short volume represent all short positions?", False),
    ("How do FINRA short volumes affect my short position?", True),
])
def test_personal_position_vs_public_market_exposure(question, personal):
    assert (decision_core.infer_question_intent(question) == "position_risk_decision") == personal


def test_selected_release_keeps_country_indicator_and_caller_overrides(monkeypatch):
    monkeypatch.setattr(atlas_intelligence, "shadow_enabled", lambda: True)
    selection = {"required": ["macro.official_releases"], "include": ["macro.official_releases"]}
    result = atlas_intelligence.plan(selection, "美國 CPI 最近的官方發布資料與發布時間有哪些？", "us_macro", "US")
    assert result["parameters"]["macro.official_releases"] == {"country": "US", "group": "cpi", "release_view": "latest_published"}
    assert result["required"] == selection["required"]
    result = atlas_intelligence.plan({**selection, "parameters": {"macro.official_releases": {"release_id": "US_test"}}},
                                     "美國 CPI", "us_macro", "US")
    assert result["parameters"]["macro.official_releases"] == {"release_id": "US_test"}


@pytest.mark.parametrize("expected_status", ["released", "overdue"])
def test_latest_publication_uses_release_evidence_and_excludes_future_schedule(monkeypatch, expected_status):
    monkeypatch.setattr(atlas_intelligence, "shadow_enabled", lambda: True)
    published = {"id": "US_CPI_2026-10", "status": "released", "release_group": "cpi", "country_code": "US",
                 "source_published_at": "2026-11-10T13:30:00.000Z"}
    upcoming = {"id": "US_CPI_2026-11", "status": "scheduled", "scheduled_at": "2026-12-10T13:30:00.000Z"}
    def request(path, query):
        data = [upcoming]
        if path.endswith(published["id"]):
            data = {**published, "status": expected_status}
        elif "to" in query:
            data = [published, upcoming]
        return 200, {"contract_version": "1.2", "profile": "macro_v1", "generated_at": "2026-12-02T14:00:00Z",
                     "coverage": {"status": "partial", "groups": [{"group": "cpi", "expected_release_id": published["id"]}]},
                     "data": data}
    monkeypatch.setattr(atlas_intelligence.atlas_endpoint, "request_json", request)
    got = atlas_intelligence.read("macro.official_releases", {"country":"US", "group":"cpi", "release_view":"latest_published"}, 10)
    assert got["items"] == [published]
    assert got["coverage"]["status"] == "partial"


def test_company_changes_recent_paging_and_forward_head(monkeypatch):
    monkeypatch.setattr(atlas_intelligence, "shadow_enabled", lambda: True)
    calls = []
    def request(path, query):
        calls.append(query)
        order = query.get("order", "recent" if query.get("cursor") == "older" else "forward")
        return 200, {"contract_version": "1.2", "profile": "change_feed_v1", "order": order,
                     "stock": {"exchange": "NASDAQ", "symbol": "NVDA"}, "data": [],
                     "pagination": {"head_cursor": "head", "next_cursor": "older" if not query.get("cursor") else None}}
    monkeypatch.setattr(atlas_intelligence.atlas_endpoint, "request_json", request)
    result = {"data": {"stock": {"exchange": "NASDAQ"}}}
    target = {"type": "us_stock", "id": "NVDA", "market": "US"}
    selection = {"required": ["news.changes"]}
    atlas_intelligence.attach(result, selection, target=target)
    first = result["data"]["atlas_changes"]["pagination"]
    assert calls[-1]["order"] == "recent"
    assert first["next_query"]["order"] == "recent" and first["head_query"]["order"] == "forward"
    for params in ({"cursor": first["next_cursor"]}, first["head_query"]):
        atlas_intelligence.attach(result, {**selection, "parameters": {"news.changes": params}}, target=target)
        assert result["data"]["atlas_changes"]["status"] == "ready_empty"
        assert calls[-1]["symbol"] == "NVDA"
    assert calls[-1]["cursor"] == "head" and calls[-1]["order"] == "forward"


def test_three_us_macro_series_preserve_individual_official_release_coverage(monkeypatch):
    monkeypatch.setattr(atlas_intelligence, "shadow_enabled", lambda: True)
    selection = {"required": ["macro.observations", "macro.series"], "optional": ["macro.official_releases"]}
    plan = atlas_intelligence.plan(selection, "美國目前 CPI、失業率與利率資料可用嗎？請列官方發布資訊。", "us_macro", "US")
    params = plan["parameters"]["macro.official_releases"]
    assert set(params["groups"]) == {"cpi", "employment", "fomc"}
    def request(path, query):
        assert query["country"] == "US"
        group = query["group"]
        return 200, {"contract_version": "1.2", "profile": "macro_v1", "coverage": {"status": "partial" if group == "cpi" else "current"},
                     "data": [{"id": group, "release_group": group}]}
    monkeypatch.setattr(atlas_intelligence.atlas_endpoint, "request_json", request)
    data = atlas_intelligence.read("macro.official_releases", params, 10)
    assert {item["id"] for item in data["items"]} == set(params["groups"])
    assert data["coverage"]["status"] == "partial"
    assert data["coverage"]["by_group"]["cpi"]["status"] == "partial"
