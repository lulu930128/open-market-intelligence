from datetime import datetime

import pytest

from app.market.exchange_calendar_cache import CachedHolidayLookup
from app.research import manual_stage_validity as validity


@pytest.mark.parametrize("market,created,checked,covered,state,reason", [
    ("TW", "2026-11-22T17:00:00Z", "2026-11-23T02:54:00Z", True, "CURRENT", "STAGE_SAME_TRADING_DAY"),
    ("TW", "2026-11-23T02:54:00Z", "2026-11-23T05:30:00Z", True, "EXPIRED", "STAGE_DECISION_EXPIRED"),
    ("TW", "2026-10-23T01:00:00Z", "2026-10-23T02:00:00Z", True, "REVIEW", "STAGE_NON_TRADING_DAY"),
    ("US", "2026-11-23T02:00:00Z", "2026-11-23T15:00:00Z", True, "EXPIRED", "STAGE_DECISION_EXPIRED"),
    ("US", "2026-11-27T14:30:00Z", "2026-11-27T17:59:59Z", True, "CURRENT", "STAGE_SAME_TRADING_DAY"),
    ("US", "2026-11-27T14:30:00Z", "2026-11-27T18:00:00Z", True, "EXPIRED", "STAGE_DECISION_EXPIRED"),
    ("US", "2026-11-23T14:30:00Z", "2026-11-23T15:00:00Z", False, "REVIEW", "STAGE_CALENDAR_UNVERIFIED"),
    ("TW", "2039-11-23T01:00:00Z", "2039-11-23T02:00:00Z", False, "REVIEW", "STAGE_CALENDAR_UNVERIFIED"),
    ("TW", "2026-11-23T10:00:00", "2026-11-23T02:54:00Z", True, "REVIEW", "STAGE_DATE_UNKNOWN"),
    ("TW", None, "2026-11-23T02:54:00Z", True, "REVIEW", "STAGE_DATE_UNKNOWN"),
])
def test_market_decision_window(monkeypatch, market, created, checked, covered, state, reason):
    monkeypatch.setattr(validity, "cached_market_holiday", lambda *args: CachedHolidayLookup(covered, None))
    monkeypatch.setattr(validity, "has_taiwan_calendar_year", lambda year: covered)
    row = {"state": "ACTIVE", "raw": {"market": market}, "manual_stage": {"state": "STAGED", "submission": None}}
    first = {**row, "recorded_at": created, "event": "CREATED"}
    window = validity.decision_window(row, first, datetime.fromisoformat(checked))
    assert (window["state"], window["reason"]) == (state, reason)
