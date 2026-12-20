"""Read-only, completed session context for equities and index research."""
from datetime import date, datetime, timezone
from math import isfinite
from statistics import fmean, pstdev
from typing import Literal

from pydantic import BaseModel
from app.resource_market.contract import list_resource_instruments
from app.resource_market.source_health import daily_bar_data_date, expected_daily_date
from app.resource_market import service

WINDOW = 21


class WatchRow(BaseModel):
    symbol: str
    name: str
    group: Literal["metals", "energy", "fx", "crypto"]
    unit: str | None
    provider: str | None
    instrument: str | None
    resource_key: str | None
    status: Literal["current", "partial", "missing", "stale"]
    expected: date | None
    as_of: date | None
    close: float | None
    change_1: float | None
    change_5: float | None
    change_20: float | None
    low_20: float | None
    high_20: float | None
    trend: Literal["up", "down", "mixed"] | None
    unusual: bool | None
    closes: list[float]
    invalid_ohlc: int


class Watch(BaseModel):
    generated_at: datetime
    items: list[WatchRow]
    limitations: list[str]
    execution_ready: Literal[False] = False


def summarize(*, symbol, name, unit, provider, bars, status, expected, group, resource_key=None,
              instrument=None, invalid_ohlc=0):
    expected = date.fromisoformat(expected) if isinstance(expected, str) else expected
    points = [(d, float(v)) for d, v in bars[-WINDOW:]]
    if any(not isfinite(v) or v <= 0 for _, v in points) or any(
            a[0] >= b[0] for a, b in zip(points, points[1:])):
        points = []
    end = points[-1][0] if points else None
    if not points:
        status = "missing"
    elif expected and end != expected:
        status = "stale"
    elif status == "current" and (not expected or len(points) < WINDOW):
        status = "partial"
    prices = [v for _, v in points]

    def change(n):
        return round(100*(prices[-1]/prices[-n-1]-1), 5) if len(prices) > n else None

    five, twenty = change(5), change(20)
    trend = unusual = None
    if status == "current":
        trend = "up" if min(five, twenty) > 0 else "down" if max(five, twenty) < 0 else "mixed"
        moves = [b/a-1 for a, b in zip(prices, prices[1:])]
        baseline = moves[:-1]
        deviation = pstdev(baseline)
        if deviation > 0:
            unusual = abs(moves[-1]-fmean(baseline)) >= 2*deviation
    return WatchRow(symbol=symbol, name=name, unit=unit, provider=provider, group=group,
                    resource_key=resource_key, instrument=instrument, invalid_ohlc=invalid_ohlc,
                    expected=expected, as_of=end, status=status, close=prices[-1] if prices else None,
                    change_1=change(1), change_5=five, change_20=twenty, trend=trend, unusual=unusual,
                    low_20=min(prices[-20:]) if len(prices)>=20 else None,
                    high_20=max(prices[-20:]) if len(prices)>=20 else None, closes=prices)


def resource_row(db, item, now):
    coverage = {}
    fx = item.exchange == "FX"
    expected = expected_daily_date(item.exchange, now)
    if fx:
        rows = service.list_fx_daily_closes(db, symbol=item.symbol, limit=WINDOW, coverage=coverage)
        invalid = coverage.get("invalid_close_count", 0)
    else:
        bars = service.list_resource_ohlcv_bars(db, symbols=item.symbol, interval="1d",
                                                limit=WINDOW, coverage=coverage)
        rows = [(daily_bar_data_date(b), b.close_price) for b in bars]
        invalid = coverage.get("invalid_ohlc_count", 0)
    return summarize(symbol=item.symbol, name=item.display_name, unit=item.quote_asset,
                     provider=item.provider, instrument=item.provider_symbol, resource_key=item.key,
                     group="fx" if fx else item.group, expected=expected, bars=list(reversed(rows)),
                     status="partial" if invalid else "current",
                     invalid_ohlc=coverage.get("invalid_ohlc_count", 0))


def read_watch(db):
    from app.crypto_market.observer import read_daily

    now = datetime.now(timezone.utc)
    items = [resource_row(db, item, now) for item in list_resource_instruments()]
    for r in read_daily(db, now):
        items.append(summarize(symbol=r["symbol"], name=r.get("current_ticker") or r["symbol"],
                               unit=r["unit"], provider=r["provider"], group="crypto",
                               instrument=r.get("provider_symbol") or r.get("pair"),
                               bars=r["bars"], status=r["status"], expected=r["expected"]))
    return Watch(generated_at=now, items=items, limitations=[
        "Completed observations only. Returns use 1/5/20 available closes, not calendar days.",
        "Commodity front-month references may roll. FX pairs include inverse directions.",
        "FX uses validated closes only. Crypto sessions use UTC.",
        "Trend requires agreeing 5 and 20 changes. Unusual means at least two population standard deviations from the previous 19 moves.",
        "Observation only. No trade or execution authority.",
    ])
