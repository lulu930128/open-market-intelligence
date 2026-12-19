"""Offline integrity check of one published generation; writes only the requested receipt."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import duckdb
from market_history_files import atomic_json, file_hash


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = args.history_root.resolve(strict=True)
    current = (root / "market-history.json").read_bytes()
    pointer = json.loads(current)
    generation = (root / pointer["manifest"]).resolve(strict=True)
    if (
        generation.parent != (root / "manifests")
        or file_hash(generation) != pointer["sha256"]
    ):
        raise ValueError("Bad generation reference")
    catalog = json.loads(generation.read_bytes())
    report = {
        "started": datetime.now(timezone.utc).isoformat(),
        "manifest_sha256": pointer["sha256"],
        "manifest": pointer["manifest"],
        "publication": catalog["publication"],
        "status": "verifying",
        "partitions": [],
        "groups": {},
    }
    try:
        with duckdb.connect(config={"threads": 2, "memory_limit": "1GB"}) as db:
            for token, record in catalog["partitions"].items():
                region, name, period = token.split("/")
                file = (root / record["path"]).resolve(strict=True)
                if (
                    region not in ("TW", "US")
                    or name not in catalog["datasets"]
                    or file.parent
                    != (root / region / name / ("period=" + period)).resolve(
                        strict=True
                    )
                    or file.name != record["sha256"] + ".parquet"
                    or file.stat().st_size != record["bytes"]
                ):
                    raise ValueError("Bad partition identity: " + token)
                digest = file_hash(file)
                key = (
                    "bar_id"
                    if name == "us_intraday_observation_state"
                    else "(id,raw_result_id)"
                    if name == "market_daily_price_revision"
                    else "id"
                )
                n, unique = db.execute(
                    f"SELECT count(*), count(distinct {key}) FROM read_parquet(?,hive_partitioning=false)",
                    [str(file)],
                ).fetchone()
                if (
                    digest != record["sha256"]
                    or not n == unique == record["rows"] == record["source_rows"]
                    or record["different_rows"]
                ):
                    raise ValueError("Integrity mismatch: " + token)
                report["partitions"].append(
                    dict(
                        partition=token,
                        sha256=digest,
                        rows=n,
                        distinct_keys=unique,
                        bytes=record["bytes"],
                    )
                )
                group = report["groups"].setdefault(
                    region + "/" + name, {"files": 0, "rows": 0, "bytes": 0}
                )
                group["files"] += 1
                group["rows"] += n
                group["bytes"] += record["bytes"]
        report.update(
            status="verified",
            pointer_unchanged=(root / "market-history.json").read_bytes() == current,
        )
    finally:
        report["ended"] = datetime.now(timezone.utc).isoformat()
        atomic_json(args.output, report)


if __name__ == "__main__":
    main()
