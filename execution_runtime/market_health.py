"""Fail-closed v1 connection view when the selected worker has no fresh receipt."""


def unavailable_snapshot(market, reason, pid, state, simulation):
    disabled = state in {"DISABLED", "STOPPED", "STOPPING", "OFFLINE"}
    actual = {"STARTING": "STARTING", "RECOVERING": "RECOVERING", "STOPPING": "STOPPING",
              "DISABLED": "OFFLINE", "STOPPED": "OFFLINE", "OFFLINE": "OFFLINE"}.get(state, "BLOCKED")
    # v1 requires a string date and integer generation. No worker session has
    # been verified by this receipt. Do not synthesize today's market date.
    connection = {"contract": "omi.execution.connection.v1", "market": market,
        "timezone": "America/New_York" if market == "US" else "Asia/Taipei",
        "desired": "OFFLINE" if disabled else "ONLINE", "actual": actual,
        "session_bound": False, "date_ready": False, "ready": False, "disconnect_observed": False,
        "disconnect_callback_registered": False, "session_generation": 0, "trade_date": "",
        "busy": None, "retry_attempt": 0, "retry_at": None, "last_error": reason, "last_broker_read": None,
        "foreground_admission": {"contract": "omi.execution.admission.v1", "state": "BLOCKED"}}
    return {"market": market, "pid": pid, "status": state, "broker_session": "UNVERIFIED",
            "source_matches": False, "loaded_source": None, "session_date_matches": False, "trade_date": "",
            "environment": "SIMULATION" if simulation else "PRODUCTION", "connection": connection}
