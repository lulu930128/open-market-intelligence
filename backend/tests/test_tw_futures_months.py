from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.market import tw_futures_months as owner
from app.ai.market_context.taiwan_futures import _compact_derivatives_summary


@pytest.mark.parametrize("symbol", ["TXF", "MXF", "TMF"])
def test_months_do_not_mix_dates_or_settlement_and_close(symbol):
    day = date(2026, 7, 14)
    def bar(month, price, settlement, basis=day):
        return SimpleNamespace(contract_month=month, contract_symbol=symbol+month, trade_date=basis,
                               close_price=price, settlement_price=settlement,
                               total_volume=0, open_interest=None)
    with patch.object(owner, "list_taiwan_futures_daily_bars", return_value=[
            bar("202609", 107, 104), bar("202608", 100, None),
            bar("202607", 92, 94, date(2026, 7, 13))]) as read:
        curve = owner.read_contract_months(None, symbol, end_date=date(2026, 7, 15))
    assert not read.call_args.kwargs["active_only"]
    assert curve["front_month"] == "202608"
    assert curve["status"] == "stale" and curve["quality"] == "partial"
    assert curve["rows"][1]["close_spread"] == 7
    assert curve["rows"][1]["settlement_spread"] is None
    assert curve["rows"][0]["total_volume"] == 0 and curve["rows"][0]["open_interest"] is None
    assert _compact_derivatives_summary({"contract_months": curve})["contract_months"] == curve


def test_missing_contracts():
    with patch.object(owner, "list_taiwan_futures_daily_bars", return_value=[]):
        curve = owner.read_contract_months(None, "TXF")
    assert curve["rows"] == [] and curve["status"] == "missing" and not curve["front_month"]
