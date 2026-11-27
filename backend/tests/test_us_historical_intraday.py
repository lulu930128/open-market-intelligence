from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.ai import agentic_planning, ask_execution
from app.ai.schemas import AiAskRequest
from app.db.models import MarketIntradayBar
from app.us_market.historical_intraday import completed_intraday_window, regular_intraday_coverage
from app.us_market.intraday_acquisition import USIntradayAcquisitionExecutor
from app.us_market.intraday_platform import USIntradayMarketPlatform
from app.us_market.market_data.descriptors import YAHOO_INTRADAY_DESCRIPTOR, YAHOO_INTRADAY_RESOURCE_ID
from app.us_market.market_truth import read_us_historical_intraday_trend
from test_us_intraday_shared_core import _db, _yahoo_bars_payload


NOW = datetime(2026, 9, 7, 13, tzinfo=timezone.utc)


def test_live_coverage_counts_only_elapsed_slots_and_keeps_future_sessions_pending():
    from app.us_market.historical_intraday import session_intraday_coverage

    opened = datetime(2026, 11, 25, 14, 30, tzinfo=timezone.utc)
    coverage = session_intraday_coverage(
        [opened], trade_date=opened.date(), session_scope="all",
        evaluated_at=opened + timedelta(minutes=2),
    )
    assert coverage["expected_point_count"] == 960
    assert coverage["missing_slot_count"] == 331
    assert coverage["sessions"]["regular"]["unverified_slot_count"] == 1
    assert coverage["sessions"]["regular"]["pending_slot_count"] == 388
    assert coverage["sessions"]["after_hours"]["coverage_status"] == "not_started"
    assert coverage["sessions"]["after_hours"]["source_absent_slot_count"] is None


@pytest.mark.parametrize("empty", [False, True])
def test_full_sip_receipt_certifies_only_reported_aggregates(empty):
    from urllib.parse import urlencode
    from app.us_market.market_data.descriptors import ALPACA_MINUTE_DESCRIPTOR, ALPACA_MINUTE_RESOURCE_ID
    db = _db()
    day = date(2026, 9, 4)
    start, end = completed_intraday_window(day, now=NOW, session_scope="all")
    query = urlencode({"start": start.isoformat(), "end": end.isoformat(),
                       "feed": "sip", "adjustment": "raw", "timeframe": "1Min"})
    rows = None if empty else [{"t": start.isoformat(), "o": 101, "h": 102, "l": 100, "c": 101, "v": 12}]
    def fetch(route, req):
        return ({"symbol": "AAPL", "bars": rows, "next_page_token": None},
                "https://data.alpaca.markets/v2/stocks/AAPL/bars?" + query)
    platform = USIntradayMarketPlatform(db, bar_descriptors=(ALPACA_MINUTE_DESCRIPTOR,),
        acquisition=USIntradayAcquisitionExecutor(fetchers={ALPACA_MINUTE_RESOURCE_ID: fetch}, clock=lambda: NOW))
    outcome = platform.refresh_intraday_bars(symbol="AAPL", trade_date=day, session_scope="all", now=NOW)
    proof = outcome.projection["coverage"]
    assert outcome.postcondition_satisfied and proof["coverage_status"] == "complete"
    assert proof["source_absent_slot_count"] == (960 if empty else 959)
    assert all(row["unverified_slot_count"] == 0 and row["coverage_status"] == "complete"
               for row in proof["sessions"].values())
    assert sum(row["source_absent_slot_count"] for row in proof["sessions"].values()) == proof["source_absent_slot_count"]
    assert proof["raw_result_id"] and db.query(MarketIntradayBar).count() == (0 if empty else 1)
    assert proof["absent_slot_evidence"] == "NO_QUALIFYING_SIP_AGGREGATE_REPORTED"
    trend = read_us_historical_intraday_trend(db, symbol="AAPL", trade_date=day, session_scope="all", evaluated_at=NOW)
    assert trend["research_usable"] is (not empty)
    assert trend["facts_usable"] and not trend["is_live"] and not trend["decision_usable"]
    earlier = platform.read_intraday_bars_for_trade_date(symbol="AAPL", trade_date=day,
        completed_scope="all", now=NOW - timedelta(minutes=1))
    assert earlier.projection["coverage"]["coverage_status"] == "missing"
    assert earlier.projection["coverage"]["sessions"]["after_hours"]["unverified_slot_count"] == 240


@pytest.mark.parametrize("day", ["2026-09-07", "2026-09-08", "2026-09-06"])
def test_invalid_or_incomplete_session_is_rejected_before_io(day):
    with pytest.raises(ValueError):
        completed_intraday_window(day, now=NOW)


@pytest.mark.parametrize("day,expected_regular,expected_post", [("2026-01-02", 390, 240), ("2026-11-27", 210, 240)])
def test_completed_cache_has_no_provider_horizon_and_counts_disjoint_sessions(day, expected_regular, expected_post):
    from app.us_market.historical_intraday import session_intraday_coverage
    start, end = completed_intraday_window(day, now=datetime(2027, 1, 1, tzinfo=timezone.utc), session_scope="all")
    times = [start + timedelta(minutes=i) for i in range(int((end - start).total_seconds() // 60))]
    for scope, count in (("all", 330 + expected_regular + expected_post), ("extended", 330 + expected_post)):
        result = session_intraday_coverage(times, trade_date=start.date(), session_scope=scope)
        assert result["point_count"] == result["expected_point_count"] == count
        assert result["coverage_status"] == "complete"
        assert result["sessions"]["after_hours"]["observed_slot_count"] == expected_post


def test_early_close_and_gap_identity():
    start, end = completed_intraday_window("2026-11-27", now=datetime(2026, 11, 28, tzinfo=timezone.utc))
    assert end.hour == 13
    slots = [start + timedelta(minutes=i) for i in range(210)]
    complete = regular_intraday_coverage(slots, trade_date=start.date())
    assert complete["coverage_status"] == "complete"
    # Equal row count must not hide a missing minute replaced by a duplicate.
    slots[100] = slots[99]
    partial = regular_intraday_coverage(slots, trade_date=start.date())
    assert partial["coverage_status"] == "partial"
    assert partial["duplicate_count"] == partial["missing_slot_count"] == 1


@pytest.mark.parametrize("count", [333, 390])
@pytest.mark.parametrize("receipt_delay", [0, 1])
def test_completed_session_acquisition_persists_rereads_and_is_idempotent(count, receipt_delay):
    db = _db()
    calls = []
    def fetch(_route, requirement):
        calls.append(requirement)
        assert requirement.request.completed_only is True
        assert requirement.request.start_at.hour == 13
        assert requirement.request.end_at.hour == 20
        end = datetime(2026, 9, 4, 13, 30, tzinfo=timezone.utc) + timedelta(minutes=count)
        return _yahoo_bars_payload(end, count=count), "https://fixture.invalid/intraday"
    platform = USIntradayMarketPlatform(
        db, acquisition=USIntradayAcquisitionExecutor(fetchers={YAHOO_INTRADAY_RESOURCE_ID: fetch}, clock=lambda: NOW+timedelta(seconds=receipt_delay)),
        bar_descriptors=(YAHOO_INTRADAY_DESCRIPTOR,),
    )
    for _ in range(2):
        result = platform.refresh_intraday_bars(symbol="AAPL", trade_date="2026-09-04", now=NOW, max_provider_calls=1)
        assert result.projection["coverage"]["missing_slot_count"] == 390 - count
        assert result.projection["is_partial"] is (count != 390)
        assert result.postcondition_satisfied is (count == 390)
        assert db.query(MarketIntradayBar).count() == count
    with patch("app.us_market.market_truth.USIntradayMarketPlatform", return_value=platform):
        trend = read_us_historical_intraday_trend(db, symbol="AAPL", trade_date="2026-09-04", evaluated_at=NOW+timedelta(seconds=receipt_delay))
    if receipt_delay:
        assert not platform.read_intraday_bars_for_trade_date(symbol='AAPL',trade_date=date(2026,9,4),now=NOW).result.resolved.bars
    assert trend["point_count"] == count
    assert trend["trade_date"] == "2026-09-04"
    assert trend["is_live"] is False
    assert trend["decision_usable"] is False
    assert trend["is_partial"] is (count != 390)
    assert trend["source_status"]["session_coverage"]["missing_slot_count"] == 390 - count
    assert all(point["decision_usable"] is False for point in trend["points"])
    assert calls
    db.close()


def test_planner_preserves_historical_intraday_target():
    with patch("app.ai.agentic_planning.datetime") as clock:
        clock.now.return_value = NOW
        plan = agentic_planning._selected_us_plan(
            symbol="TSM", gaps={"missing": ["us_intraday_trend"]},
            requested_capabilities=("intraday.bars",), requested_trade_date="2026-09-04",
        )
    assert plan["tool_plan"][0]["args"]["trade_date"] == "2026-09-04"


@pytest.mark.parametrize("selected,expected", [(["quote.snapshot"], False), (["quote.snapshot", "intraday.bars"], True)])
def test_ask_date_normalization_preserves_explicit_intraday_selection(selected, expected):
    params = ask_execution._us_market_data_params(
        AiAskRequest(question="TSM 2026-09-04", market_data_params={"trade_date": "2026-09-04"}),
        policy={"query_plan": {"selected_capabilities": selected}},
    )
    assert params["include_intraday"] is expected


def test_yahoo_adapter_passes_exact_historical_period_without_recent_range():
    from app.us_market.providers.yahoo import fetch_yahoo_chart_payload
    start, end = completed_intraday_window("2026-09-04", now=NOW)
    with patch("app.us_market.providers.yahoo.provider_get") as fetch:
        fetch.return_value.json.return_value = {"chart": {"result": []}}
        fetch.return_value.url = "https://fixture.invalid/chart"
        fetch_yahoo_chart_payload(symbol="TSM", range_value="1d", interval="1m", timeout_seconds=5, start_at=start, end_at=end)
    params = fetch.call_args.kwargs["params"]
    assert "range" not in params
    assert params["period1"] == int(start.timestamp())
    assert params["period2"] == int(end.timestamp())


def test_explicit_refresh_route_preserves_completed_date_and_bounds(monkeypatch):
    from fastapi import FastAPI
    from app.routers import us_market
    from app.db.session import get_db

    app = FastAPI()
    app.include_router(us_market.router, prefix="/api/us-market")
    app.dependency_overrides[get_db] = lambda: object()
    calls = []

    def refresh(_db, **kwargs):
        calls.append(kwargs)
        return {"requested_trade_date": kwargs["trade_date"].isoformat()}

    monkeypatch.setattr(us_market, "refresh_us_intraday_bars", refresh)
    result = us_market.refresh_us_intraday_bars_api(
        "AAPL", require_live=False, max_provider_calls=3,
        trade_date=date(2026, 9, 4), session_scope="regular", db=object(),
    )
    assert result["requested_trade_date"] == "2026-09-04"
    assert calls[0]["trade_date"] == date(2026, 9, 4)
    assert calls[0]["session_scope"] == "regular"
    assert calls[0]["max_provider_calls"] == 3
    parameters = {
        item["name"]: item["schema"] for item in app.openapi()["paths"][
            "/api/us-market/intraday/{symbol}/refresh"
        ]["post"]["parameters"]
    }
    assert {"type": "string", "format": "date"} in parameters["trade_date"]["anyOf"]
    call_budget = next(schema for schema in parameters["max_provider_calls"]["anyOf"] if schema["type"] == "integer")
    assert call_budget["minimum"] == 1
    assert "maximum" not in call_budget
    assert parameters["session_scope"]["pattern"] == "^(regular|extended|all)$"
