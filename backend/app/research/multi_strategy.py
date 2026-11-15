"""Three independent, causal screens over owner-qualified canonical technical points.

No indicator implementation, provider selection, persistence or execution here.
Range anchors are frozen by date; current analysis-basis prices are reconstructed
from those dates, preserving event identity through corporate-action rebasing.
"""
from datetime import date
import hashlib
import math

from app.research.screening_contract import MultiStrategySettings, ScreeningSignal


def number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _day(point):
    return date.fromisoformat(str(point["time"])[:10])


def _event(symbol, family, *identity):
    return hashlib.sha256("|".join(map(str, ("TW", symbol, family, *identity))).encode()).hexdigest()


def _touches(values, edge, tolerance, spacing):
    chosen = []
    for index, value in enumerate(values):
        if abs(value - edge) <= tolerance and (not chosen or index - chosen[-1] >= spacing):
            chosen.append(index)
    return len(chosen)


def evaluate_screens(*, symbol, points, swings, parameters, settings: MultiStrategySettings,
                     previous_range: ScreeningSignal | None = None, blocked_families=None,
                     previous_volume: ScreeningSignal | None = None):
    """Return per-family assessments; one family's missing input cannot suppress another."""
    if settings.quality is not None:
        from app.research.screening_events_v2 import evaluate_quality_screens
        return evaluate_quality_screens(symbol=symbol, points=points, swings=swings, parameters=parameters,
            settings=settings, previous_range=previous_range, previous_volume=previous_volume,
            blocked_families=blocked_families)
    signals, assessments = [], {}
    if not points:
        return signals, {key: {"status": "data_blocked", "reasons": ["DAILY_POINTS_MISSING"]}
                         for key in ("reversal", "volume", "range")}
    dates = [_day(p) for p in points]
    if dates != sorted(set(dates)):
        raise ValueError("SCREENING_POINTS_MUST_BE_UNIQUE_AND_ORDERED")
    latest, basis = points[-1], dates[-1]
    close = number(latest.get("close"))
    atr = number((latest.get("atr") or {}).get(f"atr{parameters.atr_period}"))
    valid = all(all(number(p.get(k)) is not None for k in ("open", "high", "low", "close"))
                and 0 < p["low"] <= min(p["open"], p["close"])
                <= max(p["open"], p["close"]) <= p["high"] for p in points)
    if not valid:
        return [], {key: {"status": "data_blocked", "reasons": ["OHLC_INVALID"]}
                    for key in ("reversal", "volume", "range")}

    def assessment(family, missing=()):
        assessments[family] = {"status": "data_blocked" if missing else "no_match", "reasons": list(missing)}

    def add(family, direction, state, label, start, end, rank, metrics, reasons, counter,
            trigger=None, ready=False, event_id=None):
        signal = ScreeningSignal(family=family, settings_revision=settings.revision, direction=direction, state=state, label=label,
            basis_date=basis, anchor_start=start, anchor_end=end, trigger_date=trigger,
            event_id=event_id or _event(symbol, family, start, end, direction), rank_value=rank,
            metrics=metrics, reason_codes=tuple(reasons), counter_evidence=tuple(counter), plan_ready=ready)
        signals.append(signal)
        assessments[family] = {"status": "matched", "reasons": list(reasons)}

    for family in ("reversal", "volume", "range"):
        config = getattr(settings, family)
        if not config.enabled:
            assessments[family] = {"status": "disabled", "reasons": []}
            continue
        if blocked_families and family in blocked_families:
            assessment(family, blocked_families[family])
            continue
        required = config.lookback + 1
        if len(points) < required:
            assessment(family, ("SCREENING_WINDOW_INCOMPLETE",))
            continue
        if family != "volume" and (atr is None or atr <= 0):
            assessment(family, ("ATR_MISSING",))
            continue
        assessment(family)
        prior = points[-required:-1]
        if family == "reversal":
            mean = number((latest.get("ma") or {}).get(parameters.ma_medium_key))
            if mean is None:
                assessment(family, ("REFERENCE_MA_MISSING",))
                continue
            move = (close / prior[0]["close"] - 1) * 100
            deviation = (close - mean) / atr
            for direction, kind, label in ((1, "low", "跌深接近支撐"), (-1, "high", "漲多接近壓力")):
                if -direction * move < config.minimum_move_pct or -direction * deviation < config.minimum_deviation_atr:
                    continue
                pivots = [p for p in swings.get("pivots", []) if p.get("type") == kind
                    and p.get("confirmed_at") and date.fromisoformat(p["confirmed_at"]) <= basis
                    and number(p.get("price")) is not None
                    and 0 <= direction * (close - p["price"]) <= config.structure_distance_atr * atr]
                if not pivots:
                    continue
                pivot = min(pivots, key=lambda p: abs(close - p["price"]))
                anchor = date.fromisoformat(pivot["pivot_time"])
                add(family, direction, "triggered", label, anchor, date.fromisoformat(pivot["confirmed_at"]),
                    -direction * deviation, {"move_pct": move, "deviation_atr": deviation, "atr": atr,
                        "structure_price": pivot["price"], "distance_atr": abs(close - pivot["price"]) / atr,
                        "close": close}, ["EXTREME_AT_CONFIRMED_STRUCTURE"],
                    ["結構失守或強趨勢延續會使反轉假設失效；不代表反轉已確認。"], ready=True)
        elif family == "volume":
            volumes = [number(p.get("volume")) for p in prior]
            volume = number(latest.get("volume"))
            if volume is None or volume < 0 or any(v is None or v < 0 for v in volumes) or sum(volumes) <= 0:
                assessment(family, ("VOLUME_BASELINE_UNKNOWN",))
                continue
            baseline = sum(volumes) / len(volumes)
            ratio = volume / baseline
            if ratio < config.minimum_rvol:
                continue
            high, low = latest["high"], latest["low"]
            position = (close - low) / (high - low) if high > low else None
            upper, lower = max(p["high"] for p in prior), min(p["low"] for p in prior)
            direction, label = 0, "爆量方向未明"
            if position is not None:
                if position >= config.strong_close_fraction and close > prior[-1]["close"]:
                    direction, label = 1, "爆量上攻"
                elif position <= 1 - config.strong_close_fraction and close < prior[-1]["close"]:
                    direction, label = -1, "爆量下跌"
                elif high > max(latest["open"], close) and position < 0.5:
                    label = "爆量上影受阻"
                elif low < min(latest["open"], close) and position > 0.5:
                    label = "爆量下影收復"
            breakout = (direction == 1 and close > upper) or (direction == -1 and close < lower)
            add(family, direction, "confirmed" if breakout else "triggered", label,
                basis, basis, ratio, {"rvol": ratio, "baseline_volume": baseline, "volume": volume,
                    "close_fraction": position, "close": close, "high": high, "low": low,
                    "breakout_level": upper if direction == 1 else lower if direction == -1 else None,
                    "atr": atr}, ["VOLUME_ANOMALY", *( ["PRICE_BREAKOUT"] if breakout else [])],
                ["異常成交量不代表資金流向；需另確認價格結構與延續。"], trigger=basis,
                ready=breakout and atr is not None and atr > 0)
        else:
            old = previous_range
            if old and old.state in {"invalidated", "expired"}:
                old = None
            if old:
                prior = [p for p in points if old.anchor_start <= _day(p) <= old.anchor_end]
                if not prior or _day(prior[0]) != old.anchor_start or _day(prior[-1]) != old.anchor_end:
                    assessment(family, ("RANGE_ANCHOR_HISTORY_MISSING",))
                    continue
            upper, lower = max(p["high"] for p in prior), min(p["low"] for p in prior)
            width = (upper - lower) / atr
            tolerance = config.edge_tolerance_atr * atr
            upper_touches = _touches([p["high"] for p in prior], upper, tolerance, config.touch_spacing)
            lower_touches = _touches([p["low"] for p in prior], lower, tolerance, config.touch_spacing)
            if not old and (not config.minimum_width_atr <= width <= config.maximum_width_atr
                    or min(upper_touches, lower_touches) < config.minimum_touches
                    or tolerance * 2 >= upper - lower):
                continue
            start, end = _day(prior[0]), _day(prior[-1])
            event_id = old.event_id if old else _event(symbol, family, start, end)
            following = [p for p in points if _day(p) > end]
            direction, trigger, state, label = 0, None, "watching", "區間整理中"
            for index, point in enumerate(following):
                point_atr = number((point.get("atr") or {}).get(f"atr{parameters.atr_period}"))
                if point_atr is None or point_atr <= 0:
                    assessment(family, ("RANGE_TRANSITION_ATR_MISSING",))
                    break
                margin = config.breakout_margin_atr * point_atr
                if trigger is None:
                    direction = 1 if point["close"] > upper + margin else -1 if point["close"] < lower - margin else 0
                    if direction:
                        trigger, state, label = _day(point), "confirmed", "向上突破" if direction == 1 else "向下跌破"
                else:
                    level = upper if direction == 1 else lower
                    if direction * (point["close"] - level) < 0:
                        state, label = "invalidated", "突破失敗，返回區間"
                        break
                    extreme = point["low"] if direction == 1 else point["high"]
                    if direction * (extreme - level) <= config.edge_tolerance_atr * point_atr:
                        state, label = "retest_held", "回測守住"
                    if sum(_day(p) >= trigger for p in following[:index + 1]) > config.followup_sessions:
                        state, label = "expired", "突破追蹤到期"
                        break
                if trigger is None and index + 1 > config.maximum_age_sessions:
                    state, label = "expired", "整理追蹤到期"
                    break
            if assessments[family]["status"] == "data_blocked":
                continue
            add(family, direction, state, label, start, end,
                abs(close - (upper if direction == 1 else lower)) / atr if direction else min(upper_touches, lower_touches),
                {"upper": upper, "lower": lower, "width_atr": width, "upper_touches": upper_touches,
                    "lower_touches": lower_touches, "atr": atr, "close": close,
                    "breakout_distance_atr": max(0, direction * (close - (upper if direction == 1 else lower)) / atr)},
                ["RANGE_" + state.upper()], ["收盤返回原區間使突破失效；寬幅箱型不要求 Squeeze。"],
                trigger=trigger, ready=state in {"confirmed", "retest_held"}, event_id=event_id)
    return signals, assessments
