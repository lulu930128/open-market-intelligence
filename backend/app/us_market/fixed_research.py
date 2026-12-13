"""Fixed-session research from completed US observations. All inputs are cache reads."""
from datetime import date, datetime, time

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select

from app.db.models import USCompanyProfile
from app.research.trade_proposal import content_hash
from app.us_market import observation_research as observation
from app.us_market.classification import read_us_classification
from app.us_market.corporate_action_history import analysis_prices, read_coverage
from app.us_market.corporate_events import fixed_session_events
from app.us_market.financials_service import fixed_session_facts
from app.us_market.history_platform import read_history
from app.us_market.price_map import build_price_map, entry_exit_strategy
from app.us_market.trading_calendar import US_MARKET_TIMEZONE


def _relative(db, symbol, basis, cutoff, daily):
    """Compare the exact same 20/40 close-to-close intervals on adjusted prices."""
    if not symbol:
        return {"status": "missing", "reason_codes": ["US_COMPARATOR_UNAVAILABLE"]}
    try:
        read = read_history(db, symbol=symbol, basis=basis, bars=41, cutoff=cutoff)
    except (LookupError, ValueError) as exc:
        return {"symbol": symbol, "status": "missing", "reason_codes": [str(exc)]}
    points = observation.daily_points(read)
    if (len(points) < 41 or not read.temporal_postcondition_satisfied or not read.coverage_postcondition_satisfied
            or any(b.finalization.value not in {"final", "corrected"} or b.price_basis != "raw"
                   for b in read.result.resolved.bars)):
        return {"symbol": symbol, "status": "partial", "reason_codes": ["US_COMPARATOR_HISTORY_INCOMPLETE"]}
    coverage = read_coverage(db, symbol=symbol, start=date.fromisoformat(points[0]["time"]), end=basis, cutoff=cutoff)
    adjusted, reasons = analysis_prices(points, coverage, basis=basis)
    if reasons or [p["time"] for p in adjusted[-41:]] != [p["time"] for p in daily[-41:]]:
        return {"symbol": symbol, "status": "partial", "reason_codes": reasons or ["US_COMPARISON_SESSIONS_DIFFER"]}
    windows = {}
    for n in (20, 40):
        stock = daily[-1]["close"] / daily[-1-n]["close"] - 1
        benchmark = adjusted[-1]["close"] / adjusted[-1-n]["close"] - 1
        windows[str(n)] = {"from": daily[-1-n]["time"], "to": str(basis), "stock_return": stock,
                           "comparator_return": benchmark, "excess_percentage_points": (stock - benchmark) * 100}
    return {"symbol": symbol, "status": "available", "windows": windows, "input_revision": content_hash(points),
            "source": points[-1]["source"], "action_checkpoint_id": coverage.get("checkpoint_id")}


def _peer_strength(db, symbol, basis, cutoff, context_at, daily):
    def profiles(symbols):
        return read_us_classification(db, now=context_at, member_symbols=symbols)["profiles"]
    profile = profiles([symbol]).get(symbol, {})
    sector = profile.get("sector")
    comparisons = []
    if sector:
        # Only compare profiles selected by the classification owner, in the same provider taxonomy.
        candidates = db.scalars(select(USCompanyProfile.symbol).where(
            USCompanyProfile.provider == profile["provider"], USCompanyProfile.sector == sector,
            USCompanyProfile.symbol != symbol, USCompanyProfile.fetched_at <= context_at)
            .distinct().order_by(USCompanyProfile.symbol).limit(12)).all()
        peers = profiles(candidates)
        ordered = sorted(peers.values(), key=lambda p: (p["industry"] != profile["industry"], p["symbol"]))
        for peer in ordered:
            if peer["provider"] == profile["provider"] and peer["sector"] == sector:
                comparisons.append(_relative(db, peer["symbol"], basis, cutoff, daily))
                if comparisons[-1]["status"] == "available":
                    break
    return {"classification": profile, "scope": "same_provider_sector_peer_sample",
            "status": "available" if any(r["status"] == "available" for r in comparisons) else "missing",
            "comparisons": comparisons, "effective_membership_date": "unknown"}


def report(db, symbol, basis, cutoff, assessment, roster_revision):
    evidence = assessment["evidence"]
    price_map = build_price_map(assessment)
    reasons = list(dict.fromkeys([*assessment["missing"], *price_map["reason_codes"]]))
    blocked = bool(reasons) or not assessment["decision_usable"]
    directions = {}
    for side in ("long", "short"):
        status, why, strategy = "NO_SETUP", [], None
        if blocked:
            status, why = "DATA_BLOCKED", reasons
        elif side not in assessment["qualified_directions"]:
            why = ["US_DIRECTION_SCORE_BELOW_THRESHOLD"]
        else:
            try:
                strategy, _ = entry_exit_strategy(price_map, direction=side)
                status = "SETUP"
            except ValueError as exc:
                why = [str(exc)]
        counter = (["日線收盤跌破已確認支撐，或週線轉弱。"] if side == "long"
                   else ["日線收盤突破已確認壓力，或週線轉強。"])
        directions[side] = {"status": status, "reason_codes": why, "signals": [] if not strategy else [
            {"label": strategy.thesis, "counter_evidence": list(strategy.counter_evidence)}],
            "reassessment": "完成日線更新後重新檢查方向分數、結構與風險報酬。",
            "counter_evidence": counter if not blocked else [],
            "strategy": strategy.model_dump(mode="json") if strategy else None}
    status = "DATA_BLOCKED" if blocked else "SETUP" if any(d["status"] == "SETUP" for d in directions.values()) else "NO_SETUP"
    # Repairs may learn about revised bars later. Never introduce later sessions, filings or events.
    context_at = min(cutoff, datetime.combine(basis, time.max, US_MARKET_TIMEZONE))
    daily = evidence["daily"]
    technical = {"score": assessment["signed_score"], "minimum_score": assessment["minimum_score"],
                 "factors": assessment["components"], "windows": {}}
    if not blocked:
        for n in (20, 40, 120):
            window = daily[-n:]
            technical["windows"][str(n)] = {"from": window[0]["time"], "to": window[-1]["time"],
                "high": max(b["high"] for b in window), "low": min(b["low"] for b in window),
                "close": window[-1]["close"], "change_over_n_sessions": window[-1]["close"] / daily[-n-1]["close"] - 1}
        weeks = evidence["weekly"]
        technical["completed_week_windows"] = {}
        for count in (4, 12, 26):
            window = weeks[-count:]
            if len(weeks) > count:
                technical["completed_week_windows"][str(count)] = {"from": window[0]["time"], "to": window[-1]["time"],
                    "high": max(b["high"] for b in window), "low": min(b["low"] for b in window),
                    "return": window[-1]["close"] / weeks[-count-1]["close"] - 1}
        technical["market_relative"] = _relative(db, "SPY", basis, cutoff, daily)
        technical["sector_peer_relative"] = _peer_strength(db, symbol, basis, cutoff, context_at, daily)
    coverage = evidence["corporate_action_coverage"]
    lineage = evidence["daily_lineage"]
    return {"market": "US", "stock_id": symbol, "basis": str(basis), "cutoff": cutoff.isoformat(),
        "status": status, "reason_codes": reasons, "directions": directions, "observations": [],
        "roster_revision": roster_revision, "policy_revision": assessment["settings_revision"],
        "input_revision": assessment["input_revision"], "price_basis": "adjustment_unavailable" if lineage["adjustment_reasons"] else assessment["price_basis"],
        "source_refs": sorted({p["source"] for p in evidence["raw_daily"]}),
        "context": {"technical_parameter_revision": assessment["technical_parameter_revision"],
            "context_cutoff": context_at.isoformat(), "knowledge_cutoff": cutoff.isoformat(),
            "action_checkpoint_id": coverage.get("checkpoint_id"), "action_raw_result_ids": coverage.get("raw_result_ids", []),
            "daily_lineage": lineage, "daily_count": len(daily), "complete_week_count": len(evidence["weekly"])},
        "timeframes": {frame: {"completed": {**point, "time": evidence[frame][-1]["time"]} if evidence[frame] else None,
                               "decision_usable": not blocked} for frame, point in evidence["latest_indicators"].items()},
        "technical": technical, "price_map": price_map,
        "fundamentals": fixed_session_facts(db, symbol=symbol, basis=basis, cutoff=context_at),
        "events": jsonable_encoder(fixed_session_events(db, symbol=symbol, basis=basis, cutoff=context_at)),
        "research_warnings": assessment["limitations"], "execution_ready": False}
