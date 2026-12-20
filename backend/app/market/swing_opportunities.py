"""Read-only structural scenarios. Prices are reference levels, never order instructions."""
from statistics import mean


def ladder(candidates):
    """Keep the strongest cluster and fill remaining slots nearest first."""
    if not candidates:
        return None, []
    primary = min(candidates, key=lambda pair: pair[0])[1]
    kept = [primary]
    def proximity(pair):
        rank, zone = pair
        return (zone["distance_pct"], rank)
    for _, zone in sorted(candidates, key=proximity):
        if all(zone["upper_bound"] < other["lower_bound"] or
               zone["lower_bound"] > other["upper_bound"] for other in kept):
            kept.append(zone)
            if len(kept) == 3:
                break
    return primary, sorted(kept, key=lambda z: z["distance_pct"])


def _atr(bars):
    return mean(max(b["high"], a["close"]) - min(b["low"], a["close"])
                for a, b in zip(bars[-15:-1], bars[-14:])) if len(bars) >= 15 else None


def similar_windows(bars, entry, stop, sign, sessions):
    """Past anchors matched on trailing trend and volatility before the test begins."""
    def context(sample):
        last = sample[-1]["close"]
        vol = _atr(sample)
        if not vol or last <= 0:
            return None
        move = (last - sample[0]["close"]) / vol
        return (1 if move > 1 else -1 if move < -1 else 0, vol / last)

    current = context(bars[-21:]) if len(bars) >= 21 else None
    count = touched = held = 0
    for end in range(len(bars), sessions + 20, -sessions):
        start = end - sessions
        past = context(bars[start-21:start])
        if not current or not past or current[0] != past[0] or not .67 <= past[1]/current[1] <= 1.5:
            continue
        count += 1
        scale = bars[start-1]["close"] / bars[-1]["close"]
        window = bars[start:end]
        low = min(b["low"] for b in window)
        high = max(b["high"] for b in window)
        # Gap through the level is not evidence of trading there.
        if any(b["low"] <= entry * scale <= b["high"] for b in window):
            touched += 1
            held += (low > stop * scale if sign == 1 else high < stop * scale) and (
                sign * (window[-1]["close"] - entry * scale) >= 0)
    return dict(windows=count, touched=touched, held=held,
                held_per_window_pct=round(100 * held / count, 1) if count >= 20 else None)


def lifecycle(bars, sign):
    """Replay first 60-session box break in trailing 120 sessions using only then-known bars."""
    for i in range(max(60, len(bars)-120), len(bars)):
        box = next((b for b in ranges(bars[i-60:i+1]) if b["sessions"] == 60
                    and b["state"] == ("above" if sign == 1 else "below")), None)
        if box:
            break
    else:
        return None
    edge = box["upper" if sign == 1 else "lower"]
    stop = box["lower" if sign == 1 else "upper"]
    entry = bars[i]["close"]
    target = entry + (entry-stop)
    if target <= 0:
        return None
    events = []
    units, cost, reduced = 1, entry, None
    def record(day, action, price):
        events.append(dict(day=day, action=action, reference=round(price, 6),
                           units=units, stop=round(stop, 6)))
    record(bars[i]["time"], "probe", entry)
    field = "low" if sign == 1 else "high"
    for j in range(i+1, len(bars)):
        b = bars[j]
        day = b["time"]
        if sign * (b[field] - stop) <= 0:
            units = 0
            record(day, "exit", stop)
            break
        if reduced is None:
            if sign * (b["close"] - target) >= 0:
                reduced = j
                units /= 2
                record(day, "reduce", b["close"])
            elif units == 1 and sign * (b[field]-edge) <= 0 and sign * (b["close"]-edge) > 0:
                cost = (entry + b["close"])/2
                units = 2
                record(day, "add", b["close"])
        elif j-2 > reduced:
            # Two bars on both sides confirm a fresh pivot. Activate from next session only.
            pivot = bars[j-2][field]
            if all(sign * (bars[k][field]-pivot) > 0 for k in (j-4, j-3, j-1, j)):
                candidate = pivot - sign * .25 * _atr(bars[j-14:j+1])
                if sign * (candidate-cost) > 0 and sign * (candidate-stop) > 0:
                    stop = candidate
                    record(day, "protect", stop)
    return dict(direction="long" if sign == 1 else "short", events=events,
                tp1=target, retest=edge, remaining_units=units, research_only=True)


def ranges(bars):
    """Evaluate the prior box before testing the last close. Require separated alternating tests."""
    found = []
    for length in (30, 60, 120, 250):
        if len(bars) <= length:
            continue
        sample = bars[-length-1:-1]
        low, high = min(b["low"] for b in sample), max(b["high"] for b in sample)
        width = high - low
        if width <= 0:
            continue
        touches = []
        for i, b in enumerate(sample):
            bottom, top = b["low"] <= low + width * .15, b["high"] >= high - width * .15
            if bottom == top or touches and (touches[-1][0] == top or i - touches[-1][1] < 3):
                continue
            touches.append((top, i))
        if len(touches) < 4 or touches[-1][1] - touches[0][1] < length // 2:
            continue
        close = bars[-1]["close"]
        found.append(dict(sessions=length, start=sample[0]["time"], end=sample[-1]["time"],
                          lower=low, upper=high, alternating_tests=len(touches),
                          state="above" if close > high else "below" if close < low else "inside"))
    return found


def touch_history(bars, distance, sign, sessions):
    """Non-overlapping forward windows, same relative move, no future beyond basis."""
    hits = count = 0
    for end in range(len(bars), sessions, -sessions):
        base = bars[end-sessions-1]["close"]
        level = base * (1 - sign * distance)
        hits += any(b["low"] <= level if sign == 1 else b["high"] >= level
                    for b in bars[end-sessions:end])
        count += 1
    return dict(windows=count, touched=hits, touch_pct=round(100 * hits / count, 1) if count >= 20 else None)


def study(bars, rows, *, wait=5):
    close = bars[-1]["close"]
    boxes = ranges(bars)
    atr = _atr(bars)
    result = dict(ranges=boxes, evaluated_windows=[n for n in (30, 60, 120, 250) if len(bars) > n],
                  sessions=len(bars), mean_true_range_14=atr, scenarios=[], execution_ready=False,
                  lifecycle=[item for sign in (1, -1) if (item := lifecycle(bars, sign))],
                  limitations=["HISTORICAL_TOUCH_ONLY_NOT_FILL_OR_FORECAST", "NO_FEES_OR_SLIPPAGE",
                               "REVALIDATE_STRUCTURE_BEFORE_ENTRY", "SHORT_REQUIRES_BORROW_REVIEW"])
    if not atr:
        result["limitations"].append("NO_VOLATILITY_BASELINE")
        return result
    for direction, sign in (("long", 1), ("short", -1)):
        near, far = ("upper_bound", "lower_bound") if sign == 1 else ("lower_bound", "upper_bound")
        defend, oppose = ("support", "resistance") if sign == 1 else ("resistance", "support")
        def zones(row, side):
            return row.get(side+"s") or ([row[side]] if row[side] else [])
        daily = next(iter(zones(rows[0], defend)), None)
        weekly, monthly = [r[defend] for r in rows[1:]]
        # Daily levels inform timing, never substitute for the wave's invalidation.
        levels = [(z[far], r["timeframe"]) for r in rows[1:] for z in zones(r, oppose)]
        levels.extend((box["upper" if sign == 1 else "lower"], f"box_{box['sessions']}")
                      for box in boxes if box["sessions"] >= 60)
        ordered = sorted(levels, key=lambda pair: sign * pair[0])
        for mode, zone, anchor, days in (
            ("probe", None, weekly, 1), ("standard", daily, weekly, wait),
            ("deep", weekly, monthly or weekly, min(20, wait * 2)),
        ):
            entry = close if mode == "probe" else zone[near] if zone else None
            row = dict(direction=direction, mode=mode, wait_sessions=days, entry=entry,
                       invalidation=None, targets=[], after_tp1_stop=None, status="watch", reasons=[])
            result["scenarios"].append(row)
            if not anchor or not entry:
                row["reasons"].append("MISSING_STRUCTURE")
                continue
            if mode == "standard" and sign * (entry - anchor[near]) < 0:
                row["reasons"].append("ENTRY_BEYOND_WEEKLY_ZONE")
                continue
            stop = anchor[far] - sign * .25 * atr
            risk = sign * (entry - stop)
            if stop <= 0 or risk <= 0 or mode == "deep" and sign * (zone[far] - stop) <= 0:
                row["reasons"].append("INVALID_STRUCTURE_ORDER")
                continue
            distance = abs(close - entry) / close
            row.update(invalidation=round(stop, 6), distance_pct=round(100 * distance, 2),
                       distance_atr=round(abs(close-entry)/atr, 2),
                       anchor_zone_id=anchor["zone_id"], entry_zone_id=zone["zone_id"] if zone else None)
            if mode != "probe":
                if mode == "deep" and daily and entry == daily[near]:
                    row["reasons"].append("DUPLICATE_ENTRY")
                if abs(close-entry) > atr * 3:
                    row["reasons"].append("EXTENDED_WAIT")
                history = touch_history(bars, distance, sign, days)
                row["history"] = history
                similar = similar_windows(bars, entry, stop, sign, days)
                row["similar"] = similar
                if similar["windows"] < 20:
                    row["reasons"].append("ANALOG_SAMPLE_SMALL")
                elif similar["held_per_window_pct"] < 10:
                    row["reasons"].append("ANALOG_HOLD_WEAK")
                if history["touch_pct"] is None:
                    row["reasons"].append("INSUFFICIENT_WINDOWS")
                elif history["touch_pct"] < 10:
                    row["reasons"].append("RARE_TOUCH")
            for target, source in ordered:
                if sign * (target - close) <= 0:
                    continue
                if row["targets"] and abs(target - row["targets"][-1]["price"]) < .5 * atr:
                    continue
                row["targets"].append(dict(price=target, source=source,
                                           gross_rr=round(sign * (target-entry) / risk, 2)))
                if len(row["targets"]) == 3:
                    break
            if not row["targets"]:
                row["reasons"].append("OPEN_TREND_NO_FIXED_TARGET")
                continue
            first = row["targets"][0]["price"]
            # Only pre-existing support/resistance on the protected side of cost.
            # Former resistance cannot become support without a confirmed retest.
            locks = [z[far] - sign * .25 * atr for z in (daily, weekly, monthly) if z
                     and sign * (z[far] - entry) > .25 * atr and sign * (first-z[near]) > 0]
            if locks:
                row["after_tp1_stop"] = round(min(locks, key=lambda p: abs(p-entry)), 6)
            if not row["reasons"]:
                row["status"] = "review"
    return result
