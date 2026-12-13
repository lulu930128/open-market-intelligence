"""Compare a Git baseline and working tree on generated file-backed WAL data."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import timedelta
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from types import ModuleType

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

from app.db.models import (
    Base, FetchLog, MarketIntradayBar, MarketIntradayBarLineage, RawFetchResult,
    SourceRegistry, StockMaster, TaiwanTechnicalInputRevision, USIntradayObservationState,
)
from app.db.session import SessionLocal
from app.us_market.intraday_transaction import USIntradayBarTransaction
from test_us_intraday_receipt_ordering import _batch


ROOT = Path(__file__).resolve().parents[2]
TRANSACTION_PATH = "backend/app/us_market/intraday_transaction.py"


def baseline_owner(revision):
    source = subprocess.check_output(["git", "show", f"{revision}:{TRANSACTION_PATH}"], cwd=ROOT)
    module = ModuleType("omi_intraday_benchmark_baseline")
    sys.modules[module.__name__] = module
    exec(compile(source, TRANSACTION_PATH, "exec"), module.__dict__)
    return module.USIntradayBarTransaction


def fixture_engine(path, raw_rows):
    engine = create_engine(f"sqlite+pysqlite:///{path.as_posix()}", poolclass=NullPool)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
    spec = importlib.util.spec_from_file_location("omi_benchmark_triggers",
        ROOT / "backend/alembic/versions/20261006_0091_tw_intraday_revision.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as connection:
        Base.metadata.create_all(connection, tables=[model.__table__ for model in (
            SourceRegistry, FetchLog, RawFetchResult, MarketIntradayBar, MarketIntradayBarLineage,
            USIntradayObservationState, TaiwanTechnicalInputRevision, StockMaster,
        )])
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        # Reproduce the observed no-statistics, source-index-first plan.
        # Recreate the fixture index with its identical name and key.
        source_index = next(index for index in RawFetchResult.__table__.indexes
                            if index.name == "ix_raw_fetch_result_source_id")
        source_index.drop(connection)
        source_index.create(connection)
    receipt = _batch(0, "100")[1].receipts[0]
    with SessionLocal(bind=engine) as db:
        source, _, _ = USIntradayBarTransaction(db)._raw.source_and_raw(receipt)
        payload = '{"archive":"' + ("0123456789" * 817) + '"}'
        for offset in range(0, raw_rows, 500):
            db.execute(RawFetchResult.__table__.insert(), [
                {"source_id": source.id, "content_hash": f"{i:064x}", "raw_text": payload,
                 "parser_version": receipt.parser_version, "fetched_at": receipt.fetched_at}
                for i in range(offset, min(raw_rows, offset + 500))
            ])
        db.commit()
    return engine


def acquisition(tick, count, offset, price):
    payload = json.dumps({"tick": tick, "offset": offset, "data": "0123456789" * 13_100})
    requirement, result = _batch(tick, price, payload=payload)
    first = result.observations[0]
    fetched_at = first.start_at + timedelta(minutes=offset + count, seconds=tick)
    bars = []
    for i in range(count):
        start = first.start_at + timedelta(minutes=offset + i)
        bars.append(first.model_copy(update={
            "start_at": start,
            "end_at": start + timedelta(minutes=1),
            "lineage": first.lineage.model_copy(update={"event_at": start, "fetched_at": fetched_at}),
        }))
    request = requirement.request.model_copy(update={"start_at": bars[0].start_at, "end_at": bars[-1].end_at,
                                                     "max_bars": count})
    receipt = result.receipts[0].model_copy(update={"fetched_at": fetched_at})
    return requirement.model_copy(update={"request": request, "requested_at": fetched_at}), replace(
        result, observations=tuple(bars), receipts=(receipt,)
    )


def measure(engine, owner, data, *, explain=False):
    times = {}
    raw_lookup = []
    sql_calls = 0

    def before(_connection, _cursor, statement, _parameters, _context, _many):
        nonlocal sql_calls
        sql_calls += 1
        if statement == "BEGIN IMMEDIATE":
            times["begin"] = perf_counter()
        if statement.startswith("SELECT") and "FROM raw_fetch_result" in statement:
            times["raw_lookup_started"] = perf_counter()

    def after(_connection, _cursor, statement, parameters, _context, _many):
        if statement == "BEGIN IMMEDIATE":
            times["acquired"] = perf_counter()
        if statement.startswith("SELECT") and "FROM raw_fetch_result" in statement:
            times["raw_lookup_seconds"] = perf_counter() - times["raw_lookup_started"]
            if explain:
                raw_lookup.append((statement, parameters))

    def after_commit(_session):
        times["released"] = perf_counter()

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        with SessionLocal(bind=engine) as db:
            event.listen(db, "after_commit", after_commit)
            start = perf_counter()
            summary = owner(db).persist_bar_acquisition(*data)
            wall = perf_counter() - start
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    assert summary.committed
    plan = None
    if raw_lookup:
        ((sql, parameters),) = raw_lookup
        with engine.connect() as connection:
            plan = [row[3] for row in connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)]
    return {
        "hold_ms": 1000 * (times["released"] - times["acquired"]),
        "admission_ms": 1000 * (times["acquired"] - times["begin"]),
        "wall_ms": 1000 * wall,
        "raw_lookup_execute_ms": 1000 * times["raw_lookup_seconds"],
        "input_bars_per_second": len(data[1].observations) / wall,
        "sql_calls": sql_calls,
        "raw_index_plan": plan,
        "receipts_written": summary.receipts_written,
        "observations_written": summary.observations_written,
        "observations_unchanged": summary.observations_unchanged,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline_commit")
    parser.add_argument("--raw-rows", type=int, default=12_000)
    parser.add_argument("--bars", type=int, default=1001)
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{7,40}", args.baseline_commit):
        parser.error("baseline_commit must be a local Git commit hash")
    if not (0 <= args.raw_rows <= 24_000 and 1 <= args.bars <= 2000 and 1 <= args.repeats <= 12):
        parser.error("fixture limits: 0–24000 raw rows, 1–2000 bars, 1–12 repetitions")
    owners = {"before": baseline_owner(args.baseline_commit), "after": USIntradayBarTransaction}
    phases = ("new_bars", "same_values_new_receipt", "exact_replay", "price_revision")
    samples = {name: {phase: [] for phase in phases} for name in owners}
    with TemporaryDirectory(prefix="omi-writer-benchmark-") as directory:
        engines = {name: fixture_engine(Path(directory) / f"{name}.db", args.raw_rows) for name in owners}
        try:
            for repeat in range(args.repeats):
                offset = repeat * args.bars
                original = acquisition(1, args.bars, offset, "100")
                equivalent = acquisition(2, args.bars, offset, "100")
                revision = acquisition(3, args.bars, offset, "110")
                for phase, data in zip(phases, (original, equivalent, equivalent, revision), strict=True):
                    order = tuple(owners) if repeat % 2 == 0 else tuple(reversed(owners))
                    for name in order:
                        result = measure(engines[name], owners[name], data, explain=repeat == 0)
                        assert result["receipts_written"] == int(phase != "exact_replay")
                        written = args.bars if phase in ("new_bars", "price_revision") else 0
                        assert result["observations_written"] == written
                        assert result["observations_unchanged"] == args.bars - written
                        samples[name][phase].append(result)
        finally:
            for engine in engines.values():
                engine.dispose()
    summary = {}
    for name, phase_results in samples.items():
        summary[name] = {}
        for phase, runs in phase_results.items():
            summary[name][phase] = {
                **{f"{key}_median": round(median(run[key] for run in runs), 3)
                   for key in ("hold_ms", "admission_ms", "wall_ms", "raw_lookup_execute_ms",
                               "input_bars_per_second", "sql_calls")},
                "hold_ms_max": round(max(run["hold_ms"] for run in runs), 3),
                "raw_index_plan": runs[0]["raw_index_plan"],
            }
    print(json.dumps({"baseline_commit": args.baseline_commit, "sqlite": sqlite3.sqlite_version,
                      "fixture": vars(args), "summary": summary}, indent=2))


if __name__ == "__main__":
    main()
