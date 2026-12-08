"""Portfolio-plane dispatcher over market-owned valuation readers."""

from __future__ import annotations

from datetime import datetime
from math import isfinite

from sqlalchemy.orm import Session

from app.jp_market.valuation import read_jp_valuation_price
from app.kr_market.valuation import read_kr_valuation_price
from app.market.portfolio_valuation import read_taiwan_valuation_price
from app.market_data.valuation import ValuationPriceEvidence
from app.us_market.valuation import read_us_valuation_price


_READERS = {
    "tw": read_taiwan_valuation_price,
    "us": read_us_valuation_price,
    "jp": read_jp_valuation_price,
    "kr": read_kr_valuation_price,
}


def value_position(*, side: str | None, quantity: float | None, price: float | None,
                   cost_amount: float | None) -> dict[str, float | None]:
    """Native-currency exposure and gross trading PnL, before fees or financing."""
    direction = {"long": 1, "short": -1}.get(side)
    gross = (quantity * price if quantity is not None and isfinite(quantity) and quantity >= 0
             and price is not None and isfinite(price) and price > 0 else None)
    signed = direction * gross if gross is not None and direction is not None else None
    cost = cost_amount if cost_amount is not None and isfinite(cost_amount) and cost_amount >= 0 else None
    pnl = direction * (gross - cost) if signed is not None and cost is not None else None
    return {
        "market_value": gross,
        "gross_exposure": gross,
        "signed_exposure": signed,
        "unrealized_pnl": pnl,
        "unrealized_pnl_pct": pnl / cost * 100 if pnl is not None and cost else None,
    }


def read_portfolio_market_valuation(
    db: Session,
    *,
    market: str,
    symbol: str,
    requested_at: datetime,
) -> ValuationPriceEvidence:
    normalized_market = str(market or "").strip().casefold()
    reader = _READERS.get(normalized_market)
    if reader is None:
        raise ValueError("portfolio valuation market must be one of: tw, us, jp, kr")
    return reader(
        db,
        symbol=str(symbol or "").strip().upper(),
        requested_at=requested_at,
    )


__all__ = ["read_portfolio_market_valuation", "value_position"]
