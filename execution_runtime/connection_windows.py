"""Pure connection demand, independent of order admission and broker readiness.

No exchange calendar is qualified in the execution plane yet. Weekdays are a
best-effort monitoring schedule, never evidence that an exchange is trading.
"""

from datetime import time
from zoneinfo import ZoneInfo

from execution.validation import instant


class ConnectionWindows:
    def __init__(self, market=None):
        # Fail at composition if tzdata is unavailable; never guess the US offset.
        self._zones = {key: ZoneInfo(zone) for key, zone in
                       (("TW", "Asia/Taipei"), ("US", "America/New_York")) if market in {None, key}}

    def evaluate(self, now):
        instant(now)
        markets = {}
        for market, start, end in (("TW", time(8, 25), time(14, 35)),
                                   ("US", time(9, 20), time(16, 5))):
            if market not in self._zones:
                continue
            local = now.astimezone(self._zones[market])
            weekday = local.weekday() < 5
            required = weekday and start <= local.time() < end
            markets[market] = {
                "timezone": self._zones[market].key, "local_date": local.date().isoformat(),
                "required_online": required,
                "window_id": f"{market}:{local.date().isoformat()}" if required else None,
                "reason": "WEEKEND" if not weekday else
                    "SCHEDULED_WEEKDAY_WINDOW" if required else "OUTSIDE_WINDOW",
                "calendar_status": "WEEKDAYS_ONLY_HOLIDAYS_EARLY_CLOSE_UNSUPPORTED",
                "trading_day_confirmed": None,
            }
        return {"required_online": any(v["required_online"] for v in markets.values()),
                "active_windows": [v["window_id"] for v in markets.values() if v["required_online"]],
                "markets": markets}
