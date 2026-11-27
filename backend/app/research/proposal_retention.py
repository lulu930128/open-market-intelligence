"""Pure retention assessment and an explicit append-only expiry command.

The calendar owner supplies trading days/open times. Missing calendar or an
unproven rejection retains the proposal; no GET, provider IO or repair occurs.
The caller owns the transaction and the existing Journal CAS arbitrates moves.
"""
from datetime import datetime, time, timedelta, timezone
import json

from app.db.models import JobRun
from app.market import trading_calendar as calendar
from app.research import trade_journal as journal
from app.research.trade_proposal import utc_text

REJECTED_POLICY = "tw.research.rejected.next_open.v1"
PROGRAM_POLICY = "tw.research.program.two_full_sessions.v1"


def opening_after(anchor: datetime, count: int, *, market="TW") -> datetime | None:
    """The Nth verified opening strictly after an instant, bounded to 62 days."""
    utc_text(anchor)
    if market == "US":
        from app.us_market import trading_calendar as us_calendar
        from app.market.calendar_status import build_us_calendar_status
        zone, open_time = us_calendar.US_MARKET_TIMEZONE, us_calendar.US_SESSION_OPEN_TIME
        is_trading = us_calendar.is_us_trading_day
        verified = set(build_us_calendar_status(anchor)["calendar_verified_years"])
        has_year = lambda year: year in verified
    elif market == "TW":
        zone, open_time = calendar.TAIWAN_TZ, calendar.TAIWAN_SESSION_OPEN_TIME
        is_trading, has_year = calendar.is_taiwan_trading_day, calendar.has_taiwan_calendar_year
    else:
        return None
    day = anchor.astimezone(zone).date()
    for _ in range(62):
        if not has_year(day.year):
            return None
        opening = datetime.combine(day, open_time, zone)
        if is_trading(day) and opening > anchor:
            count -= 1
            if count == 0:
                return opening
        day += timedelta(days=1)
    return None


def assess_retention(db, version, *, as_of: datetime) -> dict:
    utc_text(as_of)
    origin = journal.workflow_origin(version)
    retained = {"status": "retained", "expires_at": None}
    if version.deleted_at is not None or version.market not in {"TW", "US"}:
        return retained
    signal = getattr(version.strategy, "screening", None)
    if signal is not None and signal.right_trend is not None:
        # Daily active-view retirement must never tombstone frozen right-side
        # research, including failed formal reviews or adopted snapshots.
        return retained
    if origin == "PROGRAM_NOMINATION":
        original = journal.list_versions(db, creation_id=version.creation_id, as_of=as_of)[0]
        if getattr(original.strategy, "management", None) is not None:
            anchor = datetime.combine(original.planned_trade_dates[-1], time(23, 59), calendar.TAIWAN_TZ)
            expires = opening_after(anchor, 1, market=version.market)
            return {"policy": "tw.research.program.observation_window.v2", "anchor_at": anchor.isoformat(),
                "expires_at": expires.isoformat() if expires else None,
                "status": "blocked" if expires is None else "due" if as_of >= expires else "scheduled",
                **({"reason": "TRADING_CALENDAR_UNVERIFIED"} if expires is None else {})}
        anchor, count, policy = original.recorded_at, 3, PROGRAM_POLICY
    elif origin == "OMI_SCREEN" and version.contract_version == "research.observation.v1":
        job = db.query(JobRun).filter(JobRun.job_type == f"{version.market.lower()}.program_nomination",
            JobRun.target == version.creation_id).order_by(JobRun.id.desc()).first()
        if job is None or job.status != "success" or job.ended_at is None:
            return retained
        result = json.loads(job.result_json or "null")
        request = json.loads(job.request_json or "null")
        if not isinstance(result, dict) or result.get("status") != "rejected":
            return retained
        binding = {"creation_id": version.creation_id, "evidence_hash": version.evidence_hash}
        if request != binding or result.get("observation_source") != binding:
            return {**retained, "status": "blocked", "reason": "REJECTION_PROVENANCE_MISMATCH"}
        # SQLite returns naive UTC for DateTime(timezone=True); Journal dates
        # are already aware. The job completion, not its creation, starts TTL.
        anchor = job.ended_at.replace(tzinfo=timezone.utc) if job.ended_at.tzinfo is None else job.ended_at
        count, policy = 1, REJECTED_POLICY
    else:
        return retained
    if anchor > as_of:
        return {**retained, "status": "blocked", "reason": "FUTURE_RETENTION_ANCHOR"}
    policy = policy.replace("tw.", f"{version.market.lower()}.", 1)
    expires = opening_after(anchor, count, market=version.market)
    result = {"policy": policy, "anchor_at": anchor.isoformat(),
              "expires_at": expires.isoformat() if expires else None}
    if expires is None:
        return {**result, "status": "blocked", "reason": "TRADING_CALENDAR_UNVERIFIED"}
    return {**result, "status": "due" if as_of >= expires else "scheduled"}


def expire_proposal(db, *, creation_id: str, expected_revision_id: str, now: datetime) -> dict:
    """Re-read classification and the head in the mutation transaction."""
    versions = journal.list_versions(db, creation_id=creation_id, as_of=now)
    if not versions or versions[-1].deleted_at is not None:
        return {"status": "already_absent"}
    head = versions[-1]
    if head.revision_id != expected_revision_id:
        return {"status": "revision_changed"}
    decision = assess_retention(db, head, as_of=now)
    if decision["status"] != "due":
        return decision
    deleted = journal.delete_proposal(db, creation_id=creation_id, expected_revision_id=head.revision_id,
        now=now, change_reason=f"Automatic retention: {decision['policy']}; due {decision['expires_at']}")
    return {**decision, "status": "deleted", "creation_id": creation_id, "revision_id": deleted.revision_id}
