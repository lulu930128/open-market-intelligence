"""Causal volume-event research over Canonical completed points. No IO or indicators.

Selection uses only each event's prefix. Outcomes never participate in selection.
Prices and reference levels are reconstructed in one owner-provided analysis basis.
"""
from bisect import bisect_left, bisect_right
from statistics import mean, median

from app.research.screening_primitives import _day, _event, number
from app.research.screening_contract import (
    DIRECTION_POLICY, ScreeningSignal,
    EventHistory, EventOutcome, EventHorizonSummary, SimilarEvent,
)

HORIZONS = (1, 3, 5, 10, 20)
LIMITATIONS = (
    "量價僅為承接／整理代理證據，不辨識主力身分。",
    "歷史事件以目前可見的同基準還原資料重建；不是當年收件時間的完整 point-in-time 回測。",
    "報酬以事件收盤為參考，不含成本或成交假設；MFE/MAE 不推定日內先後。",
    "回吐指後續任一收盤回吐事件當日漲幅的指定比例；跌回突破位只統計事件日已突破者。",
    "歷史相似與風險只供研究，不保證收益；樣本不足無法推定概率。",
    "成交量沿 Canonical 原始股數；偵測窗口跨公司行動者保守排除，不自行還原成交量。",
)


def _ohlc(point):
    values = [number(point.get(k)) for k in ("open", "high", "low", "close")]
    return all(v is not None for v in values) and 0 < values[2] <= min(values[0], values[3]) <= max(values[0], values[3]) <= values[1]


def _qualified(window, context):
    if context is None:
        return True  # Pure callers may supply synthetic data; production passes owner metadata.
    if not context.get("basis_ready") or not context.get("calendar_known") or not window:
        return False
    days = [str(_day(p)) for p in window]
    if any(days[0] <= day <= days[-1] for day in context.get("unknown_dates", ())):
        return False
    sessions = context["sessions"]
    expected = sessions[bisect_left(sessions, days[0]):bisect_right(sessions, days[-1])]
    return days == expected and all(d in context["eligible_dates"] for d in days)


def features(points, index, config, atr_key, context=None):
    """All features are known by the candidate close; exclude it from preparation."""
    prior = points[max(0, index-config.lookback):index]
    if len(prior) != config.lookback or not _qualified([*prior, points[index]], context):
        return None
    if context and any(str(_day(prior[0])) < day <= str(_day(points[index])) for day in context.get("action_dates", ())):
        return None
    point = points[index]
    if not all(_ohlc(p) for p in [*prior, point]):
        return None
    volumes = [number(p.get("volume")) for p in [*prior, point]]
    atr = number((prior[-1].get("atr") or {}).get(atr_key))
    if atr is None or atr <= 0 or any(v is None or v < 0 for v in volumes) or sum(volumes[:-1]) <= 0:
        return None
    middle = len(prior)//2
    first, last = prior[:middle], prior[middle:]
    upper, lower = max(p["high"] for p in prior), min(p["low"] for p in prior)
    width = upper-lower
    if width <= 0:
        return None
    volume_ratio = mean(volumes[middle:-1])/mean(volumes[:middle]) if sum(volumes[:middle]) > 0 else None
    early_range = mean(p["high"]-p["low"] for p in first)
    range_ratio = mean(p["high"]-p["low"] for p in last)/early_range if early_range > 0 else None
    # Distinct, interpretable preparation conditions. No OBV/CMF reimplementation.
    rising_lows = min(p["low"] for p in last) > min(p["low"] for p in first)
    recovered = sum(p["high"] > p["low"] and
        (min(p["open"], p["close"])-p["low"])/(p["high"]-p["low"]) >= 0.35 and
        (p["close"]-p["low"])/(p["high"]-p["low"]) >= 0.6 for p in prior)
    absorption = recovered >= max(2, config.lookback//5)
    contraction = volume_ratio is not None and volume_ratio <= config.contraction_ratio
    narrowing = range_ratio is not None and range_ratio <= config.contraction_ratio
    preparation = sum((rising_lows, absorption, contraction, narrowing))
    change = (point["close"]/prior[-1]["close"]-1)*100
    spread = point["high"]-point["low"]
    fraction = (point["close"]-point["low"])/spread if spread > 0 else 0.
    body = (point["close"]-point["open"])/atr
    ratio = volumes[-1]/mean(volumes[:-1])
    breakout = point["close"] > upper+config.breakout_margin_atr*atr
    return {"preparation_score": float(preparation), "width_pct": width/prior[-1]["close"]*100,
        "price_position": (prior[-1]["close"]-lower)/width, "rvol": ratio,
        "body_atr": body, "close_fraction": fraction, "change_pct": change,
        "breakout": float(breakout), "breakout_distance_atr": (point["close"]-upper)/atr,
        "upper": upper, "lower": lower, "launch_level": prior[-1]["close"], "atr": atr,
        "close": point["close"], "high": point["high"], "low": point["low"],
        "volume_contraction": volume_ratio, "range_contraction": range_ratio,
        "rising_lows": float(rising_lows), "recovered_wicks": float(recovered),
        "absorption": float(absorption)}


def _prepared(feature, config):
    return feature is not None and feature["width_pct"] <= config.maximum_width_pct and feature["preparation_score"] >= config.minimum_preparation_signals


def _triggered(feature, config):
    return _prepared(feature, config) and feature["rvol"] >= config.minimum_rvol and feature["close_fraction"] >= config.strong_close_fraction and feature["body_atr"] > 0 and feature["change_pct"] > 0 and (
        feature["change_pct"] >= config.minimum_change_pct or feature["body_atr"] >= config.minimum_body_atr)


def evaluate_accumulation(*, symbol, points, parameters, settings, previous=None, context=None):
    config = settings.accumulation
    def empty(reason, blocked=False):
        return [], {"status": "data_blocked" if blocked else "no_match", "reasons": [reason]}
    if not config.enabled:
        return [], {"status": "disabled", "reasons": []}
    if not points:
        return empty("ACCUMULATION_HISTORY_MISSING", True)
    dates = [_day(p) for p in points]
    if dates != sorted(set(dates)):
        raise ValueError("SCREENING_POINTS_MUST_BE_UNIQUE_AND_ORDERED")
    key, basis = f"atr{parameters.atr_period}", dates[-1]
    old = previous if previous and previous.event_subtype == "accumulation_launch" and previous.settings_revision == settings.revision and previous.state not in {"expired", "invalidated"} else None
    if old and (old.anchor_start not in dates or old.anchor_end not in dates):
        return empty("ACCUMULATION_ANCHOR_HISTORY_MISSING", True)
    if old and old.trigger_date and old.trigger_date not in dates:
        return empty("ACCUMULATION_TRIGGER_HISTORY_MISSING", True)
    # A watching anchor continues to its first launch; a triggered event is never
    # re-anchored by another high-volume day during its fixed follow-up window.
    event_index = dates.index(old.trigger_date) if old and old.trigger_date in dates else len(points)-1
    watch_terminal = None
    if old and old.trigger_date is None:
        anchor_points = [p for p in points if old.anchor_start <= _day(p) <= old.anchor_end]
        if not anchor_points or not _qualified(anchor_points, context) or not all(_ohlc(p) for p in anchor_points):
            return empty("ACCUMULATION_ANCHOR_HISTORY_MISSING", True)
        lower = min(p["low"] for p in anchor_points)
        # A skipped scheduler visit cannot move the first launch to a later bar.
        for index, day in enumerate(dates):
            if day <= old.basis_date:
                continue
            if index-dates.index(old.anchor_end) > config.followup_sessions:
                watch_terminal = "expired"
                break
            if not _qualified(points[dates.index(old.anchor_end):index+1], context) or not _ohlc(points[index]):
                return empty("ACCUMULATION_FOLLOWUP_MISSING", True)
            if points[index]["close"] < lower:
                watch_terminal = "invalidated"
                break
            if _triggered(features(points, index, config, key, context), config):
                event_index = index
                break
    feature = features(points, event_index, config, key, context)
    if feature is None:
        crosses_action = context and any(str(dates[max(0, event_index-config.lookback)]) < day <= str(dates[event_index]) for day in context.get("action_dates", ()))
        return empty("ACCUMULATION_RAW_VOLUME_ACTION_WINDOW" if crosses_action else "ACCUMULATION_INPUT_NOT_QUALIFIED", True)
    if old is None and not _prepared(feature, config):
        return empty("ACCUMULATION_PREPARATION_NOT_ESTABLISHED")
    triggered = watch_terminal is None and (bool(old and old.trigger_date) or _triggered(feature, config))
    anchor_start = old.anchor_start if old else dates[event_index-config.lookback]
    anchor_end = old.anchor_end if old else dates[event_index-1]
    state, phase = "watching", "preparation"
    trigger = dates[event_index] if triggered else None
    if triggered:
        state, phase = ("confirmed", "price_volume_confirmed") if feature["breakout"] else ("triggered", "launch_triggered")
    elif feature["rvol"] >= config.minimum_rvol and feature["close_fraction"] < config.strong_close_fraction:
        phase = "upper_wick_rejection"
    if not triggered and points[-1]["close"] < feature["lower"]:
        state, phase = "invalidated", "invalidated"
    if old and not triggered:
        anchor_points = [p for p in points if anchor_start <= _day(p) <= anchor_end]
        if not _qualified(anchor_points, context) or not all(_ohlc(p) for p in anchor_points):
            return empty("ACCUMULATION_ANCHOR_HISTORY_MISSING", True)
        if points[-1]["close"] < min(p["low"] for p in anchor_points):
            state, phase = "invalidated", "invalidated"
        elif len(points)-1-dates.index(anchor_end) > config.followup_sessions:
            state, phase = "expired", "expired"
    if watch_terminal:
        state, phase = watch_terminal, watch_terminal
    for index in range(event_index+1, len(points)) if triggered else ():
        point = points[index]
        if not _qualified(points[event_index:index+1], context) or not _ohlc(point):
            return empty("ACCUMULATION_FOLLOWUP_MISSING", True)
        if index-event_index > config.followup_sessions:
            state, phase = "expired", "expired"
            break
        if point["close"] < feature["launch_level"] or (state == "confirmed" and point["close"] < feature["upper"]):
            state, phase = "invalidated", "invalidated"
            break
        if point["close"] <= feature["close"]-(feature["close"]-feature["launch_level"])*config.giveback_fraction:
            phase = "giveback"
        current = features(points, index, config, key, context)
        if state == "triggered" and current and point["close"] > feature["upper"]+config.breakout_margin_atr*feature["atr"] and current["rvol"] >= config.minimum_rvol and current["close_fraction"] >= config.strong_close_fraction:
            state, phase = "confirmed", "price_volume_confirmed"
    reasons = ("ACCUMULATION_PREPARATION", "ACCUMULATION_"+phase.upper())
    labels = {"preparation": "承接／量縮蓄勢觀察", "launch_triggered": "蓄勢後第一根放量拉升",
        "price_volume_confirmed": "蓄勢拉升，量價突破確認", "upper_wick_rejection": "蓄勢後放量上影回吐",
        "giveback": "拉升後回吐提醒", "invalidated": "蓄勢拉升失效", "expired": "蓄勢事件追蹤到期"}
    signal = ScreeningSignal(policy=DIRECTION_POLICY,
        family="volume", event_subtype="accumulation_launch", direction=1 if triggered else 0,
        settings_revision=settings.revision, event_id=old.event_id if old else _event(symbol, "accumulation.v1", anchor_start, anchor_end),
        state=state, label=labels[phase], basis_date=basis, anchor_start=anchor_start, anchor_end=anchor_end, trigger_date=trigger,
        rank_value=feature["preparation_score"]+min(feature["rvol"], 10), metrics={**feature, "phase": phase,
            "event_age_sessions": len(points)-1-event_index if triggered else len(points)-1-dates.index(anchor_end),
            "breakout_level": feature["upper"], "latest_close": points[-1]["close"]},
        reason_codes=reasons, counter_evidence=(LIMITATIONS[0], "上影回吐、跌回突破位或起漲區會削弱原假設；事件不建立交易方案。"), plan_ready=False)
    return [signal], {"status": "matched", "reasons": list(reasons)}


def _similarity(current, historical, config):
    scales = {"preparation_score": 4., "width_pct": config.maximum_width_pct, "price_position": 1.,
        "rvol": max(current["rvol"], 1.), "body_atr": max(abs(current["body_atr"]), 1.),
        "close_fraction": 1., "change_pct": max(abs(current["change_pct"]), 2.), "breakout": 1.}
    distances = {k: min(1., abs(current[k]-historical[k])/scale) for k, scale in scales.items()}
    return 1-mean(distances.values()), distances


def _outcome(points_by_day, sessions, position, feature, horizon, config, context):
    following = sessions[position+1:position+1+horizon]
    if len(following) < horizon:
        return EventOutcome(sessions=horizon, status="immature")
    rows = [points_by_day.get(day) for day in following]
    if any(row is None or not _ohlc(row) or day not in context["eligible_dates"] for day, row in zip(following, rows)):
        return EventOutcome(sessions=horizon, status="missing", end_date=following[-1])
    close = feature["close"]
    return EventOutcome(sessions=horizon, status="complete", end_date=following[-1],
        reference_close=close, end_close=rows[-1]["close"],
        maximum_high=max(row["high"] for row in rows), minimum_low=min(row["low"] for row in rows),
        close_return_pct=(rows[-1]["close"]/close-1)*100,
        mfe_pct=max(0., (max(row["high"] for row in rows)/close-1)*100),
        mae_pct=min(0., (min(row["low"] for row in rows)/close-1)*100),
        below_breakout=any(row["close"] < feature["upper"] for row in rows) if feature["breakout"] else None,
        below_launch=any(row["close"] < feature["launch_level"] for row in rows),
        giveback=any(row["close"] <= close-(close-feature["launch_level"])*config.giveback_fraction for row in rows))


def research_history(*, signal, points, parameters, config, context):
    """One bounded pass; earliest event wins overlaps, independent of returns."""
    base = dict(as_of=signal.basis_date, from_date=_day(points[0]) if points else None,
        input_bar_count=len(points), requested_bar_count=config.history_sessions, price_basis=context.get("price_basis", "unknown"),
        basis_revision=context.get("basis_revision"), technical_revision=context.get("technical_revision"), limitations=LIMITATIONS)
    if signal.trigger_date is None:
        return EventHistory(status="not_triggered", **base)
    blockers = context.get("reason_codes", [])
    if not context.get("basis_ready") or not context.get("calendar_known") or not context.get("atr_usable") or context.get("unknown_dates"):
        return EventHistory(status="data_blocked", warnings=tuple(blockers or ["HISTORY_OWNER_QUALIFICATION_MISSING"]), **base)
    dates = [str(_day(p)) for p in points]
    target_day = str(signal.trigger_date)
    if target_day not in dates:
        return EventHistory(status="data_blocked", warnings=("HISTORY_TRIGGER_MISSING",), **base)
    target_index = dates.index(target_day)
    key = f"atr{parameters.atr_period}"
    target = features(points, target_index, config, key, context)
    if target is None:
        return EventHistory(status="data_blocked", warnings=("HISTORY_TRIGGER_INPUT_MISSING",), **base)
    sessions = [d for d in context["sessions"] if d <= str(signal.basis_date)]
    positions = {d: i for i, d in enumerate(sessions)}
    points_by_day = dict(zip(dates, points))
    selected, excluded, overlap, evaluated, last_event, last_sample = [], 0, 0, 0, -10000, -10000
    for index in range(config.lookback, target_index):
        feature = features(points, index, config, key, context)
        if feature is None:
            excluded += 1
            continue
        evaluated += 1
        if not _triggered(feature, config):
            continue
        position = positions[dates[index]]
        if position-last_event <= config.followup_sessions:
            overlap += 1
            continue
        last_event = position
        similarity, distances = _similarity(target, feature, config)
        if similarity < config.minimum_similarity:
            continue
        if position-last_sample <= max(HORIZONS):
            overlap += 1
            continue
        last_sample = position
        selected.append(SimilarEvent(event_date=dates[index], similarity=similarity, feature_distances=distances,
            features={k: v for k, v in feature.items() if v is not None}, outcomes=tuple(_outcome(points_by_day, sessions, position, feature, h, config, context) for h in HORIZONS)))
    summaries, warnings = [], []
    for h in HORIZONS:
        outcomes = [next(o for o in event.outcomes if o.sessions == h) for event in selected]
        valid = [o for o in outcomes if o.status == "complete"]
        breakout = [o for o in valid if o.below_breakout is not None]
        summary = EventHorizonSummary(sessions=h, sample_count=len(valid),
            immature_count=sum(o.status == "immature" for o in outcomes), missing_count=sum(o.status == "missing" for o in outcomes),
            sufficient=len(valid) >= config.minimum_samples,
            mean_return_pct=mean(o.close_return_pct for o in valid) if valid else None,
            median_return_pct=median(o.close_return_pct for o in valid) if valid else None,
            mean_mfe_pct=mean(o.mfe_pct for o in valid) if valid else None, mean_mae_pct=mean(o.mae_pct for o in valid) if valid else None,
            breakout_sample_count=len(breakout), below_breakout_rate=mean(o.below_breakout for o in breakout) if breakout else None,
            below_launch_rate=mean(o.below_launch for o in valid) if valid else None, giveback_rate=mean(o.giveback for o in valid) if valid else None)
        summaries.append(summary)
        if summary.sufficient and summary.giveback_rate >= config.risk_warning_rate:
            warnings.append(f"HISTORICAL_GIVEBACK_RISK_{h}D")
    if any(not row.sufficient for row in summaries):
        warnings.append("INSUFFICIENT_SAMPLES_CANNOT_INFER_PROBABILITY")
    if len(points) < config.history_sessions:
        warnings.append("HISTORY_WINDOW_PARTIAL")
    if context.get("action_dates"):
        warnings.append("RAW_VOLUME_ACTION_WINDOWS_EXCLUDED")
    return EventHistory(status="available" if all(s.sufficient for s in summaries) else "insufficient_samples",
        matching_count=len(selected), evaluated_count=evaluated, excluded_overlap_count=overlap, excluded_input_count=excluded,
        events=tuple(selected), horizons=tuple(summaries), warnings=tuple(warnings), **base)
