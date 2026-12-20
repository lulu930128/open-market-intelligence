"""US completed bars only, with the same adjustment and pivot owners as watchlist research."""
from calendar import monthrange
from datetime import date

from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.price_map_horizons import SCALES
from app.market.swing_opportunities import ladder, study
from app.market.tw_vegas import tunnel_points
from app.us_market.observation_research import evaluate_observation
from app.us_market.ohlc_continuity import us_trading_dates_between
from app.us_market.price_map import confirmed_pivots
from app.us_market.trading_calendar import expected_us_daily_price_date


def completed_months(points, basis):
    groups = {}
    for bar in points:
        groups.setdefault(date.fromisoformat(bar["time"]).replace(day=1), []).append(bar)
    output = []
    for first, rows in sorted(groups.items()):
        dates = us_trading_dates_between(first, first.replace(day=monthrange(first.year, first.month)[1]))
        if dates and dates[-1] <= basis and [str(d) for d in dates] == [r["time"] for r in rows]:
            output.append(dict(time=str(dates[-1]), close=rows[-1]["close"],
                               low=min(r["low"] for r in rows), high=max(r["high"] for r in rows)))
    return output


def comparison(evidence, basis, revision, wait):
    daily = evidence["daily"]
    close = daily[-1]["close"]
    spread = max(close * .002, sum(b["high"] - b["low"] for b in daily[-14:]) / 14 * .15)
    periods = dict(daily=daily, weekly=evidence["weekly"], monthly=completed_months(daily, basis))
    pivots = {frame: confirmed_pivots(points, frame) for frame, points in periods.items()}

    def zone(frame, side):
        sign = 1 if side == "support" else -1
        levels = [p for p in pivots[frame] if p["side"] == side and
                  sign * (close-p["price"]) > spread and p["price"] > spread]
        options = []
        for p in levels:
            peers = {f: [q for q in values if q["side"] == side and abs(q["price"]-p["price"]) <= spread]
                     for f, values in pivots.items()}
            overlaps = [f for f in peers if f != frame and peers[f]]
            distance = abs(close-p["price"])-spread
            options.append(((-len(overlaps), -len(peers[frame]), distance, p["date"]), dict(
                zone_id=f"{frame}-{side}-{p['date']}", lower_bound=round(p["price"]-spread, 6),
                upper_bound=round(p["price"]+spread, 6), distance_pct=round(100*distance/close, 3),
                overlaps=overlaps, evidence_ids=[q["date"] for q in peers[frame]],
                strength="high" if overlaps or len(peers[frame]) > 1 else "medium")))
        return ladder(options)

    rows = []
    for horizon, frame, window in SCALES:
        (s, supports), (r, resistances) = zone(frame, "support"), zone(frame, "resistance")
        reasons = [f"NO_STRUCTURAL_{name}" for name, value in (("SUPPORT", s), ("RESISTANCE", r)) if not value]
        rows.append(dict(horizon=horizon, timeframe=frame, window=window, basis_revision=revision,
                         completed_bars=len(periods[frame]), support=s, resistance=r, warnings=[],
                         supports=supports, resistances=resistances,
                         reasons=reasons, status="blocked" if len(periods[frame]) < 5 else "partial" if reasons else "ready"))
    tunnel = tunnel_points([date.fromisoformat(b["time"]) for b in daily], [b["close"] for b in daily],
                           [b["low"] for b in daily], [])
    return dict(version="us.structure.horizons.v1", reference_date=str(basis), reference_price=close,
                default_horizon="swing", research_only=True, rows=rows,
                vegas_context=tunnel[-1].model_dump(mode="json") if tunnel else None,
                opportunity=study(daily, rows, wait=wait),
                limitations=["VEGAS_CONTEXT_ONLY", "ZONE_DISTANCE_IS_NOT_FILL_PROBABILITY",
                             "COMPLETED_PERIODS_ONLY", "WINDOW_IS_NOT_FORCED_EXIT"])


@exchange_calendar_read_scope()
def read_map(db, symbol, cutoff, *, wait=5, requested=None, parameters=None):
    basis = expected_us_daily_price_date(now=cutoff)
    result = dict(version="us.structure.price_map.v1", market="US", stock_id=symbol, status="partial",
                  decision_usable=False, generated_at=cutoff.isoformat(), reference={"trade_date": str(basis)},
                  missing=[], warnings=[], source_refs=[{"type":"derived", "name":"app.us_market.structure_map"}])
    if requested and requested != basis or parameters:
        return {**result, "missing": ["US_CURRENT_MULTI_SCALE_ONLY"]}
    a = evaluate_observation(db, symbol=symbol, basis=basis, cutoff=cutoff)
    daily = a["evidence"]["daily"]
    if not a["decision_usable"] or not daily or daily[-1]["time"] != str(basis):
        return {**result, "missing": a["missing"] or ["US_REFERENCE_MISMATCH"]}
    data = comparison(a["evidence"], basis, a["input_revision"], wait)
    result["reference"].update(price=data["reference_price"], freshness_status="current")
    return {**result, "status": "ready" if all(r["status"] == "ready" for r in data["rows"]) else "partial",
            "basis_revision": a["input_revision"], "horizon_comparison": data,
            "limitations": a["limitations"] + ["RESEARCH_ONLY"]}
