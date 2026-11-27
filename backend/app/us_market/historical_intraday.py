"""US session validation and bounded coverage for completed intraday evidence."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum

from app.us_market.trading_calendar import (
    US_MARKET_TIMEZONE, is_us_trading_day, us_session_close_time,
    us_post_market_close_time,
)

US_INTRADAY_HISTORY_DAYS = 35

class USIntradayRequestedScope(str, Enum):
    CURRENT_SESSION = "current_session"
    COMPLETED_HISTORY = "completed_history"
    INELIGIBLE = "ineligible"


@dataclass(frozen=True)
class USIntradayScopeRequest:
    trade_date: date
    session_scope: str
    scope: USIntradayRequestedScope
    reason_code: str | None = None


def _intraday_window(
    trade_date: date | str, *, now: datetime, session_scope: str = "regular",
) -> tuple[datetime, datetime]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    day = date.fromisoformat(trade_date) if isinstance(trade_date, str) else trade_date
    if not isinstance(day, date) or isinstance(day, datetime):
        raise ValueError("trade_date must be an ISO date")
    if session_scope not in {"regular", "extended", "all"}:
        raise ValueError("unsupported US session scope")
    if not is_us_trading_day(day):
        raise ValueError("US_INTRADAY_NO_TRADING_SESSION")
    start = datetime.combine(day, time(9, 30) if session_scope == "regular" else time(4), US_MARKET_TIMEZONE)
    end = datetime.combine(day, us_session_close_time(day) if session_scope == "regular" else us_post_market_close_time(day), US_MARKET_TIMEZONE)
    return start, end


def completed_intraday_window(
    trade_date: date | str, *, now: datetime, session_scope: str = "regular",
) -> tuple[datetime, datetime]:
    start, end = _intraday_window(trade_date, now=now, session_scope=session_scope)
    if now < end:
        raise ValueError("US_INTRADAY_SESSION_NOT_COMPLETED")
    return start, end


def requested_us_intraday_scope(
    trade_date: date | str, *, now: datetime, session_scope: str = "regular",
) -> USIntradayScopeRequest:
    """Resolve explicit date intent; current evidence still belongs to Market Truth.

    An extended/all request remains current until the exchange's post-market
    close, including the early-close schedule. Eligibility does not assert
    evidence availability, freshness, or Daily release.
    """
    day = date.fromisoformat(trade_date) if isinstance(trade_date, str) else trade_date
    try:
        start, end = _intraday_window(day, now=now, session_scope=session_scope)
        if day == now.astimezone(US_MARKET_TIMEZONE).date() and start <= now < end:
            return USIntradayScopeRequest(day, session_scope, USIntradayRequestedScope.CURRENT_SESSION)
        completed_intraday_window(day, now=now, session_scope=session_scope)
    except ValueError as exc:
        if not str(exc).startswith("US_INTRADAY_"):
            raise
        return USIntradayScopeRequest(day, session_scope, USIntradayRequestedScope.INELIGIBLE, str(exc))
    return USIntradayScopeRequest(day, session_scope, USIntradayRequestedScope.COMPLETED_HISTORY)


def regular_intraday_coverage(times: list[datetime], *, trade_date: date) -> dict:
    coverage = session_intraday_coverage(times, trade_date=trade_date, session_scope="regular")
    coverage.pop("sessions")  # Existing typed regular-session projection.
    return coverage


def session_intraday_coverage(times: list[datetime], *, trade_date: date, session_scope: str,
                              unfinalized_times=(), evaluated_at=None) -> dict:
    """Attribute observed minutes to disjoint exchange sessions. Absent minutes have unknown activity."""
    opening = datetime.combine(trade_date, time(9, 30), US_MARKET_TIMEZONE)
    closing = datetime.combine(trade_date, us_session_close_time(trade_date), US_MARKET_TIMEZONE)
    windows = {
        "pre_market": (datetime.combine(trade_date, time(4), US_MARKET_TIMEZONE), opening),
        "regular": (opening, closing),
        "after_hours": (closing, datetime.combine(trade_date, us_post_market_close_time(trade_date), US_MARKET_TIMEZONE)),
    }
    scopes = {"regular": ("regular",), "extended": ("pre_market", "after_hours"), "all": tuple(windows)}
    if session_scope not in scopes:
        raise ValueError("unsupported US session scope")
    selected = {key: windows[key] for key in scopes[session_scope]}
    expected = {start + timedelta(minutes=i) for start, end in selected.values()
                for i in range(int((end - start).total_seconds() // 60))}
    observed = [value.astimezone(US_MARKET_TIMEZONE) for value in times
                if any(start <= value < end for start, end in selected.values())]
    unique = set(observed)
    elapsed_grid = expected if evaluated_at is None else {
        stamp for stamp in expected if stamp + timedelta(minutes=1) <= evaluated_at
    }
    missing = sorted(elapsed_grid - unique)
    duplicates = len(observed) - len(unique)
    non_monotonic = sum(right < left for left, right in zip(observed, observed[1:]))
    off_grid = len(unique - expected)
    gap_count = sum(index == 0 or value - missing[index - 1] != timedelta(minutes=1) for index, value in enumerate(missing))
    sessions = {}
    for key, (start, end) in selected.items():
        values = [stamp for stamp in observed if start <= stamp < end]
        slots = len(set(values) & expected)
        total = int((end - start).total_seconds() // 60)
        unfinalized = sum(start <= stamp < end for stamp in unfinalized_times)
        complete = slots == total and len(values) == slots and values == sorted(values) and not unfinalized
        sessions[key] = {"expected_point_count": total, "observed_slot_count": slots,
                         "unverified_slot_count": total - slots, "source_absent_slot_count": 0,
                         "unfinalized_count": unfinalized,
                         "coverage_status": "complete" if complete else "partial" if values else "missing"}
        if evaluated_at is not None:
            elapsed = max(0, min(total, (evaluated_at - start) // timedelta(minutes=1)))
            observed_elapsed = sum(stamp + timedelta(minutes=1) <= evaluated_at
                                   for stamp in set(values) if stamp in expected)
            sessions[key].update(elapsed_slot_count=elapsed, pending_slot_count=total-elapsed,
                                 unverified_slot_count=elapsed-observed_elapsed, source_absent_slot_count=None,
                                 coverage_status=("not_started" if evaluated_at < start else "in_progress"
                                                  if evaluated_at < end else sessions[key]["coverage_status"]))
    return {
        "sessions": sessions,
        "expected_point_count": len(expected), "point_count": len(observed),
        "unfinalized_count": sum(row["unfinalized_count"] for row in sessions.values()),
        "missing_slot_count": len(missing), "duplicate_count": duplicates,
        "non_monotonic_count": non_monotonic, "off_grid_count": off_grid,
        "gap_count": gap_count,
        "first_bar_time": min(observed).isoformat() if observed else None,
        "last_bar_time": max(observed).isoformat() if observed else None,
        "coverage_status": "not_started" if all(r["coverage_status"] == "not_started" for r in sessions.values())
                           else "in_progress" if any(r["coverage_status"] in {"not_started", "in_progress"}
                                                      for r in sessions.values())
                           else "complete" if not (missing or duplicates or non_monotonic or off_grid)
                           and all(row["coverage_status"] == "complete" for row in sessions.values())
                           else "partial" if observed else "missing",
    }
