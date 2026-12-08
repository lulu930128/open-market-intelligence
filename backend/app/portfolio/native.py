"""Inventory-only calls to the already connected Native owner."""

from app.research.candidate_control import ControlUnavailable, request_control


def _unavailable(reason: str, source: dict | None = None) -> dict:
    source = source or {}
    reasons = source.get("reason_codes")
    return {
        **{key: source[key] for key in (
            "account_ref", "startup_id", "session_generation",
            "session_connected", "session_current", "trade_date", "acquisition_started_at",
        ) if key in source},
        # A disconnected receipt is useful for correlation only. Do not expose
        # its snapshot_id or received_at as a new inventory observation.
        "acquisition_id": source.get("acquisition_id") or source.get("snapshot_id"),
        "status": "unavailable", "complete": False, "reason_code": reason,
        "reason_codes": [reason, *(reasons if isinstance(reasons, list) else [])],
        "positions": [], "ticks": [],
    }


def read_native_snapshot(*, refresh: bool = False) -> dict:
    if type(refresh) is not bool:
        raise ValueError("refresh must be boolean")
    try:
        result = request_control({
            "operation": "inventory-refresh" if refresh else "inventory-snapshot"
        })
    except ControlUnavailable as exc:
        if refresh and str(exc) == "EXECUTOR_RESPONSE_UNKNOWN":
            return _unavailable("NATIVE_INVENTORY_REFRESH_OUTCOME_UNKNOWN")
        return _unavailable("NATIVE_INVENTORY_CONTROL_UNAVAILABLE")
    if not isinstance(result, dict) or result.get("contract_version") != "omi.native.inventory.v1":
        return _unavailable("NATIVE_INVENTORY_INVALID_RESPONSE")
    if result.get("environment") != "PRODUCTION":
        return _unavailable("NATIVE_INVENTORY_PRODUCTION_REQUIRED")
    if result.get("session_connected") is not True:
        return _unavailable("NATIVE_INVENTORY_DISCONNECTED", result)
    if not result.get("snapshot_id"):
        return _unavailable("NATIVE_INVENTORY_SNAPSHOT_MISSING", result)
    if result.get("session_current") is not True:
        return _unavailable("NATIVE_INVENTORY_SESSION_NOT_CURRENT", result)
    return result
