"""Injected KGI call shapes; no SDK import, login, credentials or default factory.

Order mapping follows manual v2.7. Callback shape is statically checked against
SDK 2.1.0 Order.py; native behavior is deliberately NOT certified by these tests.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from threading import Event, RLock
from uuid import uuid4
import time

from execution.contracts import ExecutionRejected
from execution.validation import identifier, require
from .contracts import BrokerKey, Command, Observation, QueryBatch, ReportDiagnostic, SourceRead, day, decimal, parse_stamp
from .contracts import CancelNotSent, CANCEL_NOT_SENT_REASONS, SUBMIT_NOT_SENT_REASONS, TW_UNALLOCATED_ORDER_IDS, SessionTransportError
from .us_contracts import UsAccountBinding, UsCommand, us_symbol
from . import kgi_quote, kgi_us
from .inventory import (apply_cash_subtotals, resolve_cash_overlap, compare_inventory_lots, credit_inventory_evidence, fill_issue, inventory_evidence,
                        inventory_fill_evidence, inventory_price_demands, inventory_request_evidence,
                        selected_account_ref, sdk_identity)


# v2.7 public_report fields plus fill identity/quantity and source channel.
# Account/person identifiers and free-form ErrMsg are deliberately not copied.
REPORT_FIELDS = (
    "StockID", "Side", "Price", "Qty", "OrdLot", "OrderNo", "OrderFunc",
    "OrdClass", "TimeInForceN", "TradeDate", "BeforeQty", "AfterQty",
    "ErrCode", "ClientOrderTime", "ReportTime", "CNT", "DealQty", "Channel",
)


def get(value, key, default=None):
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def label(value):
    return str(getattr(value, "name", value))


def whole(value):
    number = decimal(value)
    require(number >= 0 and number == number.to_integral_value(), "INVALID_BROKER_QUANTITY")
    return int(number)


def order_price(value):
    # SDK Order.py emits this exact token for MKT callbacks and OrderReport.
    # It is never accepted as a deal price or an outgoing numeric limit.
    return ("0", "MKT") if value == "市價" else (str(decimal(value)), None)


from market_sessions.us import US_MARKET_TIMEZONE, regular_window


def _source_timestamp(raw, received_at, market):
    stamp = get(raw, "datetime")
    if isinstance(stamp, datetime):
        observed = stamp
    else:
        require(stamp is not None, "PRICE_TIME_MISSING")
        stamp = str(stamp)
        try:
            observed = (datetime.strptime(stamp, "%Y%m%d%H%M%S") if len(stamp) == 14 and stamp.isdigit()
                        else datetime.fromisoformat(stamp.replace("Z", "+00:00")))
        except ValueError:
            raise ValueError("PRICE_TIME_INVALID") from None
    time_basis = "SOURCE_TIMESTAMP"
    if observed.tzinfo is None:
        if market == "US":
            # USQuote v1 wall clock matched New York across the recorded regular
            # session. Retain this evidential basis, and independently require
            # regular session, contemporaneous receipt and advancing volume.
            require(len(str(stamp)) == 14 and str(stamp).isdigit(), "SOURCE_TIME_ZONE_UNPROVEN")
            observed = observed.replace(tzinfo=US_MARKET_TIMEZONE)
            time_basis = "USQUOTE_NY_WALL_CLOCK"
        else:
            observed = observed.replace(tzinfo=timezone(timedelta(hours=8)))
    return observed.astimezone(timezone.utc), time_basis, str(stamp)


def price_timestamp(raw, received_at, *, market="TW", fixed_plan=False):
    observed, time_basis, stamp = _source_timestamp(raw, received_at, market)
    age = (received_at - observed).total_seconds()
    require(age >= 0 and (fixed_plan or age <= 5), "PRICE_STALE_OR_FUTURE")
    return observed, time_basis, stamp


def rejected_price_time(raw, received_at, market, generation):
    observed, basis, stamp = _source_timestamp(raw, received_at, market)
    age = (received_at - observed).total_seconds()
    return {"source_time_raw": stamp, "time_basis": basis, "received_at": received_at.isoformat(),
            "age_seconds": age, "direction": "FUTURE" if age < 0 else "STALE",
            "generation": generation, **{k: str(get(raw, k))[:32] for k in
                ("symbol", "delay_time", "simtrade", "suspend", "volume", "total_volume", "odd_lot")}}


def tw_price_symbol(raw):
    symbol = get(raw, "symbol")
    identifier(symbol)
    if symbol.endswith(".Odd"):
        require(get(raw, "odd_lot") in (True, 1, "1"), "PRICE_LOT_SYMBOL_MISMATCH")
        symbol = symbol.removesuffix(".Odd")
        identifier(symbol)
    return symbol


def _quote_delay(raw, fixed_plan):
    delay = decimal(get(raw, "delay_time"))
    require(delay >= 0 and (fixed_plan or delay <= 5), "PRICE_DELAYED_OR_NO_TRADE")
    return delay


def price_session_flags(raw, received_at, *, fixed_plan=False):
    observed, _, _ = price_timestamp(raw, received_at, fixed_plan=fixed_plan)
    _quote_delay(raw, fixed_plan)
    require(all(get(raw, field) in (0, 1, "0", "1", False, True) for field in ("simtrade", "suspend")),
        "PRICE_MAPPING_UNAVAILABLE")
    symbol = tw_price_symbol(raw)
    return {"symbol": symbol, "observed_at": observed.isoformat(),
        "simtrade": get(raw, "simtrade") in (1, "1", True), "suspend": get(raw, "suspend") in (1, "1", True)}


def us_quote_time(raw, processed, received, *, fixed_plan=False):
    us_symbol(get(raw, "symbol"))
    observed, basis, text = price_timestamp(raw, processed, market="US", fixed_plan=fixed_plan)
    window = regular_window(observed.astimezone(US_MARKET_TIMEZONE).date())
    require(window and window[0] <= observed < window[1] and window[0] <= received < window[1],
            "US_REGULAR_SESSION_REQUIRED")
    require(get(raw, "trading_session") in (None, "", "REGULAR"), "US_SESSION_UNQUALIFIED")
    return observed, basis, text


def price_observation(raw, received_at, *, market="TW", regular_only=True, quote_time=None, fixed_plan=False):
    """Preserve both clocks. Only the fixed plan callback admits delayed prints."""
    formal = (get(raw, "simtrade") in (None, 0, "0", False, "False") if market == "US"
              else get(raw, "simtrade") in (0, "0", False))
    require(formal and (get(raw, "suspend") in (0, "0", False) or market == "US" and get(raw, "suspend") is None),
            "PRICE_NOT_FORMAL_TRADE")
    delay = _quote_delay(raw, fixed_plan)
    require(decimal(get(raw, "volume")) > 0, "PRICE_DELAYED_OR_NO_TRADE")
    observed, time_basis, source_time_raw = quote_time or (
        us_quote_time(raw, received_at, received_at, fixed_plan=fixed_plan) if market == "US" and regular_only
        else price_timestamp(raw, received_at, market=market, fixed_plan=fixed_plan))
    symbol = get(raw, "symbol") if market == "US" else tw_price_symbol(raw)
    if market == "US":
        us_symbol(symbol)
    price = decimal(get(raw, "close"))
    total = whole(get(raw, "total_volume"))
    require(total > 0, "PRICE_NO_TRADE_PROGRESS")
    require(price > 0 and (market == "US" or get(raw, "odd_lot") in (True, False, 0, 1, "0", "1")), "PRICE_MAPPING_UNAVAILABLE")
    return {**({"best_bid_price": str(get(raw, "best_bid_price")), "best_bid_volume": str(get(raw, "best_bid_volume"))} if market == "US" else {}),
            "symbol": symbol, "price": str(price), "odd_lot": False if market == "US" else get(raw, "odd_lot") in (True, 1, "1"),
            "observed_at": observed.isoformat(), "received_at": received_at.isoformat(),
            "total_volume": total, "delay_time": str(delay), "age_seconds": (received_at - observed).total_seconds(),
            "source_precision": "SECOND" if len(source_time_raw) == 14 and source_time_raw.isdigit() else "SOURCE_FORMAT",
            "time_basis": time_basis, "source_time_raw": source_time_raw, "source_symbol": get(raw, "symbol"),
            "source": "KGI.USQuote.set_cb_all" if market == "US" else "KGI.Quote.set_cb_all"}


def labels(action, condition, lot):
    action = {"B": "Buy", "S": "Sell"}.get(label(action), label(action))
    condition = {"0": "CASH", "3": "MARGIN", "4": "SHORT_SELLING", "9": "CASH_SELLING"}.get(
        label(condition), label(condition))
    lot = {"0": "Common", "4": "Odd", "1": "Odd_AfterMarket"}.get(label(lot), label(lot))
    require(action in {"Buy", "Sell"} and condition in {"CASH", "MARGIN", "SHORT_SELLING", "CASH_SELLING"}
            and lot in {"Common", "Odd", "Odd_AfterMarket"}, "UNSUPPORTED_BROKER_MAPPING")
    return action, condition, lot


def callback_observation(raw, account_id: str, trade_date: str) -> Observation:
    task, status = label(get(raw, "task")), label(get(raw, "status"))
    if task == "Deal":
        require(status in {"None", "Success"}, "INVALID_DEAL_STATUS")
        kind = "DEAL"
        require(bool(get(raw, "seqno")), "DEAL_ID_UNAVAILABLE")
    elif task == "NewOrder":
        kind = {"Pending": "PENDING", "Success": "ACCEPTED", "Failed": "REJECTED"}.get(status)
    elif task == "CancelOrder":
        kind = {"Pending": "CANCEL_ACK", "Success": "CANCEL_ACK", "Failed": "UNCERTAIN"}.get(status)
    else:
        kind = None
    require(kind is not None, "UNSUPPORTED_CALLBACK")
    key = BrokerKey(account_id, trade_date, str(get(raw, "order_id") or ""))
    action, condition, lot = labels(get(raw, "action"), get(raw, "order_cond"), get(raw, "odd_lot"))
    require(label(get(raw, "time_in_force")) in {"ROD", "0", "R"}, "UNSUPPORTED_TIF")
    price, price_type = (str(decimal(get(raw, "price"))), None) if kind == "DEAL" else order_price(get(raw, "price"))
    stamp = get(raw, "ts")
    # A pre-allocation refusal can carry an empty ReportTime in the SDK event.
    source_time = ("" if kind == "REJECTED" and key.order_id in TW_UNALLOCATED_ORDER_IDS and stamp in (None, "")
                   else parse_stamp(trade_date, stamp))
    observation = Observation(key, kind, "Order.set_event", source_time,
                              str(get(raw, "symbol")), action, condition, lot, str(get(raw, "seqno") or ""),
                              whole(get(raw, "quantity")), price, price_type=price_type)
    observation.validate_order_identity()
    return observation


def report_day(row: dict) -> str:
    raw_date = str(row.get("TradeDate", "")).replace("-", "")
    require(len(raw_date) == 8 and raw_date.isdigit(), "BROKER_DATE_UNAVAILABLE")
    try:
        return day(raw_date[:4] + "-" + raw_date[4:6] + "-" + raw_date[6:])
    except ValueError:
        raise ValueError("BROKER_DATE_INVALID") from None


def report_account_matches(row: dict, account_id: str) -> bool | None:
    # v2.7 public anonymous reports omit Account; the endpoint is account-scoped.
    # A supplied but unreadable cell is unknown, not a proven foreign account.
    account = row.get("Account", account_id)
    return account == account_id if type(account) is str and account else None


def report_observation(row: dict, account_id: str, *, deal: bool, native=False) -> Observation:
    require(report_account_matches(row, account_id) is True, "BROKER_ACCOUNT_MISMATCH")
    trade_date = report_day(row)
    order_id = row.get("OrderNo")
    # 0000 is present in the v2.7 rejected history; it is not an allocated ID.
    require(type(order_id) is str and order_id not in TW_UNALLOCATED_ORDER_IDS, "BROKER_ORDER_ID_UNAVAILABLE")
    key = BrokerKey(account_id, trade_date, order_id)
    key.validate()
    symbol = row.get("StockID")
    identifier(symbol, "BROKER_SYMBOL_UNAVAILABLE")
    action, condition, lot = labels(row.get("Side"), row.get("OrdClass"), row.get("OrdLot"))
    market_fill_id = None
    if deal:
        kind = "DEAL"
        seqno = row.get("CNT")
        require(type(seqno) in {str, int} and bool(seqno), "DEAL_ID_UNAVAILABLE")
        identifier(str(seqno), "DEAL_ID_UNAVAILABLE")
        market_no = row.get("MarketNo")
        if market_no is not None and str(market_no).strip():
            require(type(market_no) in {int, str}, "DEAL_MARKET_ID_INVALID")
            market_fill_id = str(market_no).strip()
            identifier(market_fill_id, "DEAL_MARKET_ID_INVALID")
    else:
        require(str(row.get("TimeInForceN")) in {"R", "ROD", "0"}, "UNSUPPORTED_TIF")
        error = row.get("ErrCode")
        require(error is not None and str(error) != "", "BROKER_REPORT_ERROR_UNAVAILABLE")
        # Failed operations describe an attempted action, not current order
        # truth. Preserve them as diagnostics, including codes other than MAT0095.
        require(str(error) == "0", "BROKER_REPORT_ERROR")
        function = str(row.get("OrderFunc"))
        kind = {"I": "ACCEPTED", "D": "CANCELLED"}.get(function)
        require(kind is not None, "UNSUPPORTED_ORDER_AMENDMENT")
        if kind == "CANCELLED":
            require(whole(row.get("AfterQty")) == 0, "CANCEL_REMAINDER_NOT_ZERO")
    price, price_type = (str(decimal(row.get("Price"))), None) if deal else order_price(row.get("Price"))
    return Observation(key, kind, "Order.ExecReport" if deal else "Account.OrderReport",
                       parse_stamp(trade_date, row.get("ReportTime")), symbol,
                       action, condition, lot, str(row.get("CNT") or ""),
                       whole(row.get("DealQty" if deal else "Qty")), price,
                       None if deal else whole(row.get("AfterQty")),
                       str(row["Channel"]) if row.get("Channel") is not None else None, price_type=price_type,
                       market_fill_id=market_fill_id, order_sequence_only=deal and native and not market_fill_id)


def report_diagnostic(row: dict, account_id: str, *, deal: bool, row_index: int,
                      reason: str) -> ReportDiagnostic:
    try:
        trade_date = report_day(row)
    except ValueError:
        trade_date = None
    return ReportDiagnostic(
        "Order.ExecReport" if deal else "Account.OrderReport", row_index, reason,
        {key: None if row[key] is None else str(row[key]) for key in REPORT_FIELDS if key in row},
        report_account_matches(row, account_id), trade_date)


def records(frame, required):
    require(frame is not None and callable(getattr(frame, "to_dict", None)), "REPORT_UNAVAILABLE")
    require(set(required) <= set(frame.columns), "REPORT_SCHEMA_MISMATCH")
    result = frame.to_dict(orient="records")
    require(type(result) is list and all(type(row) is dict for row in result), "REPORT_SCHEMA_MISMATCH")
    return result


def inventory_categories(rows, columns, *, account_id, queried_at, received_at, date_matches):
    """Project the documented InventorySum(B) fields, without a second query.

    SDK 2.1.0 collects 4310 packets using an idle timeout; its DataFrame
    discards packet completion and has no source timestamp. A returned zero
    is an observed quantity, not proof of a complete empty account.
    """
    parts = {}
    identity_errors = []
    symbols = [r.get("Symbol") for r in rows]
    if any(type(s) is not str or not s for s in symbols):
        identity_errors.append("INVENTORY_SYMBOL_INVALID")
    elif len(set(symbols)) != len(symbols):
        identity_errors.append("INVENTORY_DUPLICATE_SYMBOL")
    for row in rows:
        if report_account_matches(row, account_id) is not True:
            identity_errors.append("INVENTORY_ACCOUNT_MISMATCH" if row.get("Account") else "INVENTORY_ACCOUNT_UNREADABLE")
    if not date_matches:
        identity_errors.append("INVENTORY_SESSION_DATE_MISMATCH")
    try:
        start, end = datetime.fromisoformat(queried_at), datetime.fromisoformat(received_at)
        require(start.tzinfo is not None and end.tzinfo is not None and end >= start,
                "INVENTORY_QUERY_TIME_INVALID")
    except (ValueError, TypeError):
        identity_errors.append("INVENTORY_QUERY_TIME_INVALID")
    for name, suffix, direction in (("cash", "0", "LONG"), ("margin", "3", "LONG"),
                                    ("short_selling", "4", "SHORT_LIABILITY")):
        required = {"Symbol", f"NETQTY{suffix}"}
        if name == "cash":
            required.add("NETQTY9")
        reasons = list(dict.fromkeys(identity_errors))
        missing = sorted(required - set(columns))
        if missing:
            reasons.append("INVENTORY_FIELDS_MISSING:" + ",".join(missing))
        items = []
        if not reasons:
            for row in rows:
                try:
                    total = whole(row.get(f"NETQTY{suffix}"))
                    odd = whole(row.get("NETQTY9")) if name == "cash" else 0
                except (ValueError, TypeError):
                    reasons.append("INVENTORY_QUANTITY_INVALID:" + str(row.get("Symbol")))
                    continue
                item = {"symbol": row["Symbol"], "reported_total_shares": total,
                        "odd_shares": odd, "holding_upper_bound_shares": max(total, odd),
                        "sellable_shares": None, "quality": "PARTIAL"}
                for field, out in ((f"SALEQTY{suffix}", "closeable_shares"),
                                   (f"AORDQTY{suffix}", "orderable_shares"),
                                   *((("SALEQTY9", "odd_closeable_shares"),
                                      ("AORDQTY9", "odd_orderable_shares")) if name == "cash" else ())):
                    try:
                        item[out] = whole(row.get(field))
                    except (ValueError, TypeError):
                        item[out] = None
                        reasons.append("INVENTORY_FIELD_UNAVAILABLE:" + field)
                items.append(item)
        fatal = bool(identity_errors or missing)
        parts[name] = {"quality": "UNKNOWN" if fatal or (rows and not items) else "PARTIAL",
            "source": "Account.InventorySum(B)", "source_as_of": None,
            "queried_at": queried_at, "received_at": received_at,
            "items": None if fatal or (rows and not items) else items, "complete": False,
            "reasons": list(dict.fromkeys([*reasons, "SDK_BATCH_COMPLETENESS_UNAVAILABLE", "SOURCE_AS_OF_UNKNOWN"])),
            "quantity_unit": "SHARES", "time_basis": "BROKER_TODAY_BALANCE_WITHOUT_WATERMARK",
            "direction": direction, "empty_confirmed": None,
            "account_verified": not identity_errors,
            "account_basis": "ROW_AND_SELECTED_SESSION" if rows and all("Account" in r for r in rows) else "SELECTED_SESSION",
            "row_count": len(rows), "fields_present": sorted(set(columns) & {
                "Symbol", "Account", "BrokerID", "NETQTY0", "NETQTY9", "NETQTY3", "NETQTY4", "NETQTY5",
                "SALEQTY0", "SALEQTY9", "SALEQTY3", "SALEQTY4", "AORDQTY0", "AORDQTY9", "AORDQTY3", "AORDQTY4"})}
    return parts


@dataclass(frozen=True)
class SessionBinding:
    api: object
    sdk: object  # constants only; supplied by the operator, never imported here
    account_id: str
    trade_date: str
    current_day: object = None  # native clock guard; fixtures may use historical dates
    cash_inventory_required: bool = False  # native factory always enables; historical engine fixtures do not
    us: UsAccountBinding | None = None
    us_reason: str = "US_DISABLED"
    native_session: bool = False
    disconnect_latch: Event | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Submission:
    order_id: str
    rejected: bool
    not_sent: str | None = None
    original_id: str | None = None
    order_sequences: tuple[tuple[str, str], ...] = ()  # Exact SDK (CNT, RequestId) pairs.


def submission(trade):
    # v2.7 checks NewOrder operations, including the SDK invalid-order bucket.
    order = get(trade, "order")
    require(order is not None and get(trade, "order_status") is not None, "INVALID_TRADE_RESPONSE")
    order_id = str(get(order, "order_id") or "")
    rejected = any(label(get(op, "task")) == "NewOrder" and label(get(op, "status")) == "Failed"
                   for op in get(trade, "operations", []))
    # SDK callbacks mutate the returned Trade in place. 0000 conveys no order
    # identity even if the matching Failed operation has yet to be written.
    return Submission("" if order_id in TW_UNALLOCATED_ORDER_IDS else order_id, rejected)


class KgiSessionOwner:
    """One owner of an injected session; all SDK operations serialize here.

    The factory owns login selection outside this source slice. Reconnect closes
    the old session before creating the next; it never resubmits an order.
    """

    def __init__(self, factory, account_id, trade_date, on_event, on_price=None, on_binding=None, *, startup_id=None,
                 quote_clock=lambda: datetime.now(timezone.utc), market=None):
        self.market = market
        self._factory = factory
        self.account_id, self.trade_date = account_id, day(trade_date)
        self._on_event = on_event
        self._on_price = on_price
        self._on_binding = on_binding
        self._price_symbols = set()
        self._price_priorities = []
        self._price_subscriptions = {}
        self._quote_clock = quote_clock
        self._tw_quote_generation = None
        self._tw_replay_status = None
        self._tw_replay_audit = (0, {})
        self.tw_quote_window = (0, None, True)
        self.tw_quote_lock = RLock()
        self.tw_quote_event = {"state": "UNOBSERVED", "last_event_at": None, "event_count": 0,
                               "sdk_auto_reconnect": False}
        self._us_price_symbols = set()
        self._us_owned_labels = set()
        self._us_replay_status = None
        self._us_audited_replay = 0
        self.us_quote_window = (0, None, True)
        self.us_quote_event = {"state": "UNOBSERVED", "last_event_at": None, "event_count": 0}
        self._us_observers = {}
        self._us_quote_generation = None
        self._us_on_price = None
        self.callback_counts = {"order": 0, "deal": 0, "other": 0}
        self._lock = RLock()
        self._binding = None
        self._pending = {}
        self.tw_session_ref = None
        self.generation = 0
        self.startup_id = startup_id or uuid4().hex
        self.startup_started_at = datetime.now(timezone.utc).isoformat()
        self.inventory_receipt = None  # Replace once under the SDK lock. Readers never acquire that lock.
        self._inventory_reports = None
        self.disconnected = Event()
        self.disconnect_callback_registered = False
        self.order_callback_registered = False
        self.close_unverified = False
        self._us_pending = {}
        self._us_on_event = None
        self.us_callback_registered = False
        self._us_probe_binding = None

    def current_day(self):
        clock = getattr(self._factory, "current_day", None)
        if clock is None and self._binding is not None:
            clock = self._binding.current_day
        return clock() if clock is not None else self.trade_date

    def start(self):
        with self._lock:
            require(self._binding is None, "SESSION_ALREADY_STARTED")
            binding = self._factory()
            require(type(binding) is SessionBinding, "INVALID_SESSION_FACTORY_RESULT")
            self._binding = binding
            try:
                require(type(binding) is SessionBinding and self.account_id in {None, binding.account_id}
                        and binding.trade_date == self.trade_date, "SESSION_BINDING_MISMATCH")
                require(self.market != "TW" or binding.us is None, "COMMAND_SESSION_MISMATCH")
                require(self.market != "US" or binding.us is not None and binding.account_id == binding.us.account_id
                        and binding.us.trade_date == binding.trade_date, "US_CONTEXT_BINDING_CHANGED")
                self.account_id = binding.account_id
                with self.tw_quote_lock:
                    self.generation += 1
                    generation = self.generation
                self.tw_session_ref = uuid4().hex if binding.native_session else None
                self.disconnected = binding.disconnect_latch if binding.disconnect_latch is not None else Event()
                # The installed SDK calls this synchronously with no arguments.
                # Never login, wait, take the SDK lock or touch Journal here.
                def disconnected():
                    if generation == self.generation:
                        self.disconnected.set()
                register = getattr(binding.api, "set_disconnect_cb", None)
                self.disconnect_callback_registered = binding.disconnect_latch is not None
                if not self.disconnect_callback_registered and callable(register):
                    register(disconnected)
                    self.disconnect_callback_registered = True
                if self.disconnected.is_set():
                    raise SessionTransportError("KGI_CONNECT_FAILED")
                if self._on_binding is not None:
                    self._on_binding(binding)
                if self.disconnected.is_set():
                    raise SessionTransportError("KGI_CONNECT_FAILED")
                if self.market == "US":
                    self._attach_us_callback()
                    require(self.us_callback_registered, "US_CALLBACK_REGISTRATION_FAILED")
                    self.order_callback_registered = True
                    return
                # Freeze vendor values before the SDK can mutate a Trade/Event.
                def callback(event):
                    if generation != self.generation:
                        return
                    kind = label(get(event, "task"))
                    key = "deal" if kind == "Deal" else "order" if kind in {"NewOrder", "CancelOrder"} else "other"
                    self.callback_counts[key] += 1
                    self._on_event(event, generation)
                binding.api.Order.set_event(callback)
                self.order_callback_registered = True
                self._attach_us_callback()
                quote = getattr(binding.api, "Quote", None)
                # Do not initialize lazy quote connections for account-only login.
                # Quotes are registered only after an explicit strategy exists.
                if self._on_price is not None and self._price_symbols:
                    self._attach_prices(quote, generation)
            except BaseException:
                self.close()
                raise

    def _attach_us_callback(self):
        binding, generation = self._binding, self.generation
        self.us_callback_registered = False
        if binding.us is None:
            return
        binding.us.validate()
        def us_callback(event):
            if generation == self.generation and self._us_on_event is not None:
                try:
                    value = kgi_us.callback_observation(event, self._binding.us)
                except Exception as exc:
                    value = exc.code if isinstance(exc, ExecutionRejected) else "US_CALLBACK_UNQUALIFIED"
                    if value == "US_FILL_ID_UNQUALIFIED" and get(event, "order_id"):
                        fields = {name: str(get(event, source) or "") for name, source in
                                  (("OrderNo", "order_id"), ("orig_seqnum", "org_seqnum"),
                                   ("symbol", "symbol"), ("trade_date", "ts"), ("exe_price", "price"),
                                   ("exe_qty", "quantity"))}
                        value = ReportDiagnostic("SubOrder.set_event", 0, value, fields, True, None)
                if self.market == "US":
                    kind = label(get(event, "task"))
                    self.callback_counts["deal" if kind == "Deal" else "order" if kind in {"NewOrder", "CancelOrder"} else "other"] += 1
                self._us_on_event(value, generation)
        try:
            binding.api.SubOrder.set_event(us_callback)
            self.us_callback_registered = True
        except Exception:
            # Explicit report queries still work; callback failure does not log out TW.
            self.us_callback_registered = False

    def ensure_us_execution(self):
        require(self.market != "TW", "COMMAND_SESSION_MISMATCH")
        with self._lock:
            b = self._active(require_date=False)
            if b.us is None:
                prepare = getattr(self._factory, "prepare_us_execution", None)
                require(callable(prepare), "US_ACCOUNT_UNAVAILABLE")
                context = prepare(b, self._us_probe_binding)
                self._binding = replace(b, us=context, us_reason=None)
                if self._on_binding is not None:
                    self._on_binding(self._binding)
                self._attach_us_callback()
            self.refresh_market_dates()
            return self._binding.us

    def refresh_market_dates(self):
        """Advance local journal dates without logging out the shared session."""
        with self._lock:
            b = self._binding
            if self.market is not None or b is None or not b.native_session or b.us is None:
                return
            tw_day = self.current_day()
            us_day = b.us.current_day() if b.us.current_day else b.us.trade_date
            if (b.trade_date, b.us.trade_date) != (tw_day, us_day):
                self.trade_date = tw_day
                self._binding = replace(b, trade_date=tw_day, us=replace(b.us, trade_date=us_day))
                if self._on_binding is not None:
                    self._on_binding(self._binding)

    def us_instrument(self, symbol):
        with self._lock:
            b = self._us_active()
            return kgi_us.instrument_snapshot(b.api.SubOrder.contract("dic"), symbol)

    def close(self):
        with self._lock:
            if self._binding is not None:
                with self.tw_quote_lock:
                    self.generation += 1
                    if self._tw_quote_generation is not None:
                        self._tw_quote_status_event({"event_code": "MANUAL_DISCONNECT"}, self.generation)
                    if self._us_quote_generation is not None:
                        self._quote_status_event({"event_code": "MANUAL_DISCONNECT"}, self.generation, us=True)
                self.disconnect_callback_registered = False
                self.order_callback_registered = False
                self.us_callback_registered = False
                try:
                    self._binding.api.logout()
                except BaseException:
                    self.close_unverified = True
                    raise
                self._binding = None
                self._pending.clear()
                self._us_pending.clear()
                self._us_probe_binding = None
                self.close_unverified = False

    def reconnect(self, *, trade_date=None):
        with self._lock:
            self.close()
            if trade_date is not None:
                self.trade_date = day(trade_date)
            self.start()

    def _active(self, *, require_date=True):
        require(self._binding is not None, "SESSION_NOT_STARTED")
        require(not self.disconnected.is_set() and not self.close_unverified, "SESSION_DISCONNECTED")
        require(not require_date or self.date_matches(), "SESSION_DATE_EXPIRED")
        return self._binding

    def needs_reconnect(self):
        # A TW date rollover cannot log out the US binding. TW admission remains
        # blocked until its market-local rollover has been qualified.
        return not self.connected or (not self.date_matches() and
            (self.market is not None or self._binding is None or self._binding.us is None))

    def reassess_blocked(self, code):
        """No login here. Retain the SDK lane and every cleanup/factory latch."""
        with self._lock:
            if self.close_unverified:
                return False
            reassess = getattr(self._factory, "reassess_blocked", None)
            if not callable(reassess):
                return False
            if self._binding is not None:
                # Only a known session-state interruption permits closing an
                # adopted session here. Journal/schema/auth errors stay blocked.
                if code not in {"SESSION_DISCONNECTED", "SESSION_NOT_STARTED"}:
                    return False
            # The native factory verifies its lifetime owner before any cleanup.
            if reassess(code) is not True:
                return False
            if self._binding is not None:
                self.close()
            return True

    def us_status(self):
        b = self._binding
        context = b.us if b else None
        return {"market": "US", "timezone": "America/New_York", "account_bound": context is not None,
                "callback_registered": self.us_callback_registered, "connected": self.connected,
                "date_ready": bool(context and context.date_matches()),
                "ready": bool(context and self.connected and context.date_matches() and
                              context.environment == ("PRODUCTION" if b.native_session else "OFFLINE")),
                "live_execution": "MANUAL" if context else "NOT_BOUND",
                "date_basis": "CLIENT_SUBMISSION_UTC" if b and b.native_session else "FIXTURE",
                "broker_business_date": None,
                "reason": None if context else b.us_reason if b else "SESSION_NOT_STARTED"}

    def us_probe(self, symbol):
        """Explicit account/contract/report diagnostics; never order effects."""
        us_symbol(symbol)
        with self._lock:
            b = self._active(require_date=False)
            require(b.native_session, "US_PROBE_REQUIRES_NATIVE_PRODUCTION")
            if b.us is None and self._us_probe_binding is None:
                prepare = getattr(self._factory, "prepare_us_probe", None)
                require(callable(prepare), "US_PROBE_FACTORY_UNAVAILABLE")
                self._us_probe_binding = prepare(b)
            context = b.us or self._us_probe_binding
            require(type(context) is UsAccountBinding, "US_ACCOUNT_UNAVAILABLE")
            reads = []
            def read(source, operation):
                try:
                    value = operation()
                    reads.append({"source": source, "status": "AVAILABLE"})
                    return value
                except Exception as exc:
                    transport = isinstance(exc, (TimeoutError, ConnectionError))
                    if transport:
                        self.disconnected.set()
                    reads.append({"source": source, "status": "UNAVAILABLE", "reason":
                        exc.code if isinstance(exc, ExecutionRejected) else
                        "SDK_TRANSPORT_FAILED" if transport else "SDK_READ_FAILED"})
                    return None
            instrument = read("SubOrder.contract", lambda: kgi_us.instrument_snapshot(
                b.api.SubOrder.contract("dic"), symbol))
            reports = {}
            for name in ("OrderReport", "ExecReport"):
                rows = read("SubAccount." + name, lambda name=name: records(
                    getattr(b.api.SubAccount, name)(), {"market", "orderno", "trade_date"}))
                reports[name] = {"row_count": len(rows) if rows is not None else None,
                                 "history_complete": False}
            return {"market": "US", "broker_session": "CONNECTED" if self.connected else "DISCONNECTED",
                    "account": "SELECTED_US", "account_selected": True, "symbol": symbol,
                    "instrument": instrument, "reports": reports, "sources": reads,
                    "status": "AVAILABLE" if all(r["status"] == "AVAILABLE" for r in reads) else "PARTIAL",
                    "session_generation": self.generation, "new_login": False,
                    "operational_us_enabled": b.us is not None,
                    "order_effects": "NOT_REQUESTED", "live_execution": "MANUAL" if b.us else "NOT_BOUND"}

    def _us_active(self):
        b = self._active(require_date=False)
        require(b.us is not None, "US_ACCOUNT_UNAVAILABLE")
        return b

    def us_admit(self, command):
        with self._lock:
            b = self._us_active()
            contract = kgi_us.instrument_snapshot(b.api.SubOrder.contract("dic"), command.symbol)
            return kgi_us.order_arguments(command, b.us, contract, b.sdk, native_session=b.native_session)

    def us_submit(self, command, *, before_send=None):
        with self._lock:
            args = self.us_admit(command)
            b = self._us_active()
            if before_send is not None and not before_send():
                return Submission("", False, "US_CAPACITY_OR_PLAN_CHANGED_NOT_SENT")
            trade = b.api.SubOrder.create_order(**args)
            oid, original, rejected = kgi_us.submission_identity(trade)
            self._us_pending[command.execution_id] = trade
            return Submission(oid, rejected, original_id=original or None)

    def us_pending_returns(self):
        with self._lock:
            result = {}
            for execution_id, trade in self._us_pending.items():
                oid, original, rejected = kgi_us.submission_identity(trade)
                result[execution_id] = Submission(oid, rejected, original_id=original or None)
            return result

    def us_order_readback(self, command, *, original_id=None, order_id=None):
        with self._lock:
            b = self._us_active()
            trade = self._us_pending.get(command.execution_id)
            if trade is None and original_id:
                trades = b.api.SubOrder.get_trades()
                require(type(trades) is dict, "US_TRADES_UNAVAILABLE")
                trade = trades.get(original_id)
            if trade is None:
                return {"available": False, "reason": "US_ORDER_NOT_IN_SDK_CACHE", "resend": False}
            result = kgi_us.trade_snapshot(trade, command, original_id=original_id, order_id=order_id)
            # Recovery is by a durable original ID, never by symbol/price/quantity.
            self._us_pending[command.execution_id] = trade
            return result

    def us_query(self, *, partial=False):
        with self._lock:
            b = self._us_active()
            observations, diagnostics, sources, totals, averages = [], [], [], [], []
            for source, method, required in (
                ("SubAccount.OrderReport", b.api.SubAccount.OrderReport,
                 {"customer_id", "market", "orderno", "orig_seqnum", "trade_date"}),
                ("SubAccount.ExecReport", b.api.SubAccount.ExecReport,
                 {"customer_id", "market", "orderno", "trade_date", "exe_qty"})):
                try:
                    rows = records(method(), required)
                except Exception as exc:
                    if not partial:
                        raise
                    sources.append(SourceRead(source, "UNAVAILABLE", reason="SDK_TRANSPORT_FAILED" if
                        isinstance(exc, (TimeoutError, ConnectionError)) else "SDK_READ_FAILED"))
                    continue
                for index, row in enumerate(rows):
                    try:
                        require(source == "SubAccount.OrderReport", "US_FILL_ID_UNQUALIFIED")
                        total = kgi_us.order_total(row, b.us)
                        totals.append(total)
                        averages.append(str(row.get("exe_avg_price") or "") if isinstance(
                            row.get("exe_avg_price"), (str, int, float)) else None)
                        observations.append(kgi_us.report_observation(row, b.us, total=total))
                    except ValueError as exc:
                        reason = exc.code if isinstance(exc, ExecutionRejected) else "US_REPORT_TIME_INVALID"
                        diagnostics.append(kgi_us.diagnostic(row, b.us, source, index, reason))
                sources.append(SourceRead(source, "PARTIAL" if any(d.source == source for d in diagnostics)
                                          else "AVAILABLE", len(rows)))
            return QueryBatch(tuple(observations), frozenset(), 0, diagnostics=tuple(diagnostics),
                              sources=tuple(sources), us_order_totals=tuple(totals),
                              us_display_averages=tuple(averages))

    def us_position_cross_check(self):
        with self._lock:
            rows = records(self._us_active().api.SubOrder.get_position(), {"symbol", "market", "quantity_td"})
            result = {}
            for row in rows:
                if label(row["market"]) == "US":
                    symbol = row["symbol"]
                    us_symbol(symbol)
                    require(symbol not in result, "US_POSITION_AMBIGUOUS")
                    result[symbol] = whole(row["quantity_td"])
            return result

    def us_positions(self):
        """Selected SubAccount position report. No sellable or completeness inference."""
        with self._lock:
            b = self._us_active()
            read = getattr(b.api.SubAccount, "StockPositionReport", None)
            require(callable(read), "US_POSITION_REPORT_UNAVAILABLE")
            rows = records(read(), {"symbol", "Qty", "currency"})
            items, diagnostics = [], []
            for index, row in enumerate(rows):
                try:
                    require(row.get("market", "US") == "US", "US_POSITION_MARKET_MISMATCH")
                    require("customer_id" not in row or b.us.report_account_matches(row["customer_id"]) is True,
                            "BROKER_ACCOUNT_MISMATCH")
                    symbol = row.get("symbol")
                    us_symbol(symbol)
                    quantity = decimal(row["Qty"])
                    require(row["currency"] == "USD", "US_POSITION_CURRENCY_UNVERIFIED")
                    items.append({"symbol": symbol, "currency": "USD", "reported_quantity": str(quantity),
                                  "quantity_basis": "StockPositionReport.Qty", "sellable_shares": None})
                    if row.get("buyqty") is not None:
                        # The SDK labels this as today's buys. Do not add it to Qty.
                        try:
                            items[-1]["same_day_buy_observed"] = decimal(row["buyqty"]) > 0
                        except ValueError:
                            diagnostics.append({"source": "SubAccount.StockPositionReport", "row_index": index,
                                                "reason": "INVALID_US_BUY_QUANTITY"})
                except (TypeError, ValueError) as exc:
                    diagnostics.append({"source": "SubAccount.StockPositionReport", "row_index": index,
                        "reason": exc.code if isinstance(exc, ExecutionRejected) else "INVALID_US_POSITION"})
            return items, diagnostics, len(rows)

    def us_cancel(self, key, command, *, original_id):
        with self._lock:
            b = self._us_active()
            require(b.us.environment == command.environment == ("PRODUCTION" if b.native_session else "OFFLINE"),
                    "US_ENVIRONMENT_MISMATCH")
            # Cancellation uses the durable original ID; no calendar admission
            # or today's date is required for an already-bound historical order.
            original = kgi_us.validate_cancel(b.api.SubOrder.get_trades(), original_id, key, command, b.us)
            returned = b.api.SubOrder.cancel_order(original)
            require(returned is not None, "US_CANCEL_RESPONSE_UNKNOWN")
            return returned

    def date_matches(self):
        binding = self._binding
        return binding is not None and (binding.current_day is None or binding.current_day() == self.trade_date)

    @property
    def connected(self):
        return self._binding is not None and not self.disconnected.is_set() and not self.close_unverified

    @property
    def bound(self):
        return self._binding is not None

    @property
    def cash_inventory_required(self):
        return self._binding is not None and self._binding.cash_inventory_required

    def statement(self, trade_date):
        selected = day(trade_date)
        with self._lock:
            binding = self._active()
            require(selected <= self.trade_date, "BROKER_DATE_INVALID")
            date_arg = selected.replace("-", "")
            frame = binding.api.Account.BalanceStatement("D", date_arg, date_arg)
            rows = records(frame, {"TradeDate", "BS", "Symbol", "QTY", "PRICE"})
            items = []
            for row in rows:
                require(report_day(row) == selected and report_account_matches(row, self.account_id) is True,
                        "STATEMENT_SCOPE_MISMATCH")
                identifier(row["Symbol"])
                items.append({"symbol": row["Symbol"], "side": str(row["BS"]), "quantity": whole(row["QTY"]),
                              "price": str(decimal(row["PRICE"]))})
            return {"source": "Account.BalanceStatement(D)", "trade_date": selected, "rows": items,
                    "complete": False, "broker_order_link": None}

    def _inventory_scope_matches(self, binding, receipt, owner, broker):
        return bool(broker and self.connected and self.date_matches() and self._binding is binding
                    and self.generation == receipt["session_generation"] and self.trade_date == receipt["trade_date"]
                    and getattr(owner, "_account", None) == binding.account_id
                    and str(getattr(owner, "_broker_id", "")) == broker
                    and selected_account_ref(broker, binding.account_id) == receipt["account_ref"])

    def _read_inventory_lots(self, binding, receipt, clock):
        """Independent 4310 A comparison. Never feed lot assumptions into execution or B."""
        started = clock()
        mode = "A"
        result = {"source": "Account.InventorySum(A)", "requested_ftype": mode, "account_ref": receipt["account_ref"],
                  "session_generation": receipt["session_generation"], "trade_date": receipt["trade_date"],
                  "acquisition_started_at": started.isoformat(), "received_at": None, "source_as_of": None,
                  "complete": False, "status": "unavailable", "bound": False, "positions": [], "evidence": {}}
        try:
            query = binding.api.Account.InventorySum
            owner = getattr(query, "__self__", None)
            account = binding.account_id
            broker = str(getattr(owner, "_broker_id", "") or "")
            if not self._inventory_scope_matches(binding, receipt, owner, broker):
                return {**result, "reason_codes": ["LOT_INVENTORY_SCOPE_UNVERIFIED"]}
            old_buffer = getattr(owner, "_p", None)
            failure = []
            try:
                frame = query(mode)
                received = clock()
                rows, columns = records(frame, {"Symbol"}), frame.columns
            except Exception:
                received, rows, columns = clock(), [], ()
                failure.append("LOT_INVENTORY_READ_FAILED")
            result["received_at"] = received.isoformat()
            buffer = getattr(owner, "_p", None)
            packets = tuple(buffer) if isinstance(buffer, list) and buffer is not old_buffer else None
            result["bound"] = bool(self._inventory_scope_matches(binding, receipt, owner, broker)
                                   and packets and received >= started and received.utcoffset() is not None)
            positions, evidence, reasons = inventory_evidence(
                rows, columns, packets, broker=broker, account=account, bound=result["bound"], mode=mode)
            evidence.update(inventory_request_evidence(query, mode))
            compare_inventory_lots(receipt, positions)
            return {**result, "status": "partial" if not failure and result["bound"] else "unavailable",
                    "positions": positions, "evidence": evidence, "reason_codes": failure + reasons}
        except Exception:
            return {**result, "reason_codes": ["LOT_INVENTORY_PROJECTION_FAILED"]}

    def _read_credit_inventory(self, binding, receipt, mode, clock):
        """Keep the 4316 observation independent of 4310 and execution inventory."""
        started = clock()
        result = {"source": f"Account.Inventory({mode})", "requested_ftype": mode,
                  "account_ref": receipt["account_ref"], "session_generation": receipt["session_generation"],
                  "trade_date": receipt["trade_date"], "acquisition_started_at": started.isoformat(),
                  "source_as_of": None, "received_at": None, "bound": False, "complete": False,
                  "status": "unavailable", "rows": [], "packets": [], "packet_correlation": "unverified"}
        try:
            query = getattr(binding.api.Account, "Inventory", None)
            if not callable(query):
                return {**result, "reason_codes": ["CREDIT_INVENTORY_UNAVAILABLE"]}
            owner = getattr(query, "__self__", None)
            account = binding.account_id
            broker = str(getattr(owner, "_broker_id", "") or "")
            if not self._inventory_scope_matches(binding, receipt, owner, broker):
                return {**result, "reason_codes": ["CREDIT_INVENTORY_SCOPE_UNVERIFIED"]}
            result["sdk"] = sdk_identity(query)
            old_buffer = getattr(owner, "_px", None)
            failure = []
            try:
                frame = query(mode)
                received = clock()
                rows = records(frame, {"STOCK"})
            except Exception:
                received, rows = clock(), []
                failure.append("CREDIT_INVENTORY_READ_FAILED")
            result["received_at"] = received.isoformat()
            buffer = getattr(owner, "_px", None)
            packets = tuple(buffer) if isinstance(buffer, list) and buffer is not old_buffer else ()
            if not packets:
                failure.append("SDK_BUFFER_UNAVAILABLE")
            result["bound"] = (self._inventory_scope_matches(binding, receipt, owner, broker)
                               and received >= started and received.utcoffset() is not None)
            projected, raw, reasons = credit_inventory_evidence(
                rows, packets, account=account, broker=broker, bound=result["bound"], mode=mode)
            return {**result, "status": "partial" if not failure and result["bound"] else "unavailable",
                    "account_basis": "SELECTED_SDK_SESSION_BINDING" if result["bound"] else "UNVERIFIED",
                    "rows": projected, "packets": raw, "reason_codes": failure + reasons}
        except Exception:
            return {**result, "reason_codes": ["CREDIT_INVENTORY_PROJECTION_FAILED"]}

    def _read_inventory(self, binding, clock, *, cross_check=False, credit_subtotal=False):
        """Publish a fixed receipt. Only explicit inventory refresh requests the full comparison."""
        query = getattr(binding.api.Account, "InventorySum", None)
        owner = getattr(query, "__self__", binding.api.Account)
        broker = str(getattr(owner, "_broker_id", "") or "")
        account = binding.account_id
        previous = self.inventory_receipt
        seq = previous["snapshot_seq"] + 1 if previous else 1
        started = clock()
        receipt = {"contract_version": "omi.native.inventory.v1", "source": "Account.InventorySum(B)",
                   "requested_ftype": "B", "market": "tw", "trade_date": self.trade_date,
                   "startup_id": self.startup_id, "startup_started_at": self.startup_started_at,
                   "session_generation": self.generation, "snapshot_seq": seq,
                   "snapshot_id": f"{self.startup_id}:{self.generation}:{seq}",
                   "account_ref": selected_account_ref(broker, account) if broker or not binding.native_session else None,
                   "acquisition_started_at": started.isoformat(), "source_as_of": None,
                   "complete": False, "status": "unavailable", "positions": [], "evidence": {},
                   "reason_codes": ["INVENTORY_UNAVAILABLE"]}
        old_buffer = getattr(owner, "_p", None)
        rows, columns, received = [], (), None
        try:
            require(callable(query), "CASH_INVENTORY_UNAVAILABLE")
            frame = query(receipt["requested_ftype"])
            received = clock()
            columns = getattr(frame, "columns", ())
            rows = records(frame, {"Symbol"})
            receipt["status"] = "partial"
            return frame, rows, started.isoformat(), received.isoformat()
        finally:
            received = received or clock()
            receipt["inventory_sum_received_at"] = received.isoformat()
            # The wrapper resets its shared buffer at entry. Never associate a retained
            # previous buffer with this call, even when the SDK raised before sending.
            try:
                buffer = getattr(owner, "_p", None)
                packets = tuple(buffer) if isinstance(buffer, list) and buffer is not old_buffer else None
                bound = (getattr(owner, "_account", None if binding.native_session else account) == account and
                         (bool(broker) or not binding.native_session) and self.connected and self.date_matches()
                         and (not binding.native_session or packets is not None)
                         and received >= started and received.utcoffset() is not None)
                positions, evidence, reasons = inventory_evidence(
                    rows, columns, packets, broker=broker, account=account, bound=bound)
                evidence.update(inventory_request_evidence(query, receipt["requested_ftype"]))
                if receipt["status"] == "unavailable":
                    reasons.append("INVENTORY_UNAVAILABLE")
                receipt.update(positions=positions, evidence=evidence, reason_codes=reasons)
            except Exception:
                # A research projection failure must not change the trading guard's result.
                receipt.update(status="unavailable", positions=[], reason_codes=["INVENTORY_PROJECTION_FAILED"])
            try:
                reports = self._inventory_reports if receipt["status"] == "partial" and bound else None
                fills, limitations, issues = inventory_fill_evidence(receipt, reports, broker)
            except Exception:
                # A malformed supporting report does not invalidate an independent inventory row.
                fills, limitations = [], ["FILL_PROJECTION_FAILED"]
                issues = [fill_issue("FILL_PROJECTION_FAILED")]
            receipt.update(fill_evidence=fills, fill_reason_codes=limitations, fill_issues=issues)
            resolve_cash_overlap(receipt)
            receipt["lot_cross_check"] = self._read_inventory_lots(binding, receipt, clock) if (
                cross_check and receipt["status"] == "partial") else None
            modes = ("M1", "D1", "M", "D") if cross_check else ()
            if not modes and any(row["account_verified"] and row["positive_observed"] and (
                    (credit_subtotal and "CREDIT_QUANTITY_UNIT_UNVERIFIED" in row["reason_codes"])
                    or "CASH_ODD_OVERLAP_UNKNOWN" in row["reason_codes"]
                    or row.get("supporting_fill_ids")) for row in receipt["positions"]):
                modes = ("M",)
            receipt["inventory_cross_check"] = [
                self._read_credit_inventory(binding, receipt, mode, clock) for mode in modes]
            # The trading guard receives the original B timestamp returned above.
            # Only the combined research receipt spans the additional SDK calls.
            finished = clock() if modes else received
            receipt["received_at"] = finished.isoformat()
            checks = [receipt["lot_cross_check"], *receipt["inventory_cross_check"]]
            if finished < received or any(finished < datetime.fromisoformat(check["received_at"])
                                          for check in checks if check and check.get("received_at")):
                receipt["status"] = "unavailable"
                receipt["reason_codes"].append("INVENTORY_RECEIPT_CLOCK_REVERSED")
            apply_cash_subtotals(receipt)
            receipt["price_demands"] = inventory_price_demands(receipt, previous)
            self.inventory_receipt = receipt

    def refresh_inventory(self, clock):
        with self._lock:
            binding = self._active()
            previous = self.inventory_receipt
            try:
                self._read_inventory(binding, clock, cross_check=True)
            except Exception:
                if self.inventory_receipt is previous:
                    raise
            return self.inventory_receipt

    def cash_inventory(self, clock, *, partial=False, credit_subtotal=False, cross_check=False):
        """One serialized InventorySum(B) read for all categories.

        The legacy execution ceiling remains separate from broker-reported
        closeable/orderable quantities and readback presentation quality.
        """
        with self._lock:
            b = self._active()
            frame, rows, started, inventory_received = self._read_inventory(b, clock, credit_subtotal=credit_subtotal, cross_check=cross_check)
            categories = inventory_categories(rows, frame.columns, account_id=b.account_id, queried_at=started,
                received_at=inventory_received, date_matches=self.date_matches())
            holdings, reported = {}, []
            try:
                require({"NETQTY0", "NETQTY9"} <= set(frame.columns), "REPORT_SCHEMA_MISMATCH")
                for row in rows:
                    symbol = row.get("Symbol")
                    identifier(symbol)
                    require(report_account_matches(row, self.account_id) is True, "BROKER_ACCOUNT_MISMATCH")
                    total, odd = whole(row["NETQTY0"]), whole(row["NETQTY9"])
                    require(symbol not in holdings, "CASH_INVENTORY_AMBIGUOUS")
                    holdings[symbol] = max(total, odd)  # Preserve the existing execution ceiling.
                    reported.append({"symbol": symbol, "reported_total_shares": total, "odd_shares": odd,
                                     "holding_upper_bound_shares": holdings[symbol]})
            except (ValueError, TypeError, KeyError):
                if not partial:
                    raise
                holdings, reported = {}, []
            # All account channels, not the external_orders projection. An empty
            # or partial report does not certify that no external sell exists.
            report_error = None
            try:
                reports = records(b.api.Account.OrderReport(), {"OrderNo", "TradeDate", "StockID", "Side"})
            except Exception as exc:
                if not partial:
                    raise
                reports = []
                report_error = exc.code if isinstance(exc, ExecutionRejected) else "SDK_READ_FAILED"
            orders, diagnostics = [], []
            for index, row in enumerate(reports):
                try:
                    orders.append(report_observation(row, self.account_id, deal=False))
                except ValueError as exc:
                    diagnostics.append(report_diagnostic(row, self.account_id, deal=False,
                                                         row_index=index, reason=str(exc)))
            return {"source": "Account.InventorySum(B)+Account.OrderReport", "holdings": holdings,
                    "reported": reported,
                    "categories": categories,
                    # Only the readback projection needs the matching research
                    # evidence. Capture it under the SDK lock, never from a later read.
                    **({"credit_receipt": self.inventory_receipt} if partial else {}),
                    "orders": tuple(orders), "diagnostics": tuple(diagnostics),
                    "queried_at": started, "received_at": clock().isoformat(),
                    "generation": self.generation, "sellable_status": "UNVERIFIED",
                    "source_as_of": None, "report_complete": False, "report_error": report_error}

    def watch_price(self, symbol, odd_lot):
        identifier(symbol)
        with self._lock:
            binding = self._active()
            quote = getattr(binding.api, "Quote", None)
            require(self._on_price is not None and callable(getattr(quote, "subscribe_all", None))
                    and callable(getattr(quote, "set_cb_all", None)), "NATIVE_PRICE_SOURCE_UNAVAILABLE")
            key = (symbol, odd_lot)
            if key not in self._price_symbols:
                self._bind_tw_quote(quote, self.generation)
                subscriptions = getattr(quote, "get_subscriptions", None)
                before = set(subscriptions()) if callable(subscriptions) else set()
                quote.subscribe_all(symbol, odd_lot=odd_lot)
                if callable(subscriptions):
                    labels = set(subscriptions()) - before
                    require(bool(labels), "NATIVE_SUBSCRIPTION_NOT_ACCEPTED")
                    self._price_subscriptions[key] = labels
                self._price_symbols.add(key)

    def sync_prices(self, priorities):
        """Reconcile this owner's subscriptions only, holdings first; no fixed cap."""
        desired = list(dict.fromkeys(priorities))
        with self._lock:
            self._price_priorities = desired
            quote = getattr(self._active().api, "Quote", None)
            serial, replay = self._tw_replay_status() if self._tw_replay_status else (0, "IDLE")
            reason = self._tw_subscription_transport(serial, replay, audited=False)
            if reason and (self._price_symbols or replay in {"PENDING", "FAILED", "REJECTED"}):
                return [{"symbol": symbol, "odd_lot": odd, "reason": reason} for symbol, odd in desired]
            if self._tw_replay_status and self._price_symbols:
                window = self.tw_quote_window
                try:
                    labels = set(quote.get_subscriptions())
                    missing = {key: "NATIVE_SUBSCRIPTION_REPLAY_MISSING" for key in self._price_symbols
                               if not self._price_subscriptions.get(key)
                               or not self._price_subscriptions[key] <= labels}
                except Exception:
                    reason = "NATIVE_SUBSCRIPTION_REPLAY_UNVERIFIED"
                    self._tw_replay_audit = (serial, dict.fromkeys(self._price_symbols, reason))
                    return [{"symbol": symbol, "odd_lot": odd, "reason": reason} for symbol, odd in desired]
                if self._tw_replay_status() != (serial, replay) or self.tw_quote_window != window:
                    return [{"symbol": symbol, "odd_lot": odd, "reason": "NATIVE_SUBSCRIPTION_REPLAY_PENDING"}
                            for symbol, odd in desired]
                # A delayed SDK rejection can remove a label after replay finishes.
                # Keep original ownership, and report missing labels without retries.
                self._tw_replay_audit = (serial, missing)
            def release(key):
                owned = self._price_subscriptions.get(key, set())
                require(callable(getattr(quote, "unsubscribe", None)) or not owned,
                    "NATIVE_UNSUBSCRIBE_UNAVAILABLE")
                for subscription in owned:
                    # The SDK also clears its retained replay destination, even
                    # when the ID is already absent from the transport cache.
                    quote.unsubscribe(subscription)
                self._price_symbols.remove(key)
                self._price_subscriptions.pop(key, None)
                self._tw_replay_audit[1].pop(key, None)
            for key in self._price_symbols - set(desired):
                release(key)
            failures = []
            for index, (symbol, odd) in enumerate(desired):
                replay_failure = self._tw_replay_audit[1].get((symbol, odd))
                if replay_failure and (symbol, odd) in self._price_symbols:
                    failures.append({"symbol": symbol, "odd_lot": odd, "reason": replay_failure})
                    continue
                try:
                    self.watch_price(symbol, odd)
                except Exception as exc:
                    # Broker capacity is discovered from its actual response.
                    # Evict only this owner's lower-priority subscriptions.
                    lower = [key for key in reversed(desired[index + 1:]) if key in self._price_symbols
                             and key not in self._tw_replay_audit[1]]
                    if self._tw_replay_status and self._tw_replay_status()[1] in {"PENDING", "FAILED", "STOPPED",
                                                                             "DISCONNECTED", "REJECTED"}:
                        lower = []
                    for key in lower:
                        try:
                            release(key)
                            self.watch_price(symbol, odd)
                            break
                        except Exception as retry:
                            exc = retry
                    if (symbol, odd) in self._price_symbols:
                        continue
                    failures.append({"symbol": symbol, "odd_lot": odd,
                        "reason": exc.code if isinstance(exc, ExecutionRejected) else "NATIVE_SUBSCRIPTION_FAILED"})
            return failures

    def tw_subscription_replay(self, key):
        if self._tw_replay_status is None:
            return None
        serial, state = self._tw_replay_status()
        return self._tw_subscription_transport(serial, state) or self._tw_replay_audit[1].get(key)

    def _tw_subscription_transport(self, serial, state, *, audited=True):
        return self._subscription_transport(serial, state, self.tw_quote_window,
                                            self._tw_replay_audit[0] if audited else serial)

    @staticmethod
    def _subscription_transport(serial, state, window, audited_serial):
        if state == "PENDING" or (state == "COMPLETE" and serial != audited_serial):
            return "NATIVE_SUBSCRIPTION_REPLAY_PENDING"
        if state in {"FAILED", "STOPPED"}:
            return ("NATIVE_SUBSCRIPTION_REPLAY_FAILED" if state == "FAILED"
                    else "NATIVE_SUBSCRIPTION_TRANSPORT_STOPPED")
        if state == "REJECTED":
            return "NATIVE_SUBSCRIPTION_TRANSPORT_REJECTED"
        if state == "DISCONNECTED" or not window[2]:
            return "NATIVE_SUBSCRIPTION_TRANSPORT_DISCONNECTED"
        return None

    def us_subscription_replay(self):
        if self._us_replay_status is None:
            return None if self.us_quote_window[2] else "NATIVE_SUBSCRIPTION_TRANSPORT_DISCONNECTED"
        serial, state = self._us_replay_status()
        return self._subscription_transport(serial, state, self.us_quote_window, self._us_audited_replay)

    def watch_us_price(self, symbol):
        us_symbol(symbol)
        from .us_quote_observation import matches
        with self._lock:
            binding = self._us_active()
            quote = getattr(binding.api, "USQuote", None)
            require(self._us_on_price is not None and callable(getattr(quote, "subscribe_all", None))
                    and callable(getattr(quote, "set_cb_all", None)), "NATIVE_US_PRICE_SOURCE_UNAVAILABLE")
            key = (self.generation, symbol)
            self._attach_us_quotes(quote)
            if self._us_replay_status is not None:
                serial, state = self._us_replay_status()
                reason = self._subscription_transport(serial, state, self.us_quote_window, serial)
                if reason and (self._us_price_symbols or state in {"PENDING", "FAILED", "REJECTED"}):
                    raise ExecutionRejected(reason)
            labels = getattr(quote, "get_subscriptions", None)
            if callable(labels):
                if any(matches(x, symbol) for x in labels()):
                    self._us_price_symbols.add(key)
                    return
            elif key in self._us_price_symbols:
                return
            # Only route callbacks for demanded symbols. A returned subscribe
            # can be a silent rejection, so verify local labels when available.
            self._us_price_symbols.add(key)
            try:
                quote.subscribe_all(symbol)
                if callable(labels):
                    owned = {x for x in labels() if matches(x, symbol)}
                    require(owned, "NATIVE_US_SUBSCRIPTION_UNVERIFIED")
                    self._us_owned_labels.update(owned)
            except Exception:
                self._us_price_symbols.discard(key)
                raise

    def sync_us_prices(self, symbols):
        """Reconcile this generation's US demand without displacing live observers."""
        from .us_quote_observation import matches
        failures = []
        with self._lock:
            required = {(self.generation, symbol) for symbol, _ in symbols}
            for key in self._us_price_symbols.copy():
                if key[0] != self.generation:
                    self._us_price_symbols.discard(key)
            # The SDK's RECONNECTED event precedes the replay of local labels.
            # Do not race unsubscribe or duplicate a subscribe during replay.
            check = self._us_replay_status if self._us_quote_generation == self.generation else None
            serial, state = check() if check else (0, "IDLE")
            window = self.us_quote_window
            reason = self._subscription_transport(serial, state, window, serial)
            if reason and (self._us_price_symbols or state in {"PENDING", "FAILED", "REJECTED"}):
                return [{"symbol": s, "odd_lot": odd, "reason": reason} for s, odd in symbols], set()
            for key in self._us_price_symbols.copy() - required:
                generation, symbol = key
                if key in self._us_observers:
                    continue
                if generation == self.generation:
                    try:
                        quote = self._us_active().api.USQuote
                        for name in self._us_owned_labels.copy():
                            if matches(name, symbol):
                                if name in quote.get_subscriptions():
                                    quote.unsubscribe(name)
                                self._us_owned_labels.discard(name)
                    except Exception:
                        failures.append({"symbol": symbol, "odd_lot": False, "reason": "NATIVE_US_RELEASE_UNVERIFIED"})
                        continue
                self._us_price_symbols.discard(key)
            for symbol, odd in symbols:
                try:
                    self.watch_us_price(symbol)
                except Exception as exc:
                    failures.append({"symbol": symbol, "odd_lot": odd,
                                     "reason": exc.code if isinstance(exc, ExecutionRejected)
                                     else "NATIVE_US_PRICE_SOURCE_UNAVAILABLE"})
            if check and (check() != (serial, state) or self.us_quote_window != window):
                return [{"symbol": s, "odd_lot": odd, "reason": "NATIVE_SUBSCRIPTION_REPLAY_PENDING"}
                        for s, odd in symbols], set()
            self._us_audited_replay = serial
            registered = {(s, False) for g, s in self._us_price_symbols if g == self.generation}
            return failures, registered

    def _attach_us_quotes(self, quote):
        generation = self.generation
        if self._us_quote_generation == generation:
            return
        self._us_replay_status = kgi_quote.enable_reconnect(quote, market="US") or None
        self._us_audited_replay = 0
        self._us_owned_labels.clear()
        self.us_quote_window = (self.us_quote_window[0] + 1, None, True)
        self.us_quote_event = {"state": "UNOBSERVED", "last_event_at": None, "event_count": 0,
                               "sdk_auto_reconnect": self._us_replay_status is not None}

        def tick(batch):
            if generation != self.generation:
                return
            for event in batch if isinstance(batch, (list, tuple)) else (batch,):
                key = generation, get(event, "symbol")
                # Never wait on the SDK lock from a synchronous callback. Deliver
                # each strategy tick first, including a transient crossing in a batch.
                if key in self._us_price_symbols:
                    self._us_on_price(event, generation)
                observer = self._us_observers.get(key)
                if observer is not None:
                    observer.tick(event, self.connected and generation == self.generation)

        def status(event):
            if generation == self.generation:
                self._quote_status_event(event, generation, us=True)
                for (g, _), observer in self._us_observers.copy().items():
                    if g == generation:
                        observer.event(event)

        quote.set_cb_all(tick)
        if callable(getattr(quote, "set_cb_event", None)):
            quote.set_cb_event(status)
        self._us_quote_generation = generation

    def _bind_tw_quote(self, quote, generation):
        if self._tw_quote_generation == generation:
            return
        self._tw_replay_status = kgi_quote.enable_reconnect(quote) or None
        self._tw_replay_audit = (0, {})
        self.tw_quote_window = (self.tw_quote_window[0] + 1, None, True)
        self.tw_quote_event = {"state": "UNOBSERVED", "last_event_at": None, "event_count": 0,
                               "sdk_auto_reconnect": self._tw_replay_status is not None}
        if callable(getattr(quote, "set_cb_event", None)):
            quote.set_cb_event(lambda event: self._tw_quote_status_event(event, generation))
        quote.set_cb_all(lambda event: self._on_price(event, generation))
        self._tw_quote_generation = generation

    def _tw_quote_status_event(self, event, generation):
        self._quote_status_event(event, generation, us=False)

    def _quote_status_event(self, event, generation, *, us):
        kind = label(get(event, "event_code")).removeprefix("EVENT_")
        if kind not in {"CONNECTING", "CONNECTED", "DISCONNECTED", "MANUAL_DISCONNECT",
                        "RECONNECTING", "RECONNECTED", "RECONNECT_FAILED", "RECONNECT_MAX_REACHED"}:
            return
        with self.tw_quote_lock:
            if generation != self.generation:
                return
            now = self._quote_clock()
            window = self.us_quote_window if us else self.tw_quote_window
            current = self.us_quote_event if us else self.tw_quote_event
            epoch = window[0]
            if kind in {"DISCONNECTED", "MANUAL_DISCONNECT", "RECONNECTING",
                        "RECONNECT_FAILED", "RECONNECT_MAX_REACHED"}:
                window = (epoch + 1, now, False)
            elif kind == "RECONNECTED" or kind == "CONNECTED" and not window[2]:
                # KGI emits this before replaying subscriptions.
                window = (epoch + 1, now, True)
            event = {**current, "state": kind, "last_event_at": now.isoformat(),
                     "event_count": current["event_count"] + 1}
            if us:
                self.us_quote_window, self.us_quote_event = window, event
            else:
                self.tw_quote_window, self.tw_quote_event = window, event

    def _attach_prices(self, quote, generation):
        require(callable(getattr(quote, "set_cb_all", None)) and callable(getattr(quote, "subscribe_all", None)),
                "NATIVE_PRICE_SOURCE_UNAVAILABLE")
        self._bind_tw_quote(quote, generation)
        previous = self._price_priorities or sorted(self._price_symbols)
        self._price_symbols.clear()
        self._price_subscriptions.clear()
        # Failure of a lower priority subscription must not tear down trading.
        self.sync_prices(previous)

    def submit(self, command: Command, *, before_send=None, timing=None):
        started = time.perf_counter()
        command.validate()
        with self._lock:
            try:
                b = self._active()
                require((command.account_id, command.trade_date) == (self.account_id, self.trade_date),
                        "COMMAND_SESSION_MISMATCH")
                if before_send is not None and not before_send():
                    return Submission("", False, "CASH_EXIT_CAPACITY_CHANGED_NOT_SENT")
                if command.price_type == "MARKET":
                    native_price = b.sdk.PriceType.MKT
                else:
                    price = decimal(command.price)
                    native_price = int(price) if price == price.to_integral_value() else float(price)
                    require(decimal(native_price) == price, "PRICE_PRECISION_LOSS")
                args = dict(action=getattr(b.sdk.Action, command.action), symbol=command.symbol,
                    qty=command.quantity // command.shares_per_unit, price=native_price,
                    time_in_force=getattr(b.sdk.TimeInForce, command.time_in_force), order_cond=getattr(b.sdk.OrderCond, command.condition),
                    odd_lot=getattr(b.sdk.OddLot, command.lot), name="omiexecution")
            except Exception as exc:
                code = exc.code if isinstance(exc, ExecutionRejected) else None
                return Submission("", False, code if code in SUBMIT_NOT_SENT_REASONS else "PRE_EFFECT_CHECK_FAILED")
            # No catch across the effect boundary: SDK errors/None are UNKNOWN.
            create_started = time.perf_counter()
            if timing is not None:
                timing["before_create_order_seconds"] = create_started - started
                timing["create_order_started_at"] = datetime.now(timezone.utc).isoformat()
            try:
                trade = b.api.Order.create_order(**args)
            finally:
                if timing is not None:
                    timing["create_order_seconds"] = time.perf_counter() - create_started
                    timing["create_order_finished_at"] = datetime.now(timezone.utc).isoformat()
            result = submission(trade)
            self._pending[command.execution_id] = trade
            return result

    def pending_returns(self):
        with self._lock:
            order_api = self._binding.api.Order if self.tw_session_ref and self._binding else None
            # The SDK facade holds bound methods; its underlying Order owns
            # both maps. A fixture or SDK without a shared owner has no proof.
            sdk_order = getattr(getattr(order_api, "create_order", None), "__self__", None)
            same_sdk_order = sdk_order is not None and all(
                getattr(getattr(order_api, name, None), "__self__", None) is sdk_order
                for name in ("get_trades", "set_event"))
            requests = getattr(sdk_order, "_rid", None) if same_sdk_order else None
            sequences = getattr(sdk_order, "_cnt", None) if same_sdk_order else None
            supported = type(requests) is dict and type(sequences) is dict
            results = {}
            for execution_id, trade in self._pending.items():
                returned = submission(trade)
                if supported:
                    # In SDK 2.1.0 _OnOrderPending stores CNT -> RequestId
                    # before the event. Require the original Trade object,
                    # and an explicit NewOrder operation for the same CNT.
                    proven = []
                    for op in get(trade, "operations", []):
                        seqno = get(op, "nid")
                        if label(get(op, "task")) != "NewOrder" or type(seqno) not in {str, int} or not seqno:
                            continue
                        request_id = sequences.get(seqno)
                        if type(request_id) in {str, int} and requests.get(request_id) is trade:
                            proven.append((str(seqno), str(request_id)))
                    returned = replace(returned, order_sequences=tuple(proven))
                results[execution_id] = returned
            return results

    def _trade_query(self, binding):
        trade_map = binding.api.Order.get_trades(full=True)
        require(type(trade_map) is dict, "TRADE_QUERY_UNAVAILABLE")
        invalid = trade_map.get("無效單", [])
        require(type(invalid) is list, "INVALID_TRADE_BUCKET_FORMAT")
        for trade in [*invalid, *(t for key, t in trade_map.items() if key != "無效單")]:
            require(get(trade, "order") is not None and get(trade, "order_status") is not None,
                    "INVALID_TRADE_RESPONSE")
        cached, snapshots, invalid_count = set(), [], len(invalid)
        for order_id, trade in trade_map.items():
            if order_id == "無效單":
                continue
            require(str(get(get(trade, "order"), "order_id")) == str(order_id), "CACHE_ID_MISMATCH")
            order_id = str(order_id)
            if order_id in TW_UNALLOCATED_ORDER_IDS:
                invalid_count += 1
                continue
            key = BrokerKey(self.account_id, self.trade_date, order_id)
            cached.add(key)
            order, status = get(trade, "order"), get(trade, "order_status")
            action, condition, lot = labels(get(order, "action"), get(order, "order_cond"), get(order, "odd_lot"))
            deals = get(status, "deals")
            require(type(deals) is list, "CACHE_FILL_HISTORY_UNAVAILABLE")
            if get(status, "modified_time") and get(status, "modified_quantity") is not None:
                snapshots.append(Observation(key, "SNAPSHOT", "Order.get_trades(full=True)",
                    parse_stamp(self.trade_date, get(status, "modified_time")), str(get(order, "symbol")),
                    action, condition, lot, quantity=whole(get(order, "quantity")),
                    price=str(decimal(get(order, "price"))), remaining=whole(get(status, "modified_quantity")),
                    cumulative=sum(whole(get(deal, "quantity")) for deal in deals),
                    broker_status=label(get(status, "status")),
                    price_type=label(get(order, "price_type")) if get(order, "price_type") is not None else None))
        return cached, snapshots, invalid_count

    def query(self, *, partial=False) -> QueryBatch:
        with self._lock:
            b = self._active()
            self._inventory_reports = None
            sources = []

            def read(source, operation, fallback):
                try:
                    value = operation()
                except Exception as exc:
                    if not partial:
                        raise
                    # Only fixed validation codes leave the SDK owner. Never
                    # serialize arbitrary vendor messages/account information.
                    sources.append(SourceRead(source, "UNAVAILABLE",
                        reason=exc.code if isinstance(exc, ExecutionRejected) else
                            "SDK_TRANSPORT_FAILED" if isinstance(exc, (TimeoutError, ConnectionError)) else "SDK_READ_FAILED"))
                    return fallback
                sources.append(SourceRead(source, "AVAILABLE", len(value[0]) if source == "Order.get_trades(full=True)" else len(value),
                    scope="SELECTED_ACCOUNT_SDK_SESSION_CACHE"))
                return value

            order_rows = read("Account.OrderReport", lambda: records(b.api.Account.OrderReport(),
                {"OrderNo", "TradeDate", "StockID", "Qty"}), [])
            cached, snapshots, invalid_count = read("Order.get_trades(full=True)", lambda: self._trade_query(b), (set(), [], 0))
            # SDK 2.1.0 main.set_Account exposes this on Account, although
            # OrderAPI itself owns ExecReport. Preserve the physical source.
            exec_report = getattr(b.api.Order, "ExecReport", None)
            deal_source = "Order.ExecReport"
            if not callable(exec_report):
                exec_report = getattr(b.api.Account, "ExecReport", None)
                deal_source = "Account.ExecReport"
            def exec_rows():
                require(callable(exec_report), "EXEC_REPORT_UNAVAILABLE")
                return records(exec_report(), {"OrderNo", "TradeDate", "DealQty", "CNT"})
            deal_rows = read(deal_source, exec_rows, [])
            inventory_reports, rejected_fills = [], []
            observations, diagnostics = [], []
            for deal, rows in ((False, order_rows), (True, deal_rows)):
                for index, row in enumerate(rows):
                    try:
                        observation = report_observation(row, self.account_id, deal=deal, native=b.native_session)
                        observations.append(replace(observation, source=deal_source) if deal else observation)
                        if deal:
                            inventory_reports.append((observations[-1], "Account" in row,
                                                      row.get("BrokerId", row.get("BrokerID"))))
                    except ValueError as exc:
                        # Only row normalization errors are isolated. Session IO,
                        # schema/cache errors and unexpected bugs still propagate.
                        if deal:
                            rejected_fills.append(fill_issue("EXEC_REPORT_ROW_INVALID", row.get("StockID"),
                                                             row.get("OrdClass")))
                        diagnostic = report_diagnostic(row, self.account_id, deal=deal,
                                                       row_index=index, reason=str(exc))
                        diagnostics.append(replace(diagnostic, source=deal_source) if deal else diagnostic)
            sources = tuple(replace(s, status="PARTIAL") if s.status == "AVAILABLE" and
                            any(d.source == s.source for d in diagnostics) else s for s in sources)
            self._inventory_reports = (self.generation, sources[-1].status, tuple(inventory_reports), tuple(rejected_fills))
            return QueryBatch(tuple(observations), frozenset(cached), invalid_count, tuple(snapshots),
                              diagnostics=tuple(diagnostics), sources=sources)

    def cancel(self, key: BrokerKey, command: Command, *, before_send=None):
        key.validate()
        with self._lock:
            try:
                b = self._active()
                require(key.account_id == self.account_id and key.trade_date == self.trade_date,
                        "CANCEL_SESSION_MISMATCH")
                trades = b.api.Order.get_trades(full=True)
                require(type(trades) is dict and key.order_id in trades, "ORDER_NOT_IN_SDK_SESSION")
                order = get(trades[key.order_id], "order")
                action, condition, lot = labels(get(order, "action"), get(order, "order_cond"), get(order, "odd_lot"))
                require(str(get(order, "order_id")) == key.order_id and str(get(order, "symbol")) == command.symbol
                        and (action, condition, lot) == (command.action, command.condition, command.lot)
                        and whole(get(order, "quantity")) * command.shares_per_unit == command.quantity
                        and (label(get(order, "price_type")) == "MKT" if command.price_type == "MARKET"
                             else decimal(get(order, "price")) == decimal(command.price)), "CANCEL_TARGET_MISMATCH")
            except Exception as exc:
                code = exc.code if isinstance(exc, ExecutionRejected) else None
                raise CancelNotSent(code if code in CANCEL_NOT_SENT_REASONS else "CANCEL_PRECHECK_FAILED") from None
            # Keep the validated SDK target and durable claim under the same SDK
            # lock. A claim/call failure after this point must never permit replay.
            if before_send is not None and not before_send():
                raise CancelNotSent("CANCEL_TARGET_TERMINAL")
            result = b.api.Order.cancel_order(key.order_id)
            require(result is not None, "CANCEL_RESPONSE_UNKNOWN")
            return result


class UsSessionView:
    """Account view of the existing owner; cannot start, close or reconnect it."""

    def __init__(self, owner):
        self.owner = owner

    @property
    def context(self):
        binding = self.owner._binding
        require(binding is not None and binding.us is not None, "US_ACCOUNT_UNAVAILABLE")
        return binding.us  # status/date projection must also work while disconnected

    @property
    def generation(self):
        return self.owner.generation

    @property
    def connected(self):
        return self.owner.connected and self.owner._binding.us is not None

    @property
    def bound(self):
        return self.owner.bound and self.owner._binding.us is not None

    @property
    def disconnected(self):
        return self.owner.disconnected

    @property
    def disconnect_callback_registered(self):
        return self.owner.disconnect_callback_registered

    @property
    def cash_inventory_required(self):
        return False  # US available-to-sell is unqualified; never call TW inventory.

    def date_matches(self):
        return self.bound and self.context.date_matches()

    def admit(self, command):
        return self.owner.us_admit(command)

    def watch_price(self, symbol, odd_lot=False):
        return self.owner.watch_us_price(symbol)

    def submit(self, command, **kwargs):
        return self.owner.us_submit(command, **kwargs)

    def pending_returns(self):
        return self.owner.us_pending_returns()

    def query(self, *, partial=False):
        return self.owner.us_query(partial=partial)

    def cancel(self, key, command, *, original_id):
        return self.owner.us_cancel(key, command, original_id=original_id)

class UsSessionOwner(KgiSessionOwner):
    """The US market owner exposes the same execution interface on its own login."""
    admit = KgiSessionOwner.us_admit
    submit = KgiSessionOwner.us_submit
    pending_returns = KgiSessionOwner.us_pending_returns
    query = KgiSessionOwner.us_query
    cancel = KgiSessionOwner.us_cancel

    @property
    def cash_inventory_required(self):
        return False

    def watch_price(self, symbol, odd_lot=False):
        return self.watch_us_price(symbol)
