from unittest.mock import patch

import pytest

from app.market import price_map_horizons as horizons
from app.routers.market import get_stock_price_map


@pytest.mark.parametrize("frame", ("daily", "weekly", "monthly", "today"))
def test_terminal_reads_exact_selected_map_without_loading_siblings(frame):
    selected = {"reference": {"price": 173, "trade_date": "2026-12-18"}, "basis_revision": "kept",
                "requested_timeframe": frame, "decision_usable": False, "limitations": ["partial"]}
    with patch.object(horizons, "read_tw_stock_price_map", return_value=selected) as read, \
            patch.object(horizons, "read_tunnel_bars", side_effect=AssertionError("unused study")):
        result = get_stock_price_map("2330", candidate_close=None, timeframe=frame, db=None, terminal_view=True)
        assert result is selected
        assert read.call_count == 1
        assert read.call_args.kwargs["timeframe"] == frame
        assert read.call_args.kwargs["now"] is not None


def test_standard_read_still_returns_all_three_scales_and_does_not_change_selected_map():
    selected = {"reference": {"price": 173, "trade_date": "2026-12-18"}, "decision_usable": False}
    with patch.object(horizons, "read_tw_stock_price_map", return_value=selected) as read, \
            patch.object(horizons, "_limits", return_value=["limited"]), \
            patch.object(horizons, "compare_horizons", return_value={"limitations": []}) as compare:
        full = get_stock_price_map("2330", candidate_close=None, timeframe="weekly", db=None)
        assert [call.kwargs["timeframe"] for call in read.call_args_list] == ["weekly", "daily", "monthly"]
        assert len({call.kwargs["now"] for call in read.call_args_list}) == 1
        compare.assert_called_once()
        assert full.pop("horizon_comparison")["limitations"] == ["HISTORY_BASIS_UNAVAILABLE"]
        assert full == selected
