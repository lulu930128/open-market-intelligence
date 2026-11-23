"""Pure Native management receipts over Backend-owned completed-daily plans.

No market fetch, calendar, position ledger or broker effect lives here. The
Backend planner owns daily research calculations; Runtime pins actual fills and
consent, journals a plan, and its existing qualified price path executes exits.
"""
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone

from execution.validation import identifier, require
from .contracts import decimal, digest
from .review import stamp


CONTRACTS = ("omi.mid-swing-management.v1", "omi.screening-management.v2")
TAIPEI = timezone(timedelta(hours=8))


def validate_management(value):
    base = {"contract", "creation_id", "revision_id", "holding_sessions", "entry_validity_sessions",
            "planned_trade_dates", "holding_clock", "stop_policy"}
    require(type(value) is dict and value.get("contract") in CONTRACTS, "INVALID_RESEARCH_MANAGEMENT")
    screening = value["contract"] == CONTRACTS[1]
    require(set(value) == base | ({"screening_management"} if screening else set()), "INVALID_RESEARCH_MANAGEMENT")
    require(value["holding_clock"] == "actual_fill_inclusive" and value["stop_policy"] == "structural_buffered_price_touch",
            "INVALID_RESEARCH_MANAGEMENT")
    for key in ("creation_id", "revision_id"):
        identifier(value[key])
    require(type(value["holding_sessions"]) is int and value["holding_sessions"] in {20, 40}
            and type(value["entry_validity_sessions"]) is int and 1 <= value["entry_validity_sessions"] <= 20,
            "INVALID_HOLDING_WINDOW")
    days = value["planned_trade_dates"]
    require(type(days) is list and len(days) == value["holding_sessions"] + value["entry_validity_sessions"] - 1
            and days == sorted(set(days)) and all(date.fromisoformat(d).isoformat() == d for d in days), "INVALID_HOLDING_CALENDAR")
    if screening:
        policy = value["screening_management"]
        require(type(policy) is dict and set(policy) == {"version", "entry_atr", "close_invalidation_level",
            "after_first_target", "trailing_atr", "time_exit_sessions"}, "INVALID_SCREENING_MANAGEMENT")
        require(policy["version"] == 2 and policy["after_first_target"] in {"original", "breakeven"}, "INVALID_SCREENING_MANAGEMENT")
        require(decimal(policy["entry_atr"]) > 0, "INVALID_SCREENING_MANAGEMENT")
        for key in ("close_invalidation_level", "trailing_atr"):
            require(policy[key] is None or decimal(policy[key]) > 0, "INVALID_SCREENING_MANAGEMENT")
        require(policy["time_exit_sessions"] is None or type(policy["time_exit_sessions"]) is int
            and 1 <= policy["time_exit_sessions"] <= value["holding_sessions"], "INVALID_SCREENING_MANAGEMENT")


def position_facts(strategy, entry, exits):
    """Only canonical Native fills can qualify entry cost or first target."""
    filled = entry["filled_shares"]
    fills = entry["fills"]
    entry_price = (str(sum(decimal(f["price"]) * f["quantity"] for f in fills) / filled)
                   if filled and sum(f["quantity"] for f in fills) == filled else None)
    target_fills = [(order["trade_date"], f) for order in exits if strategy.exit_reasons.get(order["execution_id"], "").startswith("TAKE_PROFIT")
                    for f in order["fills"]]
    first_quantity = int(decimal(filled or 0) * decimal(strategy.rules.targets[0]["fraction"])) if strategy.rules.targets else 0
    first_at, total = None, 0
    try:
        # KGI's canonical TW fill stores HHMMSS, paired with the exact child
        # order trade date. Never substitute receipt time or today's date.
        def fill_time(item):
            day, fill = item
            return datetime.strptime(day + fill["source_time"], "%Y-%m-%d%H%M%S").replace(tzinfo=TAIPEI)
        for item in sorted(target_fills, key=fill_time):
            _, fill = item
            total += fill["quantity"]
            if first_quantity and total >= first_quantity:
                first_at = fill_time(item).isoformat()
                break
    except ValueError:
        first_at = None
    return {"entry_filled": filled, "entry_price": entry_price, "first_target_filled_at": first_at,
        "position_digest": digest({"rules": asdict(strategy.rules), "revision": strategy.revision,
            "entry": entry, "exits": exits, "management_state": strategy.management_state})}


def management_view(strategy, facts):
    m, state = strategy.rules.research_management, strategy.management_state
    if m is None:
        return None
    return {"contract": "omi.position-management.v1", "strategy_id": strategy.entry.strategy_id,
        "strategy_revision": strategy.revision, "market": "TW", "symbol": strategy.entry.symbol,
        "entry_trade_date": strategy.entry.trade_date, "rules": asdict(strategy.rules),
        "management_digest": digest(m), "management_state": state, **facts,
        "observation_window_sessions": m["holding_sessions"],
        "time_exit_sessions": (m.get("screening_management") or {}).get("time_exit_sessions"),
        "effects_enabled": strategy.rules.enabled, "trigger_source": "QUALIFIED_NATIVE_TICK",
        "daily_state": "WAITING_FILL" if not facts["entry_filled"] else "WAITING_COMPLETED_DAILY" if state is None else "OBSERVED"}


def validate_plan(strategy, plan, occurred_at):
    require(type(plan) is dict and set(plan) == {"contract", "request_id", "strategy_id", "expected_revision",
        "position_digest", "management_digest", "prior_trade_date", "bar", "effective_from", "held_sessions",
        "stop_price", "exit_reason", "limitations"}, "INVALID_MANAGEMENT_PLAN")
    identifier(plan["request_id"])
    require(plan["contract"] == "omi.position-management.v1" and plan["strategy_id"] == strategy.entry.strategy_id
        and plan["expected_revision"] == strategy.revision, "STALE_MANAGEMENT_PLAN")
    m = strategy.rules.research_management
    require(m is not None and plan["management_digest"] == digest(m), "RESEARCH_MANAGEMENT_MISMATCH")
    bar = plan["bar"]
    require(type(bar) is dict and set(bar) == {"trade_date", "end_at", "available_at", "received_at", "revision",
        "source_ref", "price_basis", "finalization", "open", "high", "low", "close"}, "INVALID_MANAGEMENT_BAR")
    day = date.fromisoformat(bar["trade_date"]).isoformat()
    require(day == bar["trade_date"] and day >= strategy.entry.trade_date
        and date.fromisoformat(plan["effective_from"]).isoformat() == plan["effective_from"] > day, "INVALID_MANAGEMENT_DATE")
    require(bar["finalization"] in {"final", "corrected"} and bar["price_basis"] == "raw"
        and bool(bar["revision"]) and bool(bar["source_ref"]), "UNQUALIFIED_MANAGEMENT_BAR")
    require(stamp(bar["end_at"]).astimezone(TAIPEI).date().isoformat() == day
        and stamp(bar["end_at"]) <= stamp(bar["available_at"]) <= stamp(occurred_at)
        and stamp(bar["received_at"]) <= stamp(occurred_at), "UNRELEASED_MANAGEMENT_BAR")
    values = {key: decimal(bar[key]) for key in ("open", "high", "low", "close")}
    require(0 < values["low"] <= min(values["open"], values["close"]) <= max(values["open"], values["close"]) <= values["high"], "INVALID_MANAGEMENT_BAR")
    previous = strategy.management_state
    require(plan["prior_trade_date"] == (previous["bar"]["trade_date"] if previous else None), "STALE_MANAGEMENT_CURSOR")
    correction = previous is not None and day == previous["bar"]["trade_date"]
    require(day == (previous["bar"]["trade_date"] if correction else previous["effective_from"] if previous else strategy.entry.trade_date),
        "MANAGEMENT_DAILY_GAP")
    require(type(plan["held_sessions"]) is int and plan["held_sessions"] == (
        previous["held_sessions"] + (not correction) if previous else 1), "INVALID_MANAGEMENT_CLOCK")
    old_stop = decimal(previous["stop_price"] if previous else strategy.rules.stop_loss)
    require(strategy.rules.direction * (decimal(plan["stop_price"]) - old_stop) >= 0, "MANAGEMENT_STOP_CANNOT_LOOSEN")
    policy = m.get("screening_management") or {}
    reason = plan["exit_reason"]
    boundary = policy.get("close_invalidation_level")
    require(reason in {None, "STRUCTURE_EXIT", "TIME_EXIT"}, "INVALID_MANAGEMENT_EXIT")
    require(reason != "STRUCTURE_EXIT" or boundary is not None
        and strategy.rules.direction * (values["close"] - decimal(boundary)) < 0, "UNBACKED_STRUCTURE_EXIT")
    require(reason != "TIME_EXIT" or policy.get("time_exit_sessions") is not None
        and plan["held_sessions"] >= policy["time_exit_sessions"], "UNBACKED_TIME_EXIT")


def effective_rules(strategy, trade_date):
    state = strategy.management_state
    rules = strategy.rules
    if not state or trade_date < state["effective_from"]:
        return rules
    stop = str(max(decimal(rules.stop_loss), decimal(state["stop_price"])) if rules.direction == 1
               else min(decimal(rules.stop_loss), decimal(state["stop_price"])))
    return replace(rules, stop_loss=stop, stop_limit_price=stop)
