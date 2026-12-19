"""Bounded, restart-resumable producer for persisted technical geometry."""
from __future__ import annotations

from datetime import date, datetime, timezone
from collections import Counter
from bisect import bisect_right
from itertools import zip_longest
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from math import isfinite
from time import monotonic
from threading import Lock
from typing import Any, Callable, NamedTuple

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from app.config import settings
from app.db.session import SessionLocal
from app.db.write_coordination import is_sqlite_locked_error
from app.db.models import TaiwanPriceMapSnapshot
from app.market.price_map_snapshot_repository import (
    read_price_map_universe, snapshot_storage_available, read_price_map_external_revision,
    read_input_revisions, read_price_map_snapshots, snapshot_matches, read_price_map_dependency_fingerprint,
    price_map_target_state_changed, read_price_map_publication_targets, superseded_regular_map_tokens,
)
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.trading_calendar import TAIWAN_TZ
from app.market.price_map_snapshot_transaction import (claim_price_map_snapshot, fail_price_map_snapshot,
    publish_price_map_snapshot, refresh_snapshot_revision_hints, snapshot_claim_skip_reason,
    recovered_publication_write)
from app.market.tw_bar_service import taiwan_bar_read_scope
from app.market.stock_price_map import build_tw_stock_price_map
from app.market.stock_price_map_schemas import METHODOLOGY_VERSION
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.taiwan_rules import expected_daily_research_date
from app.jobs.taiwan_historical_input_repair import (
    historical_repair_candidate, admit_taiwan_historical_input_repair,
    read_pending_historical_repair_stocks, continue_existing_historical_input_repair,
)

logger = logging.getLogger(__name__)
# In-memory rotation hints; publication, claims and repair obligations stay durable.
_repair_after_stock = ""
_build_deferred = False
# A busy failure can prevent even its receipt from being written. Another tick
# in this process may reclaim only that exact abandoned token. After a process
# exit the durable lease continues to protect other workers.
_unrecorded_busy = {}
_unrecorded_lock = Lock()


def _publish_or_reconcile(session_factory, *, stock_id, timeframe, token, payload, fingerprint_args,
                          generation, corporate_revision, built_at, clock, report):
    table = TaiwanPriceMapSnapshot
    receipt = select(table.status).where(table.stock_id == stock_id, table.timeframe == timeframe,
                                         table.claim_token == token)

    def publish(previous_busy):
        current_external = read_price_map_external_revision()
        params = get_technical_analysis_parameters()
        committed_at = clock()
        raw_target = (payload.get("candidate") or {}).get("target_trade_date")
        target = date.fromisoformat(str(raw_target)[:10]) if raw_target else None
        phase_changed = price_map_target_state_changed(target, built_at, committed_at)
        with session_factory() as reader:
            current_generation = read_input_revisions(reader, [stock_id]).get(stock_id, 0)
            dirty = (current_generation, current_external) != (generation, corporate_revision)
            same = not phase_changed and expected_daily_research_date(now=committed_at) == fingerprint_args["basis_date"]
            if same and dirty:
                fingerprint = read_price_map_dependency_fingerprint(reader, **fingerprint_args, cutoff=committed_at)
                same = fingerprint == payload["dependency_fingerprint"] and read_price_map_external_revision() == current_external
        with session_factory() as db:
            with recovered_publication_write(db, previous_busy=previous_busy):
                published = same and publish_price_map_snapshot(db, stock_id=stock_id, timeframe=timeframe,
                    token=token, payload=payload, parameters=params, corporate_revision=current_external,
                    verified_input_revision=current_generation, now=committed_at)
                if not published:
                    fail_price_map_snapshot(db, stock_id=stock_id, timeframe=timeframe, token=token,
                                            now=committed_at, error_code="INPUT_REVISION_SUPERSEDED")
                status = db.scalar(receipt)
            db.commit()
        return status

    replayed = False
    while True:
        try:
            status = publish(replayed)
        except DBAPIError as error:
            # Reconcile every acknowledgement, including the recovery commit.
            with session_factory() as db:
                status = db.scalar(receipt)
            if status == "building":
                if replayed or not is_sqlite_locked_error(error):
                    raise
                replayed = True
                continue
        if replayed and status in {"ready", "empty", "partial"}:
            report["busy_publications_recovered"] += 1
        return status


class _Equivalent(NamedTuple):
    generation: int
    fingerprint: str


def _map_projection(db, args, now, builder, *, previous_token=None):
    with taiwan_bar_read_scope():
        stock_id = args["stock_id"]
        generation = read_input_revisions(db, [stock_id]).get(stock_id, 0)
        fingerprint = read_price_map_dependency_fingerprint(db, **args, cutoff=now)
        if previous_token:
            table = TaiwanPriceMapSnapshot
            previous = db.scalar(select(table.payload_json).where(
                table.stock_id == stock_id, table.timeframe == args["timeframe"], table.claim_token == previous_token))
            if previous and json.loads(previous).get("dependency_fingerprint") == fingerprint:
                return _Equivalent(generation, fingerprint)
        payload = builder(db=db, stock_id=stock_id, timeframe=args["timeframe"],
                          now=now, parameters=args["parameters"])
        return generation, {**payload, "dependency_fingerprint": fingerprint}


def _read_map_projection(publication, args, now, external, fingerprint_only=False, previous_token=None):
    from app.jobs.postgres_readers import snapshot_session
    with snapshot_session(publication) as db:
        if read_price_map_external_revision() != external:
            return None
        if fingerprint_only:
            result = (read_input_revisions(db, [args["stock_id"]]).get(args["stock_id"], 0),
                      read_price_map_dependency_fingerprint(db, **args, cutoff=now))
        else:
            result = _map_projection(db, args, now, build_tw_stock_price_map, previous_token=previous_token)
        return result if read_price_map_external_revision() == external else None


def _use_research_reader(targets, session_factory, builder):
    from app.jobs.cooperative import current_job_stop
    if session_factory is not SessionLocal or builder is not build_tw_stock_price_map:
        return False
    token = current_job_stop.get()
    return targets is None or bool(token and not token.requested.is_set()
                                   and token.task_identity == ("app.jobs.tw_program_nomination", "run_analysis"))


def _preview_map_batch(work, *, remaining, clock, deadline, headers):
    """Read ahead in claim order. No claim is held while waiting for a batch.

    Each batch is fully joined before returning to the single publisher. Its
    generation, external version, parameters and cutoff are checked on use.
    """
    from app.jobs.postgres_readers import research_readers
    while True:
        width = min(3, remaining())
        if width <= 0 or monotonic() >= deadline:
            for kind, item in work:
                yield kind, item, None
            return
        batch = []
        builds = []
        for entry in work:
            batch.append(entry)
            if entry[0] == "build":
                builds.append(entry)
                if len(builds) == width:
                    break
        if not builds:
            for kind, item in batch:
                yield kind, item, None
            return
        params = get_technical_analysis_parameters()
        external = read_price_map_external_revision()
        cutoff = clock()
        basis = expected_daily_research_date(now=cutoff)
        def preview(entry):
            _, (symbol, timeframe) = entry
            args = dict(stock_id=symbol, timeframe=timeframe, basis_date=basis, parameters=params)
            row = headers[timeframe].get(symbol)
            token = row.claim_token if row is not None and row.basis_date == basis else None
            result = research_readers.read(_read_map_projection, args, cutoff, external, False, token)
            return (args, cutoff, external, result) if result is not None else None
        # Threads only wait on the existing verified PG process pool.
        with ThreadPoolExecutor(max_workers=width, thread_name_prefix="map-read") as pool:
            results = iter(list(pool.map(preview, builds)))
        for kind, item in batch:
            yield kind, item, next(results) if kind == "build" else None


def produce_taiwan_price_map_snapshots(*, session_factory: Callable = SessionLocal,
        builder: Callable = build_tw_stock_price_map, clock: Callable = lambda: datetime.now(timezone.utc),
        batch_size: int = 12, time_budget_seconds: float = 45,
        timeframes: tuple[str, ...] = ("daily",),
        stock_ids: tuple[str, ...] | None = None,
        allow_historical_repair: bool = True) -> dict[str, Any]:
    global _repair_after_stock, _build_deferred
    if (type(allow_historical_repair) is not bool
            or type(batch_size) is not int or not 1 <= batch_size <= 50
            or isinstance(time_budget_seconds, bool) or not isinstance(time_budget_seconds, (int, float))
            or not isfinite(time_budget_seconds) or not 1 <= time_budget_seconds <= 120
            or not isinstance(timeframes, tuple) or not timeframes
            or any(tf not in {"daily", "weekly", "monthly"} for tf in timeframes)):
        raise ValueError("Invalid bounded Price Map production budget")
    # None retains the existing full-universe rollout. An explicit empty or
    # malformed pilot must never silently expand to that universe.
    if stock_ids is not None and (not isinstance(stock_ids, tuple) or not 1 <= len(stock_ids) <= 10
            or any(not isinstance(s, str) or not s.strip() or len(s) > 20 for s in stock_ids)):
        raise ValueError("Price Map pilot requires 1 to 10 explicit stock_ids")
    targets = tuple(dict.fromkeys(s.strip() for s in stock_ids)) if stock_ids is not None else None
    timeframes = tuple(dict.fromkeys(timeframes))
    started = monotonic()
    report = {"status": "completed_batch", "attempted": 0, "published": 0, "failed": 0, "superseded": 0,
              "scope_semantics": "bounded_pilot" if targets is not None else "bounded_batch_not_full_market",
              "timeframes": list(timeframes), "requested_stock_ids": list(targets) if targets is not None else None,
              "selected_stock_ids": [], "unavailable_stock_ids": [], "publication_status_counts": {},
              "skipped_reason_counts": {}, "repair_inspected": 0, "repair_submitted": 0,
              "repair_admission_errors": 0, "equivalent_revisions": 0, "busy_publications_recovered": 0}
    # Continuation signal only, not evidence usability. Research validates the
    # published payload separately; optional monthly cannot substitute weekly.
    published_keys = set()
    report["pending_timeframes"] = []
    def pending(timeframe):
        report["pending_timeframes"] = sorted(set(report["pending_timeframes"]) | {timeframe})
    with session_factory() as db, exchange_calendar_read_scope():
        if not snapshot_storage_available(db):
            return {**report, "status": "migration_required"}
        selected = [stock.stock_id for stock in read_price_map_universe(db, stock_ids=targets or ())]
        report["selected_stock_ids"] = selected if targets is not None else None
        report["unavailable_stock_ids"] = sorted(set(targets or ()) - set(selected))
        parameters = get_technical_analysis_parameters()
        corporate_revision = read_price_map_external_revision()
        now = clock()
        pending_repairs = read_pending_historical_repair_stocks(db, now=now) if allow_historical_repair else set()
        basis = expected_daily_research_date(now=now)
        revisions = read_input_revisions(db, selected)
        headers = {tf: read_price_map_snapshots(db, selected, tf, include_payload=False) for tf in timeframes}
        states: Counter[str] = Counter()
        partials = []
        due = []
        phase_transitions = (superseded_regular_map_tokens(db, stock_ids=selected, basis_date=basis, cutoff=now)
                             if "daily" in timeframes else set())
        with _unrecorded_lock:
            abandoned = dict(_unrecorded_busy)
        today = now.astimezone(TAIWAN_TZ).date()
        for timeframe in timeframes:
            candidates = [row.stock_id for row in headers[timeframe].values()
                if row.status in {"ready", "empty", "partial"} and row.basis_date == basis
                and price_map_target_state_changed(today, row.published_at, now)]
            targets_by_token = (read_price_map_publication_targets(db, timeframe=timeframe, stock_ids=candidates)
                                if candidates else {})
            for stock_id in selected:
                row = headers[timeframe].get(stock_id)
                phase_changed = row is not None and (row.claim_token in phase_transitions
                    or price_map_target_state_changed(targets_by_token.get(row.claim_token), row.published_at, now))
                if phase_changed:
                    phase_transitions.add(row.claim_token)
                state = "not_computed" if row is None else row.status if snapshot_matches(row,
                    input_revision=revisions.get(stock_id, 0), parameter_revision=parameters.revision,
                    corporate_revision=corporate_revision, basis_date=basis) and not phase_changed else "stale"
                states[state] += 1
                if timeframe == "daily" and (state == "partial" or stock_id in pending_repairs):
                    partials.append(stock_id)  # Same existing header walk, no repair sweep.
                skip = snapshot_claim_skip_reason(row, input_revision=revisions.get(stock_id, 0),
                    parameter_revision=parameters.revision, corporate_revision=corporate_revision,
                    basis_date=basis, now=now, target_state_changed=phase_changed)
                previous = abandoned.get((stock_id, timeframe))
                if previous is not None:
                    if skip == "active_lease" and row.claim_token == previous:
                        skip = None
                    elif row is None or row.status != "building" or row.claim_token != previous:
                        with _unrecorded_lock:
                            if _unrecorded_busy.get((stock_id, timeframe)) == previous:
                                _unrecorded_busy.pop((stock_id, timeframe))
                if skip is None:
                    due.append((stock_id, timeframe))
                else:
                    if skip != "current_published":
                        pending(timeframe)
                    counts = report["skipped_reason_counts"]
                    counts[skip] = counts.get(skip, 0) + 1
        report["coverage_before"] = {"requested_items": len(selected) * len(timeframes),
            "status_counts": dict(sorted(states.items()))}
    offset = bisect_right(partials, _repair_after_stock)
    inspected = set()

    def consider_repair(stock_id, timeframe, payload=None):
        global _repair_after_stock
        if (not allow_historical_repair or timeframe != "daily" or stock_id in inspected
                or payload is None and monotonic() - started >= time_budget_seconds):
            return
        inspected.add(stock_id)
        report["repair_inspected"] += 1
        _repair_after_stock = stock_id
        try:
            if stock_id in pending_repairs:
                with session_factory() as db:
                    result = continue_existing_historical_input_repair(db, stock_id=stock_id, now=clock())
                report["repair_submitted"] += int(result["submitted"])
                if result["submitted"]:
                    return
            if payload is None:
                with session_factory() as db:
                    row = db.get(TaiwanPriceMapSnapshot, (stock_id, timeframe))
                    if row is None or row.status != "partial":
                        return
                    payload = json.loads(row.payload_json)
            if historical_repair_candidate(payload):
                with session_factory() as db:
                    result = admit_taiwan_historical_input_repair(db, stock_id=stock_id,
                        basis=basis, input_revision=revisions.get(stock_id, 0), now=clock(),
                        repair_scope="price_map_daily",
                        operation_budget=settings.taiwan_mid_swing_history_external_calls)
                report["repair_submitted"] += int(result["submitted"])
        except Exception:
            report["repair_admission_errors"] += 1
            logger.exception("Price Map repair admission failed stock=%s", stock_id)
    # Published headers/retry_after remain the checkpoint.
    def work_order(item):
        stock_id, timeframe = item
        row = headers[timeframe].get(stock_id)
        claimed = row.claimed_at if row is not None else datetime.min.replace(tzinfo=timezone.utc)
        claimed = claimed.replace(tzinfo=timezone.utc) if claimed.tzinfo is None else claimed
        recovery = row is not None and (row.status == "building" or row.error_code == "SQLITE_PUBLICATION_BUSY")
        return not recovery, claimed, stock_id, timeframes.index(timeframe)

    # Oldest attempt first: never-computed items can advance past a repeatedly
    # stale prefix. The existing durable claim time also rotates stale work;
    # restart needs no new cursor/store and claim still rechecks every gate.
    ordered = sorted(due, key=work_order)
    isolated = _use_research_reader(targets, session_factory, builder)
    if isolated:
        from app.jobs.postgres_readers import research_readers
    repair_order = partials[offset:] + partials[:offset] if allow_historical_repair else []
    # Spend the existing producer slice on both classes of due work. If an
    # admission occupied a previous slice, start with the deferred build.
    builds = (("build", item) for item in ordered)
    repairs = (("repair", item) for item in repair_order)
    lanes = (builds, repairs) if _build_deferred else (repairs, builds)
    work = (item for pair in zip_longest(*lanes) for item in pair if item is not None)
    # While a whole batch of builds is due, bound the time spent revisiting
    # existing partials. The cursor advances only for inspected stocks. New
    # publications still get their normal immediate repair admission.
    repair_seconds = 0.0
    from app.jobs.postgres_readers import admitted_release
    if isolated and targets is None and admitted_release() is not None:
        entries = _preview_map_batch(work, remaining=lambda: batch_size - report["attempted"],
                                     clock=clock, deadline=started + time_budget_seconds, headers=headers)
    else:
        entries = ((kind, item, None) for kind, item in work)
    for kind, item, preview in entries:
        if kind == "repair":
            if targets is None and len(ordered) >= batch_size and repair_seconds >= time_budget_seconds / 4:
                continue
            before_repair = monotonic()
            consider_repair(item, "daily")
            repair_seconds += monotonic() - before_repair
            continue
        stock_id, timeframe = item
        if report["attempted"] >= batch_size or monotonic() - started >= time_budget_seconds:
            pending(timeframe)
            continue
        now = clock()
        parameters = get_technical_analysis_parameters()
        corporate_revision = read_price_map_external_revision()
        token = None
        basis_date = expected_daily_research_date(now=now)
        fingerprint_args = dict(stock_id=stock_id, timeframe=timeframe, basis_date=basis_date,
                                parameters=parameters)
        try:
            projection = None
            built_at = now
            if preview is not None:
                args, cutoff, external, candidate = preview
                if (args == fingerprint_args and external == corporate_revision and cutoff <= now
                        and candidate[0] == revisions.get(stock_id, 0)
                        and not price_map_target_state_changed(now.astimezone(TAIWAN_TZ).date(), cutoff, now)):
                    projection, built_at = candidate, cutoff
            row = headers[timeframe].get(stock_id)
            # On coarse invalidation, retain a semantically identical publication.
            if (row is not None and row.status in {"ready", "empty", "partial"} and row.basis_date == basis_date
                    and row.claim_token not in phase_transitions and row.parameter_revision == parameters.revision
                    and row.methodology_version == METHODOLOGY_VERSION):
                with session_factory() as db:
                    saved = db.scalar(select(TaiwanPriceMapSnapshot.payload_json).where(
                        TaiwanPriceMapSnapshot.stock_id == stock_id, TaiwanPriceMapSnapshot.timeframe == timeframe,
                        TaiwanPriceMapSnapshot.claim_token == row.claim_token))
                    saved_payload = json.loads(saved) if saved else {}
                    saved_fingerprint = saved_payload.get("dependency_fingerprint")
                if saved_fingerprint:
                    check = None
                    if isinstance(projection, _Equivalent):
                        check = projection
                    elif projection is not None:
                        check = (projection[0], projection[1]["dependency_fingerprint"])
                    elif isolated:
                        check = research_readers.read(_read_map_projection, fingerprint_args, now, corporate_revision, True)
                    if check is None:
                        with session_factory() as db:
                            check = (read_input_revisions(db, [stock_id]).get(stock_id, 0),
                                     read_price_map_dependency_fingerprint(db, **fingerprint_args, cutoff=now))
                    generation, fingerprint = check
                if saved_fingerprint and saved_fingerprint == fingerprint and corporate_revision == read_price_map_external_revision():
                    with session_factory() as db:
                        if refresh_snapshot_revision_hints(db, row=row, input_revision=generation,
                                                          corporate_revision=corporate_revision):
                            db.commit()
                            report["equivalent_revisions"] += 1
                            if row.status == "partial" or stock_id in pending_repairs or historical_repair_candidate(saved_payload):
                                consider_repair(stock_id, timeframe, saved_payload)
                            continue
            with session_factory() as db:
                token = claim_price_map_snapshot(db, stock_id=stock_id, timeframe=timeframe,
                    parameters=parameters, corporate_revision=corporate_revision,
                    basis_date=basis_date, now=now, abandoned_token=abandoned.get((stock_id, timeframe)))
                db.commit()
            if token is None:
                pending(timeframe)
                continue
            report["attempted"] += 1
            if isinstance(projection, _Equivalent):
                # A matching preview was only a fingerprint. If the owner's
                # conditional refresh lost a race, never publish that stub.
                projection, built_at = None, now
            if isolated and projection is None:
                projection = research_readers.read(_read_map_projection, fingerprint_args, now, corporate_revision)
            if projection is None:
                with session_factory() as db:
                    conn = db.connection()
                    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
                        conn.exec_driver_sql("BEGIN")
                    projection = _map_projection(db, fingerprint_args, now, builder)
            generation, payload = projection
            publication_status = _publish_or_reconcile(session_factory, stock_id=stock_id, timeframe=timeframe,
                token=token, payload=payload, fingerprint_args=fingerprint_args, generation=generation,
                corporate_revision=corporate_revision, built_at=built_at, clock=clock, report=report)
            published = publication_status in {"ready", "empty", "partial"}
            if published:
                published_keys.add((basis_date, stock_id))
                counts = report["publication_status_counts"]
                counts[publication_status] = counts.get(publication_status, 0) + 1
                if publication_status == "partial" or stock_id in pending_repairs or historical_repair_candidate(payload):
                    consider_repair(stock_id, timeframe, payload)
            report["published" if published else "superseded"] += 1
            if not published:
                pending(timeframe)
        except Exception as exc:
            pending(timeframe)
            if isinstance(exc, IntegrityError) and token is None:
                continue  # Another process claimed this primary key.
            logger.exception("Price Map snapshot failed stock=%s timeframe=%s", stock_id, timeframe)
            report["failed"] += 1
            if token is not None:
                try:
                    with session_factory() as db:
                        busy = isinstance(exc, OperationalError) and is_sqlite_locked_error(exc)
                        with recovered_publication_write(db, previous_busy=busy):
                            fail_price_map_snapshot(db, stock_id=stock_id, timeframe=timeframe,
                                token=token, now=clock(), error_code="SQLITE_PUBLICATION_BUSY" if busy else type(exc).__name__)
                        db.commit()
                except OperationalError as record_error:
                    if not is_sqlite_locked_error(record_error):
                        raise
                    with _unrecorded_lock:
                        _unrecorded_busy[(stock_id, timeframe)] = token
                    logger.warning("Price Map failure receipt busy, exact token due on next tick stock=%s timeframe=%s",
                                   stock_id, timeframe)
    if ordered and allow_historical_repair:
        _build_deferred = not report["attempted"] and bool(report["repair_inspected"])
    if published_keys:
        from app.jobs.tw_fixed_research import wake_after_publication
        try:
            wake_after_publication(session_factory, published_keys, clock())
        except Exception as exc:
            report["fixed_research_wakeup_error"] = type(exc).__name__
            logger.exception("Committed Price Map publication awaits fixed research reconciliation")
    logger.info("Price Map bounded production: %s", report)
    return report


def add_taiwan_price_map_snapshot_jobs(scheduler: Any) -> bool:
    if not settings.enable_taiwan_price_map_snapshot_scheduler:
        return False
    configured_ids = settings.taiwan_price_map_snapshot_stock_ids
    stock_ids = tuple(s.strip() for s in configured_ids.split(",")) if configured_ids else None
    timeframes = tuple(s.strip() for s in settings.taiwan_price_map_snapshot_timeframes.split(","))
    if (not timeframes or any(tf not in {"daily", "weekly", "monthly"} for tf in timeframes)
            or (stock_ids is not None and (not 1 <= len(stock_ids) <= 10
                or any(not s or len(s) > 20 for s in stock_ids)))):
        raise ValueError("Invalid Price Map scheduler pilot selection")
    scheduler.add_job(produce_taiwan_price_map_snapshots, trigger="interval", seconds=60,
        id="taiwan_price_map_snapshots", replace_existing=True, max_instances=1, coalesce=True,
        # A full-universe date/revision rollover must use the existing bounded
        # local build capacity. The producer's clock bounds work in a tick.
        kwargs={"stock_ids": stock_ids, "timeframes": timeframes,
                **({"batch_size": 50} if stock_ids is None else {})})
    return True
