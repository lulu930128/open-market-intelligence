"""Test-only native composition with injected Fake SDK; never import/login SDK."""
import argparse
from dataclasses import asdict
from functools import partial
import io
import json
import os
from pathlib import Path
from threading import Thread
import time

from execution_runtime import __main__ as entry, control, market_processes, native
from .deployment_worker import compose
from execution_runtime.review import Draft
from execution_runtime.launch import optional_receipt
from .fake_sdk import FakeBroker, command


def eventually(predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("fixture condition not reached")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--scenario", choices=("crash_then_stop", "fatal", "stop_then_crash"), required=True)
    parser.add_argument("--persistent", action="store_true")
    parser.add_argument("--startup-id", required=True)
    args = parser.parse_args()
    root = Path(args.directory).resolve()
    assert (root / "SYNTHETIC_ONLY").is_file()
    entry.STATE = root
    control.ADDRESS = args.address
    native.deployment_modes = lambda: (True, False)
    market_processes.serve_markets = partial(market_processes.serve_markets, address=args.address, compose=compose)
    if args.scenario == "fatal":
        (root / "fatal-login").touch()
    record = market_processes.record_startup
    if args.scenario == "stop_then_crash":
        def record_then_crash(path, identity, value):
            record(path, identity, value)
            if value["status"] == "STOPPING":
                os._exit(73)  # After durable OFFLINE, before the reply.
        market_processes.record_startup = record_then_crash

    def cli(*argv):
        reply = control.request_control({"operation": "command", "market": "TW",
            "request": {"id": "synthetic-test", "argv": list(argv)}})
        assert reply["ok"], reply
        return reply["result"]["result"]

    def scenario():
        receipt = root / ("startup-" + args.startup_id + ".json")
        eventually(lambda: (optional_receipt(receipt) or {}).get("status") in {"READY", "BLOCKED"})
        if args.scenario == "fatal":
            os._exit(2)
        marker = root / "crashed-once"
        if args.scenario == "crash_then_stop" and not marker.exists():
            draft = cli("draft", "--draft-json", json.dumps(asdict(Draft(command(account_id="SELECTED"), "synthetic-crash", "MANUAL"))))
            rid = draft["review_id"]
            preview = cli("preview", rid, "--expected-revision", "1")
            result = cli("confirm", rid, "--expected-revision", "1", "--expected-digest", preview["snapshot"]["digest"])
            assert result["execution"]["state"] == "UNKNOWN"
            marker.write_text("synthetic claim before abrupt process exit", encoding="utf-8")
            os._exit(73)
        if args.scenario == "crash_then_stop":
            assert len(FakeBroker(root / "fake-broker.json").attempts) == 1
            assert cli("list")[0]["execution"]["state"] == "UNKNOWN"
            (root / "no-replay-verified").write_text("PASS", encoding="utf-8")
        control.request_control({"operation": "stop"})
    def checked():
        try:
            scenario()
        except BaseException:
            import traceback
            (root / "fixture-error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            os._exit(2)
    Thread(target=checked, daemon=True).start()
    entry.native_run(io.StringIO(), persistent=True, startup_id=args.startup_id)


if __name__ == "__main__":
    main()
