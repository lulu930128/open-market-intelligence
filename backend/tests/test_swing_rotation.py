from app.research.swing_board import candidates, score_board, page
from app.research.swing_context import metrics, observation_features


def board(day, early=False):
    data = dict(basis_trade_date=day, quality_status="partial", total_symbols=12, scenarios=[
        dict(symbol=str(i), score=45, status="qualified", analyses=[] if early and i < 4 else [dict(status="nominated")])
        for i in range(12)])
    b = candidates("US", day, data)
    b.pop("assessed")
    return score_board(b, {str(i): dict(ret=i*2, prior=i, flow=None, sector="tech", price_source="scan")
                           for i in range(12)})


def test_lanes_and_lifecycle_use_unfiltered_global_rank():
    a = board("2026-12-18", True)
    prior = board("2026-12-17")
    assert a["items"][2]["stage"] == "early"
    assert a["regime"]["sectors"][0]["positive_flow_pct"] is None
    assert a["items"][0]["leader"] and a["items"][0]["symbol"] == "11"
    assert len({r["score"] for r in a["items"]}) == 12
    result = page(a, prior, 1, "early", 1)
    assert result["next_offset"] == 2 and result["items"][0]["rank"] == 6
    assert result["items"][0]["prior_stage"] == "review"
    assert result["items"][0]["change"] == 4
    assert not result["execution_ready"]


def test_volume_evidence_is_not_net_buying():
    bars = [dict(close=i+1, volume=12) for i in range(26)]
    assert observation_features(bars[:-1]) is None
    features = observation_features(bars)
    us = metrics(features, "x", None, "US", "scan")
    assert us["flow"] == 1 and us["flow_kind"] == "signed_volume_ratio_proxy"
    assert metrics(features, "x", None, "TW", "scan")["flow"] is None
    assert metrics({}, None, 0, "TW", "raw")["flow"] == 0


def test_missing_day_does_not_close_theses():
    missing = candidates("US", "2026-12-19", {})
    missing.pop("assessed")
    result = page(score_board(missing, {}), board("2026-12-18"), 5, "all", 0)
    assert not result["dropped"] and result["regime"]["breadth"] is None
