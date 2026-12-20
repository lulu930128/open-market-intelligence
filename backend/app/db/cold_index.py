"""Versioned membership for the registered cold tables. Only maintenance writes here."""

from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import os

from sqlalchemy import text
from app.config import PROJECT_ROOT, settings
from app.db.cold_tables import (
    SPEC,
    ZONES,
    predicate,
    literal,
    publish_block,
    valid_files,
)
from app.db.market_history_files import atomic_json, file_hash, publication_lock
from app.db.market_history_staging import history_staging
from app.db.session import SessionLocal

CONTRACT = "omi.cold-index.v1"


def table_root(name):
    category, market, _ = SPEC[name]
    root = settings.cold_category_path(category).resolve(strict=True)
    path = root / "datasets" / market / name / str(settings.postgres_publication_id)
    if (
        not settings.postgres_publication_id
        or path.resolve(strict=True) != path
        or not path.is_relative_to(root)
    ):
        raise ValueError("Redirected table")
    return path


def checked(root, item):
    path = root / item["path"]
    sha = item["sha256"]
    if (
        not path.is_relative_to(root)
        or len(sha) != 64
        or any(c not in "0123456789abcdef" for c in sha)
        or path.name != sha + ".parquet"
        or path.resolve(strict=True) != path
    ):
        raise ValueError("Unexpected file")
    st = path.stat()
    if (st.st_size, st.st_mtime_ns) != (item["bytes"], item["mtime_ns"]):
        raise ValueError("Changed file")
    return str(path)


def catalog(name):
    root = table_root(name)
    ptr = root / "index.json"
    if ptr.resolve(strict=True) != ptr:
        raise ValueError("Invalid pointer")
    pointer = json.loads(ptr.read_bytes())
    file = root / "versions" / (pointer["sha256"] + ".json")
    if (
        file.parent != root / "versions"
        or file.resolve(strict=True) != file
        or file_hash(file) != pointer["sha256"]
    ):
        raise ValueError("Unverified inventory")
    meta = json.loads(file.read_bytes())
    if (
        meta["table"] != name
        or meta["contract"] != CONTRACT
        or meta["publication"] != str(settings.postgres_publication_id)
        or meta["status"] != "verified"
    ):
        raise ValueError("Invalid table identity")
    return root, meta


def register(root, file):
    return dict(
        path=file.relative_to(root).as_posix(),
        bytes=file.stat().st_size,
        mtime_ns=file.stat().st_mtime_ns,
        sha256=file.stem,
    )


def initial(root, name):
    receipts = sorted(root.glob("????-??-??/verified.json"))
    if len(receipts) != 1:
        raise ValueError("Expected a single verified baseline")
    receipt = receipts[0]
    if receipt.resolve(strict=True) != receipt:
        raise ValueError("Redirected receipt")
    v = json.loads(receipt.read_bytes())
    if (
        v["contract"] != "omi.cold-snapshot.v1"
        or v["table"] != name
        or v["publication"] != root.name
        or v["status"] != "verified"
        or v["different_rows"]
        or v["distinct_keys"] != v["rows"]
        or not valid_files(receipt.parent, v)
    ):
        raise ValueError("Wrong baseline")
    parts = [
        register(root, receipt.parent / item["file"]) for item in v.get("parts", [v])
    ]
    return {
        k: v[k]
        for k in (
            "table",
            "before",
            "columns",
            "source_oid",
            "table_oid",
            "xmax",
            "publication",
            "rows",
        )
    } | dict(files=parts)


def materialize_old(db, root, old, key):
    if "index" in old:
        path = checked(root, old["index"])
        if file_hash(Path(path)) != old["index"]["sha256"]:
            raise ValueError("Damaged index")
        db.execute(
            f"create view prior as select * from read_parquet({literal(path)},hive_partitioning=false)"
        )
    else:
        files = [checked(root, item) for item in old["files"]]
        db.execute("create table paths(filename varchar,slot integer)")
        db.executemany(
            "insert into paths values (?,?)", [(f, i) for i, f in enumerate(files)]
        )
        db.execute(
            f"""create table prior as select {key} as pk, _source_xmin::bigint as ver, slot
            from read_parquet(?,filename=true,hive_partitioning=false) join paths using(filename)""",
            [files],
        )
    if db.execute("select count(*) from prior").fetchone()[0] != old["rows"]:
        raise ValueError("Wrong prior membership")


def capture_changes(pg, db, work, meta, day, key):
    name = meta["table"]
    pg.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    pg.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    pg.execute(text("SET LOCAL extra_float_digits=3"))
    pg.execute(text("SET LOCAL lock_timeout='3s'"))
    pg.execute(text("SET LOCAL statement_timeout='180s'"))
    pub, oid, actual, table, xmax, stamp = pg.execute(
        text("""select publication_id::text,database_oid::text,
        (select oid::text from pg_database where datname=current_database()),to_regclass(:rel)::oid::text,
        pg_snapshot_xmax(pg_current_snapshot())::text,transaction_timestamp() from omi_release.main_publication"""),
        dict(rel="omi." + name),
    ).one()
    if (
        pub != meta["publication"]
        or actual != oid
        or oid != meta["source_oid"]
        or table != meta["table_oid"]
        or not 0 <= int(xmax) - int(meta["xmax"]) < 2**31
        or day < date.fromisoformat(meta["before"])
        or day > stamp.astimezone(ZoneInfo(ZONES.get(SPEC[name][1], "UTC"))).date()
    ):
        raise ValueError("Publication, epoch or date changed")
    columns = dict(
        pg.execute(
            text("""select column_name,data_type from information_schema.columns
          where table_schema='omi' and table_name=:name order by ordinal_position"""),
            dict(name=name),
        ).all()
    )
    if columns != meta["columns"]:
        raise ValueError("Schema drift")
    where = predicate(name, day)
    source = work / "membership.csv"
    expected = pg.execute(
        text(f"select count(*) from omi.{name} t where {where}")
    ).scalar_one()
    with pg.connection().connection.driver_connection.cursor() as cur:
        with (
            source.open("xb") as out,
            cur.copy(
                f"COPY (SELECT t.{key},t.xmin::text FROM omi.{name} t WHERE {where}) TO STDOUT WITH (FORMAT CSV)"
            ) as copy,
        ):
            for data in copy:
                out.write(data)
        kind = "VARCHAR" if key == "revision_id" else "BIGINT"
        db.execute(f"create table incoming(pk {kind},ver bigint)")
        if expected:
            db.execute(
                f"COPY incoming FROM {literal(source)} (FORMAT CSV,HEADER FALSE)"
            )
        if db.execute(
            "select count(*),count(distinct pk) from incoming"
        ).fetchone() != (expected, expected):
            raise ValueError("Source membership mismatch")
        ids = db.execute(
            "select pk from incoming anti join prior using(pk,ver) order by pk"
        ).fetchall()
        blocks = []
        for start in range(0, len(ids), 4000):
            chunk = ids[start : start + 4000]
            sql = f"""COPY (SELECT t.*, t.xmin::text as _source_xmin FROM omi.{name} t WHERE t.{key}=ANY(%s))
                TO STDOUT WITH (FORMAT CSV, HEADER, NULL '\\N', ENCODING 'UTF8')"""
            with cur.copy(sql, ([r[0] for r in chunk],)) as messages:
                it = iter(messages)
                header = bytes(next(it))
                out = None
                try:
                    for data in it:
                        if out is None or out.tell() >= 96 * 1024**2:
                            if out is not None:
                                out.close()
                            file = work / f"delta-{len(blocks)}.csv"
                            out = file.open("xb")
                            out.write(header)
                            blocks.append(dict(file=file, rows=0))
                        out.write(data)
                        blocks[-1]["rows"] += 1
                finally:
                    if out is not None:
                        out.close()
    if sum(r["rows"] for r in blocks) != len(ids):
        raise ValueError("Delta row count")
    meta.update(
        as_of=stamp.isoformat(),
        before=str(day),
        xmax=xmax,
        rows=expected,
        changed=len(ids),
        predicate=where,
    )
    return blocks


def advance(name, day, *, refresh=False):
    import duckdb

    root = table_root(name)
    key = "revision_id" if SPEC[name][1] == "proposals" else "id"
    with publication_lock(root):
        pointer = root / "index.json"
        meta = catalog(name)[1] if pointer.exists() else initial(root, name)
        if "index" in meta and meta["before"] == str(day) and not refresh:
            return meta
        folder = root / "versions"
        folder.mkdir(exist_ok=True)
        if folder.resolve(strict=True) != folder:
            raise ValueError("Redirected versions")
        with history_staging(PROJECT_ROOT, prefix="cold-index-") as tmp:
            work = Path(tmp)
            with duckdb.connect(
                config={
                    "threads": 2,
                    "memory_limit": "2200MB",
                    "temp_directory": str(work / "spill"),
                }
            ) as db:
                materialize_old(db, root, meta, key)
                with SessionLocal() as pg:
                    blocks = capture_changes(pg, db, work, meta, day, key)
                db.execute("create table available as select * from prior")
                for block in blocks:
                    result = publish_block(
                        block["file"],
                        dict(columns=meta["columns"], rows=block["rows"]),
                        folder,
                    )
                    file = folder / result["file"]
                    db.execute(
                        f"insert into available select {key},_source_xmin::bigint,? from read_parquet(?,hive_partitioning=false)",
                        [len(meta["files"]), str(file)],
                    )
                    meta["files"].append(register(root, file))
                out = folder / (work.name + ".partial")
                db.execute(f"""copy (select pk,ver,slot from incoming join available using(pk,ver) order by pk)
                 to {literal(out)} (FORMAT PARQUET,COMPRESSION ZSTD,ROW_GROUP_SIZE 16384)""")
                if db.execute(
                    "select count(*),count(distinct pk) from read_parquet(?)",
                    [str(out)],
                ).fetchone() != (meta["rows"], meta["rows"]):
                    raise ValueError("Incomplete membership")
                with out.open("rb+") as f:
                    os.fsync(f.fileno())
                digest = file_hash(out)
                dest = folder / (digest + ".parquet")
                if not dest.exists():
                    os.link(out, dest)
                if file_hash(dest) != digest:
                    raise ValueError("Index readback")
                out.unlink()
                meta.update(
                    contract=CONTRACT, index=register(root, dest), status="verified"
                )
        tmpfile = folder / (work.name + ".json")
        atomic_json(tmpfile, meta)
        sha = file_hash(tmpfile)
        tmpfile.rename(folder / (sha + ".json"))
        atomic_json(pointer, dict(sha256=sha))
        return meta
