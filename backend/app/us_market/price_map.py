"""US completed daily/weekly structure map and conditional entry/exit research."""
from app.research.trade_proposal import PaperStrategy, PaperTarget
from app.us_market.observation_research import SOURCE


def confirmed_pivots(bars, frame):
    levels = []
    for i in range(2, len(bars) - 2):
        bar = bars[i]
        neighbors = bars[i - 2:i] + bars[i + 1:i + 3]
        for side, field, compare in (("support", "low", min), ("resistance", "high", max)):
            if bar[field] != compare([bar[field], *(p[field] for p in neighbors)]):
                continue
            if any(p[field] == bar[field] for p in neighbors):
                continue
            sign = 1 if side == "support" else -1
            if any(sign * (p["close"] - bar[field]) < 0 for p in bars[i + 3:]):
                continue
            levels.append({"price": bar[field], "timeframe": frame, "method": "confirmed_five_bar_pivot",
                "side": side, "date": bar["time"], "confirmed_at": bars[i + 2]["time"]})
    return levels


def build_price_map(assessment):
    if not assessment["decision_usable"]:
        return {"status": "data_blocked", "reason_codes": assessment["missing"], "zones": []}
    evidence = assessment["evidence"]
    close = evidence["daily"][-1]["close"]
    atr_values = evidence["latest_indicators"]["daily"].get("atr", {})
    atr = next((float(v) for v in atr_values.values() if v is not None and v > 0), None)
    if atr is None:
        return {"status": "data_blocked", "reason_codes": ["US_PRICE_MAP_ATR_MISSING"], "zones": []}
    levels = []
    for frame in ("daily", "weekly"):
        bars = evidence[frame]
        levels.extend(confirmed_pivots(bars, frame))
        for name, value in evidence["latest_indicators"][frame].get("ma", {}).items():
            if value is not None and value > 0:
                levels.append({"price": value, "timeframe": frame, "method": name,
                    "side": "support" if value < close else "resistance", "date": bars[-1]["time"]})
    tolerance = max(close * 0.002, atr * 0.15)
    groups = []
    for level in sorted(levels, key=lambda p: p["price"]):
        if groups and level["side"] == groups[-1][0]["side"] and level["price"] - groups[-1][0]["price"] <= tolerance:
            groups[-1].append(level)
        else:
            groups.append([level])
    zones = [{"lower": min(p["price"] for p in group), "upper": max(p["price"] for p in group),
              "side": group[0]["side"], "evidence_count": len(group), "evidence": group} for group in groups]
    return {"version": "us.price_map.completed.v1", "status": "ready", "currency": "USD",
        "price_basis": "completed_reference_adjusted", "basis_date": assessment["basis_date"],
        "reference_price": close, "atr": atr, "cluster_tolerance": tolerance,
        "zones": zones, "reason_codes": [], "limitations": assessment.get("limitations", [])}


def entry_exit_strategy(price_map, *, direction):
    if price_map["status"] != "ready":
        raise ValueError("US_PRICE_MAP_NOT_READY")
    sign = 1 if direction == "long" else -1
    close, atr = price_map["reference_price"], price_map["atr"]
    side = "support" if sign == 1 else "resistance"
    entries = [z for z in price_map["zones"] if z["side"] == side
        and sign * (close - z["upper" if sign == 1 else "lower"]) > 0
        and any(p["method"] == "confirmed_five_bar_pivot" for p in z["evidence"])]
    if not entries:
        raise ValueError("US_PRICE_MAP_CONFIRMED_ENTRY_ZONE_MISSING")
    zone = min(entries, key=lambda z: abs(close - z["upper" if sign == 1 else "lower"]))
    entry = zone["upper" if sign == 1 else "lower"]
    stop = zone["lower" if sign == 1 else "upper"] - sign * atr * 0.25
    risk = sign * (entry - stop)
    if risk <= 0 or stop <= 0 or abs(close - entry) > atr * 3:
        raise ValueError("US_PRICE_MAP_ENTRY_TOO_DISTANT_OR_INVALID")
    targets = sorted({round(z["lower" if sign == 1 else "upper"], 6) for z in price_map["zones"]
        if z["side"] != side and sign * (z["lower" if sign == 1 else "upper"] - close) > 0}, reverse=sign == -1)
    if len(targets) < 2:
        raise ValueError("US_PRICE_MAP_TWO_TARGET_ZONES_MISSING")
    targets = targets[:2]
    if sign * (targets[0] - entry) / risk < 1.5:
        raise ValueError("US_PRICE_MAP_REWARD_RISK_BELOW_THRESHOLD")
    strategy = PaperStrategy(version="us.price_map.retest.v1", direction=sign, mode="aggressive",
        entry_rule="at_or_below" if sign == 1 else "at_or_above", entry_price=entry, stop_price=stop,
        targets=tuple(PaperTarget(price=p, fraction=0.5) for p in targets), shares=1,
        thesis="等待回測已確認支撐區" if sign == 1 else "等待反彈已確認壓力區",
        counter_evidence=("完成日線跌破／突破失效區即重新評估。", "公司事件、跳空、滑價及空方券源仍需人工核對。"),
        paper_eligibility="unknown", qualification_refs=(SOURCE,))
    return strategy, {"entry_zone": zone, "atr_stop_buffer": atr * 0.25,
        "entry": entry, "stop": stop, "targets": targets, "minimum_gross_reward_risk": 1.5}
