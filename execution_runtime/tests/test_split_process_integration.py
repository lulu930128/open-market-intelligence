"""Exercise authenticated Windows pipes, production workers and their real kernel containment."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes as W
import json
import multiprocessing as mp
import os
import time
from uuid import uuid4

import pytest

from execution_runtime.ipc import exchange
from execution_runtime.storage import OwnerLease
from .fake_sdk import DAY, NOW
from .fake_us_sdk import SYMBOL
from .market_process_fixture import fixture_gateway
from .test_priority_stop import market

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Native deployment uses Windows named pipes and jobs")


def until(read, condition=bool, timeout=16):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            last = read()
        except (FileNotFoundError, EOFError):
            time.sleep(.04)
            continue
        if condition(last):
            return last
        time.sleep(.04)
    pytest.fail(f"fixture condition timed out, last={last!r}")


def events(state, name):
    try:
        return [json.loads(v) for v in (state / (name + ".jsonl")).read_text().splitlines() if v]
    except FileNotFoundError:
        return []


@contextmanager
def running(state):
    address = r"\\.\pipe\omi-test-split-" + uuid4().hex
    (state / "fixture-only").touch()
    proc = mp.get_context("spawn").Process(target=fixture_gateway, args=(state, address))
    proc.start()
    def wire(operation, **kwargs):
        return exchange(address, {"operation": operation, **kwargs}, expected_pid=proc.pid, timeout=4)
    def ok(op, **kwargs):
        value = wire(op, **kwargs)
        assert value["ok"], value
        return value["result"]
    try:
        until(lambda: ok("status"))
        yield proc, wire, ok
    finally:
        for phase in ("attach", "compose"):
            (state / ("hold-" + phase)).unlink(missing_ok=True)
        for m in ("TW", "US"):
            (state / ("hold-" + m)).unlink(missing_ok=True)
        if proc.is_alive():
            try:
                ok("stop")
            except (AssertionError, OSError, TimeoutError):
                pass
            proc.join(8)
        if proc.is_alive():
            proc.terminate()  # Owned fixture process HANDLE only; job closes on gateway death.
        proc.join(5)
        assert not proc.is_alive()
        proc.close()


@pytest.mark.parametrize("phase", ["attach", "compose"])
def test_stop_during_start_does_not_login(tmp_path, phase):
    hold = tmp_path / ("hold-" + phase)
    hold.touch()
    with running(tmp_path) as (gateway, wire, ok):
        until((tmp_path / ("attached" if phase == "attach" else "composing-US")).exists)
        assert ok("stop")["status"] == "STOPPING"
        hold.unlink()
        gateway.join(8)
        assert gateway.exitcode == 0
        assert not events(tmp_path, "TW") and not events(tmp_path, "US")
        if phase == "attach":
            assert not list(tmp_path.glob("composing-*"))


def test_failed_logout_retires_exact_process_without_retry_or_clean_receipt(tmp_path):
    (tmp_path / "fail-logout").touch()
    with running(tmp_path) as (gateway, wire, ok):
        for market_name in ("TW", "US"):
            until(lambda: ok("status", market=market_name), lambda v: v["connection"]["ready"])
        original = ok("status", market="US")
        ok("stop")
        gateway.join(8)
        assert gateway.exitcode == 0
        value = json.loads((tmp_path / ("startup-" + "a"*32 + ".json")).read_text())
        assert value["status"] == "BLOCKED" and value["code"] == "MARKET_SHUTDOWN_UNVERIFIED"
        assert value["owner_released"] and not value["logout_verified"]
        us = value["markets"]["US"]
        assert us["pid"] == original["pid"] and us["process_generation"] == original["process_generation"]
        assert us["error"] == "KGI_SESSION_CLOSE_UNVERIFIED" and not value["markets"]["TW"]["error"]
        assert (tmp_path / "stale-stop-snapshot").exists()
        assert [v["event"] for v in events(tmp_path, "US")].count("logout") == 1
        assert [v["event"] for v in events(tmp_path, "US")].count("login") == 1
        for name in ("native-session", "native-us-session", "production.us.sqlite"):
            lease = OwnerLease(tmp_path / name)
            lease.acquire()
            lease.release()


def child_handle(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
    kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)
    assert handle, ctypes.get_last_error()
    return kernel, handle


def test_tw_held_plan_stops_once_while_us_account_bind_is_stalled_and_each_child_recovers(tmp_path):
    (tmp_path / "hold-US").touch()
    with running(tmp_path) as (gateway, wire, ok):
        us = until(lambda: events(tmp_path, "US"), lambda rows: any(r["event"] == "bind" for r in rows))
        tw = until(lambda: ok("status", market="TW"), lambda v: v["connection"]["ready"])
        assert len({us[0]["pid"], gateway.pid, tw["pid"]}) == 3
        assert tw["source_matches"] and tw["gateway_pid"] == gateway.pid
        assert not ok("status", market="US")["connection"]["ready"]
        def cmd(*args):
            return ok("command", market="TW", request={"id": "fixture", "argv": list(args)})["result"]
        view = cmd("trade-status")
        pos = next(p for p in view["positions"] if p["symbol"] == "2345")
        spec = dict(plan_id="fixture-plan", account_ref=view["account_ref"], symbol="2345", venue="TWSE",
                    position_type="cash", position_id=pos["position_id"], lot="Odd", quantity=23,
                    valid_from=DAY, entry_limit=None, stop_loss="1655", targets=[])
        draft = cmd("trade-change", spec["plan_id"], "create", "--value", json.dumps(spec))
        armed = cmd("trade-change", spec["plan_id"], "arm", "--value", json.dumps(dict(
            request_id="fixture-consent", expected_revision=draft["revision"], expected_digest=draft["digest"])))
        cmd("trade-market", spec["plan_id"], "--evidence-json", json.dumps(market(NOW, symbol="2345",
            limits={"lower": "1520", "upper": "1850"}, market_order_allowed=False, targets={})))
        (tmp_path / "breach").touch()
        plan = until(lambda: cmd("trade-status", spec["plan_id"]),
                     lambda p: len(p["orders"]) == 1 and p["orders"][0]["state"] == "ACCEPTED")
        assert (plan["digest"], plan["revision"]) == (armed["digest"], armed["revision"])
        assert plan["stop_triggered"] and plan["trigger"]["quote_lot"] == "Common"
        calls = [r for r in events(tmp_path, "TW") if r["event"] == "create"]
        assert len(calls) == 1
        assert {k: calls[0][k] for k in ("pid", "symbol", "action", "qty", "odd_lot", "price", "time_in_force")
                } == dict(pid=tw["pid"], symbol="2345", action="Sell", qty=23, odd_lot="Odd",
                          price=1520, time_in_force="ROD")
        assert not ok("status", market="US")["connection"]["ready"]
        (tmp_path / "hold-US").unlink()
        healthy = until(lambda: ok("status", market="US"), lambda v: v["connection"]["ready"])
        # A blocked US foreground call must not serialize the public pipe.
        # After the first STOP, a different held position still gets subscribed.
        with ThreadPoolExecutor(max_workers=1) as pool:
            hold = tmp_path / "hold-read"
            hold.touch()
            pending = pool.submit(ok, "query", market="US")
            try:
                until((tmp_path / "reading").exists)
                assert ok("query", market="TW")["order_effects"] == "NOT_REQUESTED"
                other = next(p for p in view["positions"] if p["symbol"] == "2330")
                fresh = dict(spec, symbol="2330", plan_id="next-plan", position_id=other["position_id"])
                new = cmd("trade-change", "next-plan", "create", "--value", json.dumps(fresh))
                cmd("trade-change", "next-plan", "arm", "--value", json.dumps(dict(
                    request_id="next-consent", expected_revision=new["revision"], expected_digest=new["digest"])))
                until(lambda: any(r["event"] == "subscribe" and r["symbol"] == "2330" and not r["odd_lot"]
                                  for r in events(tmp_path, "TW")))
                assert not pending.done()
            finally:
                hold.unlink()
            assert pending.result()["order_effects"] == "NOT_REQUESTED"
        # Crash via the fake child's own code; never signal an arbitrary PID.
        for owner, other, old in (("US", "TW", healthy), ("TW", "US", tw)):
            other_before = ok("status", market=other)
            (tmp_path / f"crash-{owner}-{old['pid']}").touch()
            newer = until(lambda: ok("status", market=owner),
                lambda v: v["pid"] != old["pid"] and v["connection"]["ready"])
            assert newer["process_generation"] != old["process_generation"]
            assert ok("status", market=other)["process_generation"] == other_before["process_generation"]
            assert wire("readback", market=owner, expected_market_pid=old["pid"])["code"] == "CONTROL_MARKET_OWNER_MISMATCH"
        assert cmd("trade-status", spec["plan_id"])["stop_triggered"]
        assert len([v for v in events(tmp_path, "TW") if v["event"] == "create"]) == 1
        assert ok("stop")["status"] == "STOPPING"
        gateway.join(8)
        assert gateway.exitcode == 0


def test_us_operates_while_tw_bind_hangs_abrupt_gateway_loss_releases_both_children(tmp_path):
    (tmp_path / "hold-TW").touch()
    with running(tmp_path) as (gateway, wire, ok):
        tw = until(lambda: events(tmp_path, "TW"), lambda rows: any(r["event"] == "bind" for r in rows))
        us = until(lambda: ok("status", market="US"), lambda v: v["connection"]["ready"])
        assert us["pid"] != tw[0]["pid"] and us["source_matches"]
        assert not (tmp_path / "production.sqlite").exists()
        ready = ok("us-status")
        assert ready["ready"]
        placed = ok("us-order", symbol=SYMBOL, request_id="us-fixture-request", action="Buy",
                    quantity=1, price="12.5", settlement_mode="MUT")
        eid = placed["execution"]["execution_id"]
        legacy = ok("command", request={"id": "existing-id",
                    "argv": ["desk-order", "--execution-id", eid]})["result"]
        assert legacy["market"] == "US" and legacy["execution"]["execution_id"] == eid
        assert ok("us-status", request_id="us-fixture-request")["execution"]["execution_id"] == eid
        assert len([v for v in events(tmp_path, "US") if v["event"] == "create"]) == 1
        record = ok("readback", market="US", expected_market_pid=us["pid"])
        assert "broker_orders" in record and "fills" in record
        handles = [child_handle(pid) for pid in (tw[0]["pid"], us["pid"])]
        try:
            (tmp_path / "crash-gateway").touch()
            gateway.join(8)
            assert gateway.exitcode == 31
            for kernel, handle in handles:
                assert kernel.WaitForSingleObject(handle, 6000) == 0, "orphaned fixture worker"
        finally:
            for kernel, handle in handles:
                kernel.CloseHandle(handle)
        for name in ("native-session", "native-us-session", "native-tw-session", "production.us.sqlite"):
            lease = OwnerLease(tmp_path / name)
            lease.acquire()
            lease.release()
