"""Build and verify TW/US Parquet from the immutable output of capture-market-history."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.db.market_history_files import atomic_json, file_hash, publication_lock
from app.db.market_history_publish import publish


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--capture", type=Path)
    mode.add_argument(
        "--rollback-to",
        type=Path,
        help="An existing verified generation in history/manifests",
    )
    ap.add_argument(
        "--expected-current-sha", help="Required compare-and-swap guard for rollback"
    )
    ap.add_argument("--history-root", type=Path, required=True)
    args = ap.parse_args()
    root = args.history_root
    if (
        not root.is_absolute()
        or not root.is_dir()
        or any(not (root / x).is_dir() for x in ("TW", "US"))
    ):
        raise ValueError("Existing absolute history/TW and history/US required")
    if args.rollback_to is not None:
        with publication_lock(root):
            pointer = root / "market-history.json"
            active = json.loads(pointer.read_bytes())
            target = args.rollback_to.resolve(strict=True)
            if (
                target.parent != (root / "manifests").resolve()
                or active["sha256"] != args.expected_current_sha
            ):
                raise ValueError("Rollback identity mismatch")
            data = json.loads(target.read_bytes())
            if (
                data["status"] != "verified"
                or data["publication"] != active["publication"]
            ):
                raise ValueError("Rollback publication mismatch")
            for item in data["partitions"].values():
                file = (root / item["path"]).resolve(strict=True)
                if (
                    not file.is_relative_to(root.resolve())
                    or file_hash(file) != item["sha256"]
                ):
                    raise ValueError("Rollback file failed verification")
            atomic_json(
                pointer,
                dict(
                    contract=data["contract"],
                    publication=data["publication"],
                    as_of=data["as_of"],
                    manifest=target.relative_to(root.resolve()).as_posix(),
                    sha256=file_hash(target),
                ),
            )
        return
    publish(root, args.capture)


if __name__ == "__main__":
    main()
