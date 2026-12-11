"""Offline compatibility and response-loss checks on the public projection."""
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
import time

import pytest

from execution_runtime.market_processes import MarketGateway, MarketProcess
from execution_runtime.market_health import unavailable_snapshot


def gateway(tmp_path, enabled=True):
    stop = Event()
    workers = {}
    for market, pid in [("TW", 100), ("US", 200)][:2 if enabled else 1]:
        w = MarketProcess(market, tmp_path, "unused", not enabled, (), "pin", None, stop, None)
        w.current = SimpleNamespace(pid=pid, is_alive=lambda: True)
        w.seen = time.monotonic()
        w.identity, w.phase = market + "-generation", "RUNNING"
        h = unavailable_snapshot(market, None, pid, "STARTING", not enabled)
        h.update(source_matches=True, loaded_source="pin", broker_session="CONNECTED")
        h["connection"].update(actual="ONLINE", ready=True, date_ready=True, us={"ready": market == "US"})
        w.health = h
        workers[market] = w
    return MarketGateway(workers, tmp_path, not enabled, "pin", stop)


@pytest.mark.parametrize("lost,other", [("TW", "US"), ("US", "TW")])
def test_stale_peer_does_not_hide_live_market(tmp_path, lost, other):
    g = gateway(tmp_path)
    g.markets[lost].seen -= 60
    with patch("execution_runtime.market_processes.source_identity", return_value="pin"):
        result = g.dispatch({"operation": "status"})["result"]
        bad, good = result["markets"][lost], result["markets"][other]
        assert bad["connection"]["contract"] == "omi.execution.connection.v1"
        assert bad["connection"]["last_error"] == "MARKET_HEARTBEAT_STALE"
        assert bad["connection"]["foreground_admission"]["state"] == "BLOCKED"
        assert not bad["source_matches"] and good["source_matches"] and good["connection"]["ready"]
        assert result["connection"]["us"]["ready"] == (other == "US")
        assert result["connection"]["ready"] == (other == "TW")
        assert g.dispatch({"operation": "status", "market": other})["result"]["pid"] == good["pid"]


def test_disabled_and_lost_response_are_distinct(tmp_path):
    g = gateway(tmp_path, enabled=False)
    result = g.dispatch({"operation": "status"})["result"]
    assert result["markets"]["US"]["status"] == "DISABLED"
    assert result["connection"]["us"]["reason"] == "US_DISABLED"
    assert not result["connection"]["us"]["account_bound"]
    with patch("execution_runtime.market_processes.exchange", side_effect=BrokenPipeError) as sent:
        result = g.markets["TW"].call({"operation": "command"})
        assert result["error_type"] == "ConnectionError"
        assert result["code"] == "MARKET_RESPONSE_UNKNOWN_DO_NOT_RESEND"
        sent.assert_called_once()
