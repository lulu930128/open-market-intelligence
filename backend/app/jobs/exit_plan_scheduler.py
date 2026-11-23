"""Bounded evidence delivery through the existing scheduler and Native owner."""

from datetime import datetime, time, timezone
import logging
from threading import Lock
from time import monotonic

from app.market.trading_calendar import TAIWAN_TZ, has_taiwan_calendar_year, is_taiwan_trading_day
from app.research.exit_plan_service import ExitPlanService


logger = logging.getLogger(__name__)
_lane = Lock()
_last_cycle = {"status": "NOT_STARTED", "last_cycle": None}


def exit_plan_cycle_status():
    return dict(_last_cycle)


def run_exit_plan_cycle(session_factory=None, service_factory=ExitPlanService, *, clock=None):
    global _last_cycle
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    result = _run_at(now, session_factory, service_factory)
    # Process-local scheduler observation. The Native Journal owns effect truth.
    _last_cycle = {"last_cycle": now.isoformat(), **{k: v for k, v in result.items() if k != "evaluation"}}
    return result


def _run_at(now, session_factory, service_factory):
    local = now.astimezone(TAIWAN_TZ)
    if (not has_taiwan_calendar_year(local.year) or not is_taiwan_trading_day(local.date())
            or not time(8, 25) <= local.time().replace(tzinfo=None) < time(14, 30)):
        return {"status": "WAITING_SESSION", "delivered": 0}
    if not _lane.acquire(blocking=False):
        return {"status": "BUSY", "delivered": 0}
    protection, errors, delivered = [], [], 0
    started = monotonic()
    try:
        if session_factory is None:
            from app.db.session import SessionLocal
            session_factory = SessionLocal
        # Per-strategy enabled consent is already durable. This delivers only
        # cache-owned market evidence; STOP itself never waits for this cycle.
        try:
            with session_factory() as db:
                protection = service_factory(db).deliver_protection_market(now)
        except Exception as exc:
            logger.exception("Exit Plan cycle could not read or deliver the protection catalog")
            errors.append({"phase": "protection", "error_type": type(exc).__name__})
        partial = bool(errors) or any(item["status"] != "DELIVERED" for item in protection)
        # The separate held-stock plan switch does not disable enabled strategies.
        catalog = service_factory(None).list()
        if not catalog["effects_enabled"]:
            return {"status": "PARTIAL" if partial else ("DELIVERED" if protection else "DISABLED"),
                    "held_plans_enabled": False, "delivered": 0, "protection": protection, "errors": errors}
        active = sorted(p["plan"]["plan_id"] for p in catalog["plans"]
                        if p["lifecycle"] == "ARMED" and p["state"] != "COMPLETED")
        for plan_id in active:
            try:
                with session_factory() as db:
                    service_factory(db).preview(plan_id)
                delivered += 1
            except Exception as exc:
                logger.exception("Exit Plan market preview failed for plan %s", plan_id)
                errors.append({"phase": "preview", "plan_id": plan_id, "error_type": type(exc).__name__})
        result = service_factory(None).evaluate_ready() if delivered else None
        return {"status": "PARTIAL" if errors or partial else "EVALUATED", "held_plans_enabled": True,
                "delivered": delivered, "protection": protection, "errors": errors,
                "evaluation": result, "elapsed_seconds": monotonic() - started}
    except Exception as exc:
        logger.exception("Exit Plan cycle stopped")
        return {"status": "PARTIAL" if protection or delivered else "UNAVAILABLE", "delivered": delivered,
                "protection": protection, "errors": errors, "error_type": type(exc).__name__}
    finally:
        _lane.release()


def add_exit_plan_job(scheduler):
    scheduler.add_job(run_exit_plan_cycle, trigger="interval", seconds=30, id="held_stock_exit_plans",
                      replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=15)
    return True
