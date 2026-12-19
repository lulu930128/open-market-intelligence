"""Capture the source relations for the history archive in one published, read-only snapshot."""

import argparse
from datetime import date
from functools import partial
import os
from pathlib import Path
import re
import subprocess
import sys


def external_copy(db, snap, name, predicate, target, *, container, database):
    commands = (
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
        f"SET TRANSACTION SNAPSHOT '{snap}';\n"
        "SET LOCAL TIME ZONE 'UTC';\nSET LOCAL extra_float_digits=3;\n"
        f"COPY (SELECT t.*,xmin::text AS _source_xmin FROM omi.{name} t{predicate}) "
        "TO STDOUT WITH (FORMAT CSV, HEADER, NULL '\\N', ENCODING 'UTF8');\n"
        f"SELECT count(*) AS copied_rows FROM omi.{name} t{predicate} \\gset\n"
        "\\warn OMI_COPY_ROWS :copied_rows\nCOMMIT;\n"
    )
    with target.open("xb") as out:
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                "-u",
                "postgres",
                container,
                "psql",
                "-U",
                "postgres",
                "-Xq",
                "-v",
                "ON_ERROR_STOP=1",
                "-d",
                database,
            ],
            input=commands.encode(),
            stdout=out,
            stderr=subprocess.PIPE,
        )
        out.flush()
        os.fsync(out.fileno())
    match = re.search(rb"OMI_COPY_ROWS\s+(\d+)", result.stderr)
    if result.returncode or not match:
        raise RuntimeError(
            f"COPY or row receipt failed: {name}, exit={result.returncode}"
        )
    return int(match[1])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ("source-root", "run", "container", "database", "publication"):
        ap.add_argument(f"--{name}", required=True)
    ap.add_argument("--region", choices=("TW", "US"))
    ap.add_argument("--day", type=date.fromisoformat)
    args = ap.parse_args()
    if bool(args.region) != bool(args.day):
        ap.error("--region and --day must be used together")
    root = Path(args.source_root).resolve(strict=True)
    run = Path(args.run).resolve()
    sys.path.insert(0, str(root / "backend"))
    from app.db.market_history_capture import capture

    capture(
        root,
        run,
        args.publication,
        args.region,
        args.day,
        database=args.database,
        copy_rows=partial(
            external_copy, container=args.container, database=args.database
        ),
    )


if __name__ == "__main__":
    main()
