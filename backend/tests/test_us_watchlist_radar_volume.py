from app.us_market import watchlist_operations as us_watchlist_operations
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.ai.data_quality_contract import _unit_summary


@pytest.mark.parametrize("lag,invalid,retained", [
    (0, False, 60), (39, False, 60), (40, False, 500),
    (100, False, 500), (0, True, 500),
])
def test_full_radar_resolution_precedes_history_projection(lag, invalid, retained):
    start = date(2024, 1, 2)
    days = [start + timedelta(days=i) for i in range(800) if (start + timedelta(days=i)).weekday() < 5][:500]
    history = [
        dict(start_at=str(day), open_price=i + 10, high_price=i + 14, low_price=i + 9,
             close_price=i + 11, volume=100 + i, volume_unit="share", source="daily")
        for i, day in enumerate(days)
    ]
    if invalid:
        history[-3]["close_price"] = None
    ranking = {"results": [dict(symbol="ABC", trade_date=days[-1], volume=800, volume_unit="share",
                                volume_trade_date=days[-1-lag], volume_source="ranking.daily")]}
    deps = SimpleNamespace(resolved_daily_batch_loader=lambda **_: {"ABC": {"bars": history}})
    args = dict(db=None, group_id=9, mode="all", calculation_limit=500)
    sizes = []

    def read_many(*, symbols, bars, project, **kwargs):
        assert symbols == ("ABC",) and bars == 500
        daily = SimpleNamespace(identity=SimpleNamespace(instrument=SimpleNamespace(symbol="ABC")),
                                projection={"bars": history})
        result = project(daily)
        sizes.append(len(result["bars"]))
        return {"ABC": result}

    with patch.object(us_watchlist_operations, "get_us_watchlist_ranking", return_value=ranking):
        with patch.object(us_watchlist_operations, "_us_watchlist_workflow_dependencies", return_value=deps):
            expected = us_watchlist_operations.get_us_watchlist_technical_radar(**args)
        with patch.object(us_watchlist_operations.USDailyOhlcvPlatform, "read_many", side_effect=read_many):
            actual = us_watchlist_operations.get_us_watchlist_technical_radar(**args)
    assert sizes == [retained]
    assert expected == actual
    assert len(history) == 500


def radar_row(*, rank_volume, rank_unit, history_unit="share", history_count=2, volume_day=1):
    history = [
        {"start_at": f"2026-12-0{i+1}T00:00:00", "open_price": "10", "high_price": "11",
         "low_price": "9", "close_price": "10", "volume": str(100 + i),
         "volume_unit": history_unit, "source": "history.daily"}
        for i in range(history_count)
    ]
    ranking = {"results": [{"symbol": "ABC", "trade_date": date(2026, 12, 2), "volume": rank_volume,
                            "volume_unit": rank_unit, "volume_source": "ranking.daily",
                            "volume_trade_date": date(2026, 12, volume_day), "volume_semantics": "completed_daily",
                            "selected_source": "price.quote"}]}
    deps = SimpleNamespace(resolved_daily_batch_loader=lambda **_: {"ABC": {"bars": history}})
    with patch.object(us_watchlist_operations, "get_us_watchlist_ranking", return_value=ranking), \
         patch.object(us_watchlist_operations, "_us_watchlist_workflow_dependencies", return_value=deps):
        radar = us_watchlist_operations.get_us_watchlist_technical_radar(None, group_id=9, mode="all")
    from app.routers.us_market import router
    route = next(route for route in router.routes if route.path.endswith("/{group_id}/radar"))
    return route.response_model.model_validate(radar).model_dump()["results"][0]


@pytest.mark.parametrize("rank_volume,unit,volume,source,day", [
    (0, "share", 0, "ranking.daily", 1),
    (None, None, 101, "history.daily", 2),
])
def test_radar_retains_selected_volume_evidence(rank_volume, unit, volume, source, day):
    row = radar_row(rank_volume=rank_volume, rank_unit=unit)
    assert (row["volume"], row["volume_unit"], row["volume_source"], row["volume_trade_date"]) == (
        volume, "share", source, date(2026, 12, day))
    assert row["volume_semantics"] == "completed_daily"


def test_no_history_does_not_invent_terminal_bar_evidence():
    row = radar_row(rank_volume=None, rank_unit="share", history_count=1)
    assert row["bucket"] == "no_data"
    assert row["volume"] is row["volume_unit"] is row["volume_source"] is row["volume_trade_date"] is None


@pytest.mark.parametrize("rank_unit,history_unit", [(None, "share"), ("share", "lot")])
def test_incompatible_or_missing_units_cannot_drive_volume_signals(rank_unit, history_unit):
    row = radar_row(rank_volume=500, rank_unit=rank_unit, history_unit=history_unit, volume_day=2)
    assert row["volume"] == 500
    assert row["indicator_snapshot"]["volume"]["volume_ratio"] is None
    assert "volume_expansion" not in row["signal_keys"]


def test_same_unit_and_previous_session_produce_comparable_volume_ratio():
    row = radar_row(rank_volume=500, rank_unit="share", volume_day=2)
    assert row["indicator_snapshot"]["volume"]["volume_ratio"] == 5
    assert "volume_expansion" in row["signal_keys"]


def test_unit_quality_checks_each_us_watchlist_row_without_counting_snapshot_containers():
    payload = {"results": [{"volume": 100, "volume_unit": "share"}, {"volume": 0}]}
    assert _unit_summary(payload, check_result_volume_units=True)["missing_volume_unit"]
    empty = {"results": [{"volume": None, "indicator_snapshot": {"volume": {"volume": None}}}]}
    assert not _unit_summary(empty, check_result_volume_units=True)["missing_volume_unit"]
