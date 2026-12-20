"""Read-side of one owner-managed SuperPy FutQuote lease. No login or subscription."""
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
import re
from threading import Lock
from zoneinfo import ZoneInfo


_TZ = ZoneInfo("Asia/Taipei")


@dataclass(frozen=True)
class FuturesTick:
    contract: str
    month: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    total_volume: int


def decode_tick(data) -> FuturesTick:
    """Parse Tick_Future_v0 only, never substitute a bid or a no-trade zero."""
    if data.exchange != "TAIFEX" or not re.fullmatch(r"TXF[A-L][0-9]", data.symbol):
        raise ValueError("CONTRACT")
    if not re.fullmatch(r"[0-9]{14}", data.datetime):
        raise ValueError("TIME")
    stamp = datetime.strptime(data.datetime, "%Y%m%d%H%M%S").replace(tzinfo=_TZ)
    month = ord(data.symbol[3]) - ord("A") + 1
    year = stamp.year + (int(data.symbol[4]) - stamp.year) % 10
    if not 0 <= (year-stamp.year)*12 + month-stamp.month <= 12:
        raise ValueError("MATURITY")
    prices = (data.open, data.high, data.low, data.close)
    if any(type(x) not in (int, float) or not isfinite(x) or x <= 0 or x % 1 for x in prices):
        raise ValueError("TXF_PRICE")
    if not (data.low <= data.close <= data.high and data.low <= data.open <= data.high):
        raise ValueError("OHLC")
    if (type(data.volume) is not int or type(data.total_volume) is not int
            or not 0 < data.volume <= data.total_volume):
        raise ValueError("VOLUME")
    return FuturesTick(data.symbol, f"{year:04d}{month:02d}", stamp, *prices, data.volume, data.total_volume)


class KgiFuturesFeed:
    """Dedicated callback target. Discard this instance when a lease ends."""

    def __init__(self):
        self._lock = Lock()
        self._tick = None
        self._state = "FUTURES_LEASE_REQUIRED"

    def bind(self, api, *, entitlement_verified: bool):
        """Explicit owner operation on a dedicated API.FutQuote, before subscription."""
        if entitlement_verified is not True:
            raise PermissionError("FUTURES_ENTITLEMENT_UNVERIFIED")
        fut_quote = getattr(api, "FutQuote", None)
        if not all(callable(getattr(fut_quote, name, None))
                   for name in ("set_cb_tick", "subscribe_tick", "get_subscriptions", "unsubscribe")):
            raise TypeError("FUTQUOTE_INTERFACE_REQUIRED")
        with self._lock:
            if self._state != "FUTURES_LEASE_REQUIRED":
                raise RuntimeError("NEW_LEASE_REQUIRED")
            self._state = "AWAITING_TICK"
        try:
            fut_quote.set_cb_tick(self.on_tick)
        except Exception:
            self.close()
            raise RuntimeError("FUTQUOTE_BIND_FAILED") from None

    def close(self):
        with self._lock:
            self._tick = None
            self._state = "LEASE_CLOSED"

    def on_tick(self, data):
        with self._lock:
            if self._state in ("FUTURES_LEASE_REQUIRED", "LEASE_CLOSED"):
                return
            try:
                tick = decode_tick(data)
            except (AttributeError, TypeError, OverflowError, ValueError):
                self._state = "INVALID_TICK"
                return
            if self._tick and self._tick.timestamp > tick.timestamp:
                return
            self._tick = tick
            self._state = "OBSERVED"

    def snapshot(self):
        with self._lock:
            return self._state, self._tick if self._state == "OBSERVED" else None
