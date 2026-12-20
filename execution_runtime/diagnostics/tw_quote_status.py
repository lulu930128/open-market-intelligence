"""Read exactly one bounded series from the Launcher-pinned TW status cache.

Stdout is saved-quote JSONL only. On success stderr carries a completion receipt.
No user-supplied operation, payload, market, output path or retry policy.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from time import monotonic, sleep

if __name__ == "__main__" and not __package__:
    # Invoked with -I by the diagnostic client, independent of its working directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from execution_runtime.control import request_control
from execution_runtime.ipc import ROOT
from execution_runtime.service import source_identity


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def snapshot(request, gateway, digest):
    require(type(gateway) is int and gateway > 0, "INVALID_GATEWAY_PID")
    reply = request({"market": "TW", "operation": "status"}, expected_pid=gateway, timeout=5)
    require(isinstance(reply, dict) and reply.get("ok") is True and isinstance(reply.get("result"), dict), "STATUS_UNAVAILABLE")
    s = reply["result"]
    require(s["market"] == "TW" and s["environment"] == "PRODUCTION"
            and Path(s["project_root"]) == ROOT and s["gateway_pid"] == gateway
            and s["source_matches"] is True and s["loaded_source"] == digest == s["gateway_loaded_source"],
            "OWNER_MISMATCH")
    require(s["session_date_matches"] is True and s["broker_session"] == "CONNECTED"
            and s["connection"]["actual"] == "ONLINE", "TW_NOT_ONLINE")
    require(type(s["pid"]) is int and s["pid"] > 0 and s["trade_date"] and s["observed_at"]
            and type(s["connection"]["session_generation"]) is int, "INCOMPLETE_STATUS")
    q = s["price_source"]
    # Exclude account, strategy, inventory and order data. Preserve the snapshot envelope.
    return {"kind": "saved", "market": "TW", "at": s["observed_at"], "trade_date": s["trade_date"],
            "pid": s["pid"], "session_generation": s["connection"]["session_generation"],
            "price_source": {k: q.get(k) for k in ("source", "status", "native_qualified", "quote_transport",
                                                  "rejections", "qualified_trade", "last_rejected_time")}}


def sample(gateway, stream):
    digest = source_identity()
    session = None
    for index in range(61):
        if index:
            sleep(1)
        start = monotonic()
        row = snapshot(request_control, gateway, digest)
        row["status_read_ms"] = round((monotonic() - start) * 1000, 3)
        row["read_at"] = datetime.now(timezone.utc).isoformat()
        current = row["pid"], row["session_generation"], row["trade_date"]
        require(session is None or session == current, "SESSION_CHANGED")
        session = current
        print(json.dumps(row, allow_nan=False), file=stream, flush=True)
    require(source_identity() == digest, "SOURCE_CHANGED")
    return {"schema": "omi.tw.quote-status.v1", "gateway_pid": gateway,
            "loaded_source": digest, "snapshot_count": 61}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--expected-pid", type=int, required=True)
    args = parser.parse_args(argv)
    receipt = sample(args.expected_pid, sys.stdout)
    print(json.dumps(receipt), file=sys.stderr)


if __name__ == "__main__":
    main()
