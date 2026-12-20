"""Broker execution values, separate from M1 synthetic admission contracts."""

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json

from execution.validation import identifier, integer, require
from execution.contracts import ExecutionRejected


SUBMIT_NOT_SENT_REASONS = frozenset({
    "US_CAPACITY_OR_PLAN_CHANGED_NOT_SENT",
    "PRE_EFFECT_CHECK_FAILED", "CASH_EXIT_CAPACITY_CHANGED_NOT_SENT",
    "SESSION_NOT_STARTED", "SESSION_DISCONNECTED", "SESSION_DATE_EXPIRED",
    "COMMAND_SESSION_MISMATCH", "PRICE_PRECISION_LOSS",
})
CANCEL_NOT_SENT_REASONS = frozenset({
    "CANCEL_PRECHECK_FAILED", "SESSION_NOT_STARTED", "SESSION_DISCONNECTED", "SESSION_DATE_EXPIRED",
    "CANCEL_SESSION_MISMATCH", "ORDER_NOT_IN_SDK_SESSION", "CANCEL_TARGET_MISMATCH", "CANCEL_TARGET_TERMINAL",
})


class CancelNotSent(ExecutionRejected):
    """SDK owner proof: validation failed before cancel_order was invoked."""

    def __init__(self, code):
        require(code in CANCEL_NOT_SENT_REASONS, "INVALID_CANCEL_NOT_SENT_REASON")
        super().__init__(code)


class SessionTransportError(ConnectionError):
    """Sanitized pre-login transport evidence; cleanup must precede retry."""

    def __init__(self, code):
        require(code in {"KGI_CONNECT_FAILED", "KGI_CONNECT_TIMEOUT"}, "INVALID_SESSION_TRANSPORT_CODE")
        self.code = code
        super().__init__(code)


class SessionRecoveryRequired(ExecutionRejected):
    """One owner-bounded retry authorized only after unknown-login cleanup."""

    def __init__(self):
        super().__init__("KGI_LOGIN_RESPONSE_UNKNOWN")


def encoded(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(encoded(value).encode("utf-8")).hexdigest()


def decimal(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("INVALID_BROKER_NUMBER") from None
    require(result.is_finite(), "INVALID_BROKER_NUMBER")
    return result


def day(value: str) -> str:
    require(type(value) is str, "INVALID_TRADE_DATE")
    parsed = date.fromisoformat(value)
    require(parsed.isoformat() == value, "INVALID_TRADE_DATE")
    return value


@dataclass(frozen=True)
class Command:
    account_id: str
    trade_date: str
    request_id: str
    intent_id: str
    symbol: str
    action: str
    quantity: int  # shares throughout the execution application
    price: str | None
    condition: str = "CASH"
    lot: str = "Odd"
    shares_per_unit: int = 1
    space_id: str = "USER_SPACE"
    strategy_id: str | None = None  # opaque lineage, never strategy rules
    revision: int | None = None
    price_type: str = "LIMIT"

    # The existing TW command codec has always mapped to KGI ROD. Keep this
    # invariant outside serialized fields so historical intent IDs replay.
    time_in_force = "ROD"

    @property
    def execution_id(self) -> str:
        return "exec-" + digest([self.account_id, self.intent_id])

    def validate(self) -> None:
        for value in (self.account_id, self.request_id, self.intent_id, self.symbol):
            identifier(value)
        day(self.trade_date)
        require(self.space_id in {"USER_SPACE", "AGENT_SPACE"}, "INVALID_SPACE")
        if self.strategy_id is not None:
            identifier(self.strategy_id)
        if self.revision is not None:
            integer(self.revision, positive=True)
        integer(self.quantity, positive=True)
        integer(self.shares_per_unit, positive=True)
        require(self.lot in {"Odd", "Common", "Odd_AfterMarket"}, "UNSUPPORTED_LOT")
        require(self.lot not in {"Odd", "Odd_AfterMarket"} or self.shares_per_unit == 1, "ODD_UNIT_MISMATCH")
        require(self.quantity % self.shares_per_unit == 0, "QUANTITY_UNIT_MISMATCH")
        require(self.action in {"Buy", "Sell"}, "UNSUPPORTED_ACTION")
        require(self.condition in {"CASH", "MARGIN", "CASH_SELLING", "SHORT_SELLING"},
                "UNSUPPORTED_CONDITION")
        require(self.condition == "CASH" or self.lot == "Common", "UNSUPPORTED_CREDIT_LOT")
        require(self.condition != "CASH_SELLING" or self.action == "Sell", "UNQUALIFIED_SHORT_SIDE")
        require(self.price_type in {"LIMIT", "MARKET"}, "UNSUPPORTED_PRICE_TYPE")
        if self.price_type == "MARKET":
            require(self.price is None and self.lot == "Common" and self.shares_per_unit == 1000,
                "INVALID_MARKET_ORDER")
        else:
            require(type(self.price) is str and decimal(self.price) > 0, "INVALID_LIMIT_PRICE")


TW_UNALLOCATED_ORDER_IDS = frozenset({"", "0000"})


@dataclass(frozen=True)
class BrokerKey:
    account_id: str
    trade_date: str
    order_id: str

    def validate(self) -> None:
        identifier(self.account_id)
        identifier(self.order_id)
        # The sentinel belongs to the TW adapter; UsBrokerKey shares the base checks.
        require(type(self) is not BrokerKey or self.order_id not in TW_UNALLOCATED_ORDER_IDS,
                "BROKER_ORDER_ID_UNAVAILABLE")
        day(self.trade_date)

    @property
    def identity(self) -> str:
        return digest(asdict(self))


@dataclass(frozen=True)
class Observation:
    key: BrokerKey
    kind: str
    source: str
    source_time: str
    symbol: str
    action: str
    condition: str
    lot: str
    seqno: str = ""
    quantity: int | None = None  # SDK units; Deal is delta, NewOrder is original
    price: str | None = None
    remaining: int | None = None
    channel: str | None = None
    cumulative: int | None = None
    broker_status: str | None = None
    price_type: str | None = None
    market_fill_id: str | None = field(default=None, kw_only=True)
    order_sequence_only: bool = field(default=False, kw_only=True)
    sdk_session_ref: str | None = field(default=None, kw_only=True)

    @property
    def is_unallocated_order_event(self) -> bool:
        return (type(self.key) is BrokerKey and self.key.order_id in TW_UNALLOCATED_ORDER_IDS
                and self.source == "Order.set_event" and self.kind in {"PENDING", "REJECTED"})

    def validate_order_identity(self) -> None:
        if not self.is_unallocated_order_event:
            self.key.validate()
            return
        # Older callbacks already used the same payload, with a blank or
        # sentinel order_id. Accept only the normalized pre-allocation shape.
        identifier(self.key.account_id)
        day(self.key.trade_date)
        require(type(self.source_time) is str, "BROKER_TIME_UNAVAILABLE")
        if self.source_time or self.kind != "REJECTED":
            parse_stamp(self.key.trade_date, self.source_time)
        identifier(self.symbol)
        require(type(self.seqno) is str, "INVALID_ORDER_SEQUENCE")
        if self.sdk_session_ref is not None:
            identifier(self.sdk_session_ref)
        require(self.action in {"Buy", "Sell"}
                and self.condition in {"CASH", "MARGIN", "SHORT_SELLING", "CASH_SELLING"}
                and self.lot in {"Common", "Odd", "Odd_AfterMarket"}, "UNSUPPORTED_BROKER_MAPPING")
        require(type(self.quantity) is int and self.quantity >= 0, "INVALID_BROKER_QUANTITY")
        require(type(self.price) is str and decimal(self.price) >= 0
                and self.price_type in {None, "MKT"}, "INVALID_BROKER_NUMBER")
        require(self.market_fill_id is None and self.order_sequence_only is False
                and self.remaining is None and self.cumulative is None, "INVALID_UNALLOCATED_ORDER_EVENT")

    @property
    def fill_key(self):
        return "market:" + self.market_fill_id if self.market_fill_id else self.seqno

    def payload(self) -> dict:
        result = asdict(self)
        if self.price_type is None:
            result.pop("price_type")
        if self.market_fill_id is None:
            result.pop("market_fill_id")
        if not self.order_sequence_only:
            result.pop("order_sequence_only")
        if self.sdk_session_ref is None:
            result.pop("sdk_session_ref")
        return result

    @property
    def event_id(self) -> str:
        return digest(self.payload())


def observation_from(payload: dict) -> Observation:
    from .us_contracts import UsObservation
    key = payload["key"]
    if "market" in key:
        kind = UsObservation if key["market"] == "US" else Observation
        return kind(**{**payload, "key": broker_key_from(key)})
    observation = Observation(**{**payload, "key": BrokerKey(**key)})
    observation.validate_order_identity()
    return observation


def command_from(payload: dict):
    """Old TW bytes retain their original codec and identity."""
    from .us_contracts import UsCommand
    require(type(payload) is dict, "INVALID_COMMAND")
    try:
        result = UsCommand(**payload) if "schema_version" in payload else Command(**payload)
    except TypeError:
        raise ValueError("INVALID_COMMAND_FIELDS") from None
    result.validate()
    return result


def command_payload(command):
    """Keep legacy US command bytes stable when no protection was attached."""
    result = asdict(command)
    if isinstance(command, Command) and command.price_type == "LIMIT":
        result.pop("price_type")  # Preserve pre-existing intent/review digests.
    if result.get("market") == "US" and result.get("strategy_id") is None:
        result.pop("strategy_id", None)
        result.pop("revision", None)
    return result


def broker_key_from(payload: dict):
    from .us_contracts import UsBrokerKey
    result = UsBrokerKey(**payload) if "market" in payload else BrokerKey(**payload)
    result.validate()
    return result


@dataclass(frozen=True)
class ReportDiagnostic:
    """Quarantined row evidence, never an order/fill fact or a synthetic key."""

    source: str
    row_index: int  # zero-based within this source's query response
    reason: str
    fields: dict[str, str | None]  # allowlisted raw cells, rendered as in v2.7
    account_matches: bool | None  # None: supplied account cell is unreadable
    trade_date: str | None  # None preserves unknown date, not the session date

    def may_affect(self, key: BrokerKey) -> bool:
        # An unreadable date cannot exonerate a matching order number. A known
        # different account/day cannot contaminate this order's reconciliation.
        return (self.account_matches is not False and self.fields.get("OrderNo") == key.order_id
                and self.trade_date in {None, key.trade_date})


@dataclass(frozen=True)
class SourceRead:
    source: str
    status: str
    row_count: int | None = None
    reason: str | None = None
    scope: str | None = None
    input_count: int | None = None
    quarantined_count: int | None = None


@dataclass(frozen=True)
class QueryBatch:
    observations: tuple[Observation, ...]
    cached_keys: frozenset[BrokerKey]
    invalid_trade_count: int
    snapshots: tuple[Observation, ...] = ()
    # Neither Account.OrderReport nor the SDK cache proves complete fill history.
    fill_history_complete: bool = False
    diagnostics: tuple[ReportDiagnostic, ...] = ()
    sources: tuple[SourceRead, ...] = ()
    us_order_totals: tuple[dict, ...] = ()
    # Kept separate from order reconciliation, one optional cell per total.
    us_display_averages: tuple[str | None, ...] = ()


def parse_stamp(day_value: str, value: object) -> str:
    raw = str(value)
    require(len(raw) == 6 and raw.isdigit(), "BROKER_TIME_UNAVAILABLE")
    try:
        datetime.strptime(day_value + raw, "%Y-%m-%d%H%M%S")
    except ValueError:
        raise ValueError("BROKER_TIME_INVALID") from None
    return raw
