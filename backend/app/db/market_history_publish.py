"""Build and verify TW/US Parquet from the immutable output of capture-market-history."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
import os
from uuid import uuid4

import duckdb

from app.db.market_history_files import atomic_json, file_hash, publication_lock

BAR = "market_intraday_bar"
LINE = "market_intraday_bar_lineage"
OBS = "us_intraday_observation_state"
DAY = "market_daily_price"
DAILY = (
    DAY,
    DAY + "_revision",
    DAY + "_lineage",
    DAY + "_reconciliation",
    "us_daily_price",
)
TABLES = (*DAILY, BAR, LINE, OBS)
US = "'NASDAQ','NYSE','US','NYSE ARCA','NYSE AMERICAN','CBOE BZX','NASDAQ_INDEX','DJI_INDEX','SP_INDEX','CBOE_INDEX'"


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def rows(db, sql, args=()):
    cur = db.execute(sql, args)
    names = [x[0] for x in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def stage_source(db, run, name, spec):
    receipt = db.execute("SELECT n FROM imported WHERE tbl=?", [name]).fetchone()
    if receipt:
        if receipt[0] != spec["rows"]:
            raise ValueError("Capture row count changed")
        return
    file = run / (name + ".csv")
    if file.stat().st_size != spec["bytes"]:
        raise ValueError(f"Capture length mismatch: {name}")
    columns = (
        "{"
        + ",".join(literal(k) + ":" + literal(v) for k, v in spec["columns"].items())
        + "}"
    )
    db.execute("BEGIN")
    try:
        db.execute(
            f"""CREATE TABLE {name} AS SELECT * FROM read_csv(?,columns={columns},
            header=true, auto_detect=false, delim=',',quote='"',escape='"',nullstr='\\N',
            allow_quoted_nulls=false,parallel=true,strict_mode=true)""",
            [str(file)],
        )
        count = db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        if count != spec["rows"]:
            raise ValueError(f"Source count mismatch: {name}")
        db.execute("INSERT INTO imported VALUES (?,?)", [name, count])
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def source_relation(db, name, cutoff, run, capture):
    if name in (BAR, LINE, OBS):
        if not db.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE table_name='bar_scope'"
        ).fetchone()[0]:
            evidence = run / "venue-F.json"
            db.execute("CREATE TEMP TABLE f_instrument(symbol VARCHAR)")
            if evidence.exists():
                ref = json.loads(evidence.read_text("utf-8-sig"))
                if (ref["snapshot"], ref["publication"]) != (
                    capture["snapshot"],
                    capture["publication"],
                ):
                    raise ValueError("Instrument evidence has different snapshot")
                members = ref["rows"]
                if isinstance(members, dict):
                    if not isinstance(members.get("value"), list) or members.get(
                        "Count"
                    ) != len(members["value"]):
                        raise ValueError("Malformed instrument membership receipt")
                    members = members["value"]
                symbols = [
                    (r["symbol"],)
                    for r in members
                    if r["exchange"] == "F"
                    and r["listing_source"] == "nasdaq_trader"
                    and r["asset_type"] in ("stock", "ETF", "etf")
                ]
                if symbols:
                    db.executemany("INSERT INTO f_instrument VALUES (?)", symbols)
            db.execute(f"""CREATE TABLE bar_scope AS WITH markets AS (
                SELECT b.id,b.stock_id,b.provider,b.market,b.canonical_market,b.venue,b.interval,
                       b.instrument_type,b.source,b.bar_time,CASE
                WHEN b.market IN ('TWSE','TPEX') AND coalesce(b.canonical_market,'TW')='TW' THEN 'TW'
                WHEN b.market IN ({US}) AND coalesce(b.canonical_market,'US')='US' THEN 'US'
                WHEN b.market='F' AND coalesce(b.canonical_market,'US')='US'
                  AND b.provider='alpaca' AND b.source='alpaca.sip.stock_bars.1m'
                  AND f.symbol IS NOT NULL THEN 'US'
                WHEN b.market IN ('JP','KR') THEN b.market ELSE 'UNCLASSIFIED' END AS region
                FROM {BAR} b LEFT JOIN f_instrument f ON f.symbol=b.stock_id)
                SELECT *, CAST(timezone(CASE WHEN region='TW' THEN 'Asia/Taipei'
                    WHEN region='US' THEN 'America/New_York' ELSE 'UTC' END,bar_time) AS DATE) AS session_day
                FROM markets""")
        key = "id" if name == BAR else "bar_id"
        return (
            f"{name} t LEFT JOIN bar_scope s ON s.id=t.{key}",
            "s.region",
            "s.session_day",
        )
    if name.endswith(("_lineage", "_reconciliation")):
        return (
            f"{name} t LEFT JOIN {DAY} p ON t.daily_price_id=p.id",
            "'TW'",
            "p.trade_date",
        )
    region = "US" if name == "us_daily_price" else "TW"
    return f"{name} t", literal(region), "t.trade_date"


def build_dataset(db, name, root, run, capture, ledger, checkpoint):
    capture_day = {
        region: db.execute(
            "SELECT CAST(timezone(?,?::TIMESTAMPTZ) AS DATE)", [zone, capture["as_of"]]
        ).fetchone()[0]
        for region, zone in [("TW", "Asia/Taipei"), ("US", "America/New_York")]
    }
    relation, region, day = source_relation(db, name, capture_day, run, capture)
    # Freeze only this local copy. Data without a definitive owner finality remains versioned.
    grain = "day" if name in (BAR, LINE, OBS) else "month"
    db.execute(f"""CREATE OR REPLACE TEMP VIEW src_window AS SELECT t.*, {region} AS _region,
        {day} AS _day, cast(date_trunc('{grain}',{day}) as date) AS _period FROM {relation}""")
    scope = rows(
        db,
        """SELECT coalesce(_region,'ORPHAN') AS region, CASE WHEN _day IS NULL THEN 'orphan'
        WHEN _region NOT IN ('TW','US') THEN 'outside_or_unclassified'
        WHEN _day>=CASE WHEN _region='TW' THEN ? ELSE ? END THEN 'hot' ELSE 'archive' END AS disposition,
        count(*) AS n FROM src_window GROUP BY ALL ORDER BY 1,2""",
        [capture_day["TW"], capture_day["US"]],
    )
    expected = capture["tables"][name]["rows"]
    if sum(r["n"] for r in scope) != expected:
        raise ValueError("Cardinality changed in scope join: " + name)
    if name == BAR:
        ledger["intraday_source_groups"] = rows(
            db,
            """SELECT region,market,canonical_market,venue,
            provider,source,interval,instrument_type,
            CASE WHEN region NOT IN ('TW','US') THEN 'outside_or_unclassified'
                 WHEN session_day>=CASE WHEN region='TW' THEN ? ELSE ? END THEN 'hot' ELSE 'archive' END disposition,
            count(*) n FROM bar_scope GROUP BY ALL ORDER BY ALL""",
            [capture_day["TW"], capture_day["US"]],
        )
        ledger["f_membership"] = rows(
            db,
            "SELECT region,stock_id,market,provider,source,count(*) n FROM bar_scope WHERE market='F' GROUP BY ALL ORDER BY ALL",
        )
        if sum(r["n"] for r in ledger["intraday_source_groups"]) != expected:
            raise ValueError("Source groups do not reconcile")
    ledger["datasets"][name] = {
        "snapshot_rows": expected,
        "scope": scope,
        "local_exclusive_cutoff": {k: str(v) for k, v in capture_day.items()},
        "columns": capture["tables"][name]["columns"],
    }
    ledger["datasets"][name]["table_oid"] = json.loads(
        (run / "table-oids.json").read_text()
    )[name]
    checkpoint()
    # A local sorted relation gives verification zone maps without rescanning PostgreSQL.
    ref = "ref_" + name
    if not db.execute(
        "select count(*) from duckdb_tables() where table_name=?", [ref]
    ).fetchone()[0]:
        db.execute(
            f"""CREATE TABLE {ref} AS SELECT * FROM src_window WHERE _region IN ('TW','US')
            AND _day < CASE WHEN _region='TW' THEN ? ELSE ? END
            ORDER BY _region,_period""",
            [capture_day["TW"], capture_day["US"]],
        )
    parts = db.execute(
        f"SELECT _region,_period,count(*) FROM {ref} GROUP BY ALL ORDER BY 1,2"
    ).fetchall()
    if sum(x[2] for x in parts) != sum(
        r["n"] for r in scope if r["disposition"] == "archive"
    ):
        raise ValueError("Eligible cardinality differs")
    keys = (
        ("bar_id",)
        if name == OBS
        else ("id", "raw_result_id")
        if name == DAY + "_revision"
        else ("id",)
    )
    key = ",".join(keys)
    pk = f"({key})" if len(keys) > 1 else key
    join_key = " AND ".join(f"a.{k}=b.{k}" for k in keys)
    if name in (BAR, LINE) or "finalization" in capture["tables"][name]["columns"]:
        if "finalization" in capture["tables"][name]["columns"]:
            ledger["datasets"][name]["source_finalization"] = rows(
                db,
                f"select _region region, finalization, count(*) n from {ref} group by all order by all",
            )
    for country, period, n in parts:
        period = period.isoformat()
        token = f"{country}/{name}/{period}"
        old = ledger["partitions"].get(token)
        if old:
            file = root / old["path"]
            if (
                file.is_file()
                and file.stat().st_size == old["bytes"]
                and file_hash(file) == old["sha256"]
            ):
                continue
        folder = root / country / name / ("period=" + period)
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / ("." + uuid4().hex + ".partial")
        sql = f"SELECT * EXCLUDE(_region,_day,_period) FROM {ref} WHERE _region={literal(country)} AND _period=DATE {literal(period)}"
        sortcols = (
            "stock_id,bar_time,id"
            if name == BAR
            else ("symbol,trade_date,id" if name == "us_daily_price" else key)
        )
        db.execute(
            f"COPY ({sql} ORDER BY {sortcols}) TO {literal(tmp)} (FORMAT PARQUET,COMPRESSION ZSTD,ROW_GROUP_SIZE 16384)"
        )
        # Counts plus a full outer join on the PK compare every nullable typed value and every key.
        count, unique = db.execute(
            f"SELECT count(*),count(distinct {pk}) FROM read_parquet(?,hive_partitioning=false)",
            [str(tmp)],
        ).fetchone()
        if (count, unique) != (n, n):
            raise ValueError(f"PK or row count mismatch: {token}")
        diff = db.execute(
            f"""SELECT count(*) FROM ({sql}) a FULL JOIN
             read_parquet(?,hive_partitioning=false) b ON {join_key}
             WHERE a IS DISTINCT FROM b""",
            [str(tmp)],
        ).fetchone()[0]
        if diff:
            raise ValueError(f"Typed row mismatch: {token}")
        with tmp.open("r+b") as completed:
            os.fsync(completed.fileno())
        digest = file_hash(tmp)
        file = folder / (digest + ".parquet")
        if file.exists():
            if file_hash(file) != digest:
                raise ValueError("Conflicting immutable partition")
            tmp.unlink()
        else:
            tmp.rename(file)
        s = file.stat()
        ledger["partitions"][token] = dict(
            path=file.relative_to(root).as_posix(),
            source_rows=n,
            rows=count,
            different_rows=diff,
            sha256=digest,
            bytes=s.st_size,
            mtime_ns=s.st_mtime_ns,
        )
        checkpoint()


def merge_refresh(root, capture, delta):
    from copy import deepcopy

    pointer = json.loads((root / "market-history.json").read_text("utf-8"))
    parent = (root / pointer["manifest"]).resolve(strict=True)
    if (
        parent.parent != (root / "manifests").resolve()
        or file_hash(parent) != pointer["sha256"]
    ):
        raise ValueError("Parent manifest identity mismatch")
    catalog = json.loads(parent.read_text("utf-8"))
    if (
        catalog["publication"] != delta["publication"]
        or catalog["source_oid"] != delta["source_oid"]
    ):
        raise ValueError("Refresh publication mismatch")
    if datetime.fromisoformat(pointer["as_of"]) > datetime.fromisoformat(
        delta["as_of"]
    ):
        raise ValueError("Older refresh cannot supersede a newer snapshot")
    if catalog["run_id"] == delta["run_id"]:
        return catalog
    scope = capture["refresh_scope"]
    region, day = scope["region"], date.fromisoformat(scope["day"])
    expected = {}
    for name in TABLES:
        if name not in (BAR, LINE, OBS) and (name == "us_daily_price") != (
            region == "US"
        ):
            continue
        period = day if name in (BAR, LINE, OBS) else day.replace(day=1)
        expected[f"{region}/{name}/{period}"] = name
    if set(delta["partitions"]) - expected.keys():
        raise ValueError("Refresh produced out-of-scope partitions")
    result = deepcopy(catalog)
    if "error_type" in result and result["status"] == "verified":
        result.setdefault("previous_failures", []).append(
            {
                "error_type": result.pop("error_type"),
                "recorded_in_generation": catalog["run_id"],
                "recovered": True,
            }
        )
    changes = {}
    for token, name in expected.items():
        previous = result["partitions"].pop(token, None)
        if (
            result["datasets"][name]["table_oid"]
            != delta["datasets"][name]["table_oid"]
        ):
            raise ValueError("Relation identity changed; a new baseline is required")
        current = delta["partitions"].get(token)
        if current:
            result["partitions"][token] = current
        changes[token] = {
            "old_sha256": previous["sha256"] if previous else None,
            "new_sha256": current["sha256"] if current else None,
            "new_rows": current["rows"] if current else 0,
        }
        result["datasets"][name]["local_exclusive_cutoff"][region] = delta["datasets"][
            name
        ]["local_exclusive_cutoff"][region]
    result.update(
        run_id=delta["run_id"],
        parent_manifest=pointer["manifest"],
        baseline_as_of=catalog.get("baseline_as_of", catalog["as_of"]),
        as_of=delta["as_of"],
        refresh_scope=scope,
        refresh_snapshot=delta["source_snapshot"],
        last_partition_changes=changes,
    )
    # Original full-table group counts describe baseline_as_of; current inventory
    # is the union of immutable partition receipts after the replacements above.
    return result


def publish(root, run, *, expected_parent=None):
    """Publish exactly one verified capture under the single maintenance lock."""
    run = run.resolve(strict=True)
    capture = json.loads((run / "capture.json").read_text("utf-8"))
    if capture["status"] != "captured":
        raise ValueError("Source capture incomplete")
    progress = run / "archive-progress.json"
    with publication_lock(root):
        if expected_parent is not None:
            active = json.loads((root / "market-history.json").read_bytes())
            if not capture.get("refresh_scope") or active["sha256"] != expected_parent:
                raise ValueError("Concurrent history publication")
        ledger = (
            json.loads(progress.read_text("utf-8"))
            if progress.is_file()
            else {
                "contract": "omi.market-history.v1",
                "run_id": run.name,
                "publication": capture["publication"],
                "source_oid": capture["database_oid"],
                "source_snapshot": capture["snapshot"],
                "as_of": capture["as_of"],
                "snapshot_xmax": capture["visibility"].split(":")[1],
                "datasets": {},
                "partitions": {},
            }
        )
        if (ledger["run_id"], ledger["source_snapshot"]) != (
            run.name,
            capture["snapshot"],
        ):
            raise ValueError("Different snapshot in progress file")
        if "error_type" in ledger:
            ledger.setdefault("previous_failures", []).append(
                {
                    "at": ledger.get("updated"),
                    "table": ledger.get("current"),
                    "error_type": ledger.pop("error_type"),
                }
            )
        pointer = root / "market-history.json"
        if ledger.get("status") == "verified" and pointer.is_file():
            active = json.loads(pointer.read_bytes())
            existing = (root / active["manifest"]).resolve(strict=True)
            if (
                existing.parent != (root / "manifests").resolve()
                or file_hash(existing) != active["sha256"]
            ):
                raise ValueError("Published manifest digest mismatch")
            if json.loads(existing.read_bytes())["run_id"] == run.name:
                # Published immutable snapshot. Maintenance of revised dates uses a
                # bounded new capture. A replay does not scan source tables or parquet.
                atomic_json(progress, ledger)
                return

        def checkpoint():
            ledger["updated"] = datetime.now(timezone.utc).isoformat()
            atomic_json(progress, ledger)

        try:
            with duckdb.connect(
                str(run / "archive.duckdb"),
                config={"threads": 3, "memory_limit": "3GB"},
            ) as db:
                db.execute("SET TimeZone='UTC'")
                db.execute("SET preserve_insertion_order=false")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS imported(tbl VARCHAR PRIMARY KEY,n BIGINT)"
                )
                for name in TABLES:
                    ledger.update(status="import", current=name)
                    checkpoint()
                    stage_source(db, run, name, capture["tables"][name])
                    ledger.update(status="verify_partitions")
                    checkpoint()
                    build_dataset(db, name, root, run, capture, ledger, checkpoint)
            ledger.update(status="verified", current=None)
            checkpoint()
            if capture.get("refresh_scope"):
                ledger = merge_refresh(root, capture, ledger)
            versions = root / "manifests"
            versions.mkdir(exist_ok=True)
            manifest = versions / (run.name + ".json")
            if manifest.exists():
                previous = json.loads(manifest.read_text("utf-8"))
                if previous["partitions"] != ledger["partitions"]:
                    raise ValueError("Manifest already published with different data")
            else:
                atomic_json(manifest, ledger)
            pointer = root / "market-history.json"
            if (
                pointer.exists()
                and json.loads(pointer.read_text("utf-8"))["as_of"] > ledger["as_of"]
            ):
                raise ValueError("Cannot replace a newer publication")
            atomic_json(
                pointer,
                dict(
                    contract=ledger["contract"],
                    publication=ledger["publication"],
                    as_of=ledger["as_of"],
                    manifest=manifest.relative_to(root).as_posix(),
                    sha256=file_hash(manifest),
                ),
            )
        except BaseException as e:
            ledger.update(status="failed", error_type=type(e).__name__)
            checkpoint()
            raise
