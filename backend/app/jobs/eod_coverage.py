from __future__ import annotations

from contextlib import nullcontext
from functools import partial
from datetime import date, datetime, timezone
import json

from sqlalchemy.orm import Session, aliased
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.db.query_expressions import json_integer
from app.db.models import JobRun, MarketDatasetCoverageCheckpoint
from app.db.write_coordination import run_with_sqlite_write_retry
from app.config import settings
from app.jobs.market_refresh_priority import active_market_refresh_priorities
from app.jobs import service as job_service
from app.jobs.owner_continuation import owner_continuation_arguments
from app.jobs.cooperative import JobPaused, current_job_stop
from app.jobs.resumption import period_binding
from app.jobs.job_types import MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE
from app.market.daily_price_transaction import TaiwanOfficialDailyTransaction
from app.market.daily_ohlcv_platform import refresh_taiwan_official_daily_venue, qualify_taiwan_eod_universe
from app.market_data.eod_coverage import (
    eod_reconcile_bounds,
    TW_DATASET_ID,
    TW_SCOPE_KEY,
    normalize_coverage_market,
)
from app.pipelines.eod_coverage import expected_eod_trade_date, reconcile_eod_coverage
from app.db.eod_checkpoint import persist_eod_coverage
from app.us_market.full_market_eod import US_FULL_MARKET_EOD_LIFECYCLE


def enqueue_pending_tw_eod_continuation(db: Session, *, current_date: date):
    """Re-enter a committed historical TW checkpoint left by a terminal worker."""
    row = MarketDatasetCoverageCheckpoint
    newer = aliased(row)
    candidate = (db.query(row.expected_trade_date, JobRun.request_json)
        .join(JobRun, JobRun.id == row.last_job_id)
        .filter(row.dataset_id == TW_DATASET_ID, row.scope_key == TW_SCOPE_KEY,
                row.expected_trade_date < current_date, row.repair_status == "partial",
                (row.next_retry_at.is_(None) | (row.next_retry_at <= datetime.now(timezone.utc))),
                JobRun.job_type == MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE, JobRun.status == "success",
                json_integer(JobRun.result_json, "$.continuation_required") == 1,
                ~db.query(newer.id).filter(newer.dataset_id == row.dataset_id, newer.scope_key == row.scope_key,
                    newer.expected_trade_date == row.expected_trade_date, newer.id > row.id).exists())
        .order_by(row.updated_at, row.id).first())
    db.rollback()
    if candidate is None:
        return None
    day, payload = candidate
    request = json.loads(payload or "{}")
    if request.get("market") != "TW" or request.get("repair") is not True or request.get("expected_trade_date") != day.isoformat():
        return None
    budget = {key: request[key] for key in ("max_symbols", "max_runtime_seconds", "sleep_seconds",
              "max_consecutive_errors", "error_backoff_seconds") if key in request}
    return enqueue_eod_coverage_reconcile(db, market="TW", repair=True, expected_trade_date=day, **budget)


def _persist_tw_checkpoint(db, computation, *, repair_activity=False, **kwargs):
    def persist():
        if repair_activity:
            TaiwanOfficialDailyTransaction(db).persist_reported_activity(
                computation.expected_trade_date, computation.provider_diagnostics)
        return persist_eod_coverage(db, computation, **kwargs)
    return run_with_sqlite_write_retry(db, persist)


def _repair_us_batch_omissions(db, job_id, day, gaps, now, progress):
    """Try the existing instrument Gateway on receipted batch omissions."""
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE, previous_us_trading_day

    scopes = {}
    for gap in gaps:
        if gap.get("reason") == "ALPACA_NO_DAILY_BAR_IN_RESPONSE" and gap.get("raw_result_ids"):
            scopes.setdefault(gap["symbol"], set()).add(gap["date"])
    if not scopes:
        return []
    knowledge_start = now.astimezone(US_MARKET_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    previous = db.query(JobRun.id, JobRun.result_json).filter(
        JobRun.job_type == MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE,
        JobRun.target == "US:full_market_stock_universe", JobRun.id != job_id,
        JobRun.started_at >= knowledge_start.astimezone(timezone.utc),
        func.json_extract(JobRun.result_json, "$.trade_date") == day.isoformat(),
    ).order_by(JobRun.id.desc())
    known = {}
    for prior_id, payload in previous:
        for item in json.loads(payload or "{}").get("instrument_fallback", []):
            if item.get("source_window_checked"):
                known.setdefault((item["symbol"], tuple(item["dates"])), (prior_id, item))
    db.rollback()
    comparison_dates = {day.isoformat(), previous_us_trading_day(day, include_value=False).isoformat()}
    results = []
    for n, (symbol, dates) in enumerate(sorted(scopes.items()), 1):
        dates = sorted(dates)
        previous_attempt = known.get((symbol, tuple(dates)))
        if previous_attempt:
            prior_id, item = previous_attempt
            results.append({**item, "evidence_job_id": item.get("evidence_job_id", prior_id), "external_call_count": 0})
        else:
            attempt = US_FULL_MARKET_EOD_LIFECYCLE.refresh_symbol(
                db, symbol=symbol, expected_trade_date=day, require_comparison=True,
                excluded_providers=("alpaca",) if comparison_dates.issubset(dates) else ())
            projection = attempt["projection"]
            results.append({"symbol": symbol, "dates": dates, "status": attempt["status"],
                "latest_trade_date": projection.get("latest_trade_date"),
                "provider": projection.get("selected_provider"), "external_call_count": attempt["external_call_count"],
                "raw_result_ids": attempt["raw_result_ids"], "provider_health": attempt["provider_health"],
                "source_window_checked": bool(attempt["provider_health"] and
                    len(attempt["raw_result_ids"]) >= len(attempt["provider_health"]) and
                    all(h["detail_code"] in {"REQUESTED_RANGE_NOT_OBSERVED", "EXPECTED_SESSION_NOT_OBSERVED"}
                        for h in attempt["provider_health"]))})
        if progress:
            progress(n, len(scopes), f"US EOD instrument fallback: {n}/{len(scopes)}")
    return results


def _us_finra_file_state(db, day, now):
    from app.db.models import USShortVolumeDaily
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE
    from datetime import time

    # FINRA publishes the full consolidated file by 18:00 ET on its trade date.
    if now < datetime.combine(day, time(18), US_MARKET_TIMEZONE):
        return {"status": "not_yet_due"}
    path = "$.finra_short_volume"
    prior = (db.query(JobRun.id, func.json_extract(JobRun.result_json, path))
             .filter(JobRun.job_type == MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE,
                     JobRun.target == "US:full_market_stock_universe",
                     func.json_extract(JobRun.result_json, "$.trade_date") == day.isoformat(),
                     func.json_extract(JobRun.result_json, path + ".status") == "success")
             .order_by(JobRun.id.desc()).first())
    if prior:
        receipt = json.loads(prior[1])
        digest = receipt.get("raw_payload_hash")
        count = (db.query(func.count(USShortVolumeDaily.id))
                 .filter(USShortVolumeDaily.provider == "finra", USShortVolumeDaily.trade_date == day,
                         USShortVolumeDaily.raw_payload_hash == digest).scalar()) if digest else 0
        if count and count == receipt.get("fetched_count"):
            return {**receipt, "evidence_job_id": receipt.get("evidence_job_id", prior[0]), "external_call_count": 0}
    return {"status": "due"}


def us_eod_publication_due(db, now):
    owner = US_FULL_MARKET_EOD_LIFECYCLE
    return (owner.distribution_due(db, now)
            or _us_finra_file_state(db, owner.expected_trade_date(now=now), now)["status"] == "due")


def _run_us_grouped(db, job_id, day, progress):
    now = datetime.now(timezone.utc)
    owner = US_FULL_MARKET_EOD_LIFECYCLE
    day = day or owner.expected_trade_date(now=now)
    alpaca_available = bool(settings.alpaca_api_key_id and settings.alpaca_api_secret_key)
    massive = {}
    prior_id = None
    if settings.massive_api_key:
        prior = (db.query(JobRun).filter(
            JobRun.job_type == MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE,
            JobRun.target == "US:full_market_stock_universe", JobRun.id != job_id,
            JobRun.started_at.isnot(None), json_integer(JobRun.request_json, "$.grouped_daily") == 1
        ).order_by(JobRun.id.desc()))
        for job in prior:
            request = json.loads(job.request_json or "{}")
            from app.us_market.daily_price_repository import _aware_utc
            basis = request.get("expected_trade_date") or owner.expected_trade_date(now=_aware_utc(job.started_at)).isoformat()
            if basis != day.isoformat():
                continue
            record = json.loads(job.result_json or "{}")
            if record.get("provider") == "alpaca" and not record.get("grouped_acquisition"):
                continue
            known = record.get("grouped_acquisition") or record
            if known.get("external_call_count") == 0:
                continue
            if not known.get("acquisition") and not known.get("reason"):
                raise job_service.JobExecutionError("Unknown prior US grouped acquisition outcome.",
                    result={"status": "blocked", "reason": "GROUPED_OUTCOME_UNKNOWN", "prior_job_id": job.id,
                            "external_call_count": 0})
            # A previously receipted date can continue through batch history without repeating grouped IO.
            massive, prior_id = known, job.id
            break
        db.rollback()
        if prior_id is None:
            massive = owner.refresh_grouped_daily(db, trade_date=day, now=now)
    if not alpaca_available and (not massive or (prior_id and massive.get("status") != "complete")):
        raise job_service.JobExecutionError("US EOD provider unavailable.", result={
            "status": "blocked", "reason": massive.get("reason") or "EOD_CREDENTIALS_NOT_CONFIGURED",
            "prior_job_id": prior_id, "external_call_count": 0})
    listing = owner.refresh_listing_directory_if_due(db, now=now) if day == owner.expected_trade_date(now=now) else {}
    batch = owner.refresh_batch_daily(db, trade_date=day, progress=progress) if alpaca_available else {}
    fallback = _repair_us_batch_omissions(db, job_id, day, batch.get("gaps", []), now, progress)
    from app.us_market.catalog_store import refresh_eod_cessations, refresh_eod_halts
    from requests.exceptions import RequestException
    from xml.etree.ElementTree import ParseError

    try:
        halt_source = refresh_eod_halts(db, day, now=now, timeout_seconds=settings.us_market_http_timeout_seconds)
    except (RequestException, ValueError, ParseError, SQLAlchemyError) as exc:
        db.rollback()
        halt_source = {"status": "unverified", "reason": type(exc).__name__, "external_call_count": None}
    from app.us_market.errors import USMarketConfigurationError, USMarketDataFetchError
    from app.observability.provider_http import ProviderHttpError
    try:
        cessations = refresh_eod_cessations(db, day, attempts=fallback, halts=halt_source,
            now=now, timeout_seconds=settings.us_market_http_timeout_seconds)
    except (RequestException, ProviderHttpError, USMarketConfigurationError, USMarketDataFetchError,
            ValueError, TimeoutError, SQLAlchemyError) as exc:
        db.rollback()
        cessations = {"status": "unverified", "reason": type(exc).__name__, "external_call_count": None}
    actions = {"status": "not_configured", "external_call_count": 0}
    if alpaca_available:
        try:
            actions = owner.refresh_action_interval(db, trade_date=day, now=now)
        except (RequestException, USMarketDataFetchError, ValueError, TimeoutError, SQLAlchemyError) as exc:
            db.rollback()
            actions = {"status": "unverified", "reason": type(exc).__name__, "external_call_count": None}
    snapshot = owner.publish_distribution(db, trade_date=day)
    finra = _us_finra_file_state(db, day, now)
    if finra["status"] == "due":
        from app.us_market.resource_refresh import refresh_us_short_volume_from_finra
        from app.us_market.errors import USMarketDataFetchError

        db.rollback()
        try:
            finra = refresh_us_short_volume_from_finra(db, trade_date=day)
            finra.update(trade_date=day.isoformat(), external_call_count=1)
        except (RequestException, USMarketDataFetchError, SQLAlchemyError) as exc:
            db.rollback()
            finra = {"status": "unverified" if isinstance(exc, SQLAlchemyError) else "unavailable",
                     "reason": type(exc).__name__, "trade_date": day.isoformat(), "external_call_count": 1}
    coverage = snapshot.get("coverage", {})
    total = coverage.get("universe_count", 0)
    verified_unavailable = coverage.get("halt_without_price_count", 0) + coverage.get("cessation_without_price_count", 0)
    complete = bool(total and coverage.get("listing_directory", {}).get("status") == "source_dated"
                    and coverage.get("inventory_current_count", 0) + verified_unavailable == total
                    and coverage.get("comparable_count", 0) + coverage.get("no_trade_count", 0) + verified_unavailable == total
                    and coverage.get("snapshot_trade_date") == day.isoformat())
    return {**batch, "market": "US", "trade_date": day.isoformat(), "snapshot": snapshot,
            "instrument_fallback": fallback, "finra_short_volume": finra, "trade_halts": halt_source,
            "corporate_action_interval": actions, "trading_cessations": cessations,
            "external_call_count": (batch.get("external_call_count", 0) + sum(r["external_call_count"] for r in fallback)
                                    + (0 if prior_id else massive.get("external_call_count", 0))
                                    + finra.get("external_call_count", 0) + halt_source["external_call_count"]
                                    + cessations["external_call_count"] + actions["external_call_count"]
                                    if halt_source["external_call_count"] is not None
                                    and cessations["external_call_count"] is not None
                                    and actions["external_call_count"] is not None else None),
            "grouped_acquisition": massive, "prior_grouped_job_id": prior_id, "listing_directory": listing,
            "status": "complete" if complete else "partial", "postcondition_met": complete}


def run_eod_coverage_reconcile_job(
    job_id: int,
    market: str,
    repair: bool,
    expected_trade_date: date | None,
    max_symbols: int,
    max_runtime_seconds: int,
    sleep_seconds: float,
    max_consecutive_errors: int,
    error_backoff_seconds: int,
    grouped_daily: bool = False,
) -> None:
    def worker(db: Session, progress: job_service.ProgressCallback):
        tw_token = current_job_stop.get() if market.strip().upper() == "TW" and repair else None
        target_date = expected_trade_date
        prior = tw_token.resume_checkpoint if tw_token else None
        if prior and prior.get("safe_point") == "tw_eod_coverage_committed":
            from app.utils.backfill_checkpoint import BackfillContextChanged
            row = db.get(MarketDatasetCoverageCheckpoint, prior["coverage_id"])
            if (row is None or row.dataset_id != TW_DATASET_ID or row.scope_key != TW_SCOPE_KEY
                    or row.expected_trade_date.isoformat() != prior["trade_date"]
                    or target_date not in {None, row.expected_trade_date}):
                raise BackfillContextChanged("JOB_TW_EOD_CHECKPOINT_CHANGED")
            target_date = row.expected_trade_date
            db.rollback()
        if grouped_daily:
            if market.strip().upper() != "US" or not repair:
                raise ValueError("grouped daily requires US repair command")
            return _run_us_grouped(db, job_id, expected_trade_date, progress)
        result = reconcile_eod_coverage(
            db,
            market=market,
            repair=repair,
            persist_checkpoint=partial(_persist_tw_checkpoint, repair_activity=repair) if market.strip().upper() == "TW" else persist_eod_coverage,
            taiwan_daily_qualifier=qualify_taiwan_eod_universe,
            expected_trade_date=target_date,
            job_id=job_id,
            max_symbols=max_symbols,
            max_runtime_seconds=max_runtime_seconds,
            sleep_seconds=sleep_seconds,
            max_consecutive_errors=max_consecutive_errors,
            error_backoff_seconds=error_backoff_seconds,
            progress_callback=progress,
            **(owner_continuation_arguments(db, "us_eod_symbols") if market.strip().upper() == "US" else {}),
            priority_symbols=(
                lambda: active_market_refresh_priorities(db, market=market)
            ) if settings.enable_market_refresh_priority else None,
            taiwan_venue_refresher=(
                refresh_taiwan_official_daily_venue
                if market.strip().upper() == "TW"
                else None
            ),
            us_port=(
                US_FULL_MARKET_EOD_LIFECYCLE
                if market.strip().upper() == "US"
                else None
            ),
        )
        if market.strip().upper() == "US":
            result["distribution_snapshot"] = US_FULL_MARKET_EOD_LIFECYCLE.publish_distribution(db)
        if result.get("postcondition_met") is not True and result.get("status") != "source_exhausted" and not (
            result.get("continuation_required") is True
            and result.get("status") == "partial"
            and result.get("error_count") == 0
        ):
            raise job_service.JobExecutionError(
                (
                    "EOD coverage postcondition not met: "
                    f"market={result.get('market')} "
                    f"current={result.get('current_count', 0)}/"
                    f"{result.get('universe_count', 0)} "
                    f"partial={result.get('partial_count', 0)} "
                    f"stale={result.get('stale_count', 0)} "
                    f"missing={result.get('missing_count', 0)}."
                ),
                result=result,
            )
        if (tw_token and result.get("continuation_required") is True and result.get("status") == "partial"
                and result.get("error_count") == 0):
            checkpoint = result["checkpoint"]
            if (checkpoint["dataset_id"] != TW_DATASET_ID or checkpoint["scope_key"] != TW_SCOPE_KEY
                    or checkpoint["last_job_id"] != job_id or db.new or db.dirty or db.deleted):
                raise RuntimeError("TW_EOD_CONTINUATION_NOT_COMMITTED")
            db.rollback()  # The coverage owner committed its route state and counts.
            raise JobPaused({"safe_point": "tw_eod_coverage_committed", "coverage_id": checkpoint["id"],
                             "job_id": job_id, "trade_date": str(checkpoint["expected_trade_date"]),
                             "binding": period_binding(tw_token.task_identity, tw_token.task_args)}, reason="work_slice")
        return result

    job_service.run_tracked_job(job_id, worker)


def enqueue_eod_coverage_reconcile(
    db: Session,
    *,
    market: str,
    repair: bool = True,
    grouped_daily: bool = False,
    expected_trade_date: date | None = None,
    max_symbols: int = 250,
    max_runtime_seconds: int = 600,
    sleep_seconds: float = 1.0,
    max_consecutive_errors: int = 5,
    error_backoff_seconds: int = 1800,
    message: str = "Queued full-market EOD coverage reconciliation.",
) -> tuple[JobRun, bool]:
    normalized = normalize_coverage_market(market)
    if grouped_daily and (normalized != "US" or not repair):
        raise ValueError("grouped daily requires US repair command")
    bounds = eod_reconcile_bounds(normalized)
    effective_max_symbols = min(
        max(int(max_symbols), 1),
        bounds.max_symbols,
        bounds.max_calls,
    )
    effective_max_runtime_seconds = min(
        max(int(max_runtime_seconds), 1),
        bounds.timeout_seconds,
    )
    target = f"{normalized}:full_market_stock_universe"
    admission = (
        job_service.job_target_transaction(db, max_wait_seconds=effective_max_runtime_seconds)
        if normalized == "TW" else nullcontext()
    )
    with admission:
        if normalized == "TW":
            expected_trade_date = expected_trade_date or expected_eod_trade_date("TW")
            # The same venue owner serves current and historical dates. Keep its
            # target identity, but coalesce only interchangeable obligations.
        active = job_service.find_active_job_by_target(
            db, MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE, target,
            **({"tw_eod_date": expected_trade_date, "tw_requires_repair": repair} if normalized == "TW" else {}),
        )
        if active is not None:
            if normalized == "TW":
                # Re-enter admission on the next producer visit. Committing the
                # disposition released the SQLite cross-process reservation.
                job_service.reconcile_failed_worker(db, active)
            return active, False
        request = {
            "market": normalized,
            "repair": repair,
            "grouped_daily": grouped_daily,
            "expected_trade_date": expected_trade_date,
            "max_symbols": effective_max_symbols,
            "max_runtime_seconds": effective_max_runtime_seconds,
            "sleep_seconds": sleep_seconds,
            "max_consecutive_errors": max_consecutive_errors,
            "error_backoff_seconds": error_backoff_seconds,
        }
        return job_service.enqueue_job(
            db=db,
            job_type=MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE,
            target=target,
            request=request,
            progress_total=effective_max_symbols,
            message=message,
            task=run_eod_coverage_reconcile_job,
            task_args=(
                normalized,
                repair,
                expected_trade_date,
                effective_max_symbols,
                effective_max_runtime_seconds,
                sleep_seconds,
                max_consecutive_errors,
                error_backoff_seconds,
                grouped_daily,
            ),
        )


__all__ = [
    "enqueue_eod_coverage_reconcile",
    "run_eod_coverage_reconcile_job",
]
