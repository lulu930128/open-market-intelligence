from datetime import date, datetime, time, timedelta, timezone

from app.market.exchange_calendar_cache import cached_market_holiday

from market_sessions.us import (
    US_MARKET_TIMEZONE,
    US_PRE_MARKET_OPEN_TIME,
    US_SESSION_OPEN_TIME,
    US_SESSION_CLOSE_TIME,
    US_POST_MARKET_CLOSE_TIME,
    US_EARLY_CLOSE_TIME,
    US_EARLY_POST_MARKET_CLOSE_TIME,
    US_DAILY_PRICE_RELEASE_TIME,
    US_EARLY_DAILY_PRICE_RELEASE_TIME,
    US_EARLY_CLOSE_DATES_V1,
    US_SPECIAL_CLOSURE_DATES_V1,
    us_market_holidays,
    us_market_holiday_names,
)


def us_market_holiday_name(value: date) -> str | None:
    cached = cached_market_holiday("us", value)
    if cached.covered:
        return cached.name
    return us_market_holiday_names(value.year).get(value)


def is_us_trading_day(value: date) -> bool:
    return value.weekday() < 5 and us_market_holiday_name(value) is None


def is_us_early_close_day(value: date) -> bool:
    return is_us_trading_day(value) and value in US_EARLY_CLOSE_DATES_V1


def us_session_close_time(value: date) -> time:
    return US_EARLY_CLOSE_TIME if is_us_early_close_day(value) else US_SESSION_CLOSE_TIME


def us_post_market_close_time(value: date) -> time:
    return (
        US_EARLY_POST_MARKET_CLOSE_TIME
        if is_us_early_close_day(value)
        else US_POST_MARKET_CLOSE_TIME
    )


def us_daily_price_release_time(value: date) -> time:
    return (
        US_EARLY_DAILY_PRICE_RELEASE_TIME
        if is_us_early_close_day(value)
        else US_DAILY_PRICE_RELEASE_TIME
    )


def previous_us_trading_day(value: date, *, include_value: bool = True) -> date:
    current = value if include_value else value - timedelta(days=1)

    while not is_us_trading_day(current):
        current -= timedelta(days=1)

    return current


def next_us_trading_day(value: date, *, include_value: bool = False) -> date:
    current = value if include_value else value + timedelta(days=1)

    while not is_us_trading_day(current):
        current += timedelta(days=1)

    return current


def _as_new_york_datetime(value: datetime | None = None) -> datetime:
    if value is None:
        value = datetime.now(timezone.utc)

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)

    return value.astimezone(US_MARKET_TIMEZONE)


def us_daily_price_finalization_time(trade_date: date) -> datetime:
    return datetime.combine(
        trade_date,
        us_daily_price_release_time(trade_date),
        tzinfo=US_MARKET_TIMEZONE,
    ).astimezone(timezone.utc)


def is_us_daily_price_finalized(
    *,
    trade_date: date,
    fetched_at: datetime | None,
) -> bool:
    """Legacy release-window predicate; does not prove vendor data accuracy."""
    if fetched_at is None:
        return False

    normalized_fetched_at = fetched_at
    if normalized_fetched_at.tzinfo is None:
        normalized_fetched_at = normalized_fetched_at.replace(tzinfo=timezone.utc)

    return normalized_fetched_at.astimezone(
        timezone.utc
    ) >= us_daily_price_finalization_time(trade_date)


def us_historical_daily_receipt_boundary(trade_date: date) -> datetime:
    return datetime.combine(trade_date + timedelta(days=1), time.min, US_MARKET_TIMEZONE)


def is_us_historical_daily_receipt(*, trade_date: date, fetched_at: datetime | None) -> bool:
    """A same-exchange-date chart is still a revisable session observation.

    Historical retrieval is a conservative vendor maturity gate, not official
    close proof. Time passing never upgrades a previously captured receipt.
    """
    return bool(
        fetched_at is not None
        and is_us_trading_day(trade_date)
        and _as_new_york_datetime(fetched_at) >= us_historical_daily_receipt_boundary(trade_date)
    )


def us_daily_revision_check_due(*, fetched_at: datetime, now: datetime) -> bool:
    """Revalidate the latest vendor daily once in the next active session.

    Calendar sessions, not wall-clock TTL, keep weekends/holidays valid. A
    successful receipt in that session satisfies the checkpoint; reads do no IO.
    """
    local_now = _as_new_york_datetime(now)
    return (
        is_us_trading_day(local_now.date())
        and local_now.time() >= US_PRE_MARKET_OPEN_TIME
        and _as_new_york_datetime(fetched_at).date() < local_now.date()
    )


def expected_us_daily_price_date(
    *,
    include_today: bool | None = None,
    now: datetime | None = None,
) -> date:
    local_now = _as_new_york_datetime(now)
    target_date = local_now.date()

    if include_today is False:
        return previous_us_trading_day(target_date, include_value=False)

    if include_today is None:
        if (
            not is_us_trading_day(target_date)
            or local_now.time() < us_daily_price_release_time(target_date)
        ):
            return previous_us_trading_day(target_date, include_value=False)

    return previous_us_trading_day(target_date, include_value=True)


def latest_completed_us_intraday_trade_date(*, now: datetime | None = None) -> date:
    """Return the latest completed regular session, independent of cache rows.

    Minute evidence follows the actual session close, not the later Daily
    publication buffer. An empty cache does not remove the expected session.
    """
    local_now = _as_new_york_datetime(now)
    today = local_now.date()
    return previous_us_trading_day(
        today,
        include_value=is_us_trading_day(today) and local_now.time() >= us_session_close_time(today),
    )


def expected_us_intraday_trade_date(
    *,
    market_phase: str,
    now: datetime | None = None,
) -> date | None:
    """Return the only trade date eligible as current-session intraday truth.

    Off-session reads intentionally return ``None``.  Those callers may expose
    a clearly historical latest session, but must not label it as current.
    """

    if market_phase not in {"pre_market", "regular", "after_hours"}:
        return None
    local_date = _as_new_york_datetime(now).date()
    return local_date if is_us_trading_day(local_date) else None


__all__ = [
    "US_DAILY_PRICE_RELEASE_TIME",
    "US_EARLY_CLOSE_DATES_V1",
    "US_EARLY_CLOSE_TIME",
    "US_EARLY_DAILY_PRICE_RELEASE_TIME",
    "US_EARLY_POST_MARKET_CLOSE_TIME",
    "US_MARKET_TIMEZONE",
    "US_POST_MARKET_CLOSE_TIME",
    "US_PRE_MARKET_OPEN_TIME",
    "US_SESSION_CLOSE_TIME",
    "US_SESSION_OPEN_TIME",
    "US_SPECIAL_CLOSURE_DATES_V1",
    "expected_us_daily_price_date",
    "expected_us_intraday_trade_date",
    "latest_completed_us_intraday_trade_date",
    "is_us_early_close_day",
    "is_us_daily_price_finalized",
    "is_us_historical_daily_receipt",
    "us_historical_daily_receipt_boundary",
    "us_daily_revision_check_due",
    "is_us_trading_day",
    "next_us_trading_day",
    "previous_us_trading_day",
    "us_daily_price_finalization_time",
    "us_daily_price_release_time",
    "us_market_holiday_name",
    "us_market_holiday_names",
    "us_market_holidays",
    "us_post_market_close_time",
    "us_session_close_time",
]
