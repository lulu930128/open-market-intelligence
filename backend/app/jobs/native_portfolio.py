"""Observe Native without invoking the SDK. JobService owns inventory projection."""

from datetime import datetime, timezone
import time

from app.config import settings
from app.db.session import SessionLocal
from app.jobs import service as jobs
from app.market.indices import is_taiwan_index_live_refresh_window
from app.market.kgi_native_quotes import project_native_ticks
from app.portfolio import kgi_sync, native


JOB_TYPE = "portfolio.native_snapshot_projection"


def run_native_portfolio_projection(job_id: int) -> None:
    def worker(db, progress):
        # Admission or restart may precede a reconnect. Re-read the published
        # snapshot, never replay a broker operation or queue private account rows.
        db.rollback()
        snapshot = native.read_native_snapshot()
        try:
            result = kgi_sync.apply_native_snapshot(db, snapshot)
        except Exception as exc:
            db.rollback()
            # Job errors are public. Do not include SQL arguments or SDK rows.
            raise RuntimeError(f"NATIVE_PROJECTION_FAILED:{type(exc).__name__}") from None
        return {
            **{k: result[k] for k in (
                "status", "snapshot_id", "revision", "updated_count", "closed_count",
                "unresolved_count", "created_count", "observation_accepted", "complete",
            ) if k in result},
            "reason_code": snapshot.get("reason_code"),
            "acquisition_id": snapshot.get("acquisition_id") or snapshot.get("snapshot_id"),
            "acquisition_started_at": snapshot.get("acquisition_started_at"),
            "received_at": snapshot.get("received_at"),
            "projected_at": datetime.now(timezone.utc).isoformat(),
        }

    jobs.run_tracked_job(job_id, worker, expected_job_type=JOB_TYPE)


def collect_native_snapshot() -> dict:
    snapshot = native.read_native_snapshot()
    with SessionLocal() as db:
        ticks = project_native_ticks(db, snapshot, now=datetime.now(timezone.utc))
        if kgi_sync.snapshot_projected(db, snapshot):
            return {"inventory": "unchanged", "ticks": ticks}
        db.rollback()
        job, created = jobs.enqueue_job(
            db=db, job_type=JOB_TYPE, target="TW", dedupe_active=True,
            task=run_native_portfolio_projection,
        )
        return {"inventory": "queued" if created else "active", "job_id": job.id, "ticks": ticks}


def add_native_portfolio_job(scheduler) -> None:
    # Match existing market clocks. The fast path reads a published snapshot,
    # never requests InventorySum. Native owns the independent account heartbeat.
    live = max(int(settings.scheduler_taiwan_market_index_interval_seconds), 5)
    idle = max(int(settings.scheduler_taiwan_market_breadth_interval_seconds), 30)
    next_due = 0.0
    was_live = None

    def observe():
        nonlocal next_due, was_live
        active = is_taiwan_index_live_refresh_window()
        now = time.monotonic()
        cadence = live if active else idle
        if cadence == min(live, idle) or active != was_live or now >= next_due:
            next_due = now + cadence
            was_live = active
            return collect_native_snapshot()

    scheduler.add_job(
        observe, trigger="interval", seconds=min(live, idle),
        id="native_portfolio_projection", next_run_time=datetime.now(timezone.utc),
        replace_existing=True, coalesce=True, max_instances=1,
    )
