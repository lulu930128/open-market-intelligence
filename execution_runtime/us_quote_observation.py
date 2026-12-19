"""Public USQuote v1 evidence only. No order, strategy, journal or login capability."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import re
from threading import Lock
from time import perf_counter_ns, sleep
from zoneinfo import ZoneInfo

from execution.validation import require
from .kgi import get, price_observation
from .us_contracts import us_symbol

FIELDS = ("datetime delay_time trading_session suspend simtrade open high low close volume "
          "total_volume best_bid_price best_bid_volume best_ask_price best_ask_volume amount").split()


def now():
    return datetime.now(timezone.utc)


def public(value):
    value = getattr(value, "value", value)
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, Decimal)):
        return str(value)
    return None


def code(value):
    value = public(value) or ""
    return value if re.fullmatch(r"[A-Z0-9_]+", value) else None


def number(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() else None
    except InvalidOperation:
        return None


def matches(label, symbol):
    parts = label.split(".", 2)
    return len(parts) == 3 and ((parts[0] == "qtAllv1" and parts[2] == symbol)
                               or parts == ["qtAll", symbol, "v1"])


def clock_offsets(value, received):
    """Compare naive wall times without assigning a source zone or promoting them."""
    if not value:
        return None
    try:
        stamp = (datetime.strptime(value, "%Y%m%d%H%M%S") if value.isdigit() and len(value) == 14
                 else datetime.fromisoformat(value))
    except ValueError:
        return None
    if stamp.tzinfo:
        return {"explicit_offset": (received - stamp).total_seconds()}
    return {zone: (received - stamp.replace(tzinfo=ZoneInfo(zone))).total_seconds()
            for zone in ("America/New_York", "UTC", "Asia/Taipei")}


def normalize(raw, received, previous, last_source):
    total = number(raw["total_volume"])
    if total is not None and (total < 0 or total != int(total)):
        total = None
    progress = total is not None and previous is not None and total > previous
    offsets = clock_offsets(raw["datetime"], received)
    age = (offsets or {}).get("explicit_offset")
    basis = "EXPLICIT_OFFSET"
    if age is None and raw["datetime"] and len(raw["datetime"]) == 14 and raw["datetime"].isdigit():
        age = (offsets or {}).get("America/New_York")
        basis = "USQUOTE_NY_WALL_CLOCK"
    source = received - timedelta(seconds=age) if age is not None else None
    ordered = source is not None and last_source is not None and source >= last_source
    result = {"received_at": received.isoformat(), "source_time": raw["datetime"],
              "candidate_age_seconds": offsets, "source_nondecreasing": ordered if source is not None else None,
              "eligible_regular_stop": False, "stop_reason": "SESSION_UNPROVEN_OBSERVATION_ONLY",
              "source_time_basis": basis if age is not None else None,
              "session_code": raw["trading_session"], "session": "UNKNOWN",
              "cumulative_progress": progress, "native_trade": None, "qualified_trade": None}
    for name in ("close", "volume", "total_volume", "delay_time", "best_bid_price",
                 "best_bid_volume", "best_ask_price", "best_ask_volume"):
        n = number(raw[name])
        result[name] = str(n) if n is not None else None
    result["trade_activity"] = bool(progress and (number(raw["volume"]) or 0) > 0
                                    and (number(raw["close"]) or 0) > 0)
    if not progress:
        result["reason"] = "BASELINE_OR_NO_VOLUME_PROGRESS"
    elif age is not None and -1 < age < 0 and basis == "USQUOTE_NY_WALL_CLOCK":
        result["reason"] = "AWAITING_SOURCE_SECOND"
    elif raw["simtrade"] not in (None, "0", "False"):
        result["reason"] = "SIMULATED_OR_UNKNOWN"
    else:
        try:
            trade = price_observation(raw, received, market="US", regular_only=False)
        except (ValueError, ArithmeticError, RuntimeError) as exc:
            result["reason"] = getattr(exc, "code", type(exc).__name__)
        else:
            result["native_trade"] = trade
            if not ordered:
                result["reason"] = "SOURCE_BASELINE_OR_REGRESSION"
            else:
                result.update(qualified_trade=trade["price"], reason="FRESH_TRADE_PROGRESS")
    if source is not None and age >= 0:
        last_source = source if last_source is None else max(last_source, source)
    return result, total if previous is None else max(previous, total or 0), last_source


class Sample:
    def __init__(self, symbol):
        self.symbol = symbol
        self.lock = Lock()
        self.open = True
        self.rows, self.events, self.errors = [], [], []

    def tick(self, event, connected):
        start = perf_counter_ns()
        received = now()
        with self.lock:
            if not self.open:
                return
            try:
                raw = {k: public(get(event, k)) for k in FIELDS}
                raw["symbol"] = self.symbol
                self.rows.append((received, raw, connected, perf_counter_ns() - start))
            except Exception as exc:
                self.errors.append(type(exc).__name__)

    def event(self, event):
        with self.lock:
            if not self.open:
                return
            info = get(event, "info") or {}
            label = get(info, "sub_id") or get(info, "subscription_id") or ""
            scoped = isinstance(label, str) and matches(label, self.symbol)
            self.events.append({"received_at": now().isoformat(), "event": code(get(event, "event_code")),
                                "response": code(get(event, "respond_code")),
                                "scope": "SYMBOL" if scoped else "CHANNEL_OR_UNATTRIBUTED"})

    def finish(self):
        with self.lock:
            self.open = False
        rows, times, previous, last_source = [], [], None, None
        for received, raw, connected, elapsed in self.rows:
            normalized, previous, last_source = normalize(raw, received, previous, last_source)
            normalized["session_connected"] = connected
            if not connected:
                normalized.update(native_trade=None, qualified_trade=None, reason="SESSION_DISCONNECTED")
                previous = last_source = None
            rows.append({"raw": raw, "normalized": normalized})
            times.append(elapsed)
        times.sort()
        denied = any(e["scope"] == "SYMBOL" and e["response"] in ("S004", "Q011", "Q009") for e in self.events)
        return {"callbacks": rows, "events": self.events, "errors": self.errors,
                "callback_count": len(rows), "raw_quote_observed": bool(rows),
                "eligible_regular_stop_count": 0,
                "native_count": sum(r["normalized"]["native_trade"] is not None for r in rows),
                "subscription_ok_event": any(e["scope"] == "SYMBOL" and e["event"] == "EVENT_SUBSCRIBE_OK"
                                             for e in self.events),
                "trade_activity_count": sum(r["normalized"]["trade_activity"] for r in rows),
                "volume_advances": sum(r["normalized"]["cumulative_progress"] for r in rows),
                "qualified_count": sum(r["normalized"]["qualified_trade"] is not None for r in rows),
                "book_count": sum(any((number(r["raw"][k]) or 0) > 0 for k in
                                      ("best_bid_price", "best_ask_price")) for r in rows),
                "entitlement": "DENIAL_OBSERVED" if denied else "UNKNOWN",
                "handshake_observed": any(e["event"] in ("EVENT_CONNECTED", "EVENT_RECONNECTED") for e in self.events),
                "snapshot_ns": {"median": times[len(times)//2], "p95": times[(95*len(times)-1)//100],
                                "max": times[-1]} if times else None}


def observe(runtime, symbol, seconds, *, wait=sleep):
    us_symbol(symbol)
    require(type(seconds) is int and seconds > 0, "INVALID_SAMPLE_DURATION")
    owner = runtime.session
    sample = Sample(symbol)
    result = dict(source="KGI.USQuote.All.v1", symbol=symbol, seconds=seconds,
                  subscription="NOT_REQUESTED", release="NOT_OWNED", order_effects="NOT_REQUESTED")
    registered = attempted = False
    try:
        with runtime.foreground_operation("us-quote-subscribe"), owner._lock:
            binding = owner._active(require_date=False)
            quote = binding.api.USQuote
            generation = owner.generation
            key = generation, symbol
            require(key not in owner._us_observers, "OBSERVATION_ALREADY_ACTIVE")
            result.update(generation=generation, started_at=now().isoformat())
            owner._us_observers[key] = sample
            registered = True
            try:
                owner._attach_us_quotes(quote)
                prior = set(quote.get_subscriptions())
                before = any(matches(x, symbol) for x in prior)
                result["registered_before"] = before
                if before or key in owner._us_price_symbols:
                    result["subscription"] = "SHARED"
                else:
                    attempted = True
                    result["subscription"] = "CALL_UNKNOWN"
                    reply = quote.subscribe_all(symbol)
                    result["subscription"] = "RETURNED"
                    result["sdk_return"] = None if reply is None else type(reply).__name__
                after = set(quote.get_subscriptions())
                result["new_local_labels"] = len(after - prior)
                result["registered_after"] = any(matches(x, symbol) for x in after)
            except Exception as exc:
                sample.errors.append(type(exc).__name__)
        # Never hold the foreground lane, SDK lock or a Journal transaction while sampling.
        wait(seconds)
    finally:
        if registered:
            with owner._lock:
                result["same_session"] = owner.generation == generation and owner.connected
                if attempted:
                    result["release"] = "UNKNOWN"
                    try:
                        if owner.generation != generation:
                            result["release"] = "GENERATION_CHANGED"
                        elif not owner.connected:
                            result["release"] = "SESSION_DISCONNECTED"
                        elif key in owner._us_price_symbols:
                            result["release"] = "RETAINED_FOR_STRATEGY"
                            owner._us_owned_labels.update(x for x in quote.get_subscriptions() if matches(x, symbol))
                        else:
                            labels = [x for x in quote.get_subscriptions() if matches(x, symbol)]
                            for label in labels:
                                quote.unsubscribe(label)
                            remaining = any(matches(x, symbol) for x in quote.get_subscriptions())
                            result["release"] = ("STILL_REGISTERED" if remaining else
                                                 "REMOVED_LOCALLY" if labels else "NO_LOCAL_LABEL")
                    except Exception as exc:
                        sample.errors.append(type(exc).__name__)
                owner._us_observers.pop(key)
    return dict(result, ended_at=now().isoformat(), **sample.finish())
