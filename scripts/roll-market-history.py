"""Explicit maintenance only. Pin the initial baseline or advance one elapsed date."""

import argparse
from datetime import datetime, timezone, date
from pathlib import Path
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.config import settings
from app.db.market_history_files import atomic_json, file_hash, publication_lock
from app.db.market_history import (
    TW_SNAPSHOTS,
    prepare_owned_history_reader,
    history_reader_preparation,
)
from app.jobs.history_archive import CONTRACT, _active, initialize, run_once


def queue_revision(root, publication, region, day, expected_parent, *, deferred=False):
    """Queue exactly one previously covered day, with crash recovery by the rolling owner."""
    control = root / "rolling"
    path = control / "state.json"
    if region not in ("TW", "US") or path.resolve(strict=True) != path:
        raise ValueError("Invalid scope or redirected state")
    with publication_lock(control):
        state = json.loads(path.read_bytes())
        digest, catalog = _active(root)
        if (
            digest != expected_parent
            or state["generation"] != digest
            or state["contract"] != CONTRACT
            or state["publication"] != publication
            or not state["enabled"]
            or state["pending"] is not None
            or day > date.fromisoformat(state["through"][region])
            or f"{region}/market_intraday_bar/{day}" not in catalog["partitions"]
        ):
            raise ValueError("Unexpected baseline, pending work or uncovered date")
        scope = dict(region=region, day=str(day))
        if scope not in state["recheck"]:
            state["recheck"].append(scope)
        if not deferred:
            state["pending"] = dict(scope, kind="revision", run_id=None)
        atomic_json(path, state)


def admit_tw(day, publication):
    base = (
        settings.cold_category_path("fundamentals").resolve(strict=True)
        / "datasets"
        / "TW"
    )
    if base.resolve(strict=True) != base:
        raise ValueError("Redirected archive")
    with publication_lock(base):
        pointer = base / "current.json"
        result = {}
        for table in sorted(TW_SNAPSHOTS):
            receipt = base / table / publication / str(day) / "verified.json"
            if receipt.resolve(strict=True) != receipt:
                raise ValueError("Redirected receipt")
            digest = file_hash(receipt)
            meta = json.loads(receipt.read_bytes())
            if (
                meta["contract"] != "omi.cold-snapshot.v1"
                or meta["status"] != "verified"
                or meta["table"] != table
                or meta["before"] != str(day)
                or meta["publication"] != publication
                or meta["timezone"] != "Asia/Taipei"
                or meta["rows"] != meta["distinct_keys"]
                or meta["different_rows"]
            ):
                raise ValueError("Wrong snapshot")
            for part in meta.get("parts", [meta]):
                path = receipt.parent / part["file"]
                if (
                    path.parent != receipt.parent
                    or path.resolve(strict=True) != path
                    or path.name != part["sha256"] + ".parquet"
                    or file_hash(path) != part["sha256"]
                ):
                    raise ValueError("Snapshot bytes changed")
            result[table] = dict(before=str(day), sha256=digest)
        if pointer.exists() and any(
            v["before"] > str(day) for v in json.loads(pointer.read_bytes()).values()
        ):
            raise ValueError("Cannot rewind TW snapshots")
        atomic_json(pointer, result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publication", required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--initialize-from")
    group.add_argument("--once", action="store_true")
    group.add_argument("--recheck", nargs=3, metavar=("REGION", "DAY", "PARENT_SHA256"))
    group.add_argument(
        "--revision", nargs=3, metavar=("REGION", "DAY", "PARENT_SHA256")
    )
    group.add_argument("--admit-tw-before", type=date.fromisoformat)
    args = parser.parse_args()
    if (
        not settings.market_history_cold_enabled
        or not settings.postgres_publication_id
        or args.publication != str(settings.postgres_publication_id)
    ):
        raise ValueError("Inactive storage or unexpected publication")
    prepare_owned_history_reader()
    if history_reader_preparation() != "ready":
        raise RuntimeError("Reader unavailable")
    root = settings.cold_category_path("history").resolve(strict=True)
    if args.initialize_from:
        print(initialize(root, args.initialize_from))
    elif args.recheck:
        region, day, parent = args.recheck
        queue_revision(
            root,
            args.publication,
            region,
            date.fromisoformat(day),
            parent,
            deferred=True,
        )
        print("queued")
    elif args.once or args.revision:
        if args.revision:
            region, day, parent = args.revision
            queue_revision(
                root, args.publication, region, date.fromisoformat(day), parent
            )
        print(run_once(root, datetime.now(timezone.utc)))
    else:
        print(admit_tw(args.admit_tw_before, args.publication))


if __name__ == "__main__":
    main()
