"""Selected-stock comparison only. Never publish, rank nominations or authorize orders."""
from datetime import date

from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.price_map_structure import structural_zones
from app.market.stock_price_map import build_tw_stock_price_map, read_tw_stock_price_map, taiwan_now
from app.market.stock_price_map_schemas import HorizonComparison, PRICE_MAP_VERSION
from app.market.tw_bar_service import analysis_basis_for_window, taiwan_bar_read_scope
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_vegas import read_tunnel_bars, vegas_series
from app.market.swing_opportunities import ladder, study


SCALES = (
    ("short", "daily", "3～10 個交易日"),
    ("swing", "weekly", "2 週～3 個月"),
    ("long", "monthly", "3～12 個月以上"),
)


def _limits(primary, item, frame):
    ref = item.get("reference") or {}
    reasons = []
    if (item.get("version") != PRICE_MAP_VERSION or item.get("stock_id") != primary["stock_id"]
            or item.get("structure_timeframe") != frame or not item.get("basis_revision")
            or str(ref.get("trade_date")) != str(primary["reference"]["trade_date"])
            or ref.get("price") != primary["reference"]["price"]
            or not (item.get("parameter_contract") or {}).get("parameter_revision")
            or item["parameter_contract"]["parameter_revision"] !=
                (primary.get("parameter_contract") or {}).get("parameter_revision")):
        reasons.append("BASIS_MISMATCH")
    if (item.get("status") != "ready" or item.get("decision_usable") is not True
            or item.get("structure_input_usable") is not True or ref.get("official_final") is not True
            or ref.get("finalization") != "completed_session" or ref.get("release_status") != "released"
            or ref.get("freshness_status") != "current"):
        reasons.append("STRUCTURE_NOT_CURRENT_OR_USABLE")
    return reasons


def compare_horizons(primary, maps, vegas=None):
    ref = primary["reference"]
    price = ref["price"]
    reasons = {f: _limits(primary, maps[f], f) for _, f, _ in SCALES}
    zones = {f: [] if reasons[f] else structural_zones(maps[f], f) for f in reasons}

    def select(frame, support):
        edge = "upper_bound" if support else "lower_bound"
        side = "downside" if support else "upside"
        candidates = []
        for zone in zones[frame]:
            distance = (price - zone[edge]) * (1 if support else -1)
            if zone["side"] != side or distance <= 0:
                continue
            overlaps = [other for other, peers in zones.items() if other != frame and any(
                peer["side"] == side and peer["lower_bound"] <= zone["upper_bound"]
                and peer["upper_bound"] >= zone["lower_bound"] for peer in peers)]
            # Prefer substantiated structures within this scale. Distance only breaks ties.
            rank = (-len(overlaps), -{"high": 2, "medium": 1}.get(zone["strength"], 0),
                    -zone["method_family_count"], distance, zone["zone_id"])
            candidates.append((rank, dict(zone, overlaps=overlaps, distance_pct=round(100 * distance / price, 3))))
        return ladder(candidates)

    rows = []
    for horizon, frame, window in SCALES:
        item = maps[frame]
        (support, supports), (resistance, resistances) = select(frame, True), select(frame, False)
        limits = list(reasons[frame])
        if not limits:
            if not support:
                limits.append("NO_STRUCTURAL_SUPPORT")
            if not resistance:
                limits.append("NO_STRUCTURAL_RESISTANCE")
        rows.append(dict(horizon=horizon, timeframe=frame, window=window, support=support,
                         resistance=resistance, supports=supports, resistances=resistances,
                         basis_revision=item.get("basis_revision"),
                         status="blocked" if reasons[frame] else "partial" if limits else "ready",
                         reasons=limits, warnings=item.get("warnings") or []))
    return HorizonComparison(reference_date=ref["trade_date"], reference_price=price, rows=rows,
        vegas_context=vegas, limitations=["WINDOW_IS_NOT_FORCED_EXIT", "ZONE_DISTANCE_IS_NOT_FILL_PROBABILITY",
        "STRUCTURES_ARE_NOT_ORDERS", "VEGAS_CONTEXT_ONLY", *([] if vegas else ["VEGAS_UNAVAILABLE"])]
    ).model_dump(mode="json")


def _completed_history(series, basis):
    by_day = {b.start_at.astimezone(TAIWAN_TZ).date(): (b, state)
              for b, state in zip(series.bars, series.bar_states)}
    days = set(series.expected_sessions) | {s.trade_date for s in series.day_states if s.market_open is None}
    points = []
    for day in sorted((d for d in days if d <= basis), reverse=True):
        if day not in by_day or not points and day != basis:
            break
        b, state = by_day[day]
        if (not state.technical_eligible or b.finalization.value not in ("final", "corrected")
                or (analysis_basis_for_window(series.analysis_basis, day) or {}).get("status") != "ready"
                or None in (b.low_price, b.high_price, b.close_price)):
            break
        points.append(dict(time=str(day), low=float(b.low_price), high=float(b.high_price), close=float(b.close_price)))
    return points[::-1]


def read_horizon_map(*, db, stock_id, timeframe="daily", candidate_close=None, now=None, as_of_date=None, wait=5,
                     include_comparison: bool = True):
    with exchange_calendar_read_scope(), taiwan_bar_read_scope():
        cutoff = taiwan_now(now)
        if as_of_date is None:
            primary = read_tw_stock_price_map(db=db, stock_id=stock_id, timeframe=timeframe,
                                              candidate_close=candidate_close, now=cutoff)
        else:
            primary = build_tw_stock_price_map(db=db, stock_id=stock_id, timeframe=timeframe,
                candidate_close=candidate_close, now=cutoff, as_of_date=as_of_date)
        # The single-frame terminal projects only the selected map. Keep the
        # same cutoff, snapshot checks, and evidence path as the full read.
        if not include_comparison:
            return primary
        ref = primary.get("reference") or {}
        # Simulations and historical reads must never mix in current evidence.
        if (candidate_close is not None or as_of_date is not None or timeframe == "today"
                or not ref.get("trade_date") or not ref.get("price") or ref["price"] <= 0):
            return primary
        maps = {timeframe: primary}
        for _, frame, _ in SCALES:
            if frame not in maps:
                try:
                    maps[frame] = read_tw_stock_price_map(db=db, stock_id=stock_id, timeframe=frame, now=cutoff)
                except ValueError as exc:
                    maps[frame] = {"warnings": [f"PERIOD_INPUT_INVALID:{type(exc).__name__}"]}
        basis = date.fromisoformat(str(ref["trade_date"]))
        vegas = None
        bars = []
        if not _limits(primary, maps["daily"], "daily"):
            try:
                history = read_tunnel_bars(db, stock_id, basis=basis, cutoff=cutoff)
                bars = _completed_history(history, basis)
                series = vegas_series(history, basis)
            except ValueError:
                series = None
            if series and series.points and series.points[-1].day == basis:
                vegas = series.points[-1].model_dump(mode="json")
        comparison = compare_horizons(primary, maps, vegas)
        if bars and bars[-1]["close"] == ref["price"]:
            comparison["opportunity"] = study(bars, comparison["rows"], wait=wait)
        else:
            comparison["limitations"].append("HISTORY_BASIS_UNAVAILABLE")
        return {**primary, "horizon_comparison": comparison}
