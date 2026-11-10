"""Post-close projections retain publication boundaries and unknown evidence."""

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import event

from app.ai.market_context.taiwan_market import _market_breadth_from_index_summary
from app.ai import capability_contract
from app.db.models import TaiwanPriceMapSnapshot
from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots
from app.market import tw_corporate_events as events
from app.market.indices import get_market_index_summary
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_price_map_screening import build_tw_price_map_screening_snapshot
from test_tw_breadth_session_selection import at, persist, persist_mis
from test_tw_corporate_required_scope import cache
from test_tw_official_breadth_platform import db
from test_tw_price_map_real_early_producer import seed_history
from test_tw_price_map_screening import sessions
from test_ai_implemented_feature_contracts import public, response_for


@pytest.mark.parametrize("published", [(), ("TWSE",), ("TWSE", "TPEX")])
@pytest.mark.parametrize("narrow", [False, True])
def test_ai_projects_selected_official_lane_without_substituting_mis(db, published, narrow):
    for venue in ("TWSE", "TPEX"):
        persist_mis(db, venue)
        if venue in published:
            persist(db, venue)
    statements = []
    event.listen(db.get_bind(), "before_cursor_execute",
                 lambda _c, _cur, sql, *_: statements.append(sql))
    with patch("requests.sessions.Session.request", side_effect=AssertionError("external IO")):
        summary = get_market_index_summary(db, requested_at=at(18), allow_universe_fallback=False)
        result = _market_breadth_from_index_summary(
            db=db, dependencies=SimpleNamespace(get_market_index_summary=lambda *a, **k: summary),
            warnings=[], source_refs=[],
        )
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    assert set(result["markets"]) == {"TWSE", "TPEX"}
    if len(published) == 2:
        assert result["total_count"] == 1088 + 897
        assert result["advance_count"] == 58 + 59
        return
    assert result["status"] == ("pending" if not published else "partial")
    assert result["release_status"] == "pending_release"
    assert not result["decision_usable"]
    assert result["missing_markets"] == []
    assert result["pending_markets"] == [v for v in ("TWSE", "TPEX") if v not in published]
    assert "OFFICIAL_AGGREGATE_PENDING" in result["limitations"]
    response = response_for(["market.breadth"])
    response["scope"] = {"type": "market", "market": "TW"}
    response["query_plan"]["selection"] = capability_contract.normalize_selection(
        selection={"include": ["market.breadth"],
                   **({"fields": {"market.breadth": ["total_count"]}} if narrow else {})}, output="evidence_only",
        realtime_policy="cache_only", payload_level="compact", scope_type="market",
        target_market="TW", question_intent="analysis",
    )
    response["result"]["data"]["compact"]["breadth"] = result
    outward = public(response)
    assert outward["ok"]
    quality = outward["evidence"]["capability_status"]["market.breadth"]
    assert quality["release_status"] == "pending_release"
    assert quality["availability_status"] != "missing"
    assert quality["coverage_status"] == "partial"
    assert not quality["decision_usable"]
    assert outward["evidence"]["data"]["market.breadth"]["total_count"] is None
    for key in ("advance_count", "decline_count", "total_count", "coverage_count", "trade_value"):
        assert result[key] is None
    for venue in result["pending_markets"]:
        component = result["markets"][venue]
        assert component["total_count"] is None
        assert component["advance_count"] is None
        assert component["selected_lane"] == "official_daily"
        assert component["breadth_lanes"]["current_registered"]["received_count"] > 0
    if published:
        assert result["markets"]["TWSE"]["advance_count"] == 58


@pytest.mark.parametrize("day,hour,minute,expected", [
    (3, 13, 29, date(2026, 11, 2)),
    (3, 13, 30, date(2026, 11, 2)),
    (3, 14, 29, date(2026, 11, 2)),
    (3, 14, 30, date(2026, 11, 3)),
    (3, 15, 15, date(2026, 11, 3)),
    (7, 15, 15, date(2026, 11, 6)),
])
def test_scanner_uses_research_publication_date(sessions, day, hour, minute, expected):
    with sessions() as db:
        result = build_tw_price_map_screening_snapshot(
            db, parameters={"lane": "completed_daily"},
            generated_at=datetime(2026, 11, day, hour, minute, tzinfo=TAIWAN_TZ),
        )
    assert result["expected_basis_date"] == expected


def test_scanner_keeps_previous_research_session_on_verified_holiday(sessions):
    with sessions() as db:
        result = build_tw_price_map_screening_snapshot(
            db, parameters={"lane": "completed_daily"},
            generated_at=datetime(2026, 10, 9, 15, 15, tzinfo=TAIWAN_TZ),
        )
    assert result["expected_basis_date"] == date(2026, 10, 8)


def test_close_does_not_overwrite_usable_previous_snapshot_before_research_release(sessions, cache, monkeypatch):
    monkeypatch.setattr(
        "app.jobs.taiwan_price_map_snapshot_scheduler.admit_taiwan_historical_input_repair",
        lambda *a, **k: {"submitted": False},
    )
    before = at(13, 29)
    with sessions() as db:
        seed_history(db)
    events.backfill_taiwan_corporate_event_history(
        years=1, force=True, now=before, cache_path=cache, fetch_provider=lambda *a, **k: [],
    )
    def produce(now):
        return produce_taiwan_price_map_snapshots(
            session_factory=sessions, clock=lambda: now, stock_ids=("1102",),
            batch_size=1, time_budget_seconds=45,
        )
    assert produce(before)["published"] == 1
    with sessions() as db:
        row = db.get(TaiwanPriceMapSnapshot, ("1102", "daily"))
        assert row.status in {"ready", "empty"}
        original = row.payload_json
    for now in (at(13, 30), at(14, 29)):
        assert produce(now)["attempted"] == 0
        with sessions() as db:
            row = db.get(TaiwanPriceMapSnapshot, ("1102", "daily"))
            assert row.payload_json == original
            scan = build_tw_price_map_screening_snapshot(db, parameters={"lane": "completed_daily"}, generated_at=now)
            assert scan["coverage"]["eligible_symbols"] == 1
    # Once today's research window opens, absence of today's receipt remains partial.
    assert produce(at(14, 30))["published"] == 1
    with sessions() as db:
        row = db.get(TaiwanPriceMapSnapshot, ("1102", "daily"))
        assert row.status == "partial"
        scan = build_tw_price_map_screening_snapshot(db, parameters={"lane": "completed_daily"}, generated_at=at(14, 30))
        assert scan["coverage"]["eligible_symbols"] == 0
