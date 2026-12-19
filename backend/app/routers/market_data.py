from __future__ import annotations

from typing import Literal
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.jobs import service as job_service
from app.jobs.eod_coverage import enqueue_eod_coverage_reconcile
from app.jobs.schemas import JobRunRead
from app.db.eod_checkpoint import cached_eod_coverage_projection
from app.market_data.eod_coverage_schemas import (
    EODCoverageListRead,
    EODCoverageReconcileRequest,
)


router = APIRouter()


@router.get("/archive/bars/{region}")
def read_archived_observations(
    region: Literal["US", "TW"], day: date, interval: Literal["1m", "1d"],
    symbol: str = Query(min_length=1, max_length=32),
):
    """Raw archive observations by provider. No live selection, adjustments or refresh."""
    from app.db.cold_catalog import observations
    try:
        return observations(region, symbol, day, interval)
    except LookupError:
        raise HTTPException(status_code=404, detail="No archived partition") from None
    except (OSError, ValueError, RuntimeError, TypeError):
        raise HTTPException(status_code=503, detail="Archive unavailable or changed") from None


@router.get("/archive/{dataset}")
def read_archived_dataset(
    dataset: str, after: str | None = Query(default=None, max_length=80),
    limit: int = Query(default=50, ge=1, le=200),
    generation: str | None = Query(default=None, pattern="^[a-f0-9]{64}$"),
):
    """Read a frozen archive page. Never refresh or substitute current market data."""
    from app.db.cold_catalog import page
    try:
        return page(dataset, after=after, limit=limit, generation=generation)
    except FileExistsError:
        raise HTTPException(status_code=409, detail="Archive generation changed") from None
    except LookupError:
        raise HTTPException(status_code=404, detail="Unknown archive dataset") from None
    except (OSError, ValueError, RuntimeError, TypeError):
        raise HTTPException(status_code=503, detail="Archive unavailable or changed") from None


@router.get("/eod-coverage", response_model=EODCoverageListRead)
def get_eod_coverage(
    market: Literal["TW", "US"] | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """Read the latest saved checkpoints without provider or job side effects."""

    return cached_eod_coverage_projection(db, market=market)


@router.post(
    "/eod-coverage/reconcile",
    response_model=JobRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def reconcile_eod_coverage(payload: EODCoverageReconcileRequest, db: Session = Depends(get_db)):
    try:
        job, _created = enqueue_eod_coverage_reconcile(
            db,
            market=payload.market,
            repair=payload.repair,
            grouped_daily=payload.grouped_daily,
            expected_trade_date=payload.expected_trade_date,
            max_symbols=payload.max_symbols,
            max_runtime_seconds=payload.max_runtime_seconds,
            sleep_seconds=payload.sleep_seconds,
            max_consecutive_errors=payload.max_consecutive_errors,
        )
    except job_service.JobExecutionCapacityFull as exc:
        if str(exc) != "JOB_TARGET_ADMISSION_BUSY":
            raise
        raise HTTPException(status_code=503, detail="JOB_TARGET_ADMISSION_BUSY") from exc
    return job_service.serialize_job(job)


__all__ = ["router"]
