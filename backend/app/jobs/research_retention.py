"""Bounded Scheduler-owned journal maintenance, independent of provider jobs."""

import logging
from threading import Lock
from time import monotonic

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.db.models import utc_now
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.research import proposal_retention, trade_journal
from app.research.journal_projection import checkpoint, projection

logger = logging.getLogger(__name__)
_lock = Lock()
_status = {"status": "not_started"}


def retention_status():
    return dict(_status)


def run_cycle(session_factory=None, *, now=None, limit=None, time_budget_seconds=10):
    global _status
    if not _lock.acquire(blocking=False):
        return {"status": "already_running"}
    if session_factory is None:
        from app.db.session import SessionLocal

        session_factory = SessionLocal
    started = monotonic()
    summary = {
        "status": "bounded",
        "observed_at": (now or utc_now()).isoformat(),
        "examined": 0,
        "retired": 0,
        "deleted": 0,
        "blocked": 0,
        "conflicts": 0,
        "errors": 0,
    }
    try:
        with exchange_calendar_read_scope():
            while (limit is None or summary["examined"] < limit) and monotonic() - started < time_budget_seconds:
                at = now or utc_now()
                delta = {key: 0 for key in ("examined", "deleted", "retired", "blocked", "errors")}
                with session_factory() as db, db.begin():
                    trade_journal.reserve_write(db)
                    cursor = db.scalar(select(checkpoint.c.after_id).where(checkpoint.c.id == 1))
                    if cursor is None:
                        db.execute(checkpoint.insert().values(id=1, after_id=""))
                        cursor = ""
                    query, _ = trade_journal._proposal_heads_query(
                        as_of=at, origins=("OMI_SCREEN", "PROGRAM_NOMINATION"), after_creation_id=cursor
                    )
                    heads = db.execute(
                        query.order_by(projection.c.creation_id).limit(
                            50 if limit is None else min(50, limit - summary["examined"])
                        )
                    ).all()
                    for head in heads:
                        try:
                            with db.begin_nested():
                                decision = proposal_retention.expire_head(db, head, now=at)
                            if decision["status"] in ("deleted", "retired", "blocked"):
                                delta[decision["status"]] += 1
                        except (ValueError, LookupError, TypeError):
                            logger.exception("Research retention preserved invalid proposal %s", head.creation_id)
                            delta["errors"] += 1
                        delta["examined"] += 1
                        cursor = head.creation_id
                        if monotonic() - started >= time_budget_seconds:
                            break
                    db.execute(
                        checkpoint.update().where(checkpoint.c.id == 1).values(after_id=cursor if heads else "")
                    )
                for key, value in delta.items():
                    summary[key] += value
                if not heads:
                    summary["status"] = "completed_scan"
                    break
    except OperationalError:
        summary["status"] = "database_unavailable"
        summary["errors"] += 1
        logger.exception("Research retention deferred; database unavailable")
    except Exception:
        summary["status"] = "error"
        summary["errors"] += 1
        logger.exception("Research retention failed; unfinished proposals retained")
    finally:
        summary["elapsed_seconds"] = round(monotonic() - started, 3)
        _status = summary
        _lock.release()
    logger.info("RESEARCH_RETENTION %s", summary)
    return dict(summary)


def add_research_retention_job(scheduler):
    # Exact open-minute trigger plus catch-up after an offline/restart interval.
    # Calendar eligibility is decided by Research, never by weekday cron math.
    scheduler.add_job(
        run_cycle,
        trigger="cron",
        minute="*",
        second=0,
        timezone="Asia/Taipei",
        id="research_proposal_retention",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
