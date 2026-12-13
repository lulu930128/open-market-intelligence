"""Bounded command adapters over the single Taiwan materialization owner."""

from datetime import datetime, timedelta
from time import monotonic, sleep

from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.jobs.taiwan_intraday_demand import enqueue_intraday_materialization_demand
from app.market.intraday import get_market_intraday_history
from app.market.trading_calendar import TAIWAN_TZ, is_taiwan_trading_day, taiwan_presentation_session
from app.market.tw_intraday_platform import (
    completed_taiwan_intraday_repair_eligibility, intraday_history_start,
)


def refresh_intraday_history_command(
    db: Session, *, stock_id: str, interval: str, range_value: str,
    policy: str, requested_at: datetime | None = None, wait_seconds: float = 8,
) -> dict:
    """Bound each session's work, return the entire chart's durable job set."""
    now = (requested_at or datetime.now(TAIWAN_TZ)).astimezone(TAIWAN_TZ)
    presentation_date = taiwan_presentation_session(now)["trade_date"]
    first = intraday_history_start(interval, range_value, now).date()
    dates = [presentation_date - timedelta(days=i)
             for i in range((presentation_date - first).days + 1)
             if is_taiwan_trading_day(presentation_date - timedelta(days=i))]
    reachable = [day for day in dates if day == presentation_date or
                 completed_taiwan_intraday_repair_eligibility(day.isoformat(), now=now)["eligible"]]
    # require_live applies to the acquisition demand, never to a historical repair.
    if policy == "require_live":
        reachable = reachable[:1]
    jobs: list[JobRun] = []
    attempted_dates: list[str] = []
    for position, day in enumerate(reachable):
        job, _ = enqueue_intraday_materialization_demand(
            db, stock_id=stock_id, consumer="front", requested_at=now,
            trade_date=day.isoformat(), policy=policy, timeout_seconds=60,
            max_external_calls=2, preceding_sessions=position,
        )
        if job is not None:
            attempted_dates.append(day.isoformat())
            jobs.append(job)
    deadline = monotonic() + max(0, min(wait_seconds, 8))
    while jobs and any(job.status in {"queued", "running"} for job in jobs) and monotonic() < deadline:
        # End the read transaction between polls so other connections' commits
        # (including canonical writes) are visible to the synchronous reread.
        db.rollback()
        sleep(min(0.1, max(0, deadline - monotonic())))
        for job in jobs:
            db.refresh(job)
    db.rollback()
    payload = get_market_intraday_history(db=db, stock_id=stock_id,
        interval=interval, range_value=range_value, refresh=False,
        requested_at=requested_at, bypass_snapshot_cache=True)
    pending = any(job.status in {"queued", "running"} for job in jobs)
    complete = (bool(jobs) and len(attempted_dates) == len(dates)
                and all(job.status == "success" for job in jobs))
    payload["acquisition_status"] = "pending" if pending else "success" if complete else "partial"
    payload["materialization_jobs"] = [
        {"job_id": job.id, "status": job.status, "poll_url": f"/api/ai/refresh-status/{job.id}"}
        for job in jobs]
    payload["repair_scope"] = {"requested_trade_dates": [day.isoformat() for day in dates],
        "attempted_trade_dates": attempted_dates, "max_external_calls": 2 * len(reachable),
        "unattempted_trade_dates": [day.isoformat() for day in dates if day.isoformat() not in attempted_dates]}
    limitations = list(payload.get("limitations") or [])
    if pending:
        limitations.append("TW_INTRADAY_MATERIALIZATION_PENDING")
    if len(attempted_dates) < len(dates):
        limitations.append("TW_INTRADAY_REPAIR_WINDOW_BOUNDED")
    if not complete and not pending:
        limitations.append("TW_INTRADAY_MATERIALIZATION_INCOMPLETE")
    payload["limitations"] = list(dict.fromkeys(limitations))
    return payload
