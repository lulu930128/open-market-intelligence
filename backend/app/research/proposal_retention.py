"""Current active-list policy. Historical Journal reads have no dependency on these receipts."""

from datetime import date, datetime, time
import json

from sqlalchemy import func, literal_column, select

from .candidate_store import candidates
from .journal_projection import projection, retirements
from .market_policy import market_timezone, session_close
from app.market import trading_calendar as calendar
from datetime import timedelta
from .trade_proposal import utc_text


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


ADOPTION_PATHS = ("$.raw.reference_notes.research_proposal.proposal_id", "$.raw.research_proposal.creation_id")


def _candidate_links(as_of, creation_id=None):
    links = []
    for path in ADOPTION_PATHS:
        key = func.json_extract(candidates.c.payload, literal_column(f"'{path}'"))
        links.append(
            select(key).where(
                key.is_not(None) if creation_id is None else key == creation_id,
                func.julianday(candidates.c.recorded_at) <= func.julianday(utc_text(as_of)),
            )
        )
    return links[0].union_all(links[1])


def retirement_visible(heads, as_of):
    """Later explicit adoption/upgrade can restore visibility, including as-of pages."""
    # Compact ranked heads omit large summaries. Resolve evidence only for
    # retired immutable revisions instead of carrying every summary through sort.
    reference = heads if "summary_json" in heads.c else projection.alias("retired_record")
    children = projection.alias("upgraded")
    upgraded = (
        select(children.c.revision_id)
        .where(
            children.c.source_id == reference.c.creation_id,
            children.c.source_hash == func.json_extract(reference.c.summary_json, "$.evidence_hash"),
            children.c.recorded_at <= utc_text(as_of),
        )
        .correlate(reference)
        .exists()
    )
    adopted = reference.c.creation_id.in_(_candidate_links(as_of))
    retired = select(retirements.c.revision_id)
    if reference is not heads:
        retired = retired.select_from(retirements.join(
            reference, retirements.c.revision_id == reference.c.revision_id))
    return (
        retired
        .where(
            retirements.c.revision_id == heads.c.revision_id,
            retirements.c.retired_at <= utc_text(as_of),
            ~upgraded,
            ~adopted,
        )
        .correlate(heads)
        .exists()
    )


def assessment(db, head, original, *, as_of):
    fields = json.loads(head.fields)
    retained = {"status": "retained", "expires_at": None}
    if fields[4]:
        return {**retained, "status": "deleted"}
    origin, market = head.origin, head.market
    if origin not in ("OMI_SCREEN", "PROGRAM_NOMINATION"):
        return retained
    if db.scalar(_candidate_links(as_of, head.creation_id).limit(1)):
        return {**retained, "reason": "CANDIDATE_ADOPTED"}
    anchor = datetime.fromisoformat(original.recorded_at)
    zone = market_timezone(market)
    if origin == "OMI_SCREEN":
        evidence_hash = json.loads(head.summary_json)["evidence_hash"]
        upgraded = (
            select(projection.c.revision_id)
            .where(
                projection.c.source_id == head.creation_id,
                projection.c.source_hash == evidence_hash,
                projection.c.recorded_at <= utc_text(as_of),
            )
            .limit(1)
        )
        if db.scalar(upgraded):
            return {**retained, "reason": "UPGRADED_OBSERVATION"}
        return screen_deadline(original, as_of)
    elif original.managed_until:
        anchor = datetime.combine(date.fromisoformat(original.managed_until), time.max, zone)
        policy = f"{market.lower()}.research.program.observation_window.v2"
        expires = opening_after(anchor, 1, market=market)
    else:
        policy = PROGRAM_POLICY.replace("tw.", market.lower() + ".", 1)
        expires = opening_after(anchor, 3, market=market)
    return {
        "policy": policy,
        "anchor_at": anchor.isoformat(),
        "expires_at": expires.isoformat() if expires else None,
        "status": "blocked" if expires is None else "due" if as_of >= expires else "scheduled",
        **({"reason": "TRADING_CALENDAR_UNVERIFIED"} if expires is None else {}),
    }


def screen_deadline(original, as_of):
    fields = json.loads(original.fields)
    market = original.market
    if fields[17] is not True:
        return {"status": "blocked", "expires_at": None, "reason": "AUTOMATIC_ORIGIN_UNVERIFIED"}
    if original.mid_swing:
        if not fields[18] or not fields[19]:
            return {"status": "blocked", "expires_at": None, "reason": "FROZEN_WINDOW_UNVERIFIED"}
        close = session_close(market, date.fromisoformat(fields[18]))
        if as_of <= close:
            return {"status": "retained", "expires_at": None, "reason": "ACTIVE_MID_SWING_WINDOW",
                    "next_check_at": (close + timedelta(microseconds=1)).isoformat()}
    anchor = datetime.fromisoformat(original.recorded_at)
    opening = opening_after(anchor, 1, market=market)
    expires = session_close(market, opening.date()) if opening else None
    return {"status": "blocked" if expires is None else "due" if as_of >= expires else "scheduled",
            "anchor_at": anchor.isoformat(), "expires_at": expires.isoformat() if expires else None,
            "policy": f"{market.lower()}.research.screen.next_complete_close.v2",
            **({"reason": "TRADING_CALENDAR_UNVERIFIED"} if expires is None else {})}


def expire_head(db, head, *, now):
    """Caller holds the Journal writer reservation and selected this current revision."""
    from . import trade_journal

    original = (
        head
        if head.revision == 1
        else db.execute(
            select(projection).where(projection.c.creation_id == head.creation_id, projection.c.revision == 1)
        ).one()
    )
    decision = assessment(db, head, original, as_of=now)
    if decision["status"] != "due":
        return decision
    if head.origin == "OMI_SCREEN":
        db.execute(
            retirements.insert().values(
                revision_id=head.revision_id,
                retired_at=utc_text(now),
                expires_at=decision["expires_at"],
                policy=decision["policy"],
            )
        )
        return {**decision, "status": "retired"}
    marker = trade_journal.delete_proposal(
        db,
        creation_id=head.creation_id,
        expected_revision_id=head.revision_id,
        now=now,
        change_reason=f"Automatic retention: {decision['policy']}; due {decision['expires_at']}",
    )
    return {**decision, "status": "deleted", "revision_id": marker.revision_id}


def assess_retention(db, version, *, as_of):
    head = db.execute(select(projection).where(projection.c.revision_id == version.revision_id)).one()
    original = db.execute(
        select(projection).where(projection.c.creation_id == version.creation_id, projection.c.revision == 1)
    ).one()
    return assessment(db, head, original, as_of=as_of)
