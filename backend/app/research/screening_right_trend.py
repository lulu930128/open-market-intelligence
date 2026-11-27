"""Post-close directional preparation over the existing Technical owner output.

No indicator engine, IO, provider policy, trade sizing or execution authority.
Horizontal envelopes are conservative bounds; sloping flags are never silently
treated as measured dynamic channels. Every price belongs to the current basis.
"""
from statistics import mean
from app.research.screening_structures import completed_window

from app.market.technical_evidence import build_fibonacci_evidence
from app.research.screening_primitives import _day, _event, number
from app.research.screening_contract import (
    DIRECTION_POLICY, RESEARCH_CATEGORIES, FibonacciProjection, RightPreparationSettings,
    RightTrendEvidence, ScreeningSignal, SwingAnchor,
)


def _known_window(points, context):
    return completed_window(points, context)


def _anchors(swings, points, context):
    dates = {_day(p) for p in points}
    basis, result = _day(points[-1]), []
    for pivot in swings.get("pivots", ()):
        if (pivot.get("status", "confirmed") != "confirmed" or not pivot.get("confirmed_at")
                or not pivot.get("pivot_time") or pivot.get("type") not in {"high", "low"}
                or number(pivot.get("price")) is None or pivot["price"] <= 0):
            continue
        start, confirmed = _day({"time": pivot["pivot_time"]}), _day({"time": pivot["confirmed_at"]})
        if start not in dates or confirmed not in dates or not start <= confirmed <= basis:
            continue
        if not _known_window([p for p in points if start <= _day(p) <= confirmed], context):
            continue
        if context and pivot.get("price_basis") not in {None, context.get("price_basis")}:
            continue
        result.append(SwingAnchor(kind=pivot["type"], pivot_date=start, confirmed_date=confirmed,
            price=pivot["price"], scale=pivot.get("scale") or "owner_confirmed"))
    return sorted(result, key=lambda p: (p.pivot_date, p.confirmed_date, p.kind))


def fibonacci(anchors, sign):
    """Latest causal, directionally ordered impulse; never optimize fit to price."""
    end_kind, start_kind = ("high", "low") if sign == 1 else ("low", "high")
    for end in reversed(anchors):
        if end.kind != end_kind:
            continue
        start = next((p for p in reversed(anchors) if p.kind == start_kind and p.pivot_date < end.pivot_date), None)
        if start is None or sign * (end.price - start.price) <= 0:
            continue
        low, high = (start, end) if sign == 1 else (end, start)
        # Select a causal research impulse, then use the existing Technical
        # Fibonacci owner for its price arithmetic and rounding convention.
        projected = build_fibonacci_evidence({"pivots": [{"type": p.kind, "price": p.price,
            "status": "confirmed", "pivot_time": str(p.pivot_date), "confirmed_at": str(p.confirmed_date)}
            for p in (start, end)]})
        return FibonacciProjection(status="available", low=low, high=high,
            retracements={str(p["ratio"]): p["price"] for p in projected["levels"] if p["kind"] == "retracement" and p["ratio"] in {0.382, 0.5, 0.618}},
            extensions={str(p["ratio"]): p["price"] for p in projected["levels"] if p["kind"] == "extension"},
            reason_codes=("FIB_PRICE_MAP_ALIGNMENT_UNCONFIRMED",))
    return FibonacciProjection(status="data_unknown", reason_codes=("CONFIRMED_IMPULSE_ANCHORS_MISSING",))


def evaluate_right_trend(*, symbol, points, swings, parameters, settings, blocked=(), context=None, previous=()):
    config = settings.directions
    preparation = config.preparation or RightPreparationSettings()
    def empty(reason, data=False):
        return [], {"status": "data_blocked" if data else "no_match", "reasons": [reason]}
    if not config.trend_enabled:
        return [], {"status": "disabled", "reasons": []}
    if blocked:
        return [], {"status": "data_blocked", "reasons": list(blocked)}
    if len(points) <= max(20, config.trend_lookback, config.trend_slope_sessions):
        return empty("TREND_WINDOW_INCOMPLETE", True)
    window = points[-max(21, config.trend_lookback+1):]
    if not _known_window(window, context):
        return empty("RIGHT_COMPLETED_WINDOW_UNQUALIFIED", True)
    latest, basis = points[-1], _day(points[-1])
    atr_key = f"atr{parameters.atr_period}"
    atr = number((latest.get("atr") or {}).get(atr_key))
    prior_atr = number((points[-2].get("atr") or {}).get(atr_key))
    short = number((latest.get("ma") or {}).get(parameters.ma_short_key))
    medium = number((latest.get("ma") or {}).get(parameters.ma_medium_key))
    earlier = number((points[-1-config.trend_slope_sessions].get("ma") or {}).get(parameters.ma_medium_key))
    if any(v is None for v in (atr, prior_atr, short, medium, earlier)) or min(atr, prior_atr) <= 0:
        return empty("TREND_MA_OR_ATR_MISSING", True)
    close = latest["close"]
    sign = 1 if close > medium and short > medium and medium > earlier else -1 if close < medium and short < medium and medium < earlier else 0
    if not sign:
        # No forced direction. Old snapshots remain frozen, latest view retires
        # them on the next completed basis even when no replacement qualifies.
        retired = []
        anchors = _anchors(swings, points, context)
        for old in previous:
            if old.right_trend is None or old.state == "invalidated":
                continue
            # Rebuild on this basis, never compare historical adjusted prices
            # directly against a newly rebased close.
            region = [p for p in points if old.right_trend.range_start <= _day(p) <= old.right_trend.range_end]
            if not region or not _known_window(region, context):
                continue
            upper, lower = max(p["high"] for p in region), min(p["low"] for p in region)
            reason = "TREND_ALIGNMENT_LOST"
            ev = old.right_trend.model_copy(update={"phase": "INVALIDATED", "proximity_status": "outside_range",
                "proximity_fraction": None, "upper": upper, "lower": lower,
                "trigger": (upper if old.direction == 1 else lower)+old.direction*config.trend_breakout_margin_atr*prior_atr,
                "conditions": {"ma_alignment": "fail"}, "measurements": {"atr_prior": prior_atr, "atr_current": atr},
                "anchors": tuple(anchors), "fibonacci": fibonacci(anchors, old.direction),
                "price_basis": (context or {}).get("price_basis", "unknown"), "basis_revision": (context or {}).get("basis_revision"),
                "technical_revision": (context or {}).get("technical_revision"), "invalidation_reasons": (reason,)})
            retired.append(old.model_copy(update={"basis_date": basis, "state": "invalidated", "plan_ready": False,
                "settings_revision": settings.revision, "right_trend": ev, "price_research": None,
                "metrics": {"close": close, "atr": prior_atr, "entry_mode": old.metrics["entry_mode"]},
                "reason_codes": (reason,), "rank_value": 1}))
        return (retired, {"status": "matched", "reasons": ["TREND_ALIGNMENT_LOST"]}) if retired else empty("TREND_ALIGNMENT_NOT_ESTABLISHED")
    anchors = _anchors(swings, points, context)
    fib = fibonacci(anchors, sign)
    prior = points[-config.trend_lookback-1:-1]
    upper, lower = max(p["high"] for p in prior), min(p["low"] for p in prior)
    window_boundary = upper if sign == 1 else lower
    mode, method, region = "breakout", "prior_window", prior
    structure = None
    support_kind = "low" if sign == 1 else "high"
    candidates = [a for a in anchors if a.kind == support_kind and a.confirmed_date < basis
        and 0 <= sign*(close-a.price) <= config.trend_structure_distance_atr*prior_atr
        and all(sign*(p["close"]-a.price) >= 0 for p in points if _day(p) >= a.confirmed_date)]
    if candidates:
        structure = candidates[-1]
    # A confirmed impulse followed by a bounded correction gives a legal local
    # resumption edge; it is not replaced by yesterday's high/low alone.
    end = fib.high if sign == 1 else fib.low
    correction = [p for p in prior if end and _day(p) > end.pivot_date]
    if (structure and len(correction) >= 3 and end.confirmed_date < basis
            and sign*(close-window_boundary) <= config.trend_breakout_margin_atr*prior_atr):
        region = correction
        upper, lower = max(p["high"] for p in region), min(p["low"] for p in region)
        method = "confirmed_swing_pullback_envelope"
        touched = sign*(latest["low" if sign == 1 else "high"]-structure.price) <= settings.range.edge_tolerance_atr*prior_atr
        mode = "retest" if touched else "continuation"
    width = upper-lower
    boundary = upper if sign == 1 else lower
    trigger = boundary + sign*config.trend_breakout_margin_atr*prior_atr
    unreliable = width <= 0 or width/prior_atr < preparation.minimum_range_atr
    inside = lower <= close <= upper
    proximity = (upper-close)/width if sign == 1 and inside and not unreliable else (close-lower)/width if inside and not unreliable else None
    proximity_status = "unreliable" if unreliable else "valid" if inside else "outside_range"
    reasons, limitations = [], []
    labels = ["directional_trend"]
    if fib.status == "available":
        labels.append("confirmed_impulse")
    pullback = len(region) >= 2 and sign*(region[-1]["close"]-region[0]["close"]) < 0
    ranges = [p["high"]-p["low"] for p in region]
    split = len(ranges)//2
    contraction = mean(ranges[split:])/mean(ranges[:split]) if split and mean(ranges[:split]) > 0 else None
    if pullback:
        labels.append("pullback")
        if sign*(region[-1]["high"]-region[0]["high"]) < 0 and sign*(region[-1]["low"]-region[0]["low"]) < 0:
            labels.append("flag_like")
            limitations.append("SLOPING_FLAG_USES_HORIZONTAL_ENVELOPE_NOT_DYNAMIC_CHANNEL")
    if contraction is not None and contraction <= preparation.compression_ratio:
        labels.append("compression")
    if width/prior_atr <= 2:
        labels.append("tight_range")
    if not pullback:
        labels.append("rectangle_envelope")
    volumes = [number(p.get("volume")) for p in points[-21:-1]]
    current_volume = number(latest.get("volume"))
    baseline_known = all(v is not None and v >= 0 for v in volumes) and sum(volumes) > 0
    actions = context.get("action_dates", ()) if context else ()
    if any(str(_day(points[-21])) <= day <= str(basis) for day in actions):
        baseline_known = False
        reasons.append("RAW_VOLUME_CORPORATE_ACTION_WINDOW")
    baseline = mean(volumes) if baseline_known else None
    rvol = current_volume/baseline if baseline and current_volume is not None and current_volume >= 0 else None
    spread = latest["high"]-latest["low"]
    clv = (close-latest["low"])/spread if spread > 0 else None
    local_resumption = sign*(close-trigger) > 0
    window_trigger = window_boundary + sign*config.trend_breakout_margin_atr*prior_atr
    price_confirmed = sign*(close-window_trigger) > 0
    strong_close = clv is not None and (clv >= preparation.strong_close_fraction if sign == 1 else clv <= 1-preparation.strong_close_fraction)
    phase, state = "WATCHING", "watching"
    if unreliable:
        phase = "DATA_UNKNOWN"
        reasons.append("RIGHT_RANGE_TOO_NARROW")
    elif price_confirmed:
        if rvol is None:
            phase = "VOLUME_UNKNOWN"
        elif rvol < preparation.minimum_breakout_rvol:
            phase = "PRICE_BREAKOUT_VOLUME_UNCONFIRMED"
        elif not strong_close:
            phase = "CLOSE_LOCATION_UNCONFIRMED"
        else:
            phase, state = "CLOSE_CONFIRMED", "confirmed"
            labels.append("resumption")
    elif proximity is not None and proximity <= preparation.near_fraction:
        phase, state = "NEAR_TRIGGER", "near_trigger"
    if local_resumption and not price_confirmed:
        reasons.append("LOCAL_RESUMPTION_WAITING_WINDOW_CONFIRMATION")
    reasons.append(phase)
    if rvol is None and "VOLUME_UNKNOWN" not in reasons:
        reasons.append("VOLUME_UNKNOWN")
    if sign*(latest["high" if sign == 1 else "low"]-trigger) > 0 and not local_resumption:
        reasons.append("INTRABAR_CROSS_NOT_CLOSE_CONFIRMED")
    conditions = {"ma_alignment": "pass", "price_confirmation": "pass" if price_confirmed else "fail",
        "local_resumption": "pass" if local_resumption else "fail",
        "volume_confirmation": "unknown" if rvol is None else "pass" if rvol >= preparation.minimum_breakout_rvol else "fail",
        "close_location": "unknown" if clv is None else "pass" if strong_close else "fail"}
    for kind, label in (("high", "swing_high_sequence"), ("low", "swing_low_sequence")):
        selected = [a for a in anchors if a.kind == kind]
        conditions[label] = "unknown" if len(selected) < 2 else "pass" if sign*(selected[-1].price-selected[-2].price) > 0 else "fail"
    adx = latest.get("adx") or {}
    strength = number(adx.get(getattr(parameters, "adx_key", "adx14")))
    plus = number(adx.get(getattr(parameters, "plus_di_key", "plus_di14")))
    minus = number(adx.get(getattr(parameters, "minus_di_key", "minus_di14")))
    ma60 = number((latest.get("ma") or {}).get("ma60"))
    conditions.update(dmi_direction="unknown" if plus is None or minus is None else "pass" if sign*(plus-minus) > 0 else "fail",
        adx_strength="unknown" if strength is None else "pass" if strength >= 25 else "fail",
        long_background="unknown" if ma60 is None else "pass" if sign*(close-ma60) > 0 else "fail")
    def volume_mean(rows):
        values = [number(p.get("volume")) for p in rows]
        return mean(values) if values and all(v is not None and v >= 0 for v in values) else None
    pullback_volume = volume_mean(region)
    impulse = [p for p in points if fib.low and fib.high and min(fib.low.pivot_date, fib.high.pivot_date) <= _day(p) <= max(fib.low.pivot_date, fib.high.pivot_date)]
    impulse_volume = volume_mean(impulse)
    ratio = pullback_volume/impulse_volume if baseline_known and pullback_volume is not None and impulse_volume else None
    if impulse and any(str(_day(impulse[0])) <= day <= str(_day(region[-1])) for day in actions):
        ratio = None
        reasons.append("IMPULSE_VOLUME_CORPORATE_ACTION_WINDOW")
    if ratio is not None and ratio < 1:
        reasons.append("PULLBACK_VOLUME_CONTRACTION" if pullback else "TREND_ADVANCE_VOLUME_EXHAUSTION_RISK")
    invalidations = []
    for old in previous:
        if old.right_trend and old.direction != sign:
            invalidations.append("PREVIOUS_DIRECTION_REVERSED")
        if old.right_trend and old.direction == sign:
            old_dates = (old.right_trend.range_start, old.right_trend.range_end)
            if old_dates != (_day(region[0]), _day(region[-1])):
                invalidations.append("PREVIOUS_STRUCTURE_REDRAWN")
            old_supports = [p for p in old.right_trend.anchors if p.kind == support_kind]
            if old_supports:
                current_support = next((p for p in anchors if p.kind == support_kind and p.pivot_date == old_supports[-1].pivot_date), None)
                if current_support and any(sign*(p["close"]-current_support.price) < -settings.quality.reclaim_margin_atr*prior_atr
                        for p in points if _day(p) >= current_support.confirmed_date):
                    invalidations.append("PREVIOUS_CONFIRMED_STRUCTURE_BROKEN")
    measurements = {"atr_prior": prior_atr, "atr_current": atr, "ma20_slope_prior_atr": (medium-earlier)/prior_atr,
        "window_breakout_trigger": window_trigger,
        "ma20_distance_prior_atr": (close-medium)/prior_atr, "ma60_distance_prior_atr": (close-ma60)/prior_atr if ma60 is not None else None,
        "adx14": strength, "plus_di14": plus, "minus_di14": minus, "rvol20": rvol, "volume_baseline20": baseline,
        "clv": clv, "range_width_prior_atr": width/prior_atr, "distance_trigger_prior_atr": sign*(trigger-close)/prior_atr,
        "range_contraction": contraction, "pullback_to_impulse_volume": ratio,
        "pullback_to_prior20_volume": pullback_volume/baseline if baseline and pullback_volume is not None else None,
        **preparation.model_dump()}
    evidence = RightTrendEvidence(phase=phase, proximity_status=proximity_status, proximity_fraction=proximity,
        upper=upper, lower=lower, trigger=trigger, range_start=_day(region[0]), range_end=_day(region[-1]),
        range_method=method, structure_labels=tuple(labels), conditions=conditions, measurements=measurements,
        anchors=tuple(anchors), fibonacci=fib, price_basis=(context or {}).get("price_basis", "unknown"),
        basis_revision=(context or {}).get("basis_revision"), technical_revision=(context or {}).get("technical_revision"),
        invalidation_reasons=tuple(dict.fromkeys(invalidations)),
        limitations=(*RightTrendEvidence.model_fields["limitations"].default, *limitations))
    signal = ScreeningSignal(policy=DIRECTION_POLICY, family="trend", research_category=RESEARCH_CATEGORIES[("trend", sign)],
        settings_revision=settings.revision, event_id=_event(symbol, "right.preparation.v1", sign, mode, _day(region[0]), _day(region[-1])),
        direction=sign, state=state, label="右側做多盤後預備" if sign == 1 else "右側做空盤後預備", basis_date=basis,
        anchor_start=_day(region[0]), anchor_end=_day(region[-1]), trigger_date=basis if price_confirmed else None,
        rank_value=proximity if proximity is not None else 1, right_trend=evidence,
        metrics={"close": close, "atr": prior_atr, "structure_price": structure.price if structure else None,
            "breakout_level": boundary, "entry_mode": mode, "ma_short": short, "ma_medium": medium,
            "ma_slope_atr": (medium-earlier)/prior_atr, "distance_atr": abs(close-boundary)/prior_atr},
        reason_codes=tuple(dict.fromkeys(reasons)), counter_evidence=("盤後條件預備；缺結構或量價未確認不形成正式方案。",),
        plan_ready=phase == "CLOSE_CONFIRMED")
    return [signal], {"status": "matched", "reasons": list(signal.reason_codes)}
