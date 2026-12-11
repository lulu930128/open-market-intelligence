"""Existing-holding exit intent and pure Journal replay; never invent entry fills."""

from dataclasses import asdict, dataclass, field
from datetime import datetime

from execution.validation import identifier, integer, money, require
from .contracts import command_from, Command, command_payload, day, decimal, digest
from .review import stamp
from .protection import rod_released


VERSION = 1
KINDS = frozenset({"EXIT_PLAN_CREATED", "EXIT_PLAN_ARMED", "EXIT_PLAN_PAUSED",
                   "EXIT_PLAN_MARKET", "EXIT_PLAN_CLAIMED", "EXIT_PLAN_FLAT"})


@dataclass(frozen=True)
class Leg:
    leg_id: str
    quantity: int
    limit_price: str


@dataclass(frozen=True)
class Plan:
    plan_id: str
    symbol: str
    venue: str
    lot: str
    quantity: int
    cost_basis: str  # User assertion for display only; never inventory or fill evidence.
    valid_from: str
    valid_until: str
    legs: tuple[Leg, ...]
    mode: str = "AUTO_PLACE_LIMIT"

    def validate(self):
        identifier(self.plan_id)
        identifier(self.symbol)
        require(self.venue in {"TWSE", "TPEX"}, "EXIT_PLAN_VENUE_UNSUPPORTED")
        require(self.mode == "AUTO_PLACE_LIMIT", "PRICE_TRIGGER_NOT_SUPPORTED")
        require(self.lot in {"Common", "Odd"}, "UNSUPPORTED_LOT")
        integer(self.quantity, positive=True)
        require(type(self.cost_basis) is str and len(self.cost_basis) <= 32
                and decimal(self.cost_basis) > 0, "INVALID_COST_BASIS")
        require(day(self.valid_from) <= day(self.valid_until), "INVALID_PLAN_DATES")
        require(type(self.legs) is tuple and 1 <= len(self.legs) <= 20, "INVALID_PLAN_LEGS")
        for leg in self.legs:
            require(type(leg) is Leg, "INVALID_PLAN_LEG")
            identifier(leg.leg_id)
            integer(leg.quantity, positive=True)
            require(type(leg.limit_price) is str and len(leg.limit_price) <= 32
                    and decimal(leg.limit_price) > 0, "INVALID_LIMIT_PRICE")
            money(decimal(leg.limit_price), positive=True)
        require(len({leg.leg_id for leg in self.legs}) == len(self.legs), "DUPLICATE_PLAN_LEG")
        require(sum(leg.quantity for leg in self.legs) == self.quantity, "PLAN_QUANTITY_MISMATCH")
        require((self.quantity == 1000 and len(self.legs) == 1) if self.lot == "Common"
                else 1 <= self.quantity <= 999, "PLAN_LOT_QUANTITY_MISMATCH")

    @property
    def digest(self):
        return digest(asdict(self))


def plan_from(value):
    require(type(value) is dict, "INVALID_EXIT_PLAN")
    try:
        plan = Plan(**{**value, "legs": tuple(Leg(**item) for item in value["legs"])})
    except (KeyError, TypeError):
        require(False, "INVALID_EXIT_PLAN")
    plan.validate()
    return plan


def daily_command(plan, leg, quantity, account_id, trade_date, attempt=0):
    identity = [account_id, plan.plan_id, leg.leg_id, trade_date]
    token = "exit-" + digest(identity + ([attempt] if attempt else []))
    command = Command(account_id, trade_date, token, token, plan.symbol, "Sell", quantity,
                      leg.limit_price, lot=plan.lot, shares_per_unit=1000 if plan.lot == "Common" else 1)
    command.validate()
    return command


def validate_market(plan, value):
    require(type(value) is dict and set(value) == {"contract", "plan_digest", "symbol", "venue", "lot",
        "trade_date", "evaluated_at", "valid_until", "accept_from", "accept_until", "calendar_known",
        "trading_day", "source", "legs"}, "INVALID_EXIT_MARKET_EVIDENCE")
    require(value["contract"] == "omi.exit-market.v1" and value["plan_digest"] == plan.digest
        and (value["symbol"], value["venue"], value["lot"]) == (plan.symbol, plan.venue, plan.lot),
        "EXIT_MARKET_IDENTITY_MISMATCH")
    day(value["trade_date"])
    start, end = stamp(value["evaluated_at"]), stamp(value["valid_until"])
    require(0 < (end - start).total_seconds() <= 90, "EXIT_MARKET_TTL_INVALID")
    require(stamp(value["accept_from"]) < stamp(value["accept_until"]), "EXIT_MARKET_WINDOW_INVALID")
    require(type(value["calendar_known"]) is bool and type(value["trading_day"]) is bool,
            "EXIT_MARKET_CALENDAR_INVALID")
    require(type(value["source"]) is dict and type(value["legs"]) is list
        and len(value["legs"]) == len(plan.legs), "EXIT_MARKET_LEGS_MISMATCH")
    for leg, proof in zip(plan.legs, value["legs"]):
        require(type(proof) is dict and set(proof) == {"leg_id", "limit_price", "legal", "reasons"}
            and (proof["leg_id"], proof["limit_price"]) == (leg.leg_id, leg.limit_price)
            and type(proof["legal"]) is bool and type(proof["reasons"]) is list,
            "EXIT_MARKET_LEGS_MISMATCH")
        require(not proof["legal"] or (not proof["reasons"] and bool(value["source"])),
                "EXIT_MARKET_SOURCE_MISSING")


def admission(plan, evidence, now, trade_date):
    if not plan.valid_from <= trade_date <= plan.valid_until:
        return "WAITING_SESSION", "OUTSIDE_PLAN_VALID_DATES"
    if evidence is None:
        return "WAITING_VALID_PRICE", "MARKET_EVIDENCE_MISSING"
    if evidence["trade_date"] != trade_date or not stamp(evidence["evaluated_at"]) <= now < stamp(evidence["valid_until"]):
        return "WAITING_VALID_PRICE", "MARKET_EVIDENCE_EXPIRED"
    if not evidence["calendar_known"] or not evidence["trading_day"] or not stamp(evidence["accept_from"]) <= now < stamp(evidence["accept_until"]):
        return "WAITING_SESSION", "OUTSIDE_ORDER_ACCEPTANCE_WINDOW"
    return "ARMED", None


@dataclass
class Projection:
    plan: Plan
    revision: int = 1
    state: str = "DRAFT"
    claims: list[dict] = field(default_factory=list)
    requests: dict = field(default_factory=dict)
    market: dict | None = None


def replay(records):
    plans = {}
    for kind, at, payload in records:
        stamp(at)
        require(kind in KINDS and payload.get("version") == VERSION, "UNSUPPORTED_EXIT_PLAN_EVENT")
        pid = payload.get("plan_id")
        identifier(pid)
        if kind == "EXIT_PLAN_CREATED":
            require(set(payload) == {"version", "plan_id", "plan"} and pid not in plans,
                    "EXIT_PLAN_CREATE_CONFLICT")
            spec = plan_from(payload["plan"])
            require(spec.plan_id == pid, "EXIT_PLAN_IDENTITY_MISMATCH")
            plans[pid] = Projection(spec)
            continue
        require(pid in plans, "EXIT_PLAN_NOT_FOUND")
        plan = plans[pid]
        if kind == "EXIT_PLAN_FLAT":
            require(plan.state == "ARMED" and payload.get("snapshot_id"), "INVALID_FLAT_PROOF")
            plan.state = "CLOSED"
            plan.revision += 1
        elif kind == "EXIT_PLAN_MARKET":
            require(set(payload) == {"version", "plan_id", "evidence"}, "INVALID_EXIT_PLAN_EVENT")
            validate_market(plan.plan, payload["evidence"])
            require(stamp(payload["evidence"]["evaluated_at"]) <= stamp(at), "EXIT_MARKET_FUTURE")
            plan.market = payload["evidence"]
        elif kind in {"EXIT_PLAN_ARMED", "EXIT_PLAN_PAUSED"}:
            require(set(payload) == {"version", "plan_id", "request_id", "expected_revision", "digest"},
                    "INVALID_EXIT_PLAN_EVENT")
            identifier(payload["request_id"])
            require(payload["request_id"] not in plan.requests, "DUPLICATE_EXIT_PLAN_REQUEST")
            require(payload["expected_revision"] == plan.revision and payload["digest"] == plan.plan.digest,
                    "STALE_EXIT_PLAN_REVISION")
            plan.requests[payload["request_id"]] = (kind, payload)
            plan.state = "ARMED" if kind == "EXIT_PLAN_ARMED" else "PAUSED"
            plan.revision += 1
        else:
            require(set(payload) == {"version", "plan_id", "revision", "leg_id", "command", "market_digest"},
                    "INVALID_EXIT_PLAN_EVENT")
            require(plan.state == "ARMED" and payload["revision"] == plan.revision, "UNARMED_EXIT_PLAN_CLAIM")
            leg = next((leg for leg in plan.plan.legs if leg.leg_id == payload["leg_id"]), None)
            require(leg is not None, "EXIT_PLAN_LEG_MISSING")
            raw = payload["command"]
            expected = daily_command(plan.plan, leg, raw["quantity"], raw["account_id"], raw["trade_date"],
                sum(c["leg_id"] == leg.leg_id and c["command"]["trade_date"] == raw["trade_date"] for c in plan.claims))
            require(command_payload(expected) == raw and 0 < raw["quantity"] <= leg.quantity,
                    "EXIT_PLAN_COMMAND_MISMATCH")
            require(plan.market is not None and digest(plan.market) == payload["market_digest"]
                and admission(plan.plan, plan.market, stamp(at), raw["trade_date"])[0] == "ARMED"
                and next(p for p in plan.market["legs"] if p["leg_id"] == leg.leg_id)["legal"],
                "EXIT_PLAN_CLAIM_WITHOUT_MARKET_PROOF")
            plan.claims.append(payload)
    return plans


def terminal(order):
    """Finished for leg allocation only. Preserve the independent broker state."""
    if order.get("rod_expired") or order.get("rollover_fill_gap"):
        return rod_released(order)
    return (order["submit_stage"] == "NOT_SENT" or
            bool(order["broker_order_id"]) and (not order["reconcile_required"] or order.get("prior_day_terminal_proven", False))
            and order["state"] in {"FILLED", "CANCELLED"})


def leg_status(projection, leg, orders, trade_date):
    claims = [c for c in projection.claims if c["leg_id"] == leg.leg_id]
    rows = [orders[command_from(c["command"]).execution_id] for c in claims]
    filled = sum(row["filled_shares"] for row in rows)
    require(filled <= leg.quantity, "EXIT_PLAN_OVERFILL")
    remaining = leg.quantity - filled
    blocked = [row for row in rows if not terminal(row)]
    state = "FILLED" if remaining == 0 and not blocked else "ARMED"
    if blocked:
        last = blocked[-1]
        state = ("UNKNOWN" if last["state"] == "UNKNOWN" else "RECONCILING"
                 if last["reconcile_required"] or last["trade_date"] != trade_date else
                 "PARTIALLY_FILLED" if filled else "CLAIMED"
                 if last["submit_stage"] == "CLAIMED" else "SUBMITTED")
    return {**asdict(leg), "state": state, "filled_shares": filled, "remaining_shares": remaining,
            "claimable": remaining > 0 and not blocked, "orders": rows}
