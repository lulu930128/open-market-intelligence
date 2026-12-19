"""Independent long-side research filter over the current TW rotation."""
from app.market.tw_vegas import VegasPoint


def project_screen(state, basis, signal):
    if state.get("basis_trade_date") != str(basis) or state.get("version") != "tw.observation.rotation.v1":
        state = {}
    universe = state.get("universe_stock_ids", [])
    records = state.get("deferred", {})
    rows = []
    checked = ready = weighted = 0
    for symbol in universe:
        item = records.get(symbol, {})
        assessment = item.get("observation_assessment") or {}
        vegas = assessment.get("vegas")
        if (not vegas or item.get("source_change_pending") or assessment.get("stock_id") != symbol
                or assessment.get("basis_date") != str(basis)
                or "INPUT_REVISION_CHANGED_DURING_SCORE" in assessment.get("missing", [])):
            continue
        checked += 1
        if vegas["sessions"] < 170 or not vegas["latest"]:
            continue
        point = VegasPoint.model_validate(vegas["latest"])
        if point.day != basis:
            continue
        ready += 1
        weighted += int(point.weight is not None)
        if point.signal == signal:
            rows.append({"symbol": symbol, "name": assessment.get("stock_name"), **point.model_dump()})
    # Missing long history is unranked and shares neutral priority only.
    rows.sort(key=lambda row: (-(row["weight"] or 0), row["symbol"]))
    return {"basis": basis, "universe": len(universe), "checked": checked,
            "ready": ready, "weighted": weighted, "items": rows}
