"""Pure protection order policy over Backend-owned official session evidence.

No provider, clock, position store or sender. Journal claims pin this evidence.
"""
from dataclasses import replace

from execution.validation import require
from .contracts import Command, decimal, day
from .review import stamp


POLICY = "PRIORITY_STOP_V1"


def validate_market(value, symbol):
    require(type(value) is dict and set(value) == {"contract", "symbol", "trade_date", "evaluated_at",
        "valid_until", "source", "windows", "market_order_allowed", "limits", "targets", "reasons"},
        "INVALID_PROTECTION_MARKET")
    require(value["contract"] == "omi.protection-market.v1" and value["symbol"] == symbol,
        "PROTECTION_MARKET_IDENTITY_MISMATCH")
    day(value["trade_date"])
    require(stamp(value["evaluated_at"]) < stamp(value["valid_until"]), "INVALID_PROTECTION_MARKET_TIME")
    require(type(value["market_order_allowed"]) is bool and type(value["reasons"]) is list,
        "INVALID_PROTECTION_MARKET")
    for lot, window in value["windows"].items():
        require(lot in {"Common", "Odd", "Odd_AfterMarket", "Continuous"}
            and len(window) == 2 and stamp(window[0]) < stamp(window[1]), "INVALID_PROTECTION_WINDOW")
    if value["limits"] is not None:
        require(bool(value["source"]) and set(value["limits"]) == {"lower", "upper"}
            and 0 < decimal(value["limits"]["lower"]) <= decimal(value["limits"]["upper"]),
            "INVALID_PROTECTION_LIMITS")
    require(type(value["targets"]) is dict and all(type(v) is bool for v in value["targets"].values()),
        "INVALID_PROTECTION_TARGETS")


def in_window(market, lot, now):
    window = market["windows"].get(lot)
    return bool(window and stamp(window[0]) <= now < stamp(window[1]))


def order_terms(market, quantity, action, now, *, target=None):
    """Return the immediately legal portion; never wait to combine released lots."""
    if not market or not stamp(market["evaluated_at"]) <= now < stamp(market["valid_until"]):
        return None
    if market["reasons"] or market["limits"] is None:
        return None
    if quantity >= 1000 and in_window(market, "Common", now):
        lot, unit, amount = "Common", 1000, quantity // 1000 * 1000
    else:
        lot = "Odd" if in_window(market, "Odd", now) else "Odd_AfterMarket"
        if not in_window(market, lot, now):
            return None
        lot, unit, amount = lot, 1, min(quantity, 999)
    if target is not None:
        if not market["targets"].get(target, False):
            return None  # Never lower TP to fit the daily band.
        return dict(lot=lot, shares_per_unit=unit, quantity=amount, price=target, price_type="LIMIT")
    return dict(lot=lot, shares_per_unit=unit, quantity=amount,
        price=market["limits"]["lower" if action == "Sell" else "upper"], price_type="LIMIT")


def command_for(strategy, base_command, quantity, purpose, market, now, *, historical_market=False):
    target = None
    if purpose.startswith("TAKE_PROFIT"):
        index = int(purpose.split(":")[1]) if ":" in purpose else 0
        target = str(strategy.rules.targets[index]["limit_price"]) if strategy.rules.targets else strategy.rules.take_profit
    terms = order_terms(market, quantity, base_command.action, now, target=target)
    if historical_market and terms and not target and terms["lot"] == "Common" and market["market_order_allowed"] and in_window(market, "Continuous", now):
        terms.update(price=None, price_type="MARKET")
    if terms and terms["price_type"] == "MARKET" and base_command.action == "Sell" and base_command.condition in {"SHORT_SELLING", "CASH_SELLING"}:
        terms = {**terms, "price_type": "LIMIT", "price": market["limits"]["lower"]}
    if terms and base_command.condition != "CASH" and terms["lot"] != "Common":
        return None  # Credit positions cannot be converted into cash odd lots.
    return replace(base_command, **terms) if terms else None


def rod_expired(command, today):
    return type(command) is Command and command.time_in_force == "ROD" and command.trade_date < today


def rod_released(order):
    """Day validity and unresolved fill exposure are separate from broker terminal proof."""
    return order.get("rod_expired", False) and not order.get("rollover_fill_gap")


def needs_reconciliation(order):
    return bool(order.get("rollover_fill_gap") or (
        order["reconcile_required"] and not rod_released(order)
        and not order.get("terminal_proven") and not order.get("rejection_proven")
    ))


def occupied(command, order):
    """Count confirmed fills plus any live remainder or specific unresolved fill exposure."""
    filled = order["filled_shares"]
    if filled is None:
        filled = order.get("confirmed_filled_shares", 0)
    if rod_released(order):
        return filled
    if order.get("rollover_fill_gap"):
        return command.quantity
    if order["submit_stage"] == "NOT_SENT" or order.get("rejection_proven"):
        return 0
    if order["state"] in {"CANCELLED", "FILLED"} and (
            not order["reconcile_required"] or order.get("terminal_proven", False)
            or order.get("prior_day_terminal_proven", False)):
        return filled
    return command.quantity
