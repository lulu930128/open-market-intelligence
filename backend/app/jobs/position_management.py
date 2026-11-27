"""Daily evidence delivery only; Native retains the existing exit coordinator."""
from datetime import datetime, timezone
import logging
from app.research.candidate_service import CandidateService
from app.research.candidate_control import ControlRejected, ControlUnavailable
from app.research.position_management import PositionManagementService

logger = logging.getLogger(__name__)
_cursor = ""
_status = {"state": "NOT_STARTED"}


def management_status():
    return dict(_status)


def run_cycle(session_factory=None, service_factory=PositionManagementService, *, limit=50):
    global _cursor, _status
    if session_factory is None:
        from app.db.session import SessionLocal
        session_factory = SessionLocal
    summary = {"state": "OBSERVED", "last_cycle": datetime.now(timezone.utc).isoformat(), "results": []}
    try:
        with session_factory() as db:
            rows = CandidateService(db).staged(after=_cursor, limit=limit)
        for row in rows:
            try:
                with session_factory() as db:
                    result = service_factory(db).observe(row["id"])
                if result["state"] != "NOT_SUBMITTED":
                    summary["results"].append({"stage_id": row["id"], **result})
            except ControlRejected as exc:
                summary["results"].append({"stage_id": row["id"], "state": "REJECTED", "reason": str(exc)})
            except ControlUnavailable as exc:
                summary.update(state="UNAVAILABLE", reason=str(exc))
                break
            except (ValueError, LookupError) as exc:
                summary["results"].append({"stage_id": row["id"], "state": "UNAVAILABLE", "reason": str(exc)})
            _cursor = row["id"]
        else:
            if len(rows) < limit:
                _cursor = ""
    except Exception as exc:
        logger.error("Position management cycle failed: %s", type(exc).__name__)
        summary.update(state="UNAVAILABLE", reason=type(exc).__name__)
    _status = summary
    return dict(summary)


def add_position_management_job(scheduler):
    scheduler.add_job(run_cycle, trigger="interval", seconds=30, id="research_position_management",
                      replace_existing=True, coalesce=True, max_instances=1)
