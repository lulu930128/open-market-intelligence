"""Read-only decision window for a locally staged order, independent of broker state."""
from datetime import date, datetime

from app.market.exchange_calendar_cache import cached_market_holiday
from app.market.trading_calendar import has_taiwan_calendar_year, is_taiwan_trading_day
from app.us_market.trading_calendar import is_us_trading_day

from .market_policy import market_timezone, session_close


def decision_window(record, first, now: datetime, *, entry_dates: tuple[date, ...] | None = None):
    """None means an ordinary day decision. An empty research window is unverified."""
    created_at = first.get("recorded_at") if first and first.get("event") == "CREATED" else None
    market = record["raw"].get("market", "TW")
    result = dict(created_at=created_at, decision_date=None, market_date=None, expires_at=None)

    def outcome(state, reason):
        return {**result, "state": state, "reason": reason}

    if market not in ("TW", "US") or now.utcoffset() is None:
        return outcome("REVIEW", "STAGE_DATE_UNKNOWN")
    local = now.astimezone(market_timezone(market))
    today = local.date()
    result["market_date"] = today.isoformat()
    try:
        created = datetime.fromisoformat(created_at)
    except (ValueError, TypeError):
        return outcome("REVIEW", "STAGE_DATE_UNKNOWN")
    if (created.utcoffset() is None or created > now
            or first["raw"].get("market", "TW") != market):
        return outcome("REVIEW", "STAGE_DATE_UNKNOWN")
    decision_date = created.astimezone(local.tzinfo).date()
    result["decision_date"] = decision_date.isoformat()
    if record["manual_stage"].get("submission") is not None or record["manual_stage"]["state"] != "STAGED":
        return outcome("LOCKED", "STAGE_SUBMISSION_LOCKED")
    if entry_dates is not None:
        if not entry_dates:
            return outcome("REVIEW", "STAGE_ENTRY_WINDOW_UNVERIFIED")
        if today > entry_dates[-1]:
            return outcome("EXPIRED", "STAGE_DECISION_EXPIRED")
        if today not in entry_dates:
            return outcome("REVIEW", "STAGE_OUTSIDE_ENTRY_WINDOW")
    elif decision_date < today:
        return outcome("EXPIRED", "STAGE_DECISION_EXPIRED")
    covered = has_taiwan_calendar_year(today.year) if market == "TW" else cached_market_holiday("us", today).covered
    if not covered:
        return outcome("REVIEW", "STAGE_CALENDAR_UNVERIFIED")
    trading_day = is_taiwan_trading_day(today) if market == "TW" else is_us_trading_day(today)
    if not trading_day:
        return outcome("REVIEW", "STAGE_NON_TRADING_DAY")
    close = session_close(market, today)
    result["expires_at"] = close.isoformat()
    if now >= close:
        if entry_dates and today < entry_dates[-1]:
            return outcome("REVIEW", "STAGE_OUTSIDE_ENTRY_WINDOW")
        return outcome("EXPIRED", "STAGE_DECISION_EXPIRED")
    if record["state"] != "ACTIVE":
        return outcome("LOCKED", "STAGE_NOT_SENDABLE")
    return outcome("CURRENT", "STAGE_ENTRY_WINDOW" if entry_dates else "STAGE_SAME_TRADING_DAY")
