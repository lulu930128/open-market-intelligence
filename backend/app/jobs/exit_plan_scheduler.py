"""Bounded evidence delivery through the existing scheduler and Native owner."""

from datetime import datetime, time, timezone
import logging
from threading import Lock
from time import monotonic

from app.market.trading_calendar import TAIWAN_TZ, has_taiwan_calendar_year, is_taiwan_trading_day
from app.research.candidate_control import ControlUnavailable
from app.research.exit_plan_service import ExitPlanService, deliver_protection_market


logger = logging.getLogger(__name__)
_lane = Lock()
_cursor = ""  # Fairness only. Plan/intent/progress truth stays in Native Journal.


def run_exit_plan_cycle(session_factory=None, service_factory=ExitPlanService, *, clock=None):
    global _cursor
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    local = now.astimezone(TAIWAN_TZ)
    if (not has_taiwan_calendar_year(local.year) or not is_taiwan_trading_day(local.date())
            or not time(8, 25) <= local.time().replace(tzinfo=None) < time(14, 30)):
        return {"status": "WAITING_SESSION", "delivered": 0}
    if not _lane.acquire(blocking=False):
        return {"status": "BUSY", "delivered": 0}
    try:
        if session_factory is None:
            from app.db.session import SessionLocal
            session_factory = SessionLocal
        # Per-strategy enabled consent is already durable. This delivers only
        # cache-owned market evidence; STOP itself never waits for this cycle.
        if service_factory is ExitPlanService:
            with session_factory() as db:
                deliver_protection_market(db, now=now)
        # The separate held-stock plan switch does not disable enabled strategies.
        catalog = service_factory(None).list()
        if not catalog["effects_enabled"]:
            return {"status": "DISABLED", "delivered": 0}
        active = sorted(p["plan"]["plan_id"] for p in catalog["plans"]
                        if p["lifecycle"] == "ARMED" and p["state"] != "COMPLETED")
        selected = [pid for pid in active if pid > _cursor]
        if not selected:
            selected = active
        delivered, errors, started = 0, [], monotonic()
        for plan_id in selected:
            try:
                with session_factory() as db:
                    service_factory(db).preview(plan_id)
                delivered += 1
                _cursor = plan_id
            except ControlUnavailable as exc:
                # These commands deliver idempotent evidence, not order effects.
                # An unrelated plan must not suppress already-delivered work.
                errors.append(str(exc))
                _cursor = plan_id
            except (ValueError, LookupError) as exc:
                errors.append(type(exc).__name__)
                _cursor = plan_id
        result = service_factory(None).evaluate_ready() if delivered else None
        return {"status": "PARTIAL" if errors else "EVALUATED", "delivered": delivered,
                "errors": errors, "evaluation": result, "elapsed_seconds": monotonic() - started}
    except Exception as exc:
        logger.error("Exit Plan cycle stopped: %s", type(exc).__name__)
        return {"status": "UNAVAILABLE", "delivered": 0, "error_type": type(exc).__name__}
    finally:
        _lane.release()


def add_exit_plan_job(scheduler):
    scheduler.add_job(run_exit_plan_cycle, trigger="interval", seconds=30, id="held_stock_exit_plans",
                      replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=15)
    return True
