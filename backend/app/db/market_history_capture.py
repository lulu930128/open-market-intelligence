"""Capture the source relations for the history archive in one published, read-only snapshot."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo
from app.db.market_history_files import atomic_json as save

TABLES = (
    "market_daily_price",
    "market_daily_price_revision",
    "market_daily_price_lineage",
    "market_daily_price_reconciliation",
    "us_daily_price",
    "market_intraday_bar",
    "market_intraday_bar_lineage",
    "us_intraday_observation_state",
)
TYPES = {
    "integer": "INTEGER",
    "bigint": "BIGINT",
    "text": "VARCHAR",
    "character varying": "VARCHAR",
    "date": "DATE",
    "double precision": "DOUBLE",
    "boolean": "BOOLEAN",
    "timestamp with time zone": "TIMESTAMPTZ",
}


def now():
    return datetime.now(timezone.utc).isoformat()


def range_filter(table, region, day):
    if not region:
        return ""
    zone = ZoneInfo("Asia/Taipei" if region == "TW" else "America/New_York")
    if table in (
        "market_intraday_bar",
        "market_intraday_bar_lineage",
        "us_intraday_observation_state",
    ):
        start = datetime.combine(day, time.min, zone).isoformat()
        end = datetime.combine(day + timedelta(days=1), time.min, zone).isoformat()
        venues = (
            "'TWSE','TPEX'"
            if region == "TW"
            else "'NASDAQ','NYSE','US','NYSE ARCA','NYSE AMERICAN','CBOE BZX','NASDAQ_INDEX','DJI_INDEX','SP_INDEX','CBOE_INDEX','F'"
        )
        alias = "t" if table == "market_intraday_bar" else "b"
        pred = f"{alias}.bar_time >= TIMESTAMPTZ '{start}' AND {alias}.bar_time < TIMESTAMPTZ '{end}' AND {alias}.market IN ({venues})"
        if table != "market_intraday_bar":
            pred = f"EXISTS (SELECT 1 FROM omi.market_intraday_bar b WHERE b.id=t.bar_id AND {pred})"
        return " WHERE " + pred
    if (table == "us_daily_price") != (region == "US"):
        return " WHERE false"
    start = day.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    pred = f"trade_date >= DATE '{start}' AND trade_date < DATE '{end}'"
    if table.endswith(("_lineage", "_reconciliation")):
        pred = f"EXISTS (SELECT 1 FROM omi.market_daily_price p WHERE p.id=t.daily_price_id AND {pred})"
    return " WHERE " + pred


def direct_copy(db, snap, name, predicate, target):
    """Reuse the read-only PG session and role, never invoke an external database client."""
    from sqlalchemy import text

    db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    db.execute(text("SET LOCAL extra_float_digits=3"))
    db.execute(text("SET LOCAL lock_timeout='3s'"))
    db.execute(text("SET LOCAL statement_timeout='75s'"))
    query = (
        f"COPY (SELECT t.*,xmin::text AS _source_xmin FROM omi.{name} t{predicate}) "
        "TO STDOUT WITH (FORMAT CSV, HEADER, NULL '\\N', ENCODING 'UTF8')"
    )
    with (
        db.connection().connection.driver_connection.cursor() as cur,
        target.open("xb", buffering=4 * 1024 * 1024) as out,
    ):
        with cur.copy(query) as blocks:
            for block in blocks:
                out.write(block)
        count = cur.rowcount
        out.flush()
        os.fsync(out.fileno())
    expected = db.execute(
        text(f"SELECT count(*) FROM omi.{name} t{predicate}")
    ).scalar_one()
    if count >= 0 and count != expected:
        raise ValueError("Unexpected COPY row count")
    return expected


def capture(
    root: Path,
    run: Path,
    expected_publication: str,
    region,
    day: date | None,
    *,
    database=None,
    copy_rows=direct_copy,
):
    if region not in (None, "TW", "US") or bool(day) != bool(region):
        raise ValueError("Invalid history scope")
    run.mkdir(parents=True, exist_ok=False)
    from app.db.session import SessionLocal, engine
    from sqlalchemy import text

    state = {
        "status": "capturing",
        "started": now(),
        "pid": os.getpid(),
        "source_root": str(root),
        "run_id": run.name,
        "tables": {},
    }
    try:
        if engine.dialect.name != "postgresql" or (
            database and engine.url.database != database
        ):
            raise ValueError("Published source database mismatch")
        with SessionLocal() as db:
            db.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
            binding = db.execute(
                text("""
                SELECT publication_id::text,revision,database_oid::text,
                       (SELECT oid::text FROM pg_database WHERE datname=current_database()),
                       pg_export_snapshot(),pg_current_snapshot()::text,transaction_timestamp()
                FROM omi_release.main_publication
            """)
            ).one()
            publication, revision, oid, actual, snap, visibility, asof = binding
            if (
                publication != expected_publication
                or oid != actual
                or not re.fullmatch(r"[A-F0-9-]+", snap)
            ):
                raise ValueError("Snapshot publication identity mismatch")
            state.update(
                publication=publication,
                revision=revision,
                database_oid=oid,
                snapshot=snap,
                visibility=visibility,
                as_of=asof.isoformat(),
            )
            if region:
                zone = ZoneInfo("Asia/Taipei" if region == "TW" else "America/New_York")
                if day >= asof.astimezone(zone).date():
                    raise ValueError("Refresh requires an elapsed local calendar date")
                state["refresh_scope"] = {"region": region, "day": str(day)}
            instruments = db.execute(
                text("""SELECT symbol,exchange,asset_type,listing_source
                FROM omi.us_stock_master WHERE exchange='F' AND listing_source='nasdaq_trader' ORDER BY symbol""")
            ).mappings()
            save(
                run / "venue-F.json",
                dict(
                    snapshot=snap,
                    publication=publication,
                    rows=[dict(r) for r in instruments],
                ),
            )
            identifiers = db.execute(
                text("""SELECT relname,oid::text FROM pg_class
                WHERE relnamespace='omi'::regnamespace AND relkind='r'""")
            )
            save(run / "table-oids.json", dict(identifiers.all()))
            for name in TABLES:
                columns = db.execute(
                    text("""
                    SELECT column_name,data_type FROM information_schema.columns
                    WHERE table_schema='omi' AND table_name=:name ORDER BY ordinal_position
                """),
                    {"name": name},
                ).all()
                if not columns or any(t not in TYPES for _, t in columns):
                    raise ValueError(f"Unsupported column contract in {name}")
                state.update(current=name)
                save(run / "capture-progress.json", state)
                # An independent count in the same snapshot detects truncation of the COPY stream.
                # READ ONLY and SET TRANSACTION SNAPSHOT apply before any table access.
                predicate = range_filter(name, region, day)
                target = run / (name + ".csv")
                count = copy_rows(db, snap, name, predicate, target)
                state["tables"][name] = {
                    "rows": count,
                    "bytes": target.stat().st_size,
                    "columns": {k: TYPES[t] for k, t in columns}
                    | {"_source_xmin": "VARCHAR"},
                    "completed": now(),
                }
                save(run / "capture-progress.json", state)
        state.update(status="captured", completed=now(), current=None)
        save(run / "capture.json", state)
        return state
    except BaseException as err:
        state.update(
            status="failed",
            error=type(err).__name__,
            detail=str(err) if type(err) in (RuntimeError, ValueError) else None,
        )
        raise
    finally:
        save(run / "capture-progress.json", state)
