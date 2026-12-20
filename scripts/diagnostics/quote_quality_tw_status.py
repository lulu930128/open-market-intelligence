"""Bounded read-only sampling of the existing TW Native status on the production host."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
OBSERVER = ROOT / "execution_runtime/diagnostics/tw_quote_status.py"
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
            and result["startup_status"] == "READY" and type(result["native_pid"]) is int
            and result["native_pid"] > 0, "LAUNCHER_NOT_READY")
    return {k: result[k] for k in ("owner_id", "request_id", "native_pid", "supervisor_pid", "observed_at")}


def collect(gateway, raw):
    require(type(gateway) is int and gateway > 0, "INVALID_GATEWAY_PID")
    # Pin a single bounded observer. Keep partial JSONL if it fails or times out.
    with raw.open("xb") as stream:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(OBSERVER), "--expected-pid", str(gateway)],
            stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.PIPE, check=True, timeout=400)
    receipt = json.loads(result.stderr)
    digest = receipt.get("loaded_source")
    require(receipt.get("schema") == "omi.tw.quote-status.v1" and receipt.get("gateway_pid") == gateway
            and receipt.get("snapshot_count") == 61 and isinstance(digest, str) and len(digest) == 64
            and all(c in "0123456789abcdef" for c in digest), "OBSERVER_MISMATCH")
    with raw.open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream]
    require(len(rows) == 61 and all(row.get("kind") == "saved" and row.get("market") == "TW"
            for row in rows), "INCOMPLETE_SERIES")
    require(len({(r["pid"], r["session_generation"], r["trade_date"]) for r in rows}) == 1,
            "SESSION_CHANGED")
    return digest, rows


def main():
    sys.path.insert(0, str(ROOT))
    from scripts.validation.workspace import project_run, run_output

    project_run()
    before = launcher()
    tools = (Path(__file__), OBSERVER, TOOL)
    hashes = {p.name: sha256(p.read_bytes()).hexdigest() for p in tools}
    folder = run_output("tw-status-" + before["request_id"])
    folder.mkdir()
    print(folder, flush=True)
    raw, report = folder / "snapshots.jsonl", folder / "report.json"
    digest, rows = collect(before["native_pid"], raw)
    after = launcher()
    require(all(before[k] == after[k] for k in ("owner_id", "native_pid", "supervisor_pid")),
            "LAUNCHER_CHANGED")
    require(all(sha256(p.read_bytes()).hexdigest() == hashes[p.name] for p in tools), "SOURCE_CHANGED")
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
