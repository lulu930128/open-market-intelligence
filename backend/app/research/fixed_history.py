"""Bounded read-only views of fixed obligations; a day query never creates a missing day."""
from datetime import timezone
import json
from sqlalchemy import func, select
from sqlalchemy.orm import load_only
from app.db.models import FixedResearchResult, FixedResearchSession


def history(db, *, market="TW", basis=None, stock_id=None, offset=0, limit=100):
    if market == "US":
        from app.db.models import USFixedResearchResult as Result, USFixedResearchSession as Day
    elif market == "TW":
        Result, Day = FixedResearchResult, FixedResearchSession
    else:
        raise ValueError("INVALID_FIXED_RESEARCH_MARKET")
    selected_day = basis
    if not selected_day and not stock_id:
        selected_day = db.scalar(select(func.max(Day.basis)))
    query = select(Result).order_by(Result.basis.desc(), Result.position)
    if selected_day:
        query = query.where(Result.basis == selected_day)
    if stock_id:
        query = query.where(Result.stock_id == stock_id)
    detail = bool(basis and stock_id)
    session = None
    if selected_day:
        day = db.get(Day, selected_day, options=[load_only(Day.policy_revision, Day.roster_revision, Day.enabled_json)])
        if day:
            enabled = json.loads(day.enabled_json)
            counts = db.execute(select(Result.status, func.count()).where(Result.basis == selected_day,
                Result.stock_id.in_(enabled)).group_by(Result.status)).all() if enabled else []
            session = {"policy_revision": day.policy_revision, "roster_revision": day.roster_revision,
                "enabled_stock_ids": enabled, "status_counts": dict(counts)}
    if not detail:
        query = query.options(load_only(Result.basis, Result.stock_id, Result.status, Result.attempts,
            Result.next_check, Result.summary_json))
    items = []
    rows = db.scalars(query.limit(limit + 1).offset(offset)).all()
    for row in rows[:limit]:
        report = json.loads(row.result_json) if detail and row.result_json else None
        if report and market == "TW":
            from app.jobs.tw_program_nomination import analysis_outcome
            for ref in report.get("observations", []):
                ref["analysis"] = analysis_outcome(db, ref["creation_id"])
        items.append({"basis": row.basis, "stock_id": row.stock_id, "status": row.status, "attempts": row.attempts,
            "next_check": row.next_check.replace(tzinfo=timezone.utc) if row.next_check else None,
            **(json.loads(row.summary_json) if row.summary_json else {}), **({"report": report} if detail else {})})
    return {"market": market, "basis": selected_day, "items": items, "has_more": len(rows) > limit,
        "session": session, "session_recorded": session is not None if selected_day else None,
        "execution_ready": False}
