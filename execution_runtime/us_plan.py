"""Order admission and regular-session evidence for authorized US equity plans."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_FLOOR
from zoneinfo import ZoneInfo

from market_sessions.us import US_MARKET_TIMEZONE, regular_window
from execution.validation import require
from .contracts import decimal
from .review import stamp


def preorder_open(day):
    # Local submission policy, not an assertion of broker acceptance or trading.
    return datetime.combine(day, time(18), ZoneInfo("Asia/Taipei"))


def rod_release_at(trade_date):
    window = regular_window(date.fromisoformat(trade_date))
    return window[1] + timedelta(hours=1) if window else None


def preorder_allowed(market, now):
    return bool(market.get("preorder_from") and stamp(market["preorder_from"]) <= now
                < stamp(market["windows"]["Shares"][0]))


def valid_limit(value):
    price = decimal(value)
    step = Decimal("0.01") if price >= 1 else Decimal("0.0001")
    return price > 0 and price % step == 0


def current_bid(bid, now):
    # Old journal records have only the source clock. New bids also preserve
    # the arrival clock for the existing five-second local pricing window.
    if not bid:
        return False
    observed = stamp(bid["observed_at"])
    if "received_at" not in bid:
        return 0 <= (now - observed).total_seconds() <= 5
    received = stamp(bid["received_at"])
    bounds = regular_window(observed.astimezone(US_MARKET_TIMEZONE).date())
    return bool(bounds and bounds[0] <= observed <= now < bounds[1]
                and bounds[0] <= received <= now and (now - received).total_seconds() <= 5)


def sell_limit(trigger, bid, now):
    if not trigger or not current_bid(bid, now):
        return None
    floor = Decimal("0.50") if decimal(trigger["price"]) >= 1 else Decimal("0.0001")
    price = decimal(bid["price"])
    if price <= 0:
        return None
    step = Decimal("0.01") if price >= 1 else Decimal("0.0001")
    return str(max(floor, price.quantize(step, rounding=ROUND_FLOOR)))


def session_evidence(t, instrument, environment, now, bid):
    day = now.astimezone(US_MARKET_TIMEZONE).date()
    bounds = regular_window(day)
    if bounds is None or not preorder_open(day) <= now < bounds[1]:
        return None
    window = [x.isoformat() for x in bounds]
    prices = [p["limit_price"] for p in t.spec["targets"]]
    if t.spec["entry_limit"]:
        prices.append(t.spec["entry_limit"])
    return dict(
        symbol=t.key[0],
        trade_date=day.isoformat(),
        windows={"Shares": window},
        preorder_from=preorder_open(day).isoformat(),
        evaluated_at=now.isoformat(),
        valid_until=window[1],
        reasons=[],
        targets={p: valid_limit(p) for p in prices},
        environment=environment,
        instrument_revision=instrument["revision"],
        board_lot=instrument["board_lot"],
        bid=bid,
        route_unverified=True,
    )


def validate_session(m, symbol):
    day = date.fromisoformat(m["trade_date"])
    bounds = regular_window(day)
    # Previously journaled evidence only permits regular-session claims.
    if "preorder_from" in m:
        require(m["preorder_from"] == preorder_open(day).isoformat(), "INVALID_US_PLAN_MARKET")
    require(
        bounds
        and m["symbol"] == symbol
        and m["windows"] == {"Shares": [x.isoformat() for x in bounds]}
        and (preorder_open(day) if "preorder_from" in m else bounds[0]) <= stamp(m["evaluated_at"]) < bounds[1]
        and m["valid_until"] == bounds[1].isoformat()
        and m["board_lot"] > 0
        and m["environment"] in ("OFFLINE", "PRODUCTION"),
        "INVALID_US_PLAN_MARKET",
    )
