from datetime import date, timedelta

import pytest
from app.ai import capability_contract

from app.ai.market_context.capability_context import read_capability_status
from app.ai.market_context.regional_watchlist_context import read_us_watchlist_directory
from app.db.models import USWatchlistGroup
from app.us_market.research_service import _advanced_daily_evidence
from app.us_market.sector_distribution import build_us_sector_distribution
from test_us_sector_distribution import DAY, PREVIOUS, NOW, db, stock, profile, bar  # noqa: F401


def test_us_inventory_reports_eod_owners_and_separates_earnings_from_options():
    inventory = read_capability_status(market_data_params={"market": "us"}, now=NOW)["data"]
    caps = {item["id"]: item for item in inventory["capability_registry"]}
    for capability in ("market.indices", "market.sectors", "market.hot_groups", "market.volume_state",
                       "screening.ranking", "screening.coverage"):
        assert "market" in caps[capability]["scopes"]
        assert not any(op.startswith("tw.") for op in caps[capability]["operations"])
    assert "market.margin_short" not in caps
    providers = {item["id"]: item for item in inventory["provider_contracts"]}
    assert providers["company_news_documents"]["outward_target"] == "us_stock"
    assert providers["us_earnings_calendar"]["payload_ref"].endswith("events.upcoming")
    assert providers["us_options_flow"]["status"] == "provider_not_connected"
    assert "tw_full_market_breadth" not in providers
    for capability in ("market.breadth", "market.hot_groups", "market.sectors"):
        row = caps[capability]
        assert row["schema_version"] == f"us.{capability}.v2"
        assert row["event_time_basis"] == "us_completed_trade_date"
        assert row["frequency"] == "daily"
        assert "twd" not in row["unit_semantics"]
    for metric, unit in (("market.volume_state", "provider_reported_shares"),
                         ("screening.ranking", "percent_price_return"), ("screening.coverage", "counts_and_ratio")):
        row = caps[metric]
        assert (row["frequency"], row["event_time_basis"], row["unit_semantics"]) == ("daily", "us_completed_trade_date", unit)
    spec = capability_contract.CAPABILITIES["market.volume_state"]
    assert spec.as_public_dict(target_market="TW")["fill_operations"]["market"] == "market.index_summary_refresh"
    assert not spec.as_public_dict(target_market="US")["fill_operations"]
    assert spec.as_public_dict()["market_contracts"]["US"]["unit_semantics"] == "provider_reported_shares"
    params = {"screening.ranking":{"metric":"price_return_pct", "sort_order":"asc"}}
    assert capability_contract._normalized_parameters(params,selected=("screening.ranking",),target_market="US") == params
    with pytest.raises(ValueError, match="metric"):
        capability_contract._normalized_parameters(params, selected=("screening.ranking",), target_market="TW")
    stock = {row["capability_id"]: row for row in capability_contract.capability_catalog(scope_type="us_stock", target_market="US")}
    for method in ("breakout", "relative_strength", "anchored_vwap"):
        value = stock[f"technical.{method}"]
        assert value["schema_version"] == f"us.technical.{method}.v1"
        assert "Taiwan" not in value["title"]
        assert not value["fill_operations"]
    assert stock["technical.relative_strength"]["unit_semantics"] == "percentage_points"


def test_directory_discovers_id_and_handles_valid_empty_filter(db):
    db.add_all([USWatchlistGroup(group_name="US Chips", is_active=True),
                USWatchlistGroup(group_name="Retired", is_active=False)])
    db.commit()
    result = read_us_watchlist_directory(db, search="chiPs")["data"]["watchlist_groups"]
    assert result["matched_count"] == result["total_groups"] == 1
    assert result["groups"][0]["target"]["id"] == str(result["groups"][0]["group_id"])
    assert result["groups"][0]["name"] == "US Chips"
    empty = read_us_watchlist_directory(db, search="unmatched")["data"]["watchlist_groups"]
    assert empty["status"] == "ready" and empty["matched_count"] == 0


def test_directory_default_page_matches_public_selection_and_reaches_last_group(db):
    page_size = capability_contract.CAPABILITIES["watchlist.groups"].default_limit
    db.add_all([USWatchlistGroup(group_name=f"Group {i:03}", is_active=True) for i in range(page_size + 1)])
    db.commit()
    first = read_us_watchlist_directory(db)["data"]["watchlist_groups"]
    assert first["pagination"] == {"offset": 0, "returned": page_size, "next_offset": page_size}
    second = read_us_watchlist_directory(db, offset=page_size)["data"]["watchlist_groups"]
    assert second["pagination"] == {"offset": page_size, "returned": 1, "next_offset": None}
    assert len({row["group_id"] for row in first["groups"] + second["groups"]}) == page_size + 1


def test_daily_volume_and_screen_preserve_comparable_vs_received_denominators(db):
    for symbol in ("AAA", "BBB", "CCC"):
        stock(db, symbol)
        profile(db, symbol)
    bar(db, "AAA", DAY, close=120, volume=150)
    bar(db, "AAA", PREVIOUS, close=100)
    bar(db, "BBB", DAY, close=30, volume=0)
    db.commit()
    snapshot = build_us_sector_distribution(db, now=NOW)
    assert snapshot.screening["coverage"]["covered_count"] == 1
    assert snapshot.screening["coverage"]["universe_count"] == 3
    row, = snapshot.screening["ranking"]["rows"]
    assert row["symbol"] == "AAA" and row["value"] == pytest.approx(20)
    assert len(row["raw_receipt_ids"]) == 2
    assert snapshot.volume_state["covered_count"] == 2
    assert snapshot.volume_state["observed_volume_shares"] == 150
    assert snapshot.volume_state["status"] == "partial"


def test_us_advanced_preserves_adjusted_inputs_and_separates_methods():
    points = []
    for i in range(80):
        close = 100 + (i % 10 if (i // 10) % 2 == 0 else 10 - i % 10) + i / 20
        points.append({"time": (date(2026, 3, 2) + timedelta(days=i)).isoformat(),
                       "open": close, "high": close + 1, "low": close - 1, "close": close,
                       "volume": 150 + i, "price_basis": "corporate_action_adjusted_as_of_session"})
    relative = {"benchmark_symbol":"SPY", "period_sessions":20, "method":"matched_returns",
                "from_date":points[-21]["time"], "to_date":points[-1]["time"], "status":"available",
                "value":1.234, "benchmark_provider":"alpaca", "benchmark_checkpoint_id":31}
    selection = {"technical." + method for method in ("breakout", "anchored_vwap", "relative_strength")}
    kwargs = dict(requested=selection, points=points, relative=relative, basis=DAY, lineage={"selected_source":"fixture"})
    output = _advanced_daily_evidence(**kwargs, usable=True, reason=None)
    assert output["breakout"]["method"] == "completed_bar_close_level_volume_pvo_state_machine"
    assert output["relative_strength"]["horizons"]["20d"]["excess_return_pct"] == 1.234
    anchor = output["anchored_vwap"]
    assert anchor["status"] == "ready"
    window = [pt for pt in points if pt["time"] >= anchor["anchor_time"]]
    assert anchor["value"] == pytest.approx(sum(pt["close"] * pt["volume"] for pt in window) /
                                              sum(pt["volume"] for pt in window), abs=0.0001)
    missing = _advanced_daily_evidence(**kwargs, usable=False, reason="US_DAILY_REQUESTED_SESSION_EVIDENCE_MISSING")
    assert all(item["status"] == "missing" and item["warnings"] for item in missing.values())
