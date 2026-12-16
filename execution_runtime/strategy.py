"""Pure mutable-strategy contracts/replay/projections, never a broker ledger.

Broker quantities come from the runtime's existing order/fill facts. TW ROD
expiry releases unused capacity while preserving fills and scoped uncertainty.
"""

from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta, timezone

from execution.validation import identifier, integer, money, require
from .contracts import Command, command_from, decimal, digest, encoded
from .review import stamp
from .research_management import validate_management, validate_plan, effective_rules
from .protection import POLICY, command_for, needs_reconciliation, occupied, validate_market


STRATEGY_VERSION = 1
KINDS = frozenset({"STRATEGY_CREATED", "STRATEGY_REVISED", "STRATEGY_EXIT_REQUESTED",
                   "STRATEGY_PRICE_OBSERVED", "STRATEGY_EXIT_CLAIMED", "STRATEGY_MANAGEMENT_OBSERVED",
                   "STRATEGY_MARKET_OBSERVED"})
CONSENT_POLICY = "MUTABLE_REDUCE_EXIT_V1_PROVISIONAL"


def price_trigger(rules, price):
    value = decimal(price)
    direction = rules.direction
    if rules.stop_loss is not None and direction * (value - decimal(rules.stop_loss)) <= 0:
        return "STOP"
    reached = [i for i, target in enumerate(rules.targets)
               if direction * (value - decimal(target["price"])) >= 0]
    if reached:
        return f"TAKE_PROFIT:{max(reached)}"
    return "TAKE_PROFIT" if not rules.targets and rules.take_profit is not None and direction * (value - decimal(rules.take_profit)) >= 0 else None


def holding_status(strategy, entry, now):
    m = strategy.rules.research_management
    if m is None:
        return None
    filled = entry["filled_shares"]
    started = bool(filled)
    return {"contract": m["contract"], "holding_clock": m["holding_clock"],
        "state": "UNKNOWN" if filled is None else "WAITING_FILL" if not started else "HOLDING",
        "first_fill_trade_date": strategy.entry.trade_date if started else None,
        "observation_window_sessions": m["holding_sessions"], "observation_window_forces_exit": False,
        "time_exit_sessions": (m.get("screening_management") or {}).get("time_exit_sessions"),
        "stop_policy": m["stop_policy"], "research_structure_monitor": "SEPARATE_RESEARCH_OWNER"}


def trigger_target(rules, price, filled, unit=1, *, entry_date=None, observed_at=None):
    reason = price_trigger(rules, price)
    if reason is None:
        return None, None
    if reason.startswith("TAKE_PROFIT:"):
        fraction = sum(decimal(t["fraction"]) for t in rules.targets[:int(reason.split(":")[1]) + 1])
        sold = int(decimal(filled) * fraction // unit) * unit
        return (reason, filled - sold) if sold else (None, None)
    return reason, 0


def managed_trigger(strategy, price, filled, observed_at):
    day = stamp(observed_at).astimezone(timezone(timedelta(hours=8))).date().isoformat()
    rules = effective_rules(strategy, day)
    reason, target = trigger_target(rules, price, filled, exit_unit(strategy.entry, rules))
    state = strategy.management_state
    if filled and reason != "STOP" and state and state["exit_reason"] and day >= state["effective_from"]:
        return state["exit_reason"], 0
    return reason, target


@dataclass(frozen=True)
class StrategyRules:
    stop_loss: str | None
    take_profit: str | None
    exit_limit_price: str
    protection_mode: str = "LOCAL_SYNTHETIC"
    direction: int = 1
    targets: tuple = ()
    stop_limit_price: str | None = None
    enabled: bool = False
    research_management: dict | None = None

    def validate(self):
        if self.research_management is not None:
            validate_management(self.research_management)
            require(self.stop_loss is not None, "RESEARCH_STOP_REQUIRED")
        require(self.protection_mode == "LOCAL_SYNTHETIC", "BROKER_NATIVE_PROTECTION_UNSUPPORTED")
        require(type(self.direction) is int and self.direction in {1, -1}, "INVALID_STRATEGY_DIRECTION")
        require(type(self.enabled) is bool, "INVALID_STRATEGY_ENABLED")
        require(type(self.targets) in {tuple, list}, "INVALID_STRATEGY_TARGETS")
        for target in self.targets:
            require(type(target) is dict and set(target) == {"price", "fraction", "limit_price"}, "INVALID_STRATEGY_TARGET")
            require(0 < decimal(target["fraction"]) <= 1 and decimal(target["price"]) > 0 and decimal(target["limit_price"]) > 0, "INVALID_STRATEGY_TARGET")
        if self.targets:
            require(sum(decimal(t["fraction"]) for t in self.targets) == 1, "INVALID_TARGET_FRACTIONS")
            prices = [self.direction * decimal(t["price"]) for t in self.targets]
            require(prices == sorted(set(prices)), "INVALID_TARGET_ORDER")
        for value in (self.stop_loss, self.take_profit, self.exit_limit_price, self.stop_limit_price):
            if value is None:
                continue
            require(type(value) is str and len(value) <= 64, "INVALID_STRATEGY_PRICE")
            price = decimal(value)
            money(price, positive=True)
            native = int(price) if price == price.to_integral_value() else float(price)
            require(decimal(native) == price, "PRICE_PRECISION_LOSS")
        require(self.exit_limit_price is not None, "EXIT_LIMIT_REQUIRED")
        if self.stop_loss is not None and self.take_profit is not None:
            require(self.direction * (decimal(self.take_profit) - decimal(self.stop_loss)) > 0, "INVALID_PROTECTION_LEVELS")


@dataclass(frozen=True)
class SourceSnapshot:
    source_id: str
    observed_at: str
    content: dict

    def validate(self):
        identifier(self.source_id)
        stamp(self.observed_at)
        require(type(self.content) is dict, "INVALID_STRATEGY_SOURCE")
        require(len(encoded(self.content)) <= 65536, "STRATEGY_SOURCE_TOO_LARGE")


def source_payload(source):
    require(type(source) is SourceSnapshot, "INVALID_STRATEGY_SOURCE")
    source.validate()
    body = asdict(source)
    return {**body, "digest": digest(body)}


def validate_source(value, occurred_at):
    require(type(value) is dict and set(value) == {"source_id", "observed_at", "content", "digest"},
            "INVALID_STRATEGY_SOURCE")
    source = SourceSnapshot(value["source_id"], value["observed_at"], value["content"])
    require(value == source_payload(source), "STRATEGY_SOURCE_DIGEST_MISMATCH")
    require(stamp(source.observed_at) <= stamp(occurred_at), "FUTURE_STRATEGY_SOURCE")


@dataclass(frozen=True)
class Strategy:
    entry: Command
    review_id: str
    review_digest: str
    owner_id: str
    source: str
    revision: int
    rules: StrategyRules
    source_snapshot: dict
    created_at: str
    updated_at: str
    target_position: int | None = None
    exit_owner: str | None = None
    exit_reason: str | None = None
    exits: tuple[Command, ...] = ()
    requests: dict = field(default_factory=dict)
    last_price_at: str | None = None
    management_state: dict | None = None
    exit_reasons: dict = field(default_factory=dict)
    exit_policies: dict = field(default_factory=dict)
    market: dict | None = None


def exit_unit(entry, rules):
    return 1 if rules.research_management and entry.condition == "CASH" else entry.shares_per_unit


def exit_command(strategy, quantity, trade_date=None):
    """Deterministic child identity; all economic fields stay in the journal."""
    identity = "exit-" + digest([strategy.entry.execution_id, len(strategy.exits) + 1])
    rules, reason = effective_rules(strategy, trade_date or strategy.entry.trade_date), strategy.exit_reason or ""
    price = rules.exit_limit_price
    if reason == "STOP" and rules.stop_limit_price is not None:
        price = rules.stop_limit_price
    elif reason.startswith("TAKE_PROFIT:"):
        index = int(reason.split(":")[1])
        if index < len(rules.targets):
            price = str(rules.targets[index]["limit_price"])
    mapping = {"condition": "CASH"} if strategy.entry.condition == "CASH_SELLING" else {}
    if rules.research_management and strategy.entry.condition == "CASH" and quantity % strategy.entry.shares_per_unit:
        mapping.update(lot="Odd", shares_per_unit=1)
    return replace(strategy.entry, request_id=identity, intent_id=identity,
                   action="Sell" if strategy.entry.action == "Buy" else "Buy", quantity=quantity, price=price, **mapping,
                   revision=strategy.revision, trade_date=trade_date or strategy.entry.trade_date)


def _target(strategy, target, request_id, reason):
    if strategy.exit_reason == "STOP":
        return strategy
    if reason == "STOP":
        return replace(strategy, target_position=0, exit_owner=request_id, exit_reason=reason)
    if strategy.target_position is None or target < strategy.target_position:
        return replace(strategy, target_position=target, exit_owner=request_id, exit_reason=reason)
    return strategy


def replay(records, reviews, *, initial=None):
    """Same deterministic validation on append and startup; no database/cache."""
    strategies = {} if initial is None else dict(initial)
    for kind, occurred_at, payload in records:
        require(kind in KINDS, "UNSUPPORTED_STRATEGY_EVENT")
        require(type(payload) is dict and type(payload.get("strategy_version")) is int
                and payload["strategy_version"] == STRATEGY_VERSION, "UNSUPPORTED_STRATEGY_VERSION")
        sid, revision = payload.get("strategy_id"), payload.get("strategy_revision")
        identifier(sid)
        integer(revision, positive=True)
        stamp(occurred_at)
        base = {"strategy_version", "strategy_id", "strategy_revision"}
        extras = {
            "STRATEGY_CREATED": {"review_id", "review_digest", "rules", "source_snapshot", "consent_policy"},
            "STRATEGY_REVISED": {"request_id", "rules", "source_snapshot"},
            "STRATEGY_EXIT_REQUESTED": {"request_id", "target_position", "reason", "source_snapshot"},
            "STRATEGY_PRICE_OBSERVED": {"request_id", "symbol", "price", "source_snapshot"},
            "STRATEGY_EXIT_CLAIMED": {"command", "exit_owner", "target_position"},
            "STRATEGY_MANAGEMENT_OBSERVED": {"request_id", "plan"},
            "STRATEGY_MARKET_OBSERVED": {"market"},
        }[kind]
        optional = {"filled_quantity"} if kind == "STRATEGY_PRICE_OBSERVED" else {"policy", "purpose", "market"} if kind == "STRATEGY_EXIT_CLAIMED" else set()
        require(set(payload) - optional == base | extras, "INVALID_STRATEGY_RECORD")
        if "source_snapshot" in payload:
            validate_source(payload["source_snapshot"], occurred_at)
        if "rules" in payload:
            require(type(payload["rules"]) is dict, "INVALID_STRATEGY_RULES")
            rules = StrategyRules(**payload["rules"])
            rules.validate()
        if kind == "STRATEGY_CREATED":
            review = reviews.get(payload["review_id"])
            require(sid not in strategies and review is not None and review.state == "EXECUTION",
                    "EXECUTED_STRATEGY_REVIEW_REQUIRED")
            entry = review.draft.command
            require(entry.strategy_id == sid and entry.revision == revision and
                    review.snapshot["digest"] == payload["review_digest"], "STRATEGY_REVIEW_MISMATCH")
            require(rules.direction == (1 if entry.action == "Buy" else -1), "STRATEGY_DIRECTION_MISMATCH")
            require(payload["consent_policy"] == CONSENT_POLICY, "UNSUPPORTED_STRATEGY_CONSENT")
            require(stamp(review.confirmed_at) <= stamp(occurred_at), "STRATEGY_TIME_REVERSED")
            strategies[sid] = Strategy(entry, review.draft.review_id, payload["review_digest"],
                review.draft.owner_id, review.draft.source, revision, rules, payload["source_snapshot"],
                occurred_at, occurred_at)
            continue
        require(sid in strategies, "UNKNOWN_STRATEGY")
        strategy = strategies[sid]
        require(stamp(occurred_at) >= stamp(strategy.updated_at), "STRATEGY_TIME_REVERSED")
        require(revision == strategy.revision + (kind == "STRATEGY_REVISED"), "STALE_STRATEGY_REVISION")
        request_id = payload.get("request_id")
        if request_id is not None:
            identifier(request_id)
            require(request_id not in strategy.requests, "DUPLICATE_STRATEGY_REQUEST")
            strategy = replace(strategy, requests={**strategy.requests, request_id: (kind, payload)})
        if kind == "STRATEGY_REVISED":
            require(rules.research_management == strategy.rules.research_management, "RESEARCH_MANAGEMENT_IMMUTABLE")
            require(rules.direction == (1 if strategy.entry.action == "Buy" else -1), "STRATEGY_DIRECTION_MISMATCH")
            strategy = replace(strategy, rules=rules, revision=revision, source_snapshot=payload["source_snapshot"])
        elif kind == "STRATEGY_EXIT_REQUESTED":
            target = payload["target_position"]
            integer(target)
            require(target % strategy.entry.shares_per_unit == 0, "QUANTITY_UNIT_MISMATCH")
            require(payload["reason"] in {"MANUAL", "REDUCE"} and
                    (payload["reason"] == "REDUCE" or target == 0), "INVALID_EXIT_REASON")
            require(strategy.target_position is None or target <= strategy.target_position,
                    "NEW_EXPOSURE_REQUIRES_PREVIEW_CONFIRM")
            strategy = _target(strategy, target, request_id, payload["reason"])
        elif kind == "STRATEGY_PRICE_OBSERVED":
            require(payload["symbol"] == strategy.entry.symbol, "STRATEGY_SYMBOL_MISMATCH")
            require(type(payload["price"]) is str and decimal(payload["price"]) > 0,
                    "INVALID_STRATEGY_PRICE")
            observed_at = payload["source_snapshot"]["observed_at"]
            # Distinct ticks may share a source timestamp's precision. Only
            # strictly older ticks are ignored; request identity handles repeats.
            if strategy.last_price_at is None or stamp(observed_at) >= stamp(strategy.last_price_at):
                price, rules = decimal(payload["price"]), strategy.rules
                reason, target = managed_trigger(strategy, price, payload.get("filled_quantity", strategy.entry.quantity), observed_at)
                if reason:
                    strategy = _target(strategy, target, request_id, reason)
                strategy = replace(strategy, last_price_at=observed_at)
        elif kind == "STRATEGY_MARKET_OBSERVED":
            validate_market(payload["market"], strategy.entry.symbol)
            require(stamp(payload["market"]["evaluated_at"]) <= stamp(occurred_at), "PROTECTION_MARKET_FUTURE")
            strategy = replace(strategy, market=payload["market"])
        elif kind == "STRATEGY_MANAGEMENT_OBSERVED":
            plan = payload["plan"]
            require(request_id == plan["request_id"], "MANAGEMENT_REQUEST_MISMATCH")
            validate_plan(strategy, plan, occurred_at)
            # A correction is prospective; it cannot undo an already accepted
            # exit decision or loosen a previously established protection.
            previous = strategy.management_state
            if previous and previous["exit_reason"]:
                plan = {**plan, "exit_reason": previous["exit_reason"]}
            strategy = replace(strategy, management_state=plan)
        else:
            command = command_from(payload["command"])
            command.validate()
            claim_day = stamp(occurred_at).astimezone(timezone.utc if getattr(command, "market", "TW") == "US" else timezone(timedelta(hours=8))).date().isoformat()
            if payload.get("policy") == POLICY:
                purpose = payload["purpose"]
                require(purpose == strategy.exit_reason or purpose.startswith("TAKE_PROFIT")
                    and strategy.exit_reason != "STOP" and strategy.rules.enabled, "STRATEGY_EXIT_PURPOSE_MISMATCH")
                validate_market(payload["market"], strategy.entry.symbol)
                expected_command = command_for(strategy, exit_command(strategy, command.quantity, command.trade_date),
                    command.quantity, purpose, payload["market"], stamp(occurred_at),
                    historical_market=command.price_type == "MARKET")
            else:
                purpose = strategy.exit_reason or ""
                expected_command = exit_command(strategy, command.quantity, command.trade_date)
            require((strategy.target_position is not None or payload.get("policy") == POLICY)
                    and payload["exit_owner"] == strategy.exit_owner
                    and payload["target_position"] == strategy.target_position and
                    strategy.entry.trade_date <= command.trade_date == claim_day and
                    command == expected_command,
                    "STRATEGY_EXIT_CLAIM_MISMATCH")
            strategy = replace(strategy, exits=(*strategy.exits, command),
                exit_reasons={**strategy.exit_reasons, command.execution_id: purpose},
                exit_policies={**strategy.exit_policies, command.execution_id: payload.get("policy")})
        strategies[sid] = replace(strategy, updated_at=occurred_at)
    return strategies


def quantities(strategy, entry, exits, trade_date=None):
    """Projection from canonical orders. No virtual ownership of fungible stock."""
    known = entry["filled_shares"] is not None and all(o["filled_shares"] is not None for o in exits)
    entered = entry["filled_shares"] if entry["filled_shares"] is not None else entry.get("confirmed_filled_shares", 0)
    exited = sum(o["filled_shares"] if o["filled_shares"] is not None else o.get("confirmed_filled_shares", 0) for o in exits)
    committed = sum(occupied(c, o) if o.get("rod_expired") or strategy.rules.enabled or strategy.exit_policies.get(c.execution_id) == POLICY else
        (0 if o["submit_stage"] == "NOT_SENT" else c.quantity) for c, o in zip(strategy.exits, exits))
    # A late prior-day exit may make today's still-working protection excessive.
    # Expose that reservation to the existing excess-cancel path. Claim-time
    # backing is verified separately against the Journal prefix.
    excess = committed > entered and any(o.get("rod_expired") for o in exits)
    require(0 <= exited <= min(committed, entered) and (committed <= entered or excess),
            "STRATEGY_QUANTITY_CONFLICT")
    effective, reserved = entered - exited, committed - exited
    if entered == strategy.entry.quantity:
        remaining = 0
    elif entry["state"] in {"CANCELLED", "REJECTED"}:
        remaining = None if entry["reconcile_required"] and not entry.get("terminal_proven") else 0
    else:
        remaining = strategy.entry.quantity - entered
    prior_session = trade_date is not None and strategy.entry.trade_date < trade_date
    if prior_session and remaining:
        # Yesterday's ROD cannot be cancelled today. Absence from today's
        # reports neither proves its final balance nor erases historical fills.
        remaining = None
    entry_open = occupied(strategy.entry, entry) > entered or needs_reconciliation(entry)
    order_work = bool(entry_open or reserved or any(needs_reconciliation(o) for o in exits))
    target = strategy.target_position
    available = max(0, effective - reserved - target) if target is not None and entry["filled_shares"] is not None else 0
    unresolved = excess or (entry["reconcile_required"] and not entry.get("terminal_proven")) or any(
        needs_reconciliation(o) if o.get("rod_expired") else o["reconcile_required"] and not o.get("terminal_proven")
        for o in exits)
    if target is None:
        lifecycle = ("RECONCILING" if entry["state"] in {"UNKNOWN", "RECONCILING"} else
                     "ENTRY_ACTIVE" if not entered else "CLOSED" if effective == 0 and remaining == 0 and reserved == 0 and not unresolved
                     else "ENTRY_PARTIAL" if remaining else "ACTIVE")
    elif effective == 0 and remaining == 0 and reserved == 0 and not unresolved:
        lifecycle = "CLOSED"
    elif target > 0 and effective == target and remaining == 0 and reserved == 0 and not unresolved:
        lifecycle = "ACTIVE"
    else:
        lifecycle = "RECONCILING" if strategy.exits or entry["cancel_stage"] else "EXITING"
    if known and not effective and not order_work:
        lifecycle, unresolved = "CLOSED", False
    blocked = [o["execution_id"] for c, o in zip(strategy.exits, exits) if occupied(c, o) > (o["filled_shares"] or 0) and o["state"] in
               {"UNKNOWN", "REJECTED", "CANCELLED", "RECONCILING"} and (o["filled_shares"] is None or o["filled_shares"] < o["quantity"])
               and o["submit_stage"] != "NOT_SENT"]
    return {"state": lifecycle, "entry_filled": entered, "exit_filled": exited,
            "entry_remaining": remaining, "effective_position": effective,
            "protected_quantity": None, "reserved_exit_quantity": reserved,
            "available_exit_quantity": available, "target_position": target,
            "entry_session": "PRIOR_SESSION" if prior_session else "CURRENT_SESSION",
            "entry_cancel_eligible": not prior_session,
            "position_basis": "BROKER_CUMULATIVE" if entry.get("fill_status") == "BROKER_CUMULATIVE" else "UNQUALIFIED" if not known else "STRATEGY_FILL_LINEAGE_NOT_ACCOUNT_INVENTORY",
            "protection_guaranteed": False, "exit_order_type": "AGGRESSIVE_LIMIT_ROD" if strategy.rules.enabled else "LOCAL_LIMIT_ROD",
            "exit_fill_guaranteed": False,
            "trigger_state": "TRIGGERED" if target is not None else "NOT_TRIGGERED",
            "exit_execution_state": "FILLED" if committed and exited == committed else
                                    "CLAIMED_UNFILLED" if committed else "NOT_SUBMITTED",
            "unresolved_exit_claims": blocked, "reconcile_required": unresolved, "has_order_work": order_work,
            "not_sent_exits": [o["execution_id"] for o in exits if o["submit_stage"] == "NOT_SENT"],
            "fill_history_complete": False}
