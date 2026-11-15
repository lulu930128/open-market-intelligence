"""Cache-only workspace integration: service -> dashboard -> outward model.

All observations/stock rows are isolated fixtures, never production refreshes.
The optional export is the exact typed payload used by offline React tests.
"""
from copy import deepcopy
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import Base, StockMaster
from app.market.ohlc_overlay import qualified_taiwan_overlay
from app.market.service import list_stock_ohlc_chart_data
from app.market.tw_market_dashboard import build_tw_stock_chart, build_dashboard_moving_average_series
from app.market.tw_market_dashboard_schemas import TaiwanStockChartRead, TaiwanWorkspaceHeaderRead
from app.market.tw_workspace_research import TaiwanWorkspaceResearchRead, TaiwanTechnicalResearchRead
from app.market_data.contracts import QuoteObservation

DAY = date(2026, 11, 12)
BASE_DAY = date(2026, 11, 11)
PRESENTATION = {"trade_date": DAY, "is_current_trading_day": True, "state": "observing"}


def prefix():
    return {"source": "fixture_canonical_1m", "interval": "1m", "effective_interval": "1m",
            "bar_volume_scope": "latest_trade_date_interval_bar_sum",
            "series_coverage": {"trade_date": DAY.isoformat(), "status": "partial",
                "expected_from": f"{DAY}T09:00:00+08:00", "expected_to": f"{DAY}T10:26:00+08:00",
                "expected_bucket_count": 86, "observed_bucket_count": 75, "missing_bucket_count": 11},
            "points": [{"time": (datetime.fromisoformat(f"{DAY}T09:00:00+08:00") + timedelta(minutes=i)).isoformat(),
                        "open": 100 + i, "high": 102 + i, "low": 99 + i, "close": 101 + i,
                        "volume": 1000, "canonical_volume_unit": "shares", "bar_type": "regular_interval",
                        "finalized": True, "is_partial": False, "indicator_eligible": True}
                       for i in range(75)]}


def quote():
    return QuoteObservation.model_validate({
        "instrument": {"market": "TW", "symbol": "2330", "instrument_type": "stock", "venue": "TWSE"},
        "lineage": {"provider": "fixture", "source": "fixture_session_quote", "authority": "exchange",
                    "event_at": f"{DAY}T09:30:00+08:00", "raw_receipt_id": "offline-session-ohlc"},
        "trade_date": DAY, "state": "available", "trade_state": "trade_observed",
        "open_price": 100, "high_price": 105, "low_price": 99, "last_trade_price": 103,
        "cumulative_quantity": {"value": 12000, "unit": "share"},
        "cumulative_scope": "regular_board_lot", "cumulative_event_at": f"{DAY}T09:30:00+08:00",
        "cumulative_freshness": "stale",
    }).model_dump(mode="json")


@pytest.fixture
def isolated_chart():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(StockMaster(stock_id="2330", stock_name="離線測試", market="TWSE", instrument_type="stock", is_active=True))
        db.commit()
        base = [{"time": date(2026, 11, day), "open": 100, "high": 102, "low": 99, "close": 101,
                 "volume": 10000, "official_final": True, "release_status": "released"} for day in (4, 5, 6, 9, 10, 11)]
        with patch("app.market.service._daily_points_with_platform", side_effect=lambda *a, **k: (deepcopy(base), BASE_DAY, None)) as read, \
             patch("app.market.service.expected_daily_research_date", return_value=BASE_DAY), \
             patch("app.market.service.expected_daily_price_date", return_value=BASE_DAY), \
             patch("app.market.service.previous_taiwan_trading_day", return_value=BASE_DAY), \
             patch("app.market.service.taiwan_presentation_session", return_value=PRESENTATION), \
             patch("app.market.tw_market_dashboard.taiwan_presentation_session", return_value=PRESENTATION):
            yield db, read
    engine.dispose()


def typed_chart(db, timeframe, intraday):
    with patch("app.market.service.get_intraday_trend", return_value=intraday), \
         patch("app.market.tw_market_dashboard.get_market_intraday_history", return_value=intraday):
        return TaiwanStockChartRead.model_validate(build_tw_stock_chart(db, stock_id="2330", timeframe=timeframe, bars=90)).model_dump(mode="json")


def test_service_dashboard_schema_separate_display_from_completed_technical(isolated_chart):
    db, read = isolated_chart
    daily = typed_chart(db, "daily", prefix())
    chart = daily["chart"]
    assert read.call_args.kwargs["end_date"] == BASE_DAY  # release owner stays unchanged
    assert chart["latest_data_date"] == chart["base_latest_data_date"] == chart["latest_finalized_data_date"] == str(BASE_DAY)
    assert chart["base_official_final"] is True
    assert chart["display_latest_data_date"] == str(DAY) and chart["display_has_provisional"]
    assert chart["release_status"] == "intraday_provisional" and chart["trading_scope"] == "regular_session"
    assert chart["official_final"] is False and chart["decision_usable"] is False and chart["data_quality"] == "partial"
    point = chart["points"][-1]
    assert point["time"] == str(DAY) and point["close"] == 175 and point["volume"] == 75000
    assert point["indicator_eligible"] is False and point["technical_eligible"] is False
    assert point["is_partial"] is True and point["finalized"] is False
    assert chart["intraday_overlay"]["delayed"] is True
    assert chart["intraday_overlay"]["latest_time"].startswith(f"{DAY}T10:15:00")
    assert all(row["time"] != str(DAY) for row in daily["moving_averages"])
    assert daily["moving_averages"][-1]["ma5"] == 101
    assert build_dashboard_moving_average_series(chart["points"])[-1]["ma5"] == 101
    yesterday = prefix()
    yesterday["points"] = [{**p, "time": p["time"].replace(str(DAY), str(BASE_DAY))} for p in yesterday["points"]]
    today_missing = typed_chart(db, "today", yesterday)
    assert today_missing["intraday_chart"]["trade_date"] == str(DAY)
    assert today_missing["intraday_chart"]["status"] == "missing" and not today_missing["intraday_chart"]["points"]
    assert not today_missing["moving_averages"]
    assert today_missing["intraday_chart"]["previous_session"]["trade_date"] == str(BASE_DAY)
    today_partial = typed_chart(db, "today", prefix())
    assert today_partial["intraday_chart"]["series_coverage"]["observed_bucket_count"] == 75
    stale_quote = typed_chart(db, "daily", {"canonical_observation": quote()})
    assert stale_quote["chart"]["intraday_overlay"]["delayed"] is True
    assert stale_quote["chart"]["intraday_overlay"]["latest_time"].startswith(f"{DAY}T09:30:00")
    export = os.environ.get("OMI_UX_CHART_FIXTURE")
    if export:
        header = TaiwanWorkspaceHeaderRead.model_validate({
            "generated_at": f"{DAY}T10:26:00+08:00", "session": {**PRESENTATION, "phase": "regular",
                "presentation_state": "observing", "next_transition_at": f"{DAY}T13:30:00+08:00"},
            "freshness": {"status": "fresh", "source": "offline_fixture", "newest_as_of": f"{DAY}T10:26:00+08:00"},
            "resolved_indices": [{"index_id": "TAIEX", "market": "TWSE", "status": "partial", "value": 23000,
                "previous_close": 22900, "change": 100, "change_pct": 0.44, "event_time": f"{DAY}T10:26:00+08:00",
                "trade_date": DAY, "source": "offline_fixture", "authority": "provider", "finalization": "intraday",
                "official_source": False, "official_close_confirmed": False, "provisional_estimate": False,
                "selection_reason": "OFFLINE_FIXTURE", "resolution_version": "fixture.v1", "resolution_id": "fixture-index",
                "official_close_status": "pending", "official": False, "provisional": True, "decision_usable": False,
                "quote_semantics": "intraday", "delivery_status": "available"}], "resolved_breadth": {},
        }).model_dump(mode="json")
        completed = {"time": str(BASE_DAY), "close": 101, "bar_status": "completed", "ma": {"ma20": 100, "ma60": 102},
                     "rsi": {"rsi14": 51}, "macd": {"histogram": 0.2}, "kd": {"k9": 52, "d9": 50}}
        research_daily = TaiwanTechnicalResearchRead(stock_id="2330", timeframe="daily", max_bytes=65536,
            technical={"stock_id": "2330", "status": "ready", "decision_usable": True,
                "timeframes": {"daily": {"completed": completed, "decision_usable": True,
                    "period": {"status": "completed"}, "input_quality": {"decision_usable": True}}}},
            technical_summary={**completed, "basis": "daily_indicator"}).model_dump(mode="json")
        research_today = TaiwanWorkspaceResearchRead.model_validate({"stock_id": "2330", "timeframe": "today",
            "technical_summary": {**completed, "basis": "daily_background"},
            "technical": {"kind": "stock", "stock_id": "2330", "timeframe": "today", "phase": "日線背景",
                "confidence": "limited", "generated_at": f"{DAY}T10:26:00+08:00", "title": "離線日線背景",
                "summary": "昨日資料不得充當今日盤中結論", "score": None, "status": "partial", "decision_usable": False,
                "value_label": "日線背景", "rows": [], "data": {"daily_background": completed}}
        }).model_dump(mode="json")
        Path(export).write_text(json.dumps({"daily": daily, "today_missing": today_missing,
            "today_partial": today_partial, "stale_quote": stale_quote, "final": typed_chart(db, "daily", {}),
            "header": header, "research_daily": research_daily, "research_today": research_today}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("defect", ["opening", "interior", "duplicate", "cumulative", "price_only", "yesterday", "no_volume", "marker"])
def test_prefix_requires_opening_and_no_interior_gaps(defect):
    data = prefix()
    if defect == "opening": data["points"].pop(0)
    elif defect == "interior": data["points"].pop(7)
    elif defect == "duplicate": data["points"].append(data["points"][2])
    elif defect == "cumulative": data["bar_volume_scope"] = "regular_board_lot_cumulative"
    elif defect == "price_only": data["points"][0].pop("open")
    elif defect == "yesterday": data["series_coverage"]["trade_date"] = str(BASE_DAY)
    elif defect == "no_volume": data["points"][0]["volume"] = None
    else: data["points"][0]["bar_type"] = "official_close_marker"
    assert qualified_taiwan_overlay(data, session_date=DAY) is None


@pytest.mark.parametrize("field,value", [("open_price", None), ("high_price", 90), ("trade_date", "2026-11-11"),
    ("cumulative_scope", "unknown"), ("trade_state", "indicative"), ("state", "unavailable"),
    ("cumulative_event_at", "2026-11-12T09:29:00+08:00")])
def test_quote_cannot_invent_session_ohlcv(field, value):
    observation = quote()
    observation[field] = value
    assert qualified_taiwan_overlay({"canonical_observation": observation}, session_date=DAY) is None


def test_explicit_history_cutoff_never_adopts_today(isolated_chart):
    db, _ = isolated_chart
    with patch("app.market.service.get_intraday_trend", return_value=prefix()):
        chart = list_stock_ohlc_chart_data(db, "2330", include_intraday=True, to_date=BASE_DAY)
    assert chart["intraday_overlay"] is None and chart["points"][-1]["time"] == BASE_DAY
