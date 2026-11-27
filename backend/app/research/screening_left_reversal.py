"""Causal left-side research over completed, owner-qualified technical points.

No indicators, acquisition, persistence or execution. Empirical return windows
describe a stock's distribution; they are explicitly not independent trades.
"""
from bisect import bisect_left, bisect_right
from statistics import mean, median, stdev

from app.research.screening_primitives import _day, _event, number
from app.research.screening_contract import (
    DIRECTION_POLICY, RESEARCH_CATEGORIES, ReturnDistribution,
    ReversalEvidence, ReversalReaction, ScreeningSignal,
)


def _positive(value):
    value = number(value)
    return value if value is not None and value > 0 else None


def _quantile(values, probability):
    position = (len(values) - 1) * probability
    lower = int(position)
    return values[lower] + (values[min(lower + 1, len(values) - 1)] - values[lower]) * (position - lower)


def _window_known(points, context):
    if context is None:
        return True
    dates = {str(_day(p)) for p in points}
    required = {d for d in context.get("sessions", ()) if min(dates) <= d <= max(dates)}
    return not (dates - set(context.get("eligible_dates", ())) or required - dates
        or any(min(dates) <= d <= max(dates) for d in context.get("unknown_dates", ())))


def return_distributions(points, config, context=None):
    """Baseline ends before the tested return window; ddof=1, midrank ties."""
    result = []
    index = len(points) - 1
    for horizon in (3, 5, 10, 20):
        if index < horizon or not _window_known(points[max(0, index-horizon):], context):
            result.append(ReturnDistribution(sessions=horizon, status="data_unknown",
                reason_codes=("LEFT_RETURN_WINDOW_INCOMPLETE",)))
            continue
        current = 100 * (points[index]["close"] / points[index-horizon]["close"] - 1)
        end = index - horizon
        starts = range(max(horizon, end - config.history_sessions + 1), end + 1)
        eligible = [i for i in starts if _window_known(points[i-horizon:i+1], context)]
        values = [100 * (points[i]["close"] / points[i-horizon]["close"] - 1) for i in eligible]
        common = dict(sessions=horizon, current_return_pct=current, sample_count=len(values), excluded_sample_count=len(starts)-len(eligible),
            sample_start=_day(points[eligible[0]]) if values else None,
            sample_end=_day(points[eligible[-1]]) if values else None)
        if len(values) < config.minimum_samples:
            result.append(ReturnDistribution(**common, status="data_unknown",
                reason_codes=("LEFT_RETURN_SAMPLES_INSUFFICIENT",)))
            continue
        ordered = sorted(values)
        deviation = stdev(values)
        result.append(ReturnDistribution(**common, status="available", mean_pct=mean(values),
            standard_deviation_pct=deviation,
            percentile=(bisect_left(ordered, current) + bisect_right(ordered, current)) / (2 * len(values)),
            z_score=(current - mean(values)) / deviation if deviation > 0 else None,
            lower_quantile_pct=_quantile(ordered, config.tail_probability),
            upper_quantile_pct=_quantile(ordered, 1 - config.tail_probability),
            reason_codes=() if deviation > 0 else ("LEFT_RETURN_ZERO_VARIANCE_Z_UNKNOWN",)))
    return tuple(result)


def _rvol(points, index, lookback):
    values = [number(p.get("volume")) for p in points[max(0, index-lookback):index]]
    current = number(points[index].get("volume"))
    if (len(values) != lookback or any(v is None or v < 0 for v in values)
            or current is None or current < 0 or sum(values) <= 0):
        return None
    return current / mean(values)


def reaction_evidence(*, points, signal, parameters, settings, context=None):
    """Replay from Swing confirmation, when the anchor first became knowable.

    First-touch bar highs/lows have unknown intraday order. MFE starts on the
    next completed bar and uses first-touch close as reference (zero is valid).
    """
    config, sign = settings.left_reversal, signal.direction
    dates = [_day(p) for p in points]
    start = signal.anchor_end
    if start not in dates or signal.anchor_start not in dates:
        return ReversalReaction(status="data_unknown", reason_codes=("LEFT_ANCHOR_HISTORY_MISSING",))
    pivot = points[dates.index(signal.anchor_start)]
    level = pivot["low" if sign == 1 else "high"]
    index = dates.index(start)
    if not _window_known(points[index:], context):
        return ReversalReaction(status="data_unknown", reason_codes=("LEFT_REACTION_COMPLETED_SESSIONS_INCOMPLETE",))
    key = f"atr{parameters.atr_period}"
    prior = [_positive((p.get("atr") or {}).get(key)) for p in points[max(0, index-config.median_atr_sessions):index]]
    atr = (prior[-1] if prior else None) if config.atr_baseline == "prior" else (
        median(prior) if len(prior) == config.median_atr_sessions and all(v is not None for v in prior) else None)
    if atr is None:
        return ReversalReaction(status="data_unknown", reason_codes=("LEFT_EVENT_PRIOR_ATR_MISSING",))
    margin = settings.quality.structure_break_margin_atr
    margin = settings.quality.reclaim_margin_atr if margin is None else margin
    tolerance = config.touch_tolerance_atr * atr
    touch_indices = [i for i in range(index, len(points))
        if points[i]["low"] <= level + tolerance and points[i]["high"] >= level - tolerance]
    breached = next((i for i in range(index, len(points)) if sign * (points[i]["close"]-level) < -margin * atr), None)
    if not touch_indices:
        return ReversalReaction(status="invalidated" if breached is not None else "not_touched",
            reference_atr=atr, close_breach_date=dates[breached] if breached is not None else None,
            reason_codes=("LEFT_CLOSE_STRUCTURE_BREACH",) if breached is not None else ("LEFT_STRUCTURE_NOT_TOUCHED",))
    first = touch_indices[0]
    reference = points[first]["close"]
    after = points[first+1:]
    favorable_key = "high" if sign == 1 else "low"
    moves = [sign * (p[favorable_key]-reference)/atr for p in after]
    mfe = max([0., *moves])
    response = sign * (points[-1]["close"]-reference)/atr
    count = len(after)
    checkpoints = {}
    for horizon in (3, 5, 10):
        checkpoints[str(horizon)] = ("pending" if count < horizon else
            "invalidated" if breached is not None and breached <= first+horizon else
            "rebounded" if max([0., *moves[:horizon]]) >= config.rebound_atr else "stalled")
    state = "invalidated" if breached is not None else "expired" if len(points)-index-1 > config.maximum_followup_sessions else (
        "rebounded" if mfe >= config.rebound_atr else "stalled" if count >= 3 else "tracking")
    reasons = []
    if breached is not None:
        reasons.append("LEFT_CLOSE_STRUCTURE_BREACH")
    reasons.extend("LEFT_REVIEW_" + h + "_SESSIONS_STALLED" for h, status in checkpoints.items() if status == "stalled")
    episodes = sum(i == 0 or value > touch_indices[i-1]+1 for i, value in enumerate(touch_indices))
    if episodes > 1:
        reasons.append("LEFT_REPEATED_STRUCTURE_TESTS")
    if mfe >= config.rebound_atr and response < mfe / 2:
        reasons.append("LEFT_REBOUND_GIVEBACK")
    ratio = _rvol(points, len(points)-1, settings.quality.liquidity_lookback)
    if ratio is None:
        reasons.append("LEFT_VOLUME_PRESSURE_UNKNOWN")
    elif sign * (points[-1]["close"]-points[-2]["close"]) < 0 and ratio >= config.pressure_rvol:
        reasons.append("LEFT_ADVERSE_VOLUME_PRESSURE")
    if breached is not None:
        breach_rvol = _rvol(points, breached, settings.quality.liquidity_lookback)
        if breach_rvol is not None and breach_rvol >= config.pressure_rvol:
            reasons.append("LEFT_HIGH_VOLUME_STRUCTURE_BREACH")
    prior_ranges = [p["high"]-p["low"] for p in points[max(0, first-5):first]]
    recent_ranges = [p["high"]-p["low"] for p in points[max(first, len(points)-5):]]
    range_ratio = mean(recent_ranges)/mean(prior_ranges) if prior_ranges and mean(prior_ranges) > 0 else None
    if state == "expired":
        reasons.append("LEFT_RESEARCH_FOLLOWUP_EXPIRED")
    return ReversalReaction(status=state, first_touch_date=dates[first], completed_sessions=count,
        reference_atr=atr, reference_price=reference, mfe_atr=mfe, latest_response_atr=response,
        touch_count=len(touch_indices), retest_count=max(0, episodes-1), latest_rvol=ratio,
        range_ratio=range_ratio, close_breach_date=dates[breached] if breached is not None else None,
        checkpoints=checkpoints, reason_codes=tuple(reasons))


def evaluate_left_reversal(*, symbol, points, swings, parameters, settings, previous=(), context=None, blocked=()):
    config = settings.left_reversal
    def failed(reasons, evidence=None):
        return [], {"status": "data_blocked", "reasons": list(reasons),
            **({"evidence": evidence.model_dump(mode="json")} if evidence else {})}
    if not settings.reversal.enabled:
        return [], {"status": "disabled", "reasons": []}
    if blocked:
        return failed(blocked)
    if len(points) < 2:
        return failed(("LEFT_DAILY_HISTORY_MISSING",))
    if context is not None:
        if not context.get("basis_ready") or not context.get("atr_usable") or not context.get("calendar_known"):
            return failed((*context.get("reason_codes", ()), "LEFT_OWNER_INPUT_NOT_COMPARABLE"))
    latest, basis = points[-1], _day(points[-1])
    key = f"atr{parameters.atr_period}"
    current = _positive((latest.get("atr") or {}).get(key))
    prior = _positive((points[-2].get("atr") or {}).get(key))
    history = [_positive((p.get("atr") or {}).get(key)) for p in points[-config.median_atr_sessions-1:-1]]
    middle = median(history) if len(history) == config.median_atr_sessions and all(v is not None for v in history) else None
    atr = prior if config.atr_baseline == "prior" else middle
    distributions = return_distributions(points, config, context)
    close = latest["close"]
    ma = number((latest.get("ma") or {}).get(parameters.ma_medium_key))
    evidence = ReversalEvidence(atr_current=current, atr_prior=prior, atr_median=middle, atr_baseline=atr,
        atr_baseline_kind=config.atr_baseline, atr_expansion_ratio=current/prior if current and prior else None,
        atr_pct=100*atr/points[-2]["close"] if atr else None, distributions=distributions,
        price_basis=(context or {}).get("price_basis", "unknown"), basis_revision=(context or {}).get("basis_revision"))
    if atr is None:
        return failed(("LEFT_PRIOR_ATR_MISSING" if config.atr_baseline == "prior" else "LEFT_MEDIAN_ATR_MISSING",), evidence)
    if not any(d.status == "available" for d in distributions):
        return failed(("LEFT_RETURN_SAMPLES_INSUFFICIENT",), evidence)
    results, assessments = [], {}
    for sign, kind in ((1, "low"), (-1, "high")):
        tail = any(d.status == "available" and -sign*d.current_return_pct > 0 and (
            d.percentile <= config.tail_probability if sign == 1 else d.percentile >= 1-config.tail_probability) for d in distributions)
        old = next((s for s in previous if s.direction == sign and s.settings_revision == settings.revision
            and s.reversal_evidence is not None), None)
        pivots = [p for p in swings.get("pivots", ()) if p.get("type") == kind and p.get("confirmed_at") and p.get("pivot_time")
            and _day({"time": p["pivot_time"]}) <= _day({"time": p["confirmed_at"]}) <= basis and _positive(p.get("price"))]
        dates = [_day(p) for p in points]
        # Keep one anchor while it is active. A failed/expired study can only
        # yield to a newly confirmed structure, never revive the same anchor.
        if old and old.anchor_start in dates and old.anchor_end in dates:
            old_reaction = reaction_evidence(points=points, signal=old, parameters=parameters, settings=settings, context=context)
            fresh = [p for p in pivots if _day({"time": p["confirmed_at"]}) > old.anchor_end
                and _day({"time": p["pivot_time"]}) > old.anchor_start
                and _day({"time": p["pivot_time"]}) in dates
                and len(points)-1-dates.index(_day({"time": p["pivot_time"]})) <= settings.quality.structure_maximum_age_sessions
                and 0 <= sign*(close-p["price"]) <= settings.reversal.structure_distance_atr*atr]
            if tail and fresh and old_reaction.status in {"invalidated", "expired"}:
                old, pivots = None, fresh
        if old and old.anchor_start in dates:
            pivot = {"price": points[dates.index(old.anchor_start)][kind], "pivot_time": str(old.anchor_start), "confirmed_at": str(old.anchor_end)}
        else:
            candidates = [p for p in pivots if _day({"time": p["pivot_time"]}) in dates
                and len(points)-1-dates.index(_day({"time": p["pivot_time"]})) <= settings.quality.structure_maximum_age_sessions
                and 0 <= sign*(close-p["price"]) <= settings.reversal.structure_distance_atr*atr]
            pivot = min(candidates, key=lambda p: abs(close-p["price"])) if candidates else None
        near = pivot is not None and 0 <= sign*(close-pivot["price"]) <= settings.reversal.structure_distance_atr*atr
        conditions = {"historical_tail": "pass" if tail else "fail", "confirmed_swing": "pass" if pivots or old else "fail",
            "near_current_structure": "pass" if near else "fail", "prior_atr": "pass",
            "candle_confirmation_required": "pass"}
        reasons = []
        if not tail and old is None:
            reasons.append("LEFT_RETURN_NOT_IN_HISTORICAL_TAIL")
        if pivot is None:
            reasons.append("LEFT_CONFIRMED_NEAR_STRUCTURE_MISSING")
        if old and old.anchor_start not in dates:
            reasons.append("LEFT_ANCHOR_HISTORY_MISSING")
        if reasons:
            assessments[str(sign)] = {"status": "data_blocked" if "LEFT_ANCHOR_HISTORY_MISSING" in reasons else "no_match",
                "conditions": conditions, "reasons": reasons}
            continue
        level = float(pivot["price"])
        confirmed = _day({"time": pivot["confirmed_at"]})
        margin = settings.quality.structure_break_margin_atr
        margin = settings.quality.reclaim_margin_atr if margin is None else margin
        prior_breach = False
        missing_atr = False
        for i, point in enumerate(points[:-1]):
            if _day(point) < confirmed:
                continue
            known_atr = _positive((points[i-1].get("atr") or {}).get(key)) if i else None
            if known_atr is None:
                missing_atr = True
            elif sign*(point["close"]-level) < -margin*known_atr:
                prior_breach = True
        conditions["structure_intact"] = "unknown" if missing_atr else "fail" if prior_breach else "pass"
        if old is None and (prior_breach or missing_atr):
            assessments[str(sign)] = {"status": "data_blocked" if missing_atr else "no_match", "conditions": conditions,
                "reasons": ["LEFT_STRUCTURE_ATR_UNKNOWN" if missing_atr else "LEFT_CONFIRMED_STRUCTURE_ALREADY_BROKEN"]}
            continue
        spread = latest["high"]-latest["low"]
        candle = {"body_atr": sign*(close-latest["open"])/atr,
            "upper_wick_atr": (latest["high"]-max(close, latest["open"]))/atr,
            "lower_wick_atr": (min(close, latest["open"])-latest["low"])/atr,
            "close_fraction": (close-latest["low"])/spread if spread > 0 else None,
            "clv": (2*close-latest["high"]-latest["low"])/spread if spread > 0 else None,
            "structure_response_atr": sign*(close-level)/atr,
            "rvol": _rvol(points, len(points)-1, settings.quality.liquidity_lookback)}
        reclaim = sign*(close-points[-2]["high" if sign == 1 else "low"]) > settings.quality.reclaim_margin_atr*atr
        ready = near and (settings.quality.reversal_entry_mode == "structure_probe" or reclaim)
        candle_reasons = []
        if candle["body_atr"] < 0:
            candle_reasons.append("LEFT_CANDLE_ADVERSE_BODY")
        if candle["clv"] is not None and sign*candle["clv"] < 0:
            candle_reasons.append("LEFT_CANDLE_WEAK_DIRECTIONAL_CLOSE")
        adverse_wick = candle["upper_wick_atr" if sign == 1 else "lower_wick_atr"]
        favorable_wick = candle["lower_wick_atr" if sign == 1 else "upper_wick_atr"]
        if adverse_wick > favorable_wick:
            candle_reasons.append("LEFT_CANDLE_ADVERSE_WICK")
        adx = latest.get("adx") or {}
        strength = number(adx.get(getattr(parameters, "adx_key", "adx14")))
        plus = number(adx.get(getattr(parameters, "plus_di_key", "plus_di14")))
        minus = number(adx.get(getattr(parameters, "minus_di_key", "minus_di14")))
        candle.update(adx=strength, plus_di=plus, minus_di=minus)
        if plus is not None and minus is not None and sign*(plus-minus) < 0:
            candle_reasons.append("LEFT_DMI_TREND_COUNTER_EVIDENCE")
        start = _day({"time": pivot["pivot_time"]})
        signal = ScreeningSignal(policy=DIRECTION_POLICY, family="reversal", research_category=RESEARCH_CATEGORIES[("reversal", sign)],
            settings_revision=settings.revision, event_id=old.event_id if old else _event(symbol, "left.v1", start, confirmed, sign),
            direction=sign, state="triggered", label="左側支撐試探" if sign == 1 else "左側壓力試探",
            basis_date=basis, anchor_start=start, anchor_end=confirmed, trigger_date=old.trigger_date if old else basis,
            rank_value=max((-sign*d.z_score for d in distributions if d.z_score is not None), default=0.),
            metrics={"atr": atr, "structure_price": level, "close": close, "distance_atr": abs(close-level)/atr,
                "entry_mode": settings.quality.reversal_entry_mode, "confirmation_level": points[-2]["high" if sign == 1 else "low"]},
            reason_codes=("LEFT_HISTORICAL_TAIL_AT_STRUCTURE" if old is None else "LEFT_SAME_ANCHOR_FOLLOWUP",),
            counter_evidence=("趨勢尚未反轉；K 棒與反彈僅供研究，收盤破位警告與原方案硬停損分開。",), plan_ready=ready)
        reaction = reaction_evidence(points=points, signal=signal, parameters=parameters, settings=settings, context=context)
        terminal = reaction.status in {"invalidated", "expired", "data_unknown"}
        updated_evidence = evidence.model_copy(update={"conditions": conditions, "candle": candle, "reaction": reaction})
        signal = signal.model_copy(update={"state": reaction.status if reaction.status in {"invalidated", "expired"} else "triggered",
            "plan_ready": ready and not terminal, "reversal_evidence": updated_evidence,
            "reason_codes": (*signal.reason_codes, *candle_reasons, *reaction.reason_codes,
                *(() if near else ("LEFT_PRICE_AWAY_FROM_ORIGINAL_STRUCTURE",)))})
        results.append(signal)
        assessments[str(sign)] = {"status": "matched", "conditions": conditions, "reasons": list(signal.reason_codes)}
    return results, {"status": "matched" if results else "no_match", "reasons": list(dict.fromkeys(r for a in assessments.values() for r in a["reasons"])),
        "directions": assessments, "evidence": evidence.model_dump(mode="json")}
