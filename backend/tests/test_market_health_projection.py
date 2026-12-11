"""A worker without a fresh receipt cannot authorize a submission on any market."""
import pytest

from execution_runtime.market_health import unavailable_snapshot


@pytest.mark.parametrize("phase,actual", [("STARTING", "STARTING"), ("RECOVERING", "RECOVERING"),
    ("UNVERIFIED", "BLOCKED"), ("BLOCKED", "BLOCKED"), ("STOPPING", "STOPPING"),
    ("STOPPED", "OFFLINE"), ("DISABLED", "OFFLINE")])
@pytest.mark.parametrize("market,timezone", [("TW", "Asia/Taipei"), ("US", "America/New_York")])
def test_market_status_without_worker_receipt(market, timezone, phase, actual):
    value = unavailable_snapshot(market, "FIXTURE_REASON", None, phase, True)
    conn = value["connection"]
    assert not value["source_matches"] and not value["session_date_matches"]
    assert value["broker_session"] == "UNVERIFIED" and value["pid"] is None
    assert (conn["market"], conn["timezone"], conn["actual"]) == (market, timezone, actual)
    assert not conn["session_bound"] and not conn["date_ready"] and not conn["ready"]
    assert conn["trade_date"] == "" and conn["session_generation"] == 0
    assert conn["last_error"] == "FIXTURE_REASON" and conn["foreground_admission"]["state"] == "BLOCKED"
