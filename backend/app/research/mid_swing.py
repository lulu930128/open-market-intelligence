"""TW mid-horizon research policy over published owner snapshots, never acquisition.

Daily F01 supplies timing/quality. Weekly Price Map technical score supplies the
primary direction; its actual zones supply structure. No indicators or maps are
calculated here. The existing Journal is the only persistence boundary.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from math import isfinite
from app.market.taiwan_price_rules import normalize_taiwan_stock_price
from app.market.tw_swing_screening import SwingPriceMapEvidence, SwingReason, SwingRiskBudget, _number


STRATEGY_VERSION = "tw.nomination.mid_swing.v1"


def _signed_score(value):
    """TechnicalReport score is signed; negative finite integers are evidence."""
    if isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return score if isfinite(score) and score.is_integer() else None


def _mapping(value):
    return value if isinstance(value, dict) else {}


MidSwingRisk = SwingRiskBudget


def read_period_maps(db, request, inputs) -> dict:
    """Read published weekly/monthly research evidence for the requested instruments and cutoff."""
    from app.market.price_map_snapshot_repository import (
        read_input_revisions, read_price_map_external_revision, read_price_map_snapshots,
        published_snapshot_matches, snapshot_storage_available,
    )

    ids = [item.stock_id for item in inputs]
    if not ids or not snapshot_storage_available(db):
        return {}
    generations = read_input_revisions(db, ids)
    external = read_price_map_external_revision()
    result = {stock_id: {} for stock_id in ids}
    by_id = {item.stock_id: item for item in inputs}
    for timeframe in ("weekly", "monthly"):
        for stock_id, row in read_price_map_snapshots(db, ids, timeframe).items():
            try:
                payload = json.loads(row.payload_json or "{}")
            except (ValueError, TypeError):
                payload = {}
            technical = by_id[stock_id].technical
            matched = technical is not None and published_snapshot_matches(db, row,
                payload=payload if isinstance(payload, dict) else {},
                input_revision=generations.get(stock_id, 0),
                parameter_revision=technical.parameter_contract.get("parameter_revision"),
                corporate_revision=external, basis_date=request.as_of_trade_date, cutoff=request.requested_at)
            published = row.published_at
            if published is not None and published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            result[stock_id][timeframe] = SwingPriceMapEvidence(
                status=row.status if row.status in {"ready", "empty", "partial", "missing", "failed", "building"} else "missing",
                published_at=published, payload=payload if isinstance(payload, dict) else {},
                snapshot_header={"stock_id": row.stock_id, "timeframe": row.timeframe,
                    "input_revision": row.input_revision, "parameter_revision": row.parameter_revision,
                    "corporate_revision": row.corporate_revision, "methodology_version": row.methodology_version,
                    "basis_date": row.basis_date.isoformat() if row.basis_date else None},
                reason_codes=() if matched else (SwingReason.SNAPSHOT_REVISION_STALE,))
    return result


def map_limitations(item, evidence, timeframe, basis_date, cutoff) -> list[str]:
    prefix = timeframe.upper() + "_"
    if evidence is None:
        return [prefix + "SNAPSHOT_MISSING"]
    payload = evidence.payload
    reasons = [prefix + code.value for code in evidence.reason_codes]
    if (evidence.status != "ready" or payload.get("status") != "ready"
            or payload.get("decision_usable") is not True or payload.get("structure_input_usable") is not True):
        reasons.append(prefix + "SNAPSHOT_NOT_USABLE")
    ref = _mapping(payload.get("reference"))
    if (payload.get("version") != "tw.stock.price_map.v4" or payload.get("stock_id") != item.stock_id
            or payload.get("structure_timeframe") != timeframe or not payload.get("basis_revision")
            or str(ref.get("trade_date")) != basis_date.isoformat()
            or ref.get("finalization") != "completed_session"
            or ref.get("official_final") is not True or ref.get("release_status") != "released"
            or _mapping(payload.get("parameter_contract")).get("parameter_revision")
                != item.technical.parameter_contract.get("parameter_revision")):
        reasons.append(prefix + "SNAPSHOT_BASIS_MISMATCH")
    levels = payload.get("levels")
    if not any(isinstance(level, dict) and level.get("timeframe") == timeframe
               and level.get("confirmation") == f"completed_{timeframe}_indicator"
               for level in (levels if isinstance(levels, list) else [])):
        reasons.append(prefix + "COMPLETED_PERIOD_PROVENANCE_MISSING")
    generated = payload.get("generated_at")
    try:
        generated = datetime.fromisoformat(str(generated).replace("Z", "+00:00"))
        if generated.tzinfo is None:
            raise ValueError
        if evidence.knowledge_cutoff is not None:
            if (evidence.knowledge_cutoff != cutoff or evidence.computed_at != generated
                    or generated < cutoff or evidence.published_at is not None):
                reasons.append(prefix + "SOURCE_IDENTITY_MISMATCH")
        elif evidence.published_at is None:
            raise ValueError
        elif max(generated, evidence.published_at) > cutoff:
            reasons.append(prefix + "SOURCE_AFTER_CUTOFF")
    except (TypeError, ValueError):
        reasons.append(prefix + "SOURCE_TIME_UNKNOWN")
    corporate = _mapping(payload.get("corporate_action"))
    if corporate.get("coverage_status") != "complete" or (
        corporate.get("affected_dates") and corporate.get("adjustment_applied") is not True
    ):
        reasons.append(prefix + "CORPORATE_ACTION_NOT_USABLE")
    return list(dict.fromkeys(reasons))


def _zones(payload):
    zones = payload.get("zones")
    return [{**z, "lower_bound": float(z["lower_bound"]), "upper_bound": float(z["upper_bound"])}
            for z in (zones if isinstance(zones, list) else []) if isinstance(z, dict)
            and z.get("scanner_eligible") is True and z.get("geometry_status") == "ready"
            and _number(z.get("lower_bound")) is not None and _number(z.get("upper_bound")) is not None
            and 0 < float(z["lower_bound"]) < float(z["upper_bound"])]


def _structural_zones(payload, timeframe):
    levels = payload.get("levels")
    structural_ids = {level.get("evidence_id") for level in (levels if isinstance(levels, list) else [])
        if isinstance(level, dict) and level.get("timeframe") == timeframe
        and level.get("source_type") in {"support_resistance", "donchian", "swing_low", "swing_high"}
        and level.get("evidence_state") in {"observed", "derived", "finalized"}}
    return [z for z in _zones(payload) if timeframe in z.get("timeframes", [])
            and structural_ids.intersection(z.get("evidence_ids", []))]


def build_setup(item, direction, maps, risk: MidSwingRisk, basis_date, cutoff) -> dict:
    weekly, monthly = maps.get("weekly"), maps.get("monthly")
    reasons = map_limitations(item, weekly, "weekly", basis_date, cutoff)
    if reasons:
        raise ValueError("|".join(reasons))
    sign = 1 if direction == "long" else -1
    score = _signed_score(_mapping(weekly.payload.get("technical")).get("score"))
    if score is None or sign * score < 3:
        raise ValueError("WEEKLY_DIRECTION_NOT_CONFIRMED")
    monthly_limits = map_limitations(item, monthly, "monthly", basis_date, cutoff)
    close = float(item.bars.bars[-1].close_price)
    entry_key, stop_key, target_key = (("upper_bound", "lower_bound", "lower_bound") if sign == 1
                                     else ("lower_bound", "upper_bound", "upper_bound"))
    daily = [z for z in _zones(item.price_map.payload) if sign * (close - z[entry_key]) > 0]
    daily.sort(key=lambda z: sign * (close - z[entry_key]))
    if not daily:
        raise ValueError("CANONICAL_DAILY_ENTRY_MISSING")
    entry_zone = daily[0]
    entry = normalize_taiwan_stock_price(entry_zone[entry_key], direction="down" if sign == 1 else "up")
    if sign == -1 and max(entry, close) >= 200:
        raise ValueError("SHORT_PRICE_CAP")
    structural = [z for z in _structural_zones(weekly.payload, "weekly") if sign * (entry - z[stop_key]) > 0
                  and z.get("side") == ("downside" if sign == 1 else "upside")]
    structural.sort(key=lambda z: sign * (entry - z[stop_key]))
    if not structural:
        raise ValueError("WEEKLY_STRUCTURAL_STOP_MISSING")
    weekly_zone = structural[0]
    stop_zones = [("daily", entry_zone), ("weekly", weekly_zone)]
    if not monthly_limits:
        # Monthly confluence may widen the same structure, never substitute for weekly.
        stop_zones.extend(("monthly", z) for z in _structural_zones(monthly.payload, "monthly")
            if z["lower_bound"] <= weekly_zone["upper_bound"] and z["upper_bound"] >= weekly_zone["lower_bound"]
            and sign * (entry - z[stop_key]) > 0)
    atr = _number((item.technical.points[-1].get("atr") or {}).get("atr14"))
    if atr is None or atr <= 0 or item.technical.parameter_contract.get("atr_period") != 14:
        raise ValueError("COMPLETED_DAILY_ATR14_MISSING")
    edge = min(Decimal(str(z[stop_key])) * sign for _, z in stop_zones) * sign
    buffer = Decimal(str(atr)) * risk.atr_multiple
    raw_stop = edge - sign * buffer
    if raw_stop <= 0:
        raise ValueError("STRUCTURAL_STOP_NOT_POSITIVE")
    stop = normalize_taiwan_stock_price(raw_stop, direction="down" if sign == 1 else "up")
    candidates = [("weekly", z) for z in _zones(weekly.payload)]
    if not monthly_limits:
        candidates.extend(("monthly", z) for z in _zones(monthly.payload))
    reference = max(entry, close) if sign == 1 else min(entry, close)
    candidates = [(frame, z) for frame, z in candidates if sign * (z[target_key] - reference) > 0]
    candidates.sort(key=lambda pair: (sign * (pair[1][target_key] - entry), pair[0], pair[1].get("zone_id", "")))
    targets = []
    for frame, zone in candidates:
        price = normalize_taiwan_stock_price(zone[target_key], direction="down" if sign == 1 else "up")
        if sign * (price - entry) <= 0 or (targets and sign * (price - targets[-1][0]) <= 0):
            continue
        if targets and not (zone["lower_bound"] > targets[-1][2]["upper_bound"] if sign == 1
                            else zone["upper_bound"] < targets[-1][2]["lower_bound"]):
            continue
        targets.append((price, frame, zone))
        if len(targets) == 2:
            break
    if len(targets) < 2:
        raise ValueError("TWO_DISTINCT_HIGHER_TIMEFRAME_TARGETS_MISSING")
    distance = abs(Decimal(str(entry)) - Decimal(str(stop)))
    units = int(risk.risk_budget_twd // (distance * risk.lot_size))
    if risk.max_notional_twd is not None:
        units = min(units, int(risk.max_notional_twd // (Decimal(str(entry)) * risk.lot_size)))
    shares = units * risk.lot_size
    if shares < 2:
        raise ValueError("RISK_BUDGET_BELOW_TWO_EXIT_SHARES")
    exit_shares = [shares // 2, shares - shares // 2]
    return {"prices": [entry, stop, *(t[0] for t in targets)], "shares": shares,
        "selected_zones": [entry_zone, *(t[2] for t in targets)],
        "stop_zones": [{"timeframe": frame, "zone": zone} for frame, zone in stop_zones],
        "target_timeframes": [t[1] for t in targets], "weekly_direction_score": score,
        "atr": {"source": "TaiwanTechnicalService.atr.atr14", "value": atr,
                "analysis_basis": item.technical.input_quality.get("analysis_basis"),
                "technical_revision": item.technical.technical_revision, "bar_series_revision": item.technical.bar_series_revision,
                "trade_date": basis_date.isoformat(), "multiple": str(risk.atr_multiple), "buffer": str(buffer)},
        "risk": {**risk.model_dump(mode="json"), "gross_stop_risk_twd": str(distance * shares),
                 "budget_basis": "gross_structural_stop_distance", "exit_shares": exit_shares,
                 "exit_lots": ["Common" if q % 1000 == 0 else "Odd" for q in exit_shares],
                 "limitations": ["Costs, slippage and gap losses are not capped by the gross risk budget."]},
        "price_maps": {"weekly": weekly.model_dump(mode="json"),
                       "monthly": monthly.model_dump(mode="json") if not monthly_limits else None},
        "limitations": monthly_limits, "decision_usable": True, "research_only": True,
        "promotion_supported": False}
