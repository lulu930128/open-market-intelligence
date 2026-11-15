"""Causal event continuation over owner-provided completed bars, without IO."""
from app.research.screening_contract import QUALITY_POLICY, ScreeningSignal


def alternating_touches(points, upper, lower, tolerance, spacing):
    """Daily bars touching both edges cannot establish an intraday ordering."""
    last_side, last_index, changes = None, None, 0
    for index, point in enumerate(points):
        high = abs(point["high"] - upper) <= tolerance
        low = abs(point["low"] - lower) <= tolerance
        if high == low:
            continue
        side = 1 if high else -1
        if last_side is None:
            last_side, last_index = side, index
        elif side != last_side and index - last_index >= spacing:
            changes += 1
            last_side, last_index = side, index
    return changes


def evaluate_quality_screens(*, symbol, points, swings, parameters, settings,
                             previous_range=None, previous_volume=None, blocked_families=None):
    from app.research.multi_strategy import evaluate_screens, _day, _event, number
    quality = settings.quality
    # v1 is retained as the frozen legacy evaluator and shared base detector.
    legacy = settings.model_copy(update={"quality": None})
    signals, assessments = evaluate_screens(symbol=symbol, points=points, swings=swings,
        parameters=parameters, settings=legacy, previous_range=previous_range,
        blocked_families=blocked_families)
    if not points or any(r["reasons"] == ["OHLC_INVALID"] for r in assessments.values()):
        return signals, assessments
    result = []
    latest, basis = points[-1], _day(points[-1])
    atr_key = f"atr{parameters.atr_period}"
    atr = number((latest.get("atr") or {}).get(atr_key))

    def keep(signal, **updates):
        data = signal.model_dump(mode="python")
        data.update(policy=QUALITY_POLICY, settings_revision=settings.revision, **updates)
        updated = ScreeningSignal.model_validate(data)
        result.append(updated)
        assessments[signal.family] = {"status": "matched", "reasons": list(updated.reason_codes)}

    def reject(family, reason, blocked=False):
        assessments[family] = {"status": "data_blocked" if blocked else "no_match", "reasons": [reason]}

    for signal in signals:
        if signal.family == "volume":
            continue
        metrics = dict(signal.metrics)
        if signal.family == "reversal":
            anchors = [i for i, p in enumerate(points) if _day(p) == signal.anchor_start]
            if not anchors:
                reject("reversal", "REVERSAL_ANCHOR_MISSING", True)
                continue
            if len(points) - 1 - anchors[0] > quality.structure_maximum_age_sessions:
                reject("reversal", "REVERSAL_STRUCTURE_TOO_OLD")
                continue
            level = metrics["structure_price"]
            since = [p for p in points if _day(p) >= signal.anchor_end]
            if any(number((p.get("atr") or {}).get(atr_key)) is None for p in since):
                reject("reversal", "REVERSAL_STRUCTURE_ATR_MISSING", True)
                continue
            breached = any(signal.direction * (p["close"] - level)
                < -quality.reclaim_margin_atr * p["atr"][atr_key] for p in since)
            if breached:
                reject("reversal", "REVERSAL_CONFIRMED_STRUCTURE_BROKEN")
                continue
            reclaim = signal.direction * (latest["close"] - points[-2]["high" if signal.direction == 1 else "low"]) > quality.reclaim_margin_atr * atr
            ready = quality.reversal_entry_mode == "structure_probe" or reclaim
            metrics.update(entry_mode=quality.reversal_entry_mode,
                confirmation_level=points[-2]["high" if signal.direction == 1 else "low"])
            keep(signal, metrics=metrics, plan_ready=ready,
                reason_codes=(*signal.reason_codes, "REVERSAL_RECLAIM_CONFIRMED" if reclaim else "REVERSAL_STRUCTURE_PROBE" if ready else "REVERSAL_RECLAIM_PENDING"))
        else:
            prior = [p for p in points if signal.anchor_start <= _day(p) <= signal.anchor_end]
            anchor_atr = number((prior[-1].get("atr") or {}).get(atr_key)) if prior else None
            if anchor_atr is None or anchor_atr <= 0:
                reject("range", "RANGE_ANCHOR_ATR_MISSING", True)
                continue
            alternating = alternating_touches(prior, metrics["upper"], metrics["lower"],
                settings.range.edge_tolerance_atr * anchor_atr, settings.range.touch_spacing)
            if alternating < quality.range_minimum_alternations:
                reject("range", "RANGE_ALTERNATING_TOUCHES_INSUFFICIENT")
                continue
            metrics.update(alternating_touches=alternating, entry_mode=quality.range_entry_mode)
            keep(signal, metrics=metrics, plan_ready=signal.plan_ready and (
                quality.range_entry_mode == "breakout" or signal.state == "retest_held"))

    if not settings.volume.enabled or assessments["volume"]["status"] == "data_blocked":
        return result, assessments
    old = previous_volume
    if old and (old.policy != QUALITY_POLICY or old.settings_revision != settings.revision
                or old.state in {"invalidated", "expired"}):
        old = None
    fresh = next((s for s in signals if s.family == "volume"), None)
    event = old or fresh
    if event is None:
        return result, assessments
    indices = [i for i, p in enumerate(points) if _day(p) == event.anchor_start]
    if not indices or indices[0] < settings.volume.lookback:
        reject("volume", "VOLUME_ANCHOR_HISTORY_MISSING", True)
        return result, assessments
    index = indices[0]
    anchor, preceding = points[index], points[index-settings.volume.lookback:index]
    upper, lower = max(p["high"] for p in preceding), min(p["low"] for p in preceding)
    direction = event.direction if not old else int(event.metrics["event_direction"])
    event_direction = direction
    state, trigger = "triggered", None
    for offset, point in enumerate(points[index:]):
        value = number((point.get("atr") or {}).get(atr_key))
        if value is None or value <= 0:
            reject("volume", "VOLUME_CONTINUATION_ATR_MISSING", True)
            return result, assessments
        if offset > quality.volume_followup_sessions:
            state = "expired"
            break
        if trigger is not None:
            boundary = upper if direction == 1 else lower
            if direction * (point["close"] - boundary) < 0:
                state = "invalidated"
                break
            extreme = point["low"] if direction == 1 else point["high"]
            if direction * (extreme - boundary) <= settings.range.edge_tolerance_atr * value:
                state = "retest_held"
        else:
            if direction and offset and direction * (point["close"] - anchor["low" if direction == 1 else "high"]) < 0:
                state = "invalidated"
                break
            margin = quality.volume_breakout_margin_atr * value
            breakout = 1 if point["close"] > upper + margin else -1 if point["close"] < lower - margin else 0
            if breakout and direction in (0, breakout):
                direction, trigger, state = breakout, _day(point), "confirmed"
    metrics = {**event.metrics, "entry_mode": quality.volume_entry_mode, "event_direction": event_direction,
        "high": anchor["high"], "low": anchor["low"], "close": latest["close"], "atr": atr,
        "upper": upper, "lower": lower, "breakout_level": upper if direction == 1 else lower if direction == -1 else None,
        "event_age_sessions": len(points) - index - 1}
    labels = {"confirmed": "爆量後價格突破", "retest_held": "爆量突破後回測守住",
        "invalidated": "爆量事件失效", "expired": "爆量追蹤到期", "triggered": event.label}
    keep(event, basis_date=basis, direction=direction, state=state, trigger_date=trigger,
        event_id=old.event_id if old else _event(symbol, "volume.v2", event.anchor_start),
        metrics=metrics, label=labels[state], reason_codes=("VOLUME_ANOMALY", "VOLUME_" + state.upper()),
        plan_ready=state in {"confirmed", "retest_held"} and (
            quality.volume_entry_mode == "breakout" or state == "retest_held"))
    return result, assessments
