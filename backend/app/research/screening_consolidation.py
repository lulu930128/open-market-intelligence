"""Objective consolidation structures and causal events; no trade-plan builder.

BOX does not require volume contraction. COIL uses four observed envelopes,
not a fitted/predicted trend line. CONTRACTION measures range and raw volume
ratios; ATR and BandWidth are consumed from the existing Technical owner.
"""
from statistics import mean

from app.research.screening_primitives import _day, _event, _touches, number
from app.research.screening_consolidation_contract import ConsolidationEvidence, ConsolidationTransition
from app.research.screening_primitives import alternating_touches
from app.research.screening_structures import completed_window, market_structure


def _ratio(first, second):
    if not first or not second or any(number(v) is None or v < 0 for v in (*first, *second)) or mean(first) <= 0:
        return None
    return mean(second) / mean(first)


def _rvol(points, index, lookback, context):
    prior = points[max(0, index-lookback):index]
    if len(prior) != lookback or not completed_window([*prior, points[index]], context):
        return None, None
    if any(str(_day(prior[0])) <= d <= str(_day(points[index])) for d in (context or {}).get("action_dates", ())):
        return None, None
    values, current = [number(p.get("volume")) for p in prior], number(points[index].get("volume"))
    ratio = _ratio(values, [current])
    return ratio, mean(values) if ratio is not None else None


def analyze_structure(*, symbol, points, start, end, parameters, settings, context=None):
    """Reconstruct only the fixed anchor on the current canonical price basis."""
    region = [p for p in points if start <= _day(p) <= end]
    config, rules, quality = settings.range, settings.consolidation, settings.quality
    if (len(region) != config.lookback or _day(region[0]) != start or _day(region[-1]) != end
            or not completed_window(region, context)):
        return None, "CONSOLIDATION_ANCHOR_HISTORY_UNQUALIFIED"
    atr_key = f"atr{parameters.atr_period}"
    atr = number((region[-1].get("atr") or {}).get(atr_key))
    if atr is None or atr <= 0:
        return None, "CONSOLIDATION_ANCHOR_ATR_MISSING"
    upper, lower = max(p["high"] for p in region), min(p["low"] for p in region)
    width, tolerance = (upper-lower)/atr, config.edge_tolerance_atr*atr
    if not config.minimum_width_atr <= width <= config.maximum_width_atr or upper-lower <= 2*tolerance:
        return None, "CONSOLIDATION_WIDTH_OUTSIDE_BOUNDS"
    touches = [_touches([p[key] for p in region], edge, tolerance, config.touch_spacing)
        for key, edge in (("high", upper), ("low", lower))]
    alternating = alternating_touches(region, upper, lower, tolerance, config.touch_spacing)
    box = min(touches) >= config.minimum_touches and alternating >= quality.range_minimum_alternations
    groups = [region[i*len(region)//4:(i+1)*len(region)//4] for i in range(4)]
    highs = [max(p["high"] for p in group) for group in groups]
    lows = [min(p["low"] for p in group) for group in groups]
    coil_ratio = (highs[-1]-lows[-1])/(highs[0]-lows[0]) if highs[0] > lows[0] else None
    coil = (all(a >= b for a, b in zip(highs, highs[1:])) and all(a <= b for a, b in zip(lows, lows[1:]))
        and (highs[0]-highs[-1])/atr >= rules.coil_boundary_move_atr
        and (lows[-1]-lows[0])/atr >= rules.coil_boundary_move_atr
        and coil_ratio is not None and coil_ratio <= rules.coil_width_ratio)
    half = len(region)//2
    range_ratio = _ratio([p["high"]-p["low"] for p in region[:half]], [p["high"]-p["low"] for p in region[half:]])
    action = any(str(start) <= d <= str(end) for d in (context or {}).get("action_dates", ()))
    volume_ratio = None if action else _ratio([number(p.get("volume")) for p in region[:half]], [number(p.get("volume")) for p in region[half:]])
    contraction = range_ratio is not None and range_ratio <= rules.contraction_range_ratio and volume_ratio is not None and volume_ratio <= rules.contraction_volume_ratio
    patterns = tuple(name for name, passed in (("BOX", box), ("COIL", coil), ("CONTRACTION", contraction)) if passed)
    if not patterns:
        return None, "CONSOLIDATION_PATTERNS_NOT_ESTABLISHED"
    # A coil's last observed envelope is a known boundary, never extrapolated.
    boundary_upper, boundary_lower = (upper, lower) if box or not coil else (highs[-1], lows[-1])
    history = [p for p in points if _day(p) < start][-rules.background_sessions:]
    background, move = "unknown", None
    if len(history) == rules.background_sessions and completed_window(history, context):
        background_atr = number((history[-1].get("atr") or {}).get(atr_key))
        if background_atr is not None and background_atr > 0:
            move = (history[-1]["close"]-history[0]["close"])/background_atr
            background = "uptrend_pause" if move >= rules.background_move_atr else "downtrend_pause" if move <= -rules.background_move_atr else "neutral"
    bandwidth_key = getattr(parameters, "bollinger_bandwidth_key", "bandwidth20_pct")
    bandwidth = [number((p.get("bollinger") or {}).get(bandwidth_key)) for p in region]
    bandwidth_ratio = _ratio(bandwidth[:half], bandwidth[half:])
    atr_ratio = _ratio([number((p.get("atr") or {}).get(atr_key)) for p in region[:half]],
        [number((p.get("atr") or {}).get(atr_key)) for p in region[half:]])
    measurements = {"anchor_atr": atr, "width_atr": width, "envelope_upper": upper, "envelope_lower": lower,
        "upper_touches": touches[0], "lower_touches": touches[1], "alternating_touches": alternating,
        "coil_width_ratio": coil_ratio, "upper_boundary_move_atr": (highs[0]-highs[-1])/atr,
        "lower_boundary_move_atr": (lows[-1]-lows[0])/atr, "range_ratio": range_ratio,
        "volume_ratio": volume_ratio, "atr_ratio": atr_ratio, "bandwidth_ratio": bandwidth_ratio,
        "background_move_atr": move}
    measurements.update({f"envelope_{i+1}_{side}": values[i] for i in range(4) for side, values in (("upper", highs), ("lower", lows))})
    conditions = {"box": "pass" if box else "fail", "coil": "pass" if coil else "fail",
        "range_contraction": "pass" if range_ratio is not None and range_ratio <= rules.contraction_range_ratio else "fail",
        "volume_contraction": "unknown" if volume_ratio is None else "pass" if volume_ratio <= rules.contraction_volume_ratio else "fail",
        "bandwidth_contraction": "unknown" if bandwidth_ratio is None else "pass" if bandwidth_ratio < 1 else "fail"}
    reasons = tuple(f"CONSOLIDATION_{key.upper()}_{value.upper()}" for key, value in conditions.items())
    structure = market_structure(symbol, start, end, boundary_upper, boundary_lower,
        method="prior_window" if box or not coil else "converging_observed_envelopes", context=context)
    return {"structure": structure, "patterns": patterns, "background": background,
        "measurements": measurements, "conditions": conditions, "quality_reasons": reasons}, None


def replay_consolidation(*, points, structure, parameters, settings, context=None):
    """Replay completed prefixes; never replace an earlier confirmation with hindsight."""
    config, normal = settings.range, settings.directions
    upper, lower = structure.upper, structure.lower
    phase, sign, observed, trigger = "WATCHING", 0, 0, None
    reasons, transitions = ("CONSOLIDATION_BREAKOUT_PENDING",), []
    ratio, baseline, trigger_ratio, age, trigger_index = None, None, None, 0, None
    for index, point in enumerate(points):
        if _day(point) <= structure.end:
            continue
        age += 1
        if index == 0 or not completed_window(points[index-1:index+1], context):
            return None, "CONSOLIDATION_TRANSITION_WINDOW_UNQUALIFIED"
        atr = number((points[index-1].get("atr") or {}).get(f"atr{parameters.atr_period}"))
        if atr is None or atr <= 0:
            return None, "CONSOLIDATION_TRANSITION_ATR_MISSING"
        ratio, baseline = _rvol(points, index, normal.consolidation_volume_lookback, context)
        spread = point["high"]-point["low"]
        clv = (point["close"]-point["low"])/spread if spread > 0 else None
        if trigger is None:
            if age > config.maximum_age_sessions:
                phase, reasons = "EXPIRED", ("CONSOLIDATION_EXPIRED",)
            else:
                crossed = 1 if point["close"] > upper+config.breakout_margin_atr*atr else -1 if point["close"] < lower-config.breakout_margin_atr*atr else 0
                up, down = point["high"] > upper, point["low"] < lower
                observed = crossed or (1 if up and not down else -1 if down and not up else 0)
                phase = "BREAKOUT_ATTEMPT" if up or down else "WATCHING"
                codes = []
                if up or down:
                    if not crossed:
                        codes.append("CONSOLIDATION_CLOSE_BOUNDARY_UNCONFIRMED")
                    if ratio is None:
                        codes.append("CONSOLIDATION_VOLUME_UNKNOWN")
                    elif ratio < normal.consolidation_minimum_rvol:
                        codes.append("CONSOLIDATION_VOLUME_NOT_CONFIRMED")
                    if crossed and (clv is None or (clv < normal.consolidation_close_fraction if crossed == 1 else clv > 1-normal.consolidation_close_fraction)):
                        codes.append("CONSOLIDATION_CLOSE_NOT_CONFIRMED")
                    if crossed and not codes:
                        phase, sign, trigger, trigger_index, trigger_ratio = "BREAKOUT_CONFIRMED", crossed, _day(point), index, ratio
                reasons = tuple(codes) or (("CONSOLIDATION_PRICE_AND_VOLUME_CONFIRMED",) if trigger else ("CONSOLIDATION_BREAKOUT_PENDING",))
        else:
            boundary, opposite = (upper, lower) if sign == 1 else (lower, upper)
            if sign*(point["close"]-opposite) < -config.breakout_margin_atr*atr:
                phase, reasons = "INVALIDATED", ("CONSOLIDATION_OPPOSITE_BOUNDARY_BROKEN",)
            elif sign*(point["close"]-boundary) < 0:
                phase, reasons = "FAILED_BREAKOUT", ("CONSOLIDATION_RETURNED_INSIDE",)
            elif index-trigger_index+1 > config.followup_sessions:
                phase, reasons = "EXPIRED", ("CONSOLIDATION_FOLLOWUP_EXPIRED",)
            else:
                extreme = point["low"] if sign == 1 else point["high"]
                if sign*(extreme-boundary) <= config.edge_tolerance_atr*atr:
                    phase, reasons = "RETEST_HELD", ("CONSOLIDATION_RETEST_HELD",)
        transitions.append(ConsolidationTransition(date=_day(point), phase=phase, observed_direction=observed,
            close=point["close"], reference_atr=atr, rvol=ratio, close_fraction=clv, reason_codes=reasons))
        if phase in {"FAILED_BREAKOUT", "INVALIDATED", "EXPIRED"}:
            break
    return {"phase": phase, "direction": sign, "observed": observed, "trigger": trigger, "reasons": reasons,
        "transitions": tuple(transitions), "rvol": ratio, "baseline_volume": baseline, "trigger_rvol": trigger_ratio}, None


def evaluate_consolidation(*, symbol, points, parameters, settings, previous=None, blocked=(), context=None):
    from app.research.screening_contract import DIRECTION_POLICY, RESEARCH_CATEGORIES, ScreeningSignal
    def empty(reason, data=False):
        return [], {"status": "data_blocked" if data else "no_match", "reasons": [reason]}
    if not settings.range.enabled:
        return [], {"status": "disabled", "reasons": []}
    if blocked:
        return [], {"status": "data_blocked", "reasons": list(blocked)}
    if len(points) <= settings.range.lookback:
        return empty("CONSOLIDATION_WINDOW_INCOMPLETE", True)
    old = previous if previous and previous.settings_revision == settings.revision and previous.consolidation is not None else None
    if old and old.state in {"invalidated", "expired"}:
        # Do not resurrect the same failed anchor; a later independent window may form.
        if _day(points[-settings.range.lookback-1]) <= old.anchor_end:
            return empty("CONSOLIDATION_NEW_ANCHOR_PENDING")
        old = None
    start, end = (old.anchor_start, old.anchor_end) if old else (_day(points[-settings.range.lookback-1]), _day(points[-2]))
    structure, reason = analyze_structure(symbol=symbol, points=points, start=start, end=end,
        parameters=parameters, settings=settings, context=context)
    if reason:
        return empty(reason, "MISSING" in reason or "UNQUALIFIED" in reason)
    following = [p for p in points if _day(p) >= start]
    if not completed_window(following, context):
        return empty("CONSOLIDATION_COMPLETED_WINDOW_UNQUALIFIED", True)
    replay, reason = replay_consolidation(points=points, structure=structure["structure"], parameters=parameters, settings=settings, context=context)
    if reason:
        return empty(reason, True)
    phase, sign = replay["phase"], replay["direction"]
    modes = ("retest",) if phase == "RETEST_HELD" else ("breakout",) if phase == "BREAKOUT_CONFIRMED" else ()
    evidence = ConsolidationEvidence(**{k: v for k, v in structure.items() if k != "structure"},
        phase=phase, observed_breakout_direction=replay["observed"], transitions=replay["transitions"],
        research_entry_modes=modes, plan_eligibility="requires_price_research" if modes else "observation_only")
    state = {"WATCHING": "watching", "BREAKOUT_ATTEMPT": "watching", "BREAKOUT_CONFIRMED": "confirmed",
        "RETEST_HELD": "retest_held", "FAILED_BREAKOUT": "invalidated", "INVALIDATED": "invalidated", "EXPIRED": "expired"}[phase]
    atr = number((points[-2].get("atr") or {}).get(f"atr{parameters.atr_period}"))
    if atr is None or atr <= 0:
        return empty("CONSOLIDATION_CURRENT_ATR_MISSING", True)
    signal = ScreeningSignal(policy=DIRECTION_POLICY, family="range", research_category=RESEARCH_CATEGORIES[("range", sign)],
        settings_revision=settings.revision, event_id=old.event_id if old else _event(symbol, "range", start, end),
        direction=sign, state=state, label={1: "整理帶量突破做多", -1: "整理帶量跌破做空", 0: "整理方向未定"}[sign],
        basis_date=_day(points[-1]), anchor_start=start, anchor_end=end, trigger_date=replay["trigger"],
        rank_value=structure["measurements"]["alternating_touches"],
        metrics={**structure["measurements"], "upper": structure["structure"].upper, "lower": structure["structure"].lower,
        "atr": atr, "close": points[-1]["close"], "entry_mode": modes[0] if modes else None,
            "consolidation_rvol": replay["rvol"], "consolidation_baseline_volume": replay["baseline_volume"],
            "consolidation_trigger_rvol": replay["trigger_rvol"]}, reason_codes=replay["reasons"],
        counter_evidence=("型態及量價確認不代表可交易；需獨立結構、停損、目標及風險資格。",), plan_ready=bool(modes),
        consolidation=evidence, market_structure=structure["structure"])
    return [signal], {"status": "matched", "reasons": list(signal.reason_codes)}
