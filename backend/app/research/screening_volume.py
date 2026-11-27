"""Independent abnormal-volume event and continuation over owner technical points."""
from app.research.screening_primitives import _day, _event, number
from app.research.screening_contract import DIRECTION_POLICY, ScreeningSignal


def evaluate_volume(*, symbol, points, parameters, settings, previous=None, blocked=()):
    config, quality = settings.volume, settings.quality
    result, assessments = [], {"volume": {"status": "no_match", "reasons": []}}
    if not config.enabled:
        return [], {"status": "disabled", "reasons": []}
    if blocked or len(points) <= config.lookback:
        return [], {"status": "data_blocked", "reasons": list(blocked or ["SCREENING_WINDOW_INCOMPLETE"])}
    latest, basis = points[-1], _day(points[-1])
    atr_key = f"atr{parameters.atr_period}"
    atr = number((latest.get("atr") or {}).get(atr_key))
    prior = points[-config.lookback-1:-1]
    values = [number(p.get("volume")) for p in prior]
    current = number(latest.get("volume"))
    if current is None or current < 0 or any(v is None or v < 0 for v in values) or sum(values) <= 0:
        return [], {"status": "data_blocked", "reasons": ["VOLUME_BASELINE_UNKNOWN"]}
    baseline = sum(values) / len(values)
    ratio = current / baseline
    close, high, low = latest["close"], latest["high"], latest["low"]
    fraction = (close-low)/(high-low) if high > low else None
    direction, label = 0, "爆量方向未明"
    if fraction is not None:
        if fraction >= config.strong_close_fraction and close > prior[-1]["close"]:
            direction, label = 1, "爆量上攻"
        elif fraction <= 1-config.strong_close_fraction and close < prior[-1]["close"]:
            direction, label = -1, "爆量下跌"
        elif high > max(latest["open"], close) and fraction < .5:
            label = "爆量上影受阻"
        elif low < min(latest["open"], close) and fraction > .5:
            label = "爆量下影收復"
    fresh = ScreeningSignal(policy=DIRECTION_POLICY, family="volume", direction=direction,
        settings_revision=settings.revision, event_id=_event(symbol, "volume.v2", basis),
        basis_date=basis, anchor_start=basis, anchor_end=basis, state="triggered", label=label,
        rank_value=ratio, metrics={"rvol": ratio, "baseline_volume": baseline, "volume": current,
            "close_fraction": fraction}, reason_codes=("VOLUME_ANOMALY",),
        counter_evidence=("異常成交量不代表資金流向；需另確認價格結構與延續。",)) if ratio >= config.minimum_rvol else None

    def keep(signal, **updates):
        data = signal.model_dump()
        data.update(policy=DIRECTION_POLICY, settings_revision=settings.revision, **updates)
        updated = ScreeningSignal.model_validate(data)
        result.append(updated)
        assessments["volume"] = {"status": "matched", "reasons": list(updated.reason_codes)}

    def reject(family, reason, blocked=False):
        assessments[family] = {"status": "data_blocked" if blocked else "no_match", "reasons": [reason]}

    old = previous
    if old and (old.policy != DIRECTION_POLICY or old.settings_revision != settings.revision
                or old.state in {"invalidated", "expired"}):
        old = None
    event = old or fresh
    if event is None:
        return result, assessments["volume"]
    indices = [i for i, p in enumerate(points) if _day(p) == event.anchor_start]
    if not indices or indices[0] < settings.volume.lookback:
        reject("volume", "VOLUME_ANCHOR_HISTORY_MISSING", True)
        return result, assessments["volume"]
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
            return result, assessments["volume"]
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
    return result, assessments["volume"]
