"""Shared structural zone eligibility for research and price map consumers."""
from app.market.tw_swing_screening import _number


def eligible_zones(payload):
    zones = payload.get("zones")
    return [{**z, "lower_bound": float(z["lower_bound"]), "upper_bound": float(z["upper_bound"])}
            for z in (zones if isinstance(zones, list) else []) if isinstance(z, dict)
            and z.get("scanner_eligible") is True and z.get("geometry_status") == "ready"
            and _number(z.get("lower_bound")) is not None and _number(z.get("upper_bound")) is not None
            and 0 < float(z["lower_bound"]) < float(z["upper_bound"])]


def structural_zones(payload, timeframe):
    levels = payload.get("levels")
    structural_ids = {level.get("evidence_id") for level in (levels if isinstance(levels, list) else [])
        if isinstance(level, dict) and level.get("timeframe") == timeframe
        and level.get("source_type") in {"support_resistance", "donchian", "swing_low", "swing_high"}
        and level.get("evidence_state") in {"observed", "derived", "finalized"}}
    return [z for z in eligible_zones(payload) if timeframe in z.get("timeframes", [])
            and structural_ids.intersection(z.get("evidence_ids", []))]
