import pytest

from app.ai.query_plan import build_query_plan
from app.ai.schemas import AiAskRequest


@pytest.mark.parametrize(("cap_limits", "expected"), [
    ({}, (10, 10)), ({"watchlist.ranking": 3, "watchlist.radar": 7}, (3, 7)),
])
def test_us_market_limit_is_fallback_for_group_ranked_results(cap_limits, expected):
    capabilities = ["watchlist.ranking", "watchlist.radar", "watchlist.coverage"]
    request = AiAskRequest(question="我的美股群組成員強弱排行和 Radar", target={"type": "us_watchlist", "id":"9"},
                           mode="full", market_limit=10, include_children=True, rank_by="change_pct",
                           selection={"required": capabilities, "limits": cap_limits}, realtime_policy="cache_only")
    result = build_query_plan(payload=request, scope_type="us_watchlist", target_market="US",
                              question_intent="general", effective_mode="full")
    assert tuple(result.selection["limits"].get(c) for c in capabilities[:2]) == expected
    assert "watchlist.coverage" not in result.selection["limits"]
