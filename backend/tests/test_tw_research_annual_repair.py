"""The event reader's exact range and mandatory recheck survive repair planning."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from app.jobs import tw_technical_input_readiness as readiness
from app.market import tw_corporate_events as events
from test_next_session_plan import add_stock, make_session
from test_tw_event_owner_wp1 import _reference, _save
from test_tw_analysis_price_basis import raw_template


@pytest.mark.parametrize("scope, period", [("price_map_daily", "daily"), ("fixed_monthly_report", "monthly")])
def test_covered_report_with_known_invalid_terms_is_reacquired_in_its_window(tmp_path, monkeypatch, scope, period):
    first, last, basis = date(2026, 8, 4), date(2026, 8, 12), date(2026, 11, 27)
    path = tmp_path / "actions.json"
    monkeypatch.setattr(events.settings, "tw_corporate_event_cache_path", path)
    now = datetime.now(timezone.utc)
    _save(path, _reference("par_change", first, last, at=now), at=now, merge_instrument_evidence=True)
    calls = []
    def acquire(*, venue, family, date_from, date_to, timeout_seconds):
        calls.append((venue, family, date_from, date_to))
        return _reference(family, date_from, date_to, at=now)
    monkeypatch.setattr(events, "fetch_price_reference_history", acquire)
    db = make_session()
    try:
        add_stock(db, stock_id="2327")
        for kind in ("family_coverage", "event_adjustment_inputs"):
            issue = {"input": kind, "family": "par_change", "from_date": str(first), "to_date": str(last),
                     "operation": "annual_par_change"}
            plan = readiness.plan_taiwan_historical_input_repair({"repair_scope": scope,
                "venue": "TWSE", "analysis_bases": [{"period": period, "missing_inputs": [issue]}]}, to_date=basis)
            receipt = readiness.execute_taiwan_historical_input_step(db, stock_id="2327", basis=basis,
                repair_scope=scope, operation=issue["operation"], days=[str(last)],
                planned_dates=plan["dates"], annual_requests=plan["annual_requests"])
            assert receipt["request_count"] == (kind == "event_adjustment_inputs")
        assert calls == [("TWSE", "par_change", first, last)]
    finally:
        db.close()


@pytest.mark.parametrize("captured", [False, True], ids=["isolated-notice", "original-2327-raw"])
def test_2327_invalid_status_receipts_replay_both_windows_through_original_planner(
    tmp_path, monkeypatch, raw_template, captured
):
    from app.db.models import MarketDailyPrice
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.providers import tw_trading_status
    from test_tw_event_owner_wp1 import ENGLISH, KEY, _bars, _notice, _stock
    from app.market import trading_calendar

    spans = ((date(2022, 10, 20), date(2022, 10, 28)), (date(2025, 8, 14), date(2025, 8, 22)))
    basis = date(2026, 11, 27)
    at = datetime.now(timezone.utc) - timedelta(minutes=1)
    if captured:
        path = os.environ.get("OMI_WP1_REPLAY_CACHE")
        if not path:
            pytest.skip("supply the preserved official venue receipt to run the archived-body replay")
        provider = json.loads(Path(path).read_bytes())["providers"][KEY]
        raw = next(r for r in provider["raw_receipts"] if r["content_hash"] ==
                   "a331544cc59eb4f614a9ea7188de1f551043352e52454095c2d8df042b401534")
        assert sha256(raw["raw_text"].encode()).hexdigest() == raw["content_hash"]
    else:
        first = ENGLISH.replace("August 14, 2025", "October 20, 2022").replace(
            "August 22, 2025", "October 28, 2022").replace("August 25, 2025", "October 31, 2022")
        raw, = _notice([first, ENGLISH], "2327", first=spans[0][0], last=spans[-1][1], at=at)["raw_receipts"]
    instrument = _stock("2327")
    # Reproduce the old Writer defect: the entries predate the retained raw receipt.
    # These are the two actual legacy entry timestamps for the archived venue body.
    seen = ("2026-11-27T22:15:31.209866Z", "2026-11-27T12:49:10.398048Z")
    broken = []
    for (start, end), timestamp in zip(spans, seen, strict=True):
        parsed = tw_trading_status.parse_taiwan_instrument_event_receipt(
            instrument=instrument, start_date=start, end_date=end, receipt=raw)
        entry, = [row for row in parsed["entries"] if row["event_type"] == "suspension"]
        saved = timestamp if captured else (at - timedelta(days=1)).isoformat()
        broken.append({**entry, "lineage": {**entry["lineage"], "fetched_at": saved}})
    cache = tmp_path / "events.json"
    cache.write_text(json.dumps({"schema_version": 1, "providers": {KEY: {
        "entries": broken, "raw_receipts": [raw], "fetched_at": raw["fetched_at"],
        "market": "TWSE", "provider": "twse"}}}), encoding="utf-8")
    monkeypatch.setattr(events.settings, "tw_corporate_event_cache_path", cache)
    events.invalidate_taiwan_corporate_event_cache()
    # These two archived windows have no holiday on a weekday. Keep the test
    # independent of a locally installed historical holiday cache.
    monkeypatch.setattr(trading_calendar, "has_taiwan_calendar_year", lambda year: True)
    monkeypatch.setattr(trading_calendar, "is_taiwan_trading_day", lambda day: day.weekday() < 5)
    for name in ("fetch_taiwan_instrument_events", "fetch_twse_dated_suspensions"):
        monkeypatch.setattr(tw_trading_status, name, lambda **kw: pytest.fail("unexpected provider acquisition"))
    monkeypatch.setattr(readiness, "backfill_twse_stock_day", lambda **kw: pytest.fail("suspended dates have no OHLC"))
    with make_session() as db:
        add_stock(db, stock_id="2327")
        def read_states(bars=()):
            repo = TaiwanOfficialDailyBarRepository(db, available_at=datetime.now(timezone.utc))
            return [r.model_dump(mode="json") for start, end in spans for r in repo.resolve_daily_days(
                instrument=instrument, start_date=start, end_date=end, resolved_bars=bars)]
        def plan(states):
            return readiness.plan_taiwan_historical_input_repair({
                "repair_scope": "fixed_postclose", "repair_from_date": str(spans[0][0]),
                "day_states": states}, to_date=basis)

        before = read_states()
        days = [{str(start + timedelta(days=n)) for n in range((end - start).days + 1)
                 if (start + timedelta(days=n)).weekday() < 5} for start, end in spans]
        planned = plan(before)
        assert set(planned["dates"]) == days[0] | days[1]
        assert all(ops == ["instrument_event_refresh"] for ops in planned["dates"].values())
        assert sorted(len(group) for group in days) == [7, 7]
        for group in days:
            assert all(row["blockers"] == ["HISTORICAL_INSTRUMENT_STATUS_EVIDENCE_INVALID"]
                       for row in before if row["trade_date"] in group)
            receipt = readiness.execute_taiwan_historical_input_step(db, stock_id="2327", basis=basis,
                operation="instrument_event_refresh", days=sorted(group), repair_scope="fixed_postclose",
                planned_dates=planned["dates"])
            assert receipt["status"] == "success" and receipt["acquisition_reused"] and receipt["request_count"] == 0
        after = read_states()
        suspended = {r["trade_date"] for r in after if r["state"] == "INSTRUMENT_SUSPENDED" and not r["expected_session"]}
        assert suspended == set(planned["dates"])
        # This narrow fixture proves the two day-state windows, and supplies
        # no other data that could qualify a fixed stock's entire research.
        assert plan(after)["dates"] == {}
        assert plan(after)["blocked"] == [{"trade_date": str(basis), "reasons": ["CONSUMER_INPUT_NOT_QUALIFIED"]}]
        assert db.query(MarketDailyPrice).count() == 0
        conflict = plan(read_states(_bars(raw_template, "2327", (spans[0][0], "100"))))
        assert conflict["dates"] == {}
        assert {"trade_date": str(spans[0][0]), "reasons": ["OFFICIAL_EVIDENCE_CONFLICT"]} in conflict["blocked"]
