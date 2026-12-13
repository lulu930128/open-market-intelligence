from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time, timezone
import logging
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import RawFetchResult, SourceRegistry, StockMaster, StockProfile
from app.db.session import SessionLocal
from app.jobs import service as job_service
from app.pipelines.fetch_pipeline import refresh_source
from app.parsers.tpex_company_profile import LISTING_VERSION
from app.scripts.seed_sources import DEFAULT_SOURCES
from app.sources.defaults import (
    TPEX_DAILY_QUOTES_SOURCE_NAME,
    TPEX_DOMESTIC_COMPANY_PROFILE_SOURCE_NAME,
    TPEX_FOREIGN_COMPANY_PROFILE_SOURCE_NAME,
    TPEX_LISTING_SOURCE_NAME,
    TPEX_LISTING_URL,
    TWSE_COMPANY_PROFILE_SOURCE_NAME,
    TWSE_DAILY_TRADING_SOURCE_NAME,
)
from app.stocks.service import sync_stocks_from_market_daily
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_corporate_events import refresh_taiwan_delistings


logger = logging.getLogger(__name__)

BOOTSTRAP_JOB_TYPE = "system.stock_master_bootstrap"
BOOTSTRAP_TARGET = "TWSE,TPEX"
ProgressCallback = Callable[[int | None, int | None, str | None], None]


def _stock_master_count(db: Session) -> int:
    return int(db.query(func.count(StockMaster.id)).scalar() or 0)


def _market_counts(db: Session) -> dict[str, int]:
    rows = (
        db.query(func.upper(StockMaster.market), func.count(StockMaster.id))
        .filter(StockMaster.is_active.is_(True))
        .group_by(func.upper(StockMaster.market))
        .all()
    )
    return {str(market): int(count) for market, count in rows if market}


def _ensure_default_sources(db: Session) -> list[str]:
    source_names = [payload["source_name"] for payload in DEFAULT_SOURCES]
    existing_names = {
        row.source_name
        for row in db.query(SourceRegistry)
        .filter(SourceRegistry.source_name.in_(source_names))
        .all()
    }
    created_names: list[str] = []

    for payload in DEFAULT_SOURCES:
        if payload["source_name"] in existing_names:
            continue

        db.add(SourceRegistry(**payload))
        created_names.append(payload["source_name"])

    if created_names:
        db.commit()

    return created_names


def _refresh_named_source(db: Session, source_name: str) -> dict[str, Any]:
    source = (
        db.query(SourceRegistry)
        .filter(SourceRegistry.source_name == source_name)
        .one()
    )

    try:
        result = refresh_source(db, source.id)
        return {
            "source_name": source_name,
            "status": (
                "success"
                if result.get("fetch_status") == "success"
                and result.get("parse_status") == "success"
                else "error"
            ),
            "fetch_status": result.get("fetch_status"),
            "parse_status": result.get("parse_status"),
            "parsed_count": result.get("parsed_count"),
            "raw_result_id": result.get("raw_result_id"),
            "error_message": result.get("error_message"),
        }
    except Exception as exc:
        db.rollback()
        logger.warning(
            "Stock master bootstrap source failed. source=%s error=%s",
            source_name,
            exc,
        )
        return {
            "source_name": source_name,
            "status": "error",
            "fetch_status": "error",
            "parse_status": None,
            "parsed_count": None,
            "error_message": str(exc),
        }


def bootstrap_stock_master(
    db: Session,
    progress: ProgressCallback | None = None,
    allow_existing: bool = False,
) -> dict[str, Any]:
    initial_count = _stock_master_count(db)
    if initial_count > 0 and not allow_existing:
        return {
            "status": "skipped",
            "initial_count": initial_count,
            "stock_count": initial_count,
            "created_source_count": 0,
            "source_attempt_count": 0,
            "source_success_count": 0,
            "source_error_count": 0,
            "market_counts": _market_counts(db),
            "message": "Stock master already contains data; first-run bootstrap was skipped.",
        }

    created_sources = _ensure_default_sources(db)
    attempts: list[dict[str, Any]] = []
    total_steps = 6

    def report(step: int, message: str) -> None:
        if progress is not None:
            progress(step, total_steps, message)

    report(1, "Refreshing the official TWSE daily symbol universe.")
    attempts.append(_refresh_named_source(db, TWSE_DAILY_TRADING_SOURCE_NAME))

    report(2, "Refreshing the official TPEx daily symbol universe.")
    attempts.append(_refresh_named_source(db, TPEX_DAILY_QUOTES_SOURCE_NAME))

    report(3, "Building the local stock master from refreshed daily data.")
    sync_result = sync_stocks_from_market_daily(db)
    counts = _market_counts(db)

    if counts.get("TWSE", 0) == 0:
        report(4, "Using the official TWSE company list as a bounded fallback.")
        attempts.append(_refresh_named_source(db, TWSE_COMPANY_PROFILE_SOURCE_NAME))
    else:
        report(4, "TWSE stock symbols are ready.")

    counts = _market_counts(db)
    if counts.get("TPEX", 0) == 0:
        report(5, "Using the official TPEx domestic company list as a bounded fallback.")
        attempts.append(_refresh_named_source(db, TPEX_DOMESTIC_COMPANY_PROFILE_SOURCE_NAME))
        attempts.append(_refresh_named_source(db, TPEX_FOREIGN_COMPANY_PROFILE_SOURCE_NAME))
    else:
        report(5, "TPEx stock symbols are ready.")

    report(6, "Finalizing first-run stock symbol coverage.")
    counts = _market_counts(db)
    stock_count = _stock_master_count(db)
    successful_attempts = [row for row in attempts if row["status"] == "success"]
    failed_attempts = [row for row in attempts if row["status"] != "success"]

    if stock_count == 0:
        failures = "; ".join(
            f"{row['source_name']}: {row.get('error_message') or row['status']}"
            for row in failed_attempts
        )
        raise RuntimeError(
            "First-run stock symbol bootstrap did not produce any stock master rows. "
            f"{failures or 'No official source returned usable rows.'}"
        )

    coverage_ready = counts.get("TWSE", 0) > 0 and counts.get("TPEX", 0) > 0
    return {
        "status": "ready" if coverage_ready else "partial",
        "initial_count": initial_count,
        "stock_count": stock_count,
        "created_source_count": len(created_sources),
        "source_attempt_count": len(attempts),
        "source_success_count": len(successful_attempts),
        "source_error_count": len(failed_attempts),
        "market_counts": counts,
        "sync": sync_result,
        "results": attempts,
        "message": (
            "First-run Taiwan stock symbols were fetched from official sources."
            if coverage_ready
            else "First-run stock symbols are partially available; source failures remain visible."
        ),
    }


def refresh_stock_master_profiles(db: Session, *, expected_date: date) -> dict[str, Any]:
    """Refresh official directories and their independent listing evidence once per day.

    Receipt acquisition freshness is separate from the profile's report date.
    Only successfully parsed, persisted profile lineage can satisfy the readback.
    Existing parsers own master/profile upserts; absence never deactivates a stock.
    """
    start = datetime.combine(expected_date, time.min, tzinfo=TAIWAN_TZ).astimezone(timezone.utc)
    end = datetime.now(timezone.utc)
    if start > end:
        raise ValueError("Company profile refresh cannot target a future date")
    names = (TWSE_COMPANY_PROFILE_SOURCE_NAME, TPEX_DOMESTIC_COMPANY_PROFILE_SOURCE_NAME,
             TPEX_FOREIGN_COMPANY_PROFILE_SOURCE_NAME, TPEX_LISTING_SOURCE_NAME)
    results = []
    coverage = []
    for name in names:
        source = db.query(SourceRegistry).filter(SourceRegistry.source_name == name).one_or_none()
        def observed_receipt():
            if source is None:
                return None
            if name == TPEX_LISTING_SOURCE_NAME:
                return (db.query(RawFetchResult.id)
                        .filter(RawFetchResult.source_id == source.id, RawFetchResult.url == TPEX_LISTING_URL,
                                RawFetchResult.fetched_at >= start, RawFetchResult.fetched_at <= datetime.now(timezone.utc),
                                RawFetchResult.content_hash.is_not(None), RawFetchResult.status_code == 200,
                                RawFetchResult.parser_version == LISTING_VERSION)
                        .order_by(RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc()).first())
            return (db.query(RawFetchResult.id).join(StockProfile,
                    StockProfile.raw_result_id == RawFetchResult.id)
                .filter(StockProfile.source_id == source.id, RawFetchResult.source_id == source.id,
                        RawFetchResult.fetched_at >= start, RawFetchResult.fetched_at <= datetime.now(timezone.utc),
                        RawFetchResult.content_hash.is_not(None), RawFetchResult.parser_version.is_not(None))
                .order_by(RawFetchResult.fetched_at.desc()).first())
        receipt = observed_receipt()
        if source is None or not source.enabled:
            result = {"source_name": name, "status": "error", "error_message": "PROFILE_SOURCE_UNAVAILABLE"}
        elif receipt is not None:
            result = {"source_name": name, "status": "skipped_current", "raw_result_id": receipt[0]}
        else:
            result = _refresh_named_source(db, name)
            receipt = observed_receipt()
        current = receipt is not None and result["status"] in {"success", "skipped_current"}
        results.append(result)
        coverage.append({"source_name": name, "source_id": source.id if source else None,
                         "current": current, "raw_result_id": receipt[0] if receipt else None})
    current_count = sum(row["current"] for row in coverage)
    db.rollback()  # Release the final profile read snapshot before the official venue requests.
    lifecycle = (refresh_taiwan_delistings(expected_date=expected_date)
                 if any(row["status"] in {"success", "skipped_current"} for row in results) else {})
    lifecycle_ready = all(v["status"] in {"success", "skipped_current"} for v in lifecycle.values())
    from app.market.tw_etf import refresh_etf_listing_catalog
    etf_catalog = refresh_etf_listing_catalog(db, expected_date=expected_date)
    etf_ready = all(v["status"] in {"success", "skipped_current"} for v in etf_catalog.values())
    return {"status": "success" if current_count == len(names) and lifecycle_ready and etf_ready else "partial_success" if current_count or etf_ready else "error",
            "venue_lifecycle": lifecycle,
            "etf_catalog": etf_catalog,
            "results": results,
            "coverage": {"expected_key": expected_date.isoformat(),
                "basis": "successful_parsed_receipt_acquisition_date", "source_count": len(names),
                "current_source_count": current_count, "complete": current_count == len(names) and lifecycle_ready and etf_ready,
                "sources": coverage}}


def run_stock_master_bootstrap_job(
    job_id: int,
    allow_existing: bool = False,
) -> None:
    job_service.run_tracked_job(
        job_id,
        lambda db, progress: bootstrap_stock_master(
            db,
            progress,
            allow_existing=allow_existing,
        ),
    )


def enqueue_stock_master_bootstrap_if_needed() -> tuple[int | None, bool]:
    if not settings.enable_stock_master_bootstrap:
        return None, False

    db = SessionLocal()
    try:
        if _stock_master_count(db) > 0:
            return None, False

        _ensure_default_sources(db)

        request = {
            "reason": "empty_stock_master",
            "markets": ["TWSE", "TPEX"],
            "provider_policy": "official_bounded",
        }
        job, created = job_service.enqueue_job(
            db=db,
            job_type=BOOTSTRAP_JOB_TYPE,
            target=BOOTSTRAP_TARGET,
            request=request,
            progress_total=6,
            message="Queued first-run Taiwan stock symbol bootstrap.",
            task=run_stock_master_bootstrap_job,
            dedupe_active=True,
        )
        return job.id, created
    finally:
        db.close()


__all__ = [
    "BOOTSTRAP_JOB_TYPE",
    "bootstrap_stock_master",
    "enqueue_stock_master_bootstrap_if_needed",
    "run_stock_master_bootstrap_job",
]
