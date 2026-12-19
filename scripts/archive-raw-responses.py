"""Publish immutable, replayable RawFetchResult bodies. Never compact the source."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sys

from sqlalchemy import text
from market_history_files import atomic_json, publication_lock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.config import settings
from app.db.session import SessionLocal

from app.raw_results.export import WIDTH, snapshot, export


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--before-utc", type=date.fromisoformat, required=True)
    p.add_argument("--publication", required=True)
    p.add_argument("--workers", type=int, choices=(1, 2, 3), default=2)
    args = p.parse_args()
    cutoff = datetime.combine(args.before_utc, datetime.min.time(), timezone.utc)
    if (
        cutoff > datetime.now(timezone.utc)
        or str(settings.postgres_publication_id) != args.publication
    ):
        raise ValueError("Invalid cutoff or publication")
    root = settings.cold_category_path("raw").resolve(strict=True) / "responses"
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve(strict=True) != root:
        raise ValueError("Archive folder redirected")
    with publication_lock(root):
        folder = root / args.publication / args.before_utc.isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        plan = folder / "batch.json"
        if not plan.exists():
            with SessionLocal() as db:
                batch = snapshot(db, args.publication)
                maximum = db.execute(
                    text(
                        "SELECT max(id) FROM omi.raw_fetch_result WHERE fetched_at < :cutoff"
                    ),
                    dict(cutoff=cutoff),
                ).scalar_one()
                if not maximum:
                    raise ValueError("No rows")
            batch.update(
                contract="omi.raw-bodies.v1",
                cutoff=cutoff.isoformat(),
                maximum=maximum,
                width=WIDTH,
            )
            atomic_json(plan, batch)
        batch = json.loads(plan.read_bytes())
        if (batch["publication"], batch["width"], batch["cutoff"]) != (
            args.publication,
            WIDTH,
            cutoff.isoformat(),
        ):
            raise ValueError("Different archive batch")
        bound = batch["maximum"]

        def run(lo):
            return export(
                folder, args.publication, cutoff, lo, min(lo + WIDTH - 1, bound)
            )

        summary = dict(batch, rows=0, bytes=0, original_bytes=0, parts=0)
        with ThreadPoolExecutor(args.workers) as pool:
            for item in pool.map(run, range(1, bound + 1, WIDTH)):
                if (item["table_oid"], item["source_oid"]) != (
                    batch["table_oid"],
                    batch["source_oid"],
                ):
                    raise ValueError("Source changed")
                for key in ("rows", "bytes", "original_bytes"):
                    summary[key] += item[key]
                summary["parts"] += 1
                atomic_json(folder / "progress.json", summary)
                if summary["parts"] % 20 == 0:
                    print(
                        summary["parts"], summary["rows"], summary["bytes"], flush=True
                    )
        summary.update(
            status="verified", completed=datetime.now(timezone.utc).isoformat()
        )
        atomic_json(folder / "verified.json", summary)
        pointer = root / "current.json"
        if (
            pointer.exists()
            and json.loads(pointer.read_bytes())["cutoff"] > summary["cutoff"]
        ):
            raise ValueError("Cannot rewind current archive")
        atomic_json(pointer, summary)
        print(json.dumps(summary))


if __name__ == "__main__":
    main()
