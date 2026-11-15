"""Bounded Scheduler-owned journal maintenance, independent of provider jobs."""
import logging
from threading import Lock
from time import monotonic

from sqlalchemy.exc import IntegrityError, OperationalError

from app.db.models import utc_now
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.research import proposal_retention, trade_journal

logger = logging.getLogger(__name__)
_lock = Lock()
_cursor = ""
_status = {"status": "not_started"}


def retention_status():
    return dict(_status)


def run_cycle(session_factory=None, *, now=None, limit=500, time_budget_seconds=10):
    global _cursor, _status
    if not _lock.acquire(blocking=False):
        return {"status": "already_running"}
    if session_factory is None:
        from app.db.session import SessionLocal
        session_factory = SessionLocal
    started = monotonic()
    summary = {"status": "bounded", "observed_at": (now or utc_now()).isoformat(),
               "examined": 0, "deleted": 0, "blocked": 0, "conflicts": 0, "errors": 0}
    try:
        with exchange_calendar_read_scope():
            while summary["examined"] < limit and monotonic() - started < time_budget_seconds:
                with session_factory() as db:
                    heads = trade_journal.list_proposal_heads(db, as_of=now or utc_now(),
                        limit=min(50, limit - summary["examined"]), offset=0, market=None,
                        origins=("OMI_SCREEN", "PROGRAM_NOMINATION"), after_creation_id=_cursor)
                if not heads:
                    _cursor = ""
                    summary["status"] = "completed_scan"
                    break
                for head in heads:
                    if monotonic() - started >= time_budget_seconds:
                        break
                    try:
                        with session_factory() as db, db.begin():
                            result = proposal_retention.expire_proposal(db, creation_id=head.creation_id,
                                expected_revision_id=head.revision_id, now=now or utc_now())
                        summary["deleted"] += result["status"] == "deleted"
                        summary["blocked"] += result["status"] == "blocked"
                        summary["conflicts"] += result["status"] == "revision_changed"
                    except IntegrityError:
                        summary["conflicts"] += 1  # Concurrent move/delete wins the original CAS.
                    except (ValueError, LookupError, TypeError):
                        summary["errors"] += 1
                        logger.exception("Research retention preserved invalid proposal %s", head.creation_id)
                    _cursor = head.creation_id
                    summary["examined"] += 1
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
    scheduler.add_job(run_cycle, trigger="cron", minute="*", second=0, timezone="Asia/Taipei",
        id="research_proposal_retention", replace_existing=True, coalesce=True, max_instances=1)
