"""Reproduce isolated quote diagnostics with fresh Python processes, no application imports."""
from argparse import ArgumentParser
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
from queue import Full, Queue
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TOOL = HERE / "quote_quality.py"
SAVED = ROOT / "docs/exec-plans/active"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
PHASE1_SHA = "3e983605b5c5c279c3366c0dd28561a9278490114a07af0fb2ea3c4e28e40494"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_rows(path, rows):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, separators=(",", ":")) + "\n")


def event(i):
    when = START + timedelta(seconds=i)
    return dict(kind="synthetic", source="fixture", market="TW", symbol="DEMO", lot="Common",
                session_generation=2, quote_epoch=1, event_id=f"tick-{i}", source_precision="SECOND",
                observed_at=when.isoformat(), received_at=(when + timedelta(microseconds=125)).isoformat(),
                total_volume=f"{42391 + i}.0", trade_progress=True)


def burst():
    # One producer, paused consumer. Every row observes an offer before enqueue.
    pending = Queue(maxsize=8)
    for i in range(32):
        try:
            pending.put_nowait(i)
            drop = 0
        except Full:
            drop = 1
        yield dict(event(i), queue_stats_enabled=True, queue_depth=pending.qsize(),
                   queue_overflow_delta=drop, queue_dropped_delta=drop)
    require([pending.get_nowait() for _ in range(8)] == list(range(8)) and pending.empty(), "queue drain")


def command(inputs, kind, output, extra):
    return [sys.executable, "-I", "-B", str(TOOL), *map(str, inputs), "--kind", kind,
            "--detail-limit", "100", "--output", str(output), *extra]


def interrupt(inputs, output, extra):
    args = command(inputs, "synthetic", output, [*extra, "--progress"])
    with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as child:
        try:
            receipt = json.loads(child.stderr.readline())
            require(receipt["segment"] == 1 and receipt["sha256"] == sha(inputs[0]), "first segment")
            require(child.poll() is None, "child exited before interruption")
            child.kill()
            child.wait(timeout=30)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        require(child.returncode != 0 and not output.exists(), "partial report published")
        return {"progress": receipt, "child_exit": child.returncode, "published": False,
                "recovery": "FULL_REPLAY_FROM_SEGMENT_1"}


def compatible(old, new):
    if isinstance(old, dict):
        return isinstance(new, dict) and all(k in new and compatible(v, new[k]) for k, v in old.items())
    if isinstance(old, list):
        return (isinstance(new, list) and len(old) == len(new)
                and all(compatible(a, b) for a, b in zip(old, new)))
    return old == new


def compare_phase1(folder, parts, current):
    """Optional local preimage comparison. The original CLI accepts only one file."""
    old = ROOT / "tmp/quote-quality/phase1-baseline/quote_quality.py"
    require(sha(old) == PHASE1_SHA, "unexpected Phase 1 analyzer")
    merged = folder / "merged.jsonl"
    with merged.open("xb") as stream:
        for part in parts:
            with part.open("rb") as source:
                shutil.copyfileobj(source, stream)
    wrapper = """
import json, runpy, sys, time
peak = runpy.run_path(sys.argv[1])["peak_bytes"]
legacy = runpy.run_path(sys.argv[2])["main"]
sys.argv = sys.argv[2:]
start = time.perf_counter_ns()
legacy()
elapsed = time.perf_counter_ns() - start
print(json.dumps(dict(elapsed_ns=elapsed, peak_process_bytes=peak())))
"""
    measurements = []
    for i in range(2):
        output = folder / f"phase1-{i}.json"
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", wrapper, str(TOOL), str(old), str(merged),
                               "--kind", "synthetic", "--output", str(output)], capture_output=True, timeout=300)
        require(proc.returncode == 0, proc.stderr.decode(errors="replace"))
        receipt = json.loads(proc.stderr)
        measurements.append(dict(json.loads(proc.stdout), offline_analysis_ns=receipt["offline_analysis_ns"]))
    require(sha(folder / "phase1-0.json") == sha(output), "legacy replay mismatch")
    previous = json.loads(output.read_bytes())["groups"][0]
    for field in ("statistics", "observations", "rows", "repeated_id_count"):
        require(previous[field] == current[field], f"long replay mismatch: {field}")
    return {"tool_sha256": PHASE1_SHA, "merged_sha256": receipt["sha256"], "report_sha256": sha(output),
            "same_statistics_and_observations": True, "measurements": measurements,
            "volume_change_before": previous["quality"]["volume_change"],
            "volume_change_after": current["quality"]["volume_change"]}


def run(folder, name, inputs, kind, results, *, extra=(), baseline=None):
    path = folder / (name + ".json")
    runs = []
    for target in (path, folder / (name + ".repeat.json")):
        proc = subprocess.run(command(inputs, kind, target, extra), capture_output=True, timeout=300)
        require(proc.returncode == 0, proc.stderr.decode(errors="replace"))
        runs.append(json.loads(proc.stderr))
    require(path.read_bytes() == target.read_bytes(), f"non-deterministic report {name}")
    report = json.loads(path.read_bytes())
    require(all(t["records"] == report["input"]["records"] and t["sha256"] == report["input"]["sha256"]
                for t in runs), "receipt/report mismatch")
    item = results[kind][name] = {
        "records": report["input"]["records"], "input_bytes": sum(p.stat().st_size for p in inputs),
        "input_sha256": runs[0]["sha256"], "report_sha256": sha(path), "identical_replay": True,
        "diagnostic": report["diagnostic"], "groups": len(report["groups"]),
        "measurements": [{k: v for k, v in t.items() if k.endswith("_ns") or k == "peak_process_bytes"}
                         for t in runs]}
    if baseline:
        prior = baseline / (name + ".json")
        saved = json.loads((baseline / "timings.json").read_bytes())[name]
        require(sha(prior) == saved["report_sha256"], "baseline hash mismatch")
        require(compatible(json.loads(prior.read_bytes()), report), f"legacy field changed: {name}")
        item["baseline"] = {"report_sha256": sha(prior), "legacy_fields_equal": True,
                            "analysis_ns": [saved[r]["offline_analysis_ns"] for r in ("run1", "run2")]}
    return report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True, help="New directory below PROJECT_TEST_TEMP")
    parser.add_argument("--saved", action="store_true", help="Include local historical receipts")
    parser.add_argument("--baseline-dir", type=Path, help="Optional previous replay directory")
    parser.add_argument("--compare-phase1", action="store_true", help="Use the hash-pinned local Phase 1 preimage")
    args = parser.parse_args()
    for path in (args.output_dir, args.baseline_dir):
        if path and str(path).startswith(("\\", "//")):
            parser.error("local files only")
    folder = args.output_dir.resolve()
    test_root = Path(os.environ.get("PROJECT_TEST_TEMP", "")).resolve()
    if test_root.parent != ROOT / "temp" or test_root not in folder.parents or not test_root.is_dir():
        parser.error("choose a new directory below this project's PROJECT_TEST_TEMP")
    folder.mkdir(parents=True, exist_ok=False)
    results = {"schema": "omi.offline-quote-acceptance.v1", "python": platform.python_version(),
               "os": platform.system(), "tool_sha256": sha(TOOL), "runner_sha256": sha(Path(__file__)),
               "synthetic": {}, "saved": {}}
    run(folder, "synthetic", [HERE / "fixtures/quote_quality_synthetic.jsonl"], "synthetic", results,
        baseline=args.baseline_dir)
    if args.saved:
        paths = {"tw": SAVED / "native-market-processes-20261211/adoption/18c-tw-quote.json"}
        for name in ("PRE", "PRE_LATE", "REGULAR"):
            paths[name] = SAVED / "us-stop-quote-evidence-20261204" / (name + ".json")
        for name, path in paths.items():
            report = run(folder, name, [path], "saved", results, baseline=args.baseline_dir)
            require(report["diagnostic"]["integrity"] == "UNKNOWN", "unsupported historical gap")
        nested = SAVED / "tw-market-data-reliability-20261124/repair-20261203/broker-native-after.json"
        report = run(folder, "nested", [nested], "saved", results)
        require(len(report["groups"]) == 2 and all(
            g["interval_basis"] == "NOT_EVENT_STREAM" and g["quality"]["total_volume"] == {"VALID": 1}
            for g in report["groups"]), "nested historical receipt")

    sparse = folder / "sparse.jsonl"
    write_rows(sparse, [dict(event(i), transport_state="CONNECTED", subscription_state="LOCAL_LABELS_PRESENT")
                        for i in (0, 60)])
    g = run(folder, "sparse", [sparse], "synthetic", results,
            extra=["--as-of", "2026-01-01T00:01:05Z"])["groups"][0]
    state = g["diagnostic"]
    require(g["observation_counts"] == {"receipt_gap": 1} and state["integrity"] == "UNKNOWN"
            and state["last_event_age_us"] == 4_999_875 and state["last_trade_age_us"] == 5_000_000
            and state["transport"] == {"CONNECTED": 2}, "sparse diagnostics")
    precision = folder / "precision.jsonl"
    write_rows(precision, [dict(event(i), observed_at=v) for i, v in enumerate((
        "2026-01-01T00:00:00Z", "2026-01-01T00:00:00.123Z", "2026-01-01T00:00:00.123456Z",
        "2026-01-01T00:00:00.1234567Z", "20260101000001"))])
    g = run(folder, "precision", [precision], "synthetic", results)["groups"][0]
    require(g["quality"]["source_time"] == {"OK": 3, "UNSUPPORTED_PRECISION": 1, "TIMEZONE_UNKNOWN": 1}
            and g["statistics"]["source_interval_us"]["min"] == 456, "clock precision")
    queue_path = folder / "burst.jsonl"
    write_rows(queue_path, burst())
    g = run(folder, "burst", [queue_path], "synthetic", results)["groups"][0]
    require(g["diagnostic"]["queue"]["peak_depth"] == 8 and g["diagnostic"]["queue"]["total_drops"] == 24
            and g["diagnostic"]["integrity"] == "CONFIRMED_GAP", "bounded queue")
    results["synthetic"]["burst"]["queue"] = g["diagnostic"]["queue"]

    parts = [folder / "part1.jsonl", folder / "part2.jsonl"]
    write_rows(parts[0], (event(i) for i in range(10_000)))
    write_rows(parts[1], (event(9998 if i == 10_000 else i) for i in range(10_000, 100_000)))
    run(folder, "prefix", parts[:1], "synthetic", results)
    extra = ["--as-of", "2026-01-02T04:00:00Z"]
    results["interruption"] = interrupt(parts, folder / "long.json", extra)
    report = run(folder, "long", parts, "synthetic", results, extra=extra)
    g = report["groups"][0]
    require(g["rows"] == 100_000 and g["repeated_id_count"] == 1 and
            g["observations"]["repeated_event_id"] == [{"first": 9999, "row": 10001}]
            and g["observation_counts"] == {"repeated_event_id": 1, "source_regression": 1, "receipt_regression": 1}
            and g["statistics"]["receipt_interval_us"]["n"] == 99_999
            and g["statistics"]["receipt_minus_source_us"]["p99"] == 125
            and g["diagnostic"]["integrity"] == "UNKNOWN", "segment replay")
    results["synthetic"]["long"].update(observations=g["observations"], statistics=g["statistics"])
    if args.compare_phase1:
        results["synthetic"]["long"]["phase1"] = compare_phase1(folder, parts, g)
    summary = folder / "acceptance.json"
    summary.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(summary)


if __name__ == "__main__":
    main()
