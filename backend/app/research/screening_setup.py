"""Strategy-specific geometry over existing qualified Price Map zones."""
from decimal import Decimal

from app.market.taiwan_price_rules import normalize_taiwan_stock_price
from app.market.tw_trade_setup import TradeSetup, TradeCosts, evaluate_tw_trade_setup
from app.research.mid_swing import _zones, _structural_zones
from app.research.screening_contract import DIRECTION_POLICY, PriceResearch, PriceResearchScenario


def build_setup(item, signal, settings, risk, *, quality=None, directions=None, scenario_id=None):
    """Formal geometry retains all existing risk/liquidity/R gates; default S1."""
    zone = None
    if signal.reversal_evidence is not None or signal.right_trend is not None or signal.consolidation is not None:
        prefix = "S" if signal.direction == 1 else "R"
        if scenario_id is not None and scenario_id not in {prefix + "1", prefix + "2"}:
            raise ValueError("SCREENING_STRUCTURE_SCENARIO_INVALID")
        scenarios = (_consolidation_structure_zones(item.price_map.payload, signal) if signal.consolidation else
            _right_structure_zones(item.price_map.payload, signal) if signal.right_trend else _left_structure_zones(item.price_map.payload, signal))
        index = 1 if scenario_id in {"S2", "R2"} else 0
        if len(scenarios) <= index:
            raise ValueError("SCREENING_STRUCTURE_ZONE_MISSING")
        zone = scenarios[index]
    return _build_qualified_setup(item, signal, settings, risk, quality=quality, directions=directions, zone_override=zone)


def _build_qualified_setup(item, signal, settings, risk, *, quality=None, directions=None, zone_override=None):
    sign = signal.direction
    if not signal.plan_ready or sign == 0:
        raise ValueError("SCREENING_SIGNAL_NOT_PLAN_READY")
    if signal.consolidation and signal.metrics.get("entry_mode") not in signal.consolidation.research_entry_modes:
        raise ValueError("CONSOLIDATION_ENTRY_EVENT_NOT_READY")
    if signal.policy != DIRECTION_POLICY or quality is None:
        raise ValueError("RETIRED_SCREENING_POLICY")
    if signal.family == "trend" and directions is None:
        raise ValueError("SCREENING_TREND_SETTINGS_MISSING")
    plan = directions.trend_plan if signal.family == "trend" else getattr(quality, signal.family + "_plan")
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
        if not candidates and zone_override is None:
            raise ValueError("SCREENING_STRUCTURE_ZONE_MISSING")
        entry_zone = zone_override or min(candidates, key=lambda z: abs(close - (z["upper_bound"] if sign == 1 else z["lower_bound"])))
        entry = entry_zone["upper_bound"] if sign == 1 else entry_zone["lower_bound"]
        edge = entry_zone["lower_bound"] if sign == 1 else entry_zone["upper_bound"]
    elif signal.family == "trend":
        entry, edge = close, signal.metrics["structure_price"]
        if signal.right_trend:
            candidates = _right_structure_zones(item.price_map.payload, signal)
            if not candidates:
                raise ValueError("RIGHT_TRUE_STRUCTURE_ZONE_MISSING")
            entry_zone = zone_override or candidates[0]
            edge = entry_zone["lower_bound" if sign == 1 else "upper_bound"]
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
            if signal.reversal_evidence is not None:
                anchor = entry_zone["upper_bound" if sign == 1 else "lower_bound"]
                margin = quality.structure_break_margin_atr
                margin = quality.reclaim_margin_atr if margin is None else margin
                boundary = edge - sign * margin * atr
        else:
            boundary = signal.metrics["breakout_level"] if signal.family in {"volume", "trend"} else signal.metrics["upper" if sign == 1 else "lower"]
            anchor = boundary
            entry = close if mode in {"breakout", "continuation"} else boundary
            entry_rule = ("at_or_above" if sign == 1 else "at_or_below") if mode in {"breakout", "continuation"} else ("at_or_below" if sign == 1 else "at_or_above")
            if signal.family == "range" or mode == "retest":
                edge = boundary
            if signal.right_trend:
                edge = entry_zone["lower_bound" if sign == 1 else "upper_bound"]
                if mode == "retest":
                    entry = entry_zone["upper_bound" if sign == 1 else "lower_bound"]
                boundary = edge - sign * quality.reclaim_margin_atr * atr
            if signal.consolidation:
                candidates = _consolidation_structure_zones(item.price_map.payload, signal)
                if not candidates:
                    raise ValueError("CONSOLIDATION_TRUE_STRUCTURE_ZONE_MISSING")
                entry_zone = zone_override or candidates[0]
                edge = entry_zone["lower_bound" if sign == 1 else "upper_bound"]
                if mode == "retest":
                    entry = entry_zone["upper_bound" if sign == 1 else "lower_bound"]
                boundary = edge - sign * quality.reclaim_margin_atr * atr
        if sign * (entry - anchor) / atr > plan.maximum_chase_atr:
            raise ValueError("SCREENING_ENTRY_TOO_EXTENDED")
    entry = normalize_taiwan_stock_price(entry, direction="down" if sign == 1 else "up")
    stop = normalize_taiwan_stock_price(edge - sign * atr * plan.stop_buffer_atr,
        direction="down" if sign == 1 else "up")
    if stop <= 0 or sign * (entry - stop) <= 0 or boundary is not None and boundary <= 0:
        raise ValueError("SCREENING_STRUCTURAL_STOP_INVALID")
    stop_atr = abs(entry - stop) / atr
    if plan and not plan.minimum_stop_atr <= stop_atr <= plan.maximum_stop_atr:
        raise ValueError("SCREENING_STOP_ATR_OUTSIDE_BOUNDS")
    key = "lower_bound" if sign == 1 else "upper_bound"
    reference = entry
    candidates = sorted((z for z in zones if sign * (z[key] - reference) > 0),
                        key=lambda z: sign * (z[key] - entry))
    targets, selected, obstacles = [], [], []
    structural = {z["zone_id"] for z in _structural_zones(item.price_map.payload, "daily")}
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
    first = int(Decimal(shares) * Decimal(str(plan.first_target_fraction)))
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
        if signal.reversal_evidence is not None:
            result["management"]["close_invalidation_action"] = "warning_only"
        result["limitations"].extend(["WEIGHTED_RR_IS_TARGET_SCENARIO_NOT_EXPECTANCY", "BACKGROUND_AND_PORTFOLIO_CONTEXT_UNKNOWN"])
    return result


def _left_structure_zones(payload, signal):
    sign, level = signal.direction, signal.metrics["structure_price"]
    zones = [z for z in _structural_zones(payload, "daily")
        if z.get("side") == ("downside" if sign == 1 else "upside")]
    containing = [z for z in zones if z["lower_bound"] <= level <= z["upper_bound"]]
    if not containing:
        return []
    first = min(containing, key=lambda z: z["upper_bound"]-z["lower_bound"])
    deeper = [z for z in zones if (z["upper_bound"] < first["lower_bound"] if sign == 1
        else z["lower_bound"] > first["upper_bound"])]
    deeper.sort(key=lambda z: sign * (level-z["upper_bound" if sign == 1 else "lower_bound"]))
    return [first, *deeper[:1]]


def _right_structure_zones(payload, signal):
    sign, close = signal.direction, signal.metrics["close"]
    zones = [z for z in _structural_zones(payload, "daily")
        if sign*(close-z["upper_bound" if sign == 1 else "lower_bound"]) >= 0]
    zones.sort(key=lambda z: sign*(close-z["upper_bound" if sign == 1 else "lower_bound"]))
    selected = []
    for zone in zones:
        if not selected or (zone["upper_bound"] < selected[-1]["lower_bound"] if sign == 1 else zone["lower_bound"] > selected[-1]["upper_bound"]):
            selected.append(zone)
        if len(selected) == 2:
            break
    return selected


def _consolidation_structure_zones(payload, signal):
    if signal.direction == 0:
        return []
    level = signal.metrics["upper" if signal.direction == 1 else "lower"]
    # The observed boundary is not itself a fabricated Price Map zone. Require
    # a daily structural source covering it; derived Fib cannot supply the stop.
    zones = [z for z in _structural_zones(payload, "daily") if z["lower_bound"] <= level <= z["upper_bound"]]
    return sorted(zones, key=lambda z: (z["upper_bound"]-z["lower_bound"], z["zone_id"]))[:1]


def plan_identity_parts(signal):
    """Add a scenario discriminator only for the new consolidation contract."""
    return [signal.metrics["entry_mode"]] if signal.consolidation is not None else []


def align_right_price_map(item, signal, *, blocked=()):
    if signal.right_trend is None:
        return signal
    fib = signal.right_trend.fibonacci
    if blocked or item is None or item.price_map is None or fib.status != "available":
        return signal
    zones = _structural_zones(item.price_map.payload, "daily")
    aligned = {f"{kind}:{ratio}": tuple(z["zone_id"] for z in zones if z["lower_bound"] <= price <= z["upper_bound"])
        for kind, levels in (("retracement", fib.retracements), ("extension", fib.extensions)) for ratio, price in levels.items()}
    available = any(aligned.values())
    fib = fib.model_copy(update={"aligned_zone_ids": aligned, "alignment_status": "aligned" if available else "unconfirmed",
        "reason_codes": () if available else ("FIB_PRICE_MAP_ALIGNMENT_UNCONFIRMED",)})
    return signal.model_copy(update={"right_trend": signal.right_trend.model_copy(update={"fibonacci": fib})})


def build_price_research(item, signal, settings, *, blocked=(), fixed_research=False):
    """Price-first alternatives survive formal sizing and target-count failures."""
    right = signal.right_trend is not None
    consolidation = signal.consolidation is not None
    prefix = "CONSOLIDATION" if consolidation else "RIGHT" if right else "LEFT"
    version = "tw.consolidation_price_research.v1" if consolidation else "tw.right_price_research.v1" if right else "tw.left_price_research.v1"
    if consolidation and signal.direction == 0:
        return PriceResearch(version=version, status="data_unknown", reason_codes=("CONSOLIDATION_DIRECTION_UNCONFIRMED",))
    if blocked or item is None or item.price_map is None:
        return PriceResearch(version=version, status="data_unknown", reason_codes=tuple(blocked) or (prefix + "_PRICE_MAP_UNKNOWN",))
    payload, sign = item.price_map.payload, signal.direction
    zones = _consolidation_structure_zones(payload, signal) if consolidation else _right_structure_zones(payload, signal) if right else _left_structure_zones(payload, signal)
    if not zones:
        return PriceResearch(version=version, status="data_unknown", basis_revision=payload.get("basis_revision"),
            reason_codes=(prefix + "_TRUE_STRUCTURE_ZONE_MISSING",))
    quality = settings.quality
    plan = quality.range_plan if consolidation else settings.directions.trend_plan if right else quality.reversal_plan
    atr = signal.metrics["atr"]
    close = float(item.bars.bars[-1].close_price)
    all_zones = _zones(payload)
    structural = {z["zone_id"] for z in _structural_zones(payload, "daily")}
    margin = quality.structure_break_margin_atr
    margin = quality.reclaim_margin_atr if margin is None else margin
    scenarios = []
    from app.market.tw_swing_screening import SwingRiskBudget
    risk = SwingRiskBudget(risk_budget_twd=settings.plan.risk_budget_twd,
        max_notional_twd=settings.plan.max_notional_twd, lot_size=settings.plan.lot_size)
    modes = ("breakout", "retest") if consolidation else ("breakout", "retest", "continuation") if right else (None,)
    for index, zone, entry_mode in ((i, z, mode) for i, z in enumerate(zones) for mode in modes):
        rounding = "down" if sign == 1 else "up"
        entry = normalize_taiwan_stock_price(close if signal.metrics.get("entry_mode") == "reclaim" else
            zone["upper_bound" if sign == 1 else "lower_bound"], direction=rounding)
        if right and entry_mode != "retest":
            trigger = signal.right_trend.measurements.get("window_breakout_trigger", signal.right_trend.trigger) if entry_mode == "breakout" else signal.right_trend.trigger
            entry = normalize_taiwan_stock_price(trigger, direction="up" if sign == 1 else "down")
        if consolidation and entry_mode == "breakout":
            entry = normalize_taiwan_stock_price(close, direction=rounding)
        edge = zone["lower_bound" if sign == 1 else "upper_bound"]
        invalidation = edge - sign * margin * atr
        stop = normalize_taiwan_stock_price(edge - sign * plan.stop_buffer_atr * atr, direction=rounding)
        if stop <= 0 or sign*(entry-stop) <= 0 or invalidation <= 0:
            continue
        distance = abs(entry-stop)
        key = "lower_bound" if sign == 1 else "upper_bound"
        candidates = sorted((z for z in all_zones if sign*(z[key]-entry) > 0), key=lambda z: sign*(z[key]-entry))
        targets, selected, obstacles, reasons = [], [], [], []
        if right or consolidation:
            if not signal.plan_ready or entry_mode != signal.metrics.get("entry_mode"):
                reasons.append("SCREENING_SIGNAL_NOT_PLAN_READY")
            if right and entry_mode == "continuation" and signal.right_trend.range_method != "confirmed_swing_pullback_envelope":
                reasons.append("RIGHT_CONTINUATION_STRUCTURE_UNCONFIRMED")
            if not plan.minimum_stop_atr <= distance/atr <= plan.maximum_stop_atr:
                reasons.append("SCREENING_STOP_ATR_OUTSIDE_BOUNDS")
            if sign*(close-entry)/atr > plan.maximum_chase_atr:
                reasons.append("SCREENING_ENTRY_TOO_EXTENDED")
        for target_zone in candidates:
            target = normalize_taiwan_stock_price(target_zone[key], direction=rounding)
            if sign*(target-entry) <= 0:
                continue
            if sign*(target-entry)/atr < plan.minimum_target_atr or sign*(target-entry)/distance < plan.minimum_first_target_rr:
                reasons.append("SCREENING_NEAR_OBSTACLE_INSUFFICIENT_ROOM")
            if target_zone["zone_id"] not in structural:
                obstacles.append(target_zone["zone_id"])
                continue
            if selected and not (target_zone["lower_bound"] > selected[-1]["upper_bound"] if sign == 1 else target_zone["upper_bound"] < selected[-1]["lower_bound"]):
                continue
            targets.append(target)
            selected.append(target_zone)
            if len(targets) == 2:
                break
        ratios = tuple(sign*(target-entry)/distance for target in targets)
        weighted = ratios[0]*plan.first_target_fraction + ratios[1]*(1-plan.first_target_fraction) if len(ratios) == 2 else None
        if len(targets) < 2:
            reasons.append("SCREENING_TWO_STRUCTURAL_TARGETS_MISSING")
        if weighted is not None and weighted < settings.plan.minimum_weighted_gross_rr:
            reasons.append("SCREENING_WEIGHTED_RR_BELOW_MINIMUM")
        units = int(risk.risk_budget_twd // (Decimal(str(distance))*risk.lot_size))
        units = min(units, int(risk.max_notional_twd // (Decimal(str(entry))*risk.lot_size)))
        shares = units * risk.lot_size
        prior = item.bars.bars[-quality.liquidity_lookback-1:-1]
        liquidity_known = len(prior) == quality.liquidity_lookback and all(b.turnover_value is not None and b.turnover_currency == "TWD" for b in prior)
        if liquidity_known:
            average = sum(float(b.turnover_value) for b in prior)/len(prior)
            liquidity_units = int(Decimal(str(average))*Decimal(str(quality.maximum_turnover_participation)) // (Decimal(str(entry))*risk.lot_size))
            shares = min(shares // risk.lot_size, liquidity_units) * risk.lot_size
        else:
            shares = None
            reasons.append("SCREENING_LIQUIDITY_HISTORY_UNKNOWN")
        if shares is not None and shares < 2:
            reasons.append("SCREENING_RISK_BUDGET_TOO_SMALL")
        if not fixed_research and sign == -1 and max(close, entry) >= 200:
            reasons.append("SHORT_PRICE_CAP")
        invalidated = sign*(close-invalidation) < 0
        if invalidated:
            reasons.append(prefix + "_SCENARIO_CLOSE_INVALIDATED")
        if not right and not consolidation:
            try:
                formal = _build_qualified_setup(item, signal, settings.plan, risk, quality=quality, directions=settings.directions, zone_override=zone)
                shares = formal["shares"]
            except ValueError as exc:
                reasons.append(str(exc))
        if consolidation and entry_mode in signal.consolidation.research_entry_modes:
            # Qualification must use the exact same formal builder as nomination,
            # including chase versus the observed boundary, liquidity and F03 R.
            try:
                formal = _build_qualified_setup(item, signal, settings.plan, risk, quality=quality,
                    directions=settings.directions, zone_override=zone)
                shares = formal["shares"]
            except ValueError as exc:
                reasons.append(str(exc))
        scenarios.append(PriceResearchScenario(scenario_id=("S" if sign == 1 else "R")+str(index+1),
            zone_id=zone["zone_id"], evidence_ids=tuple(zone.get("evidence_ids", ())),
            lower_bound=zone["lower_bound"], upper_bound=zone["upper_bound"], entry=entry,
            invalidation=invalidation, stop=stop, stop_buffer_atr=plan.stop_buffer_atr,
            risk_per_share=distance, targets=tuple(targets), target_zone_ids=tuple(z["zone_id"] for z in selected),
            target_gross_rr=ratios, theoretical_weighted_gross_rr=weighted, invalidated=invalidated,
            qualification="data_unknown" if not liquidity_known else "watching" if reasons else "qualified_geometry",
            suggested_shares=shares, gross_risk_twd=distance*shares if shares is not None else None,
            reason_codes=tuple(dict.fromkeys(reasons)), obstacles=tuple(obstacles), entry_mode=entry_mode))
    return PriceResearch(version=version, status="available" if scenarios else "data_unknown", basis_revision=payload.get("basis_revision"),
        scenarios=tuple(scenarios), reason_codes=(prefix + "_SECOND_STRUCTURE_UNKNOWN",) if len(zones) == 1 and not consolidation else
        (prefix + "_VALID_STRUCTURAL_STOP_UNKNOWN",) if not scenarios else ())
