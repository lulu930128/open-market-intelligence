"""Validate a restored image in isolation and rebind copied 13F receipts to local file IDs."""

from pathlib import Path
from types import SimpleNamespace
import argparse
import json
import sys
import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.config import settings
from app.db.market_history_files import file_hash, atomic_json
from app.db.market_history import prepare_owned_history_reader
from app.db.cold_catalog import page
from app.db.cold_tables import SPEC
from app.us_market.ownership_13f_storage import holdings_read_path, mark_verified


def verify(restore, expected):
    root = restore / "store"
    manifest = restore / "image.json"
    if (
        restore.resolve(strict=True) != restore
        or root.resolve(strict=True) != root
        or root == settings.omi_cold_storage_root
        or file_hash(manifest) != expected
    ):
        raise ValueError("A sealed isolated restore is required")
    image = json.loads(manifest.read_bytes())
    if not image["parent"]:
        raise ValueError("Never update an image used for backup")
    settings.omi_cold_storage_root = root
    prepare_owned_history_reader()
    files = image["files"]
    holdings = [
        root / k
        for k in files
        if k.startswith("fundamentals/US/SEC/13F/") and k.endswith("/holdings.parquet")
    ]
    if not holdings:
        raise ValueError("Missing holdings")
    for file in holdings:
        receipt = file.with_suffix(".verified.json")
        if (
            file.resolve(strict=True) != file
            or receipt.resolve(strict=True) != receipt
            or not file.is_relative_to(root)
        ):
            raise ValueError("Unexpected restore location")
        meta = files[file.relative_to(root).as_posix()]
        if file_hash(file) != meta["sha256"]:
            raise ValueError("Unexpected 13F contents")
        # Copies on another volume have a new device and file ID. Atomic replace
        # touches only the restored receipt; backup and live receipts are not rewritten.
        mark_verified(file, meta["sha256"])
        part = SimpleNamespace(
            holdings_path=str(file),
            holdings_sha256=meta["sha256"],
            file_size_bytes=meta["bytes"],
            period_key=file.parents[1].name.removeprefix("period_key="),
            source_sha256=file.parent.name.removeprefix("release="),
        )
        if holdings_read_path(part) != file:
            raise ValueError("Unusable restored 13F partition")
    with duckdb.connect(config={"threads": 2}) as db:
        rows = db.execute(
            "SELECT count(*) FROM read_parquet(?,hive_partitioning=false)",
            [[str(p) for p in holdings]],
        ).fetchone()[0]
    counts = {name: page(name, limit=1)["rows"] for name in SPEC}
    result = dict(
        status="verified",
        image=expected,
        source=image["parent"],
        files=len(files),
        bytes=image["bytes"],
        holdings_files=len(holdings),
        holdings_rows=rows,
        datasets=counts,
    )
    atomic_json(restore / "recovery.json", result)
    print(json.dumps(result))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("restore", type=Path)
    p.add_argument("--expected-sha", required=True)
    args = p.parse_args()
    verify(args.restore, args.expected_sha)
