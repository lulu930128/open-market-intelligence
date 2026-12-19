"""US exchange session rules shared by research and execution (no I/O)."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

US_MARKET_TIMEZONE = ZoneInfo("America/New_York")
US_PRE_MARKET_OPEN_TIME = time(hour=4, minute=0)
US_SESSION_OPEN_TIME = time(hour=9, minute=30)
US_SESSION_CLOSE_TIME = time(hour=16, minute=0)
US_POST_MARKET_CLOSE_TIME = time(hour=20, minute=0)
US_EARLY_CLOSE_TIME = time(hour=13, minute=0)
US_EARLY_POST_MARKET_CLOSE_TIME = time(hour=17, minute=0)
# Earliest expected release, NOT proof of finalization or accuracy. Provider
# maturity and subsequent revision checks are independent of this window.
US_DAILY_PRICE_RELEASE_TIME = time(hour=16, minute=5)
US_EARLY_DAILY_PRICE_RELEASE_TIME = time(hour=13, minute=5)

# NYSE published early-close dates for the currently verified calendar window.
# Dates outside this registry retain the standard schedule instead of guessing
# unpublished or emergency special sessions.
US_EARLY_CLOSE_DATES_V1 = frozenset(
    {
        date(2026, 11, 27),
        date(2026, 12, 24),
        date(2027, 11, 26),
        date(2028, 7, 3),
        date(2028, 11, 24),
    }
)
US_SPECIAL_CLOSURE_DATES_V1 = {
    date(2025, 1, 9): "National Day of Mourning for President Jimmy Carter",
}


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    value = date(year, month, day)

    if value.weekday() == 5:
        return value - timedelta(days=1)

    if value.weekday() == 6:
        return value + timedelta(days=1)

    return value


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    current = date(year, month, 1)

    while current.weekday() != weekday:
        current += timedelta(days=1)

    return current + timedelta(days=7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        current = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        current = date(year, month + 1, 1) - timedelta(days=1)

    while current.weekday() != weekday:
        current -= timedelta(days=1)

    return current


def _easter_sunday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1

    return date(year, month, day)


def us_market_holidays(year: int) -> set[date]:
    return set(us_market_holiday_names(year))


def us_market_holiday_names(year: int) -> dict[date, str]:
    holidays = {
        _observed_fixed_holiday(year, 1, 1): "New Year's Day",
        _nth_weekday(year, 1, weekday=0, n=3): "Martin Luther King Jr. Day",
        _nth_weekday(year, 2, weekday=0, n=3): "Washington's Birthday",
        _easter_sunday(year) - timedelta(days=2): "Good Friday",
        _last_weekday(year, 5, weekday=0): "Memorial Day",
        _observed_fixed_holiday(year, 7, 4): "Independence Day",
        _nth_weekday(year, 9, weekday=0, n=1): "Labor Day",
        _nth_weekday(year, 11, weekday=3, n=4): "Thanksgiving Day",
        _observed_fixed_holiday(year, 12, 25): "Christmas Day",
    }

    if year >= 2022:
        holidays[_observed_fixed_holiday(year, 6, 19)] = (
            "Juneteenth National Independence Day"
        )

    holidays.update(
        {
            closure_date: name
            for closure_date, name in US_SPECIAL_CLOSURE_DATES_V1.items()
            if closure_date.year == year
        }
    )

    return holidays


def regular_window(day):
    if day.weekday() >= 5 or day in us_market_holidays(day.year):
        return None
    close = (
        US_EARLY_CLOSE_TIME if day in US_EARLY_CLOSE_DATES_V1 else US_SESSION_CLOSE_TIME
    )
    return (
        datetime.combine(day, US_SESSION_OPEN_TIME, US_MARKET_TIMEZONE),
        datetime.combine(day, close, US_MARKET_TIMEZONE),
    )
