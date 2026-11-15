"""Strategy-specific geometry over existing qualified Price Map zones."""
from decimal import Decimal

from app.market.taiwan_price_rules import normalize_taiwan_stock_price
from app.market.tw_trade_setup import TradeSetup, TradeCosts, evaluate_tw_trade_setup
from app.research.mid_swing import _zones, _structural_zones
from app.research.screening_contract import QUALITY_POLICY


def build_setup(item, signal, settings, risk, *, quality=None):
    sign = signal.direction
    if not signal.plan_ready or sign == 0:
        raise ValueError("SCREENING_SIGNAL_NOT_PLAN_READY")
    if (signal.policy == QUALITY_POLICY) != (quality is not None):
        raise ValueError("SCREENING_QUALITY_VERSION_MISMATCH")
    plan = getattr(quality, signal.family + "_plan") if quality else None
    zones = _zones(item.price_map.payload)
    close = float(item.bars.bars[-1].close_price)
    atr = signal.metrics.get("atr")
    if not isinstance(atr, (float, int)) or atr <= 0:
        raise ValueError("SCREENING_ATR_MISSING")
    entry_rule = "at_or_below" if sign == 1 else "at_or_above"
    entry_zone = None
    if signal.family == "reversal":
        level = signal.metrics["structure_price"]
        candidates = [z for z in zones if z.get("side") == ("downside" if sign == 1 else "upside")
            and z["lower_bound"] <= level <= z["upper_bound"]]
        if not candidates:
            raise ValueError("SCREENING_STRUCTURE_ZONE_MISSING")
        entry_zone = min(candidates, key=lambda z: abs(close - (z["upper_bound"] if sign == 1 else z["lower_bound"])))
        entry = entry_zone["upper_bound"] if sign == 1 else entry_zone["lower_bound"]
        edge = entry_zone["lower_bound"] if sign == 1 else entry_zone["upper_bound"]
    elif signal.family == "volume":
        entry = close
        edge = signal.metrics["low"] if sign == 1 else signal.metrics["high"]
        entry_rule = "at_or_above" if sign == 1 else "at_or_below"
    else:
        entry = signal.metrics["upper"] if sign == 1 else signal.metrics["lower"]
        edge = signal.metrics["lower"] if sign == 1 else signal.metrics["upper"]
    boundary = None
    if plan:
        mode = signal.metrics.get("entry_mode")
        if signal.family == "reversal":
            if mode == "reclaim":
                entry, entry_rule = close, "at_or_above" if sign == 1 else "at_or_below"
            anchor = signal.metrics["structure_price"]
        else:
            boundary = signal.metrics["breakout_level"] if signal.family == "volume" else signal.metrics["upper" if sign == 1 else "lower"]
            anchor = boundary
            entry = close if mode == "breakout" else boundary
            entry_rule = ("at_or_above" if sign == 1 else "at_or_below") if mode == "breakout" else ("at_or_below" if sign == 1 else "at_or_above")
            if signal.family == "range" or mode == "retest":
                edge = boundary
        if sign * (entry - anchor) / atr > plan.maximum_chase_atr:
            raise ValueError("SCREENING_ENTRY_TOO_EXTENDED")
    entry = normalize_taiwan_stock_price(entry, direction="down" if sign == 1 else "up")
    stop = normalize_taiwan_stock_price(edge - sign * atr * (plan.stop_buffer_atr if plan else settings.stop_buffer_atr),
        direction="down" if sign == 1 else "up")
    if stop <= 0 or sign * (entry - stop) <= 0:
        raise ValueError("SCREENING_STRUCTURAL_STOP_INVALID")
    stop_atr = abs(entry - stop) / atr
    if plan and not plan.minimum_stop_atr <= stop_atr <= plan.maximum_stop_atr:
        raise ValueError("SCREENING_STOP_ATR_OUTSIDE_BOUNDS")
    key = "lower_bound" if sign == 1 else "upper_bound"
    reference = entry if plan else max(entry, close) if sign == 1 else min(entry, close)
    candidates = sorted((z for z in zones if sign * (z[key] - reference) > 0),
                        key=lambda z: sign * (z[key] - entry))
    targets, selected, obstacles = [], [], []
    structural = {z["zone_id"] for z in _structural_zones(item.price_map.payload, "daily")} if plan else set()
    for zone in candidates:
        price = normalize_taiwan_stock_price(zone[key], direction="down" if sign == 1 else "up")
        if plan:
            move = sign * (price - entry)
            if move / atr < plan.minimum_target_atr or move / abs(entry - stop) < plan.minimum_first_target_rr:
                raise ValueError("SCREENING_NEAR_OBSTACLE_INSUFFICIENT_ROOM")
            if zone.get("zone_id") not in structural:
                obstacles.append(zone)
                continue
        if sign * (price - entry) <= 0 or targets and sign * (price - targets[-1]) <= 0:
            continue
        if selected and not (zone["lower_bound"] > selected[-1]["upper_bound"] if sign == 1
                             else zone["upper_bound"] < selected[-1]["lower_bound"]):
            continue
        targets.append(price)
        selected.append(zone)
        if len(targets) == 2:
            break
    if len(targets) < 2:
        raise ValueError("SCREENING_TWO_STRUCTURAL_TARGETS_MISSING")
    distance = abs(Decimal(str(entry)) - Decimal(str(stop)))
    units = int(risk.risk_budget_twd // (distance * risk.lot_size))
    if risk.max_notional_twd is not None:
        units = min(units, int(risk.max_notional_twd // (Decimal(str(entry)) * risk.lot_size)))
    average_turnover = None
    if quality:
        prior = item.bars.bars[-quality.liquidity_lookback-1:-1]
        if len(prior) != quality.liquidity_lookback or any(b.turnover_value is None or b.turnover_currency != "TWD" for b in prior):
            raise ValueError("SCREENING_LIQUIDITY_HISTORY_UNKNOWN")
        average_turnover = sum(float(b.turnover_value) for b in prior) / len(prior)
        units = min(units, int(Decimal(str(average_turnover)) * Decimal(str(quality.maximum_turnover_participation))
            // (Decimal(str(entry)) * risk.lot_size)))
    shares = units * risk.lot_size
    if shares < 2:
        raise ValueError("SCREENING_RISK_BUDGET_TOO_SMALL")
    first = int(Decimal(shares) * Decimal(str(plan.first_target_fraction))) if plan else shares // 2
    split = [first, shares - first]
    if min(split) < 1:
        raise ValueError("SCREENING_EXIT_ALLOCATION_TOO_SMALL")
    calculation = evaluate_tw_trade_setup(TradeSetup(symbol=item.stock_id, as_of_trade_date=signal.basis_date,
        direction="long" if sign == 1 else "short", entry=entry, stop=stop, targets=tuple(targets),
        quantity=shares, target_quantities=tuple(split)), TradeCosts())
    weighted = calculation.staged_target_scenario.gross_rr
    if weighted < Decimal(str(settings.minimum_weighted_gross_rr)):
        raise ValueError("SCREENING_WEIGHTED_RR_BELOW_MINIMUM")
    result = {"prices": [entry, stop, *targets], "shares": shares, "entry_rule": entry_rule,
        "selected_zones": [entry_zone or {"lower_bound": entry, "upper_bound": entry}, *selected],
        "risk": {"exit_shares": split, "gross_stop_risk_twd": str(distance * shares),
                 "risk_budget_twd": str(risk.risk_budget_twd)},
        "weighted_gross_rr": str(weighted), "minimum_weighted_gross_rr": settings.minimum_weighted_gross_rr,
        "screening": signal.model_dump(mode="json"),
        "limitations": ["NET_RR_UNKNOWN", "RESEARCH_ONLY", "COSTS_SLIPPAGE_AND_GAP_NOT_INCLUDED_IN_RISK_BUDGET"]}
    if quality:
        result["quality"] = {"stop_distance_atr": stop_atr,
            "target_distances_atr": [sign * (p-entry)/atr for p in targets],
            "target_rr": [sign * (p-entry)/abs(entry-stop) for p in targets],
            "intervening_obstacles": obstacles, "average_turnover_twd": average_turnover,
            "first_target_then_original_stop_gross_pnl": sign * (targets[0]-entry) * split[0] - float(distance) * split[1],
            "net_qualification": "unknown", "market_context": "unknown", "portfolio_exposure": "unknown"}
        result["management"] = {"version": 2, "entry_atr": atr, "close_invalidation_level": boundary,
            "after_first_target": quality.after_first_target, "trailing_atr": quality.trailing_atr,
            "time_exit_sessions": quality.time_exit_sessions}
        result["limitations"].extend(["WEIGHTED_RR_IS_TARGET_SCENARIO_NOT_EXPECTANCY", "BACKGROUND_AND_PORTFOLIO_CONTEXT_UNKNOWN"])
    return result
