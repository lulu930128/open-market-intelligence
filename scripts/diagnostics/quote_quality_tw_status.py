"""Bounded read-only sampling of the existing TW Native status on the production host."""
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
TOOL = Path(__file__).with_name("quote_quality.py")


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def launcher():
    request_id = str(uuid4())
    process = subprocess.run(
        ["powershell.exe", "-NoProfile", "-File", str(ROOT / "scripts/omi-execution-control.ps1"),
         "-Action", "Status", "-RequestId", request_id],
        capture_output=True, check=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    result = json.loads(process.stdout)
    require(result["schema"] == "omi.launcher.execution.v1" and result["request_id"] == request_id
            and result["lineage_attested"] is True and result["state"] == "RUNNING"
            and result["startup_status"] == "READY" and result["native_pid"], "LAUNCHER_NOT_READY")
    return {k: result[k] for k in ("owner_id", "request_id", "native_pid", "supervisor_pid", "observed_at")}


def snapshot(request, gateway, digest):
    reply = request({"market": "TW", "operation": "status"}, expected_pid=gateway, timeout=5)
    require(reply.get("ok") is True, "STATUS_UNAVAILABLE")
    s = reply["result"]
    require(s["market"] == "TW" and s["environment"] == "PRODUCTION"
            and Path(s["project_root"]) == ROOT and s["gateway_pid"] == gateway
            and s["source_matches"] is True and s["loaded_source"] == digest == s["gateway_loaded_source"],
            "OWNER_MISMATCH")
    require(s["session_date_matches"] is True and s["broker_session"] == "CONNECTED"
            and s["connection"]["actual"] == "ONLINE", "TW_NOT_ONLINE")
    q = s["price_source"]
    # Exclude account, strategy, inventory and order data. Preserve the snapshot envelope.
    return {"kind": "saved", "market": "TW", "at": s["observed_at"], "trade_date": s["trade_date"],
            "pid": s["pid"], "session_generation": s["connection"]["session_generation"],
            "price_source": {k: q.get(k) for k in ("source", "status", "native_qualified", "quote_transport",
                                                  "rejections", "qualified_trade", "last_rejected_time")}}


def main():
    run = Path(os.environ.get("PROJECT_TEST_TEMP", "")).resolve()
    require(run.parent == ROOT / "temp" and run.is_dir(), "PROJECT_TEST_TEMP_REQUIRED")
    sys.path.insert(0, str(ROOT))
    from execution_runtime.control import request_control
    from execution_runtime.service import source_identity

    before = launcher()
    digest = source_identity()
    hashes = {p.name: sha256(p.read_bytes()).hexdigest() for p in (Path(__file__), TOOL)}
    folder = run / ("tw-status-" + before["request_id"])
    folder.mkdir(parents=True)
    print(folder, flush=True)
    raw, report = folder / "snapshots.jsonl", folder / "report.json"
    rows = []
    with raw.open("x", encoding="utf-8", newline="\n") as stream:
        for _ in range(61):
            if rows:
                sleep(1)
            start = monotonic()
            row = snapshot(request_control, before["native_pid"], digest)
            row["status_read_ms"] = round((monotonic() - start) * 1000, 3)
            row["read_at"] = datetime.now(timezone.utc).isoformat()
            if rows:
                require(all(row[k] == rows[0][k] for k in ("pid", "session_generation", "trade_date")),
                        "SESSION_CHANGED")
            rows.append(row)
            stream.write(json.dumps(row, allow_nan=False) + "\n")
            stream.flush()
    after = launcher()
    require(all(before[k] == after[k] for k in ("owner_id", "native_pid", "supervisor_pid")),
            "LAUNCHER_CHANGED")
    require(source_identity() == digest and all(sha256(p.read_bytes()).hexdigest() == hashes[p.name]
            for p in (Path(__file__), TOOL)), "SOURCE_CHANGED")
    result = subprocess.run([sys.executable, "-I", "-B", str(TOOL), str(raw), "--kind", "saved",
                             "--output", str(report)], capture_output=True, check=True, timeout=30)
    analysis = json.loads(report.read_bytes())
    require(analysis["input"]["sha256"] == sha256(raw.read_bytes()).hexdigest()
            and analysis["input"]["snapshot_count"] == len(rows)
            and analysis["diagnostic"]["event_rows"] == 0, "REPORT_MISMATCH")
    receipt = dict(launcher_before=before, launcher_after=after, loaded_source=digest, tools=hashes,
                   worker_pid=rows[0]["pid"], generation=rows[0]["session_generation"],
                   start=rows[0]["at"], end=rows[-1]["at"], distinct_snapshots=len({r["at"] for r in rows}),
                   status_counts=Counter(r["price_source"]["status"] for r in rows),
                   timing=json.loads(result.stderr), report_sha256=sha256(report.read_bytes()).hexdigest())
    (folder / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
