"""Non-destructive sidecar archives. One read-only snapshot per dataset; no admission to live selection."""

from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import shutil
import sys
import tempfile
from zoneinfo import ZoneInfo

from sqlalchemy import text
from market_history_files import atomic_json, publication_lock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.config import settings
from app.db.session import SessionLocal

from app.db.cold_tables import SPEC, ZONES, TYPES, predicate, publish, valid_files


ROOT = Path(__file__).resolve().parents[1]


def capture(name, day, publication, csv):
    zone = ZONES.get(SPEC[name][1], "UTC")
    with SessionLocal() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        db.execute(text("SET LOCAL extra_float_digits=3"))
        db.execute(text("SET LOCAL lock_timeout='3s'"))
        pub, oid, actual, table, xmax, stamp = db.execute(
            text("""
          SELECT publication_id::text,database_oid::text,(SELECT oid::text FROM pg_database WHERE datname=current_database()),
          to_regclass(:rel)::oid::text,pg_snapshot_xmax(pg_current_snapshot())::text,transaction_timestamp()
          FROM omi_release.main_publication"""),
            dict(rel="omi." + name),
        ).one()
        if (
            pub != publication
            or oid != actual
            or not table
            or day > stamp.astimezone(ZoneInfo(zone)).date()
        ):
            raise ValueError("Source or date boundary mismatch")
        cols = dict(
            db.execute(
                text("""SELECT column_name,data_type FROM information_schema.columns
          WHERE table_schema='omi' AND table_name=:name ORDER BY ordinal_position"""),
                dict(name=name),
            ).all()
        )
        if not cols or not set(cols.values()) <= TYPES.keys():
            raise ValueError("Unknown source type")
        pred = predicate(name, day)
        query = (
            f"SELECT t.*,t.xmin::text AS _source_xmin FROM omi.{name} t WHERE {pred}"
        )
        count = db.execute(
            text(f"SELECT count(*) FROM omi.{name} t WHERE {pred}")
        ).scalar_one()
        # PostgreSQL COPY sends one CopyData message per CSV record, including
        # quoted newlines. Retain the header and check the message count against PG.
        blocks = []
        from contextlib import ExitStack

        with (
            db.connection().connection.driver_connection.cursor() as cur,
            ExitStack() as files,
        ):
            with cur.copy(
                f"COPY ({query}) TO STDOUT WITH (FORMAT CSV, HEADER, NULL '\\N', ENCODING 'UTF8')"
            ) as stream:
                messages = iter(stream)
                header = bytes(next(messages))

                def start():
                    files.close()
                    target = csv.with_name(f"chunk-{len(blocks):04d}.csv")
                    f = files.enter_context(target.open("xb"))
                    f.write(header)
                    blocks.append(
                        dict(source=target.name, rows=0, source_bytes=len(header))
                    )
                    return f

                out = start()
                for block in messages:
                    if blocks[-1]["source_bytes"] >= 96 * 1024 * 1024:
                        out = start()
                    out.write(block)
                    blocks[-1]["source_bytes"] += len(block)
                    blocks[-1]["rows"] += 1
        if sum(x["rows"] for x in blocks) != count:
            raise ValueError("COPY record count mismatch")
    return dict(
        contract="omi.cold-snapshot.v1",
        table=name,
        source_oid=oid,
        table_oid=table,
        xmax=xmax,
        publication=pub,
        as_of=stamp.isoformat(),
        before=str(day),
        timezone=zone,
        predicate=pred,
        columns=cols,
        rows=count,
        source_bytes=sum(x["source_bytes"] for x in blocks),
        blocks=blocks,
    )


def archive(name, day, publication):
    category, market, _ = SPEC[name]
    root = settings.cold_category_path(category).resolve(strict=True) / "datasets"
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve(strict=True) != root:
        raise ValueError("Dataset folder redirected")
    folder = root / market / name / publication / str(day)
    folder.mkdir(parents=True, exist_ok=True)
    if folder.resolve(strict=True) != folder:
        raise ValueError("Unexpected partition path")
    with publication_lock(folder):
        receipt = folder / "verified.json"
        if receipt.exists():
            meta = json.loads(receipt.read_bytes())
            if (
                meta["publication"] != publication
                or meta["table"] != name
                or meta["before"] != str(day)
                or meta["status"] != "verified"
                or not valid_files(folder, meta)
            ):
                raise ValueError("Verified snapshot identity mismatch")
            return meta
        if (
            min(shutil.disk_usage(folder).free, shutil.disk_usage(ROOT).free)
            < 32 * 1024**3
        ):
            raise RuntimeError("Insufficient workspace")
        scratch = ROOT / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch, prefix="cold-") as tmp:
            csv = Path(tmp) / "source.csv"
            meta = capture(name, day, publication, csv)
            print(name, "captured", meta["rows"], meta["source_bytes"], flush=True)
            return publish(csv, meta, folder)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--publication", required=True)
    p.add_argument("--before", type=date.fromisoformat, required=True)
    p.add_argument("--tables", choices=SPEC, nargs="+", required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if str(settings.postgres_publication_id) != args.publication:
        raise ValueError("Not the published database")
    result = {}
    for name in args.tables:
        try:
            result[name] = archive(name, args.before, args.publication)
            print(
                name,
                "verified",
                result[name]["rows"],
                result[name]["bytes"],
                flush=True,
            )
        except Exception as exc:
            result[name] = {"status": "failed", "type": type(exc).__name__}
            print(name, "failed", type(exc).__name__, flush=True)
        atomic_json(args.output, result)
    if any(r["status"] != "verified" for r in result.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
