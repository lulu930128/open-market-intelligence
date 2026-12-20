"""Same-session TAIFEX daily monthly contracts, independent of the continuous chart."""
from datetime import date
import re
from typing import Literal

from pydantic import BaseModel

from app.market.tw_futures import (
    TAIFEX_DAILY_PROVIDER, list_taiwan_futures_daily_bars,
    normalize_taiwan_futures_symbols, resolve_taiwan_futures_daily_refresh_window,
)


class ContractMonth(BaseModel):
    contract_month: str
    contract_symbol: str
    close_price: float | None
    settlement_price: float | None
    close_spread: float | None
    settlement_spread: float | None
    total_volume: int | None
    open_interest: int | None


class ContractMonths(BaseModel):
    symbol: str
    provider: str
    expected_date: date
    trade_date: date | None
    front_month: str | None
    status: Literal["missing", "current", "stale"]
    quality: Literal["missing", "partial", "complete"]
    rows: list[ContractMonth]
    limitations: list[str]


def read_contract_months(db, symbol, *, end_date=None):
    symbol = normalize_taiwan_futures_symbols([symbol])[0]
    end = resolve_taiwan_futures_daily_refresh_window(end_date=end_date)["effective_end_date"]
    bars = list_taiwan_futures_daily_bars(db, symbol=symbol, active_only=False, end_date=end, limit=32)
    day = max((b.trade_date for b in bars), default=None)
    current = [b for b in bars if b.trade_date == day]
    months = sorted((b for b in current if re.fullmatch(r"[0-9]{4}(0[1-9]|1[0-2])", b.contract_month)),
                    key=lambda b: b.contract_month)
    front = months[0] if months else None
    def spread(price, base):
        return round(price - base, 6) if price is not None and base is not None else None
    rows = [ContractMonth(contract_month=b.contract_month, contract_symbol=b.contract_symbol,
                          close_price=b.close_price, settlement_price=b.settlement_price,
                          close_spread=spread(b.close_price, front.close_price),
                          settlement_spread=spread(b.settlement_price, front.settlement_price),
                          total_volume=b.total_volume, open_interest=b.open_interest) for b in months]
    partial = len(rows) < 2 or len(rows) != len(current) or any(
        None in (r.close_price, r.settlement_price, r.total_volume, r.open_interest) for r in rows)
    return ContractMonths(symbol=symbol, provider=TAIFEX_DAILY_PROVIDER, expected_date=end,
                          trade_date=day, front_month=front.contract_month if front else None,
                          status="missing" if not rows else "current" if day == end else "stale",
                          quality="missing" if not rows else "partial" if partial else "complete",
                          rows=rows, limitations=["DAILY_ONLY", "SPREAD_MINUS_EARLIEST_OBSERVED_MONTH",
                                                 "FIELD_QUALITY_ONLY_LISTING_COVERAGE_UNVERIFIED"]
                          ).model_dump(mode="json")
