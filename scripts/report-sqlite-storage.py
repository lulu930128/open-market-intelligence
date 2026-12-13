"""Report SQLite capacity and lossless Raw compression costs on a closed copy."""

from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from time import monotonic
import zlib


def _index_inventory(db, tables):
    groups = defaultdict(list)
    raw_foreign_keys = []
    skipped_partial_or_expression = 0
    for (table,) in tables:
        for _, parent, column, target in db.execute(
            'SELECT id, "table", "from", "to" FROM pragma_foreign_key_list(?)', (table,)
        ):
            if parent.casefold() == "raw_fetch_result":
                raw_foreign_keys.append({"table": table, "column": column, "target": target})

        for name, unique, origin, partial in db.execute(
            'SELECT name, "unique", origin, partial FROM pragma_index_list(?)', (table,)
        ):
            details = db.execute(
                'SELECT cid, name, "desc", coll, "key" FROM pragma_index_xinfo(?) ORDER BY seqno',
                (name,),
            ).fetchall()
            if partial or any(cid == -2 for cid, *_ in details):
                skipped_partial_or_expression += 1
                continue
            # Keep collation, direction, key versus auxiliary columns, and
            # rowid/column identity. A shared name prefix is insufficient.
            groups[(table, tuple(details))].append(
                {"name": name, "unique": bool(unique), "origin": origin}
            )

    matching = [
        {"table": table, "columns": [
            {"name": name, "rowid": cid == -1, "descending": bool(desc),
             "collation": collation, "key_column": bool(key)}
            for cid, name, desc, collation, key in details
        ], "indexes": sorted(indexes, key=lambda index: index["name"])}
        for (table, details), indexes in groups.items() if len(indexes) > 1
    ]
    return {
        "same_key_groups": matching,
        "skipped_partial_or_expression": skipped_partial_or_expression,
        "raw_declared_foreign_keys": raw_foreign_keys,
    }


def _raw_sample(db, sample_rows, before_raw_id, max_payload_bytes, deadline):
    window = db.execute(
        "SELECT id, typeof(raw_text) FROM raw_fetch_result WHERE id < ? ORDER BY id DESC LIMIT ?",
        (before_raw_id, sample_rows),
    ).fetchall()
    sampled_bytes = compressed_bytes = compressed_rows = oversize = non_text = null_rows = 0
    payload_bytes_in_window = 0
    for raw_id, storage_type in window:
        if monotonic() >= deadline:
            raise TimeoutError("storage report exceeded its time budget")
        if storage_type == "null":
            null_rows += 1
            continue
        if storage_type != "text":
            non_text += 1
            continue
        # Blob access returns exact stored bytes, including embedded NUL,
        # without materializing any oversized TEXT column into Python.
        with db.blobopen("raw_fetch_result", "raw_text", raw_id, readonly=True) as payload:
            size = len(payload)
            payload_bytes_in_window += size
            if size > max_payload_bytes:
                oversize += 1
                continue
            data = payload.read()
        compressed = zlib.compress(data)
        if zlib.decompress(compressed) != data:
            raise RuntimeError("raw compression round-trip mismatch")
        sampled_bytes += len(data)
        compressed_bytes += len(compressed)
        compressed_rows += 1
    return {
        "id_window_rows": len(window),
        "next_before_raw_id": window[-1][0] if window else None,
        "null_rows": null_rows,
        "non_text_rows": non_text,
        "oversize_rows": oversize,
        "text_bytes_in_window": payload_bytes_in_window,
        "codec": "zlib",
        "round_trip_verified_rows": compressed_rows,
        "round_trip_input_bytes": sampled_bytes,
        "round_trip_compressed_bytes": compressed_bytes,
    }


def report(path: Path, *, sample_rows: int, before_raw_id: int, max_payload_bytes: int) -> dict:
    if not 0 <= sample_rows <= 64 or not 1 <= max_payload_bytes <= 1_048_576:
        raise ValueError("sample limits are 0–64 rows and 1–1048576 bytes per payload")
    if not 1 <= before_raw_id <= 2**63 - 1:
        raise ValueError("before_raw_id must be a positive SQLite integer")
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError("expected a closed, standalone SQLite copy")
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("expected a closed, standalone SQLite copy without journal sidecars")
    deadline = monotonic() + 5
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        tables = db.execute("PRAGMA table_list").fetchall()
        ordinary = sorted((name,) for schema, name, kind, *_ in tables
                          if schema == "main" and kind == "table" and not name.startswith("sqlite_"))
        page_count = db.execute("PRAGMA page_count").fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        free_pages = db.execute("PRAGMA freelist_count").fetchone()[0]
        raw_sample = None
        if sample_rows and ("raw_fetch_result",) in ordinary:
            raw_sample = _raw_sample(db, sample_rows, before_raw_id, max_payload_bytes, deadline)
        return {
            "scope": "closed_sqlite_copy",
            "sqlite_version": sqlite3.sqlite_version,
            "main_file_bytes": path.stat().st_size,
            "page_count": page_count,
            "page_size": page_size,
            "freelist_pages": free_pages,
            "freelist_bytes": free_pages * page_size,
            "encoding": db.execute("PRAGMA encoding").fetchone()[0],
            "raw_sample": raw_sample,
            **_index_inventory(db, ordinary),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("closed_copy", type=Path)
    parser.add_argument("--sample-rows", type=int, default=16, help="0 runs metadata only")
    parser.add_argument("--before-raw-id", type=int, default=2**63 - 1, help="exclusive window cursor")
    parser.add_argument("--max-payload-bytes", type=int, default=262_144)
    args = parser.parse_args()
    try:
        result = report(args.closed_copy, sample_rows=args.sample_rows, before_raw_id=args.before_raw_id,
                        max_payload_bytes=args.max_payload_bytes)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(json.dumps(result, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
