from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json

import pytest

from app.db.models import RawFetchResult
from app.market.providers import fugle_http
from app.market.taiwan_market_state import _index_amount_bucket_complete, _read_volume_baselines, _volume_comparison_identity
from app.market.trading_calendar import TAIWAN_TZ, previous_taiwan_trading_day
from app.market.tw_index_volume_history import _daily_prefixes, read_index_volume_history, refresh_taiwan_index_volume_history
from test_tw_current_market_platform import _db


def response(symbol, days):
    data = []
    for day in days:
        start = datetime.combine(day, time(9), tzinfo=TAIWAN_TZ)
        data += [{"date": (start + timedelta(minutes=i)).isoformat(), "volume": 100 + i} for i in range(271)]
    return {"symbol": symbol, "timeframe": "1", "type": "INDEX",
            "market": "TSE" if symbol == "IX0001" else "OTC",
            "exchange": "TWSE" if symbol == "IX0001" else "TPEx", "data": data}


@pytest.mark.parametrize("minute, completed", [(time(13, 30), True), (time(10), False)])
def test_history_uses_two_calls_for_full_window_and_preserves_temporal_visibility(monkeypatch, minute, completed):
    db, engine = _db()
    try:
        original_day = date(2026, 10, 30)
        day = original_day
        days = []
        for _ in range(20):
            day = previous_taiwan_trading_day(day, include_value=False)
            days.append(day)
        calls = []
        def acquire(kind, symbol, timeout_seconds, *, from_date, to_date):
            calls.append((kind, symbol, from_date, to_date))
            return fugle_http.FugleHttpPayload(json.dumps(response(symbol, days)), 200, None, 1)
        monkeypatch.setattr(fugle_http, "read_fugle_http", acquire)
        t0 = datetime.combine(original_day, time(15), tzinfo=TAIWAN_TZ)
        close = datetime.combine(original_day, minute, tzinfo=TAIWAN_TZ)
        ids = {}
        scopes = {}
        for venue in ("TWSE","TPEX"):
            comp = {"market": venue, "scope":"venue_regular_market", "trade_value_semantics":"vendor_cumulative_trade_value",
                "provider":"fugle_marketdata", "source":"fugle_http_index_quote", "trade_value_unit":"TWD",
                "currency":"TWD", "official_flag":False, "trade_value_is_estimate":False}
            ids[venue] = _volume_comparison_identity(comp)
            scopes[venue] = [comp["scope"],comp["trade_value_semantics"],False]
        def read(**kwargs):
            return _read_volume_baselines(db, selected_minute=close, generated_at=t0, current_value=123,
                component_scope=scopes, comparison_identity=ids, raw_scopes={v:s[0] for v,s in scopes.items()},
                lookback_days=20, check_receipts=True, completed_bucket=completed, **kwargs)
        before = read()
        assert sorted(before["baseline_diagnostics"]["historical_acquisition"]["trade_dates"]) == sorted(map(str, days))
        result = refresh_taiwan_index_volume_history(db, trade_dates=days, comparison_minute="13:30")
        assert result["external_call_count"] == 2 and not result["remaining_dates"] and result["qualified_date_count"] == 20
        assert len(result["raw_result_ids"]) == len(calls) == 2
        for rid in result["raw_result_ids"]:
            raw = db.get(RawFetchResult, rid)
            assert sha256(raw.raw_text.encode()).hexdigest() == raw.content_hash
        assert read()["same_time_baseline_20d"]["sample_days"] == 0
        visible = read(historical_visible_at=datetime.now(timezone.utc))
        for n in (5,20):
            baseline=visible[f"same_time_baseline_{n}d"]
            assert baseline["sample_days"] == n and baseline["median_cumulative_trade_value"] == 2*sum(range(100, 371 if completed else 161))
            assert baseline["decision_usable"] is completed
            assert (baseline["pace_ratio"] is not None) is completed
            assert all(len(s["component_raw_result_ids"])==2 for s in baseline["samples"])
        assert visible["baseline_diagnostics"].get("historical_acquisition") is None
        repeat=refresh_taiwan_index_volume_history(db, trade_dates=days[-2:], comparison_minute="10:00")
        assert not repeat["external_call_count"] and repeat["raw_result_ids"] == result["raw_result_ids"] and len(calls)==2
        now = datetime.now(timezone.utc)
        assert not _index_amount_bucket_complete(db,{},visible_at=now)
        proven = {v:{**comp,"market":v,"lineage":{"event_at":"2026-10-29T09:35:55+08:00"}} for v in ids}
        assert not _index_amount_bucket_complete(db,proven,visible_at=now)
        for item in proven.values():
            item["trade_value"] = sum(range(100,136))
        assert _index_amount_bucket_complete(db,proven,visible_at=now)
        proven["TPEX"]["trade_value"] -= 1
        assert not _index_amount_bucket_complete(db,proven,visible_at=now)
        for item in proven.values():
            item.update(lineage={"event_at":"2026-10-30T13:30:00+08:00"}, is_session_close=True)
        assert _index_amount_bucket_complete(db,proven,visible_at=now)
    finally:
        db.close()
        engine.dispose()


def test_intraday_pair_requires_published_next_bucket_and_visible_receipts(monkeypatch):
    from app.market import tw_index_volume_history as owner
    from app.market.taiwan_market_state import read_taiwan_market_volume_state

    day = date(2026, 10, 30)
    checked = datetime.combine(day, time(10, 0, 25), tzinfo=TAIWAN_TZ)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return checked.astimezone(tz)
    monkeypatch.setattr(owner, "datetime", Clock)
    db, engine = _db()
    calls = []
    def acquire(kind, symbol, timeout_seconds, **kwargs):
        calls.append(symbol)
        body = response(symbol, [day])
        body["date"] = str(day)
        body["data"] = body["data"][:60 if symbol == "IX0043" and len(calls) == 2 else 61]
        return fugle_http.FugleHttpPayload(json.dumps(body), 200, None, 1)
    monkeypatch.setattr(fugle_http, "read_fugle_http", acquire)
    try:
        first = owner.refresh_intraday_index_amounts(db, as_of=checked)
        assert first["issues"] == {"TPEX": "FUGLE_INDEX_MINUTE_NOT_CLOSED"}
        assert set(owner.read_intraday_index_amounts(db, checked)) == {"TWSE"}
        from app.jobs import backfill_tasks
        monkeypatch.setattr(backfill_tasks, "datetime", Clock)
        result = {}
        def run(job_id, worker):
            result.update(worker(db, lambda *args: None))
        monkeypatch.setattr(backfill_tasks, "run_tracked_job", run)
        backfill_tasks.run_market_index_summary_refresh_job(45, None, {"volume_current_trade_date": str(day)})
        assert result["status"] == "completed" and calls == ["IX0001", "IX0043", "IX0043"]
        assert result["volume_postcondition"]["comparison_endpoint"]["bucket_start"].endswith("09:59:00+08:00")
        assert result["external_call_count"] == 1
        # A subsequent response repeats the earlier incomplete TPEX payload.
        invalid_id = int(first["component_receipts"]["TPEX"].split(":")[-1])
        invalid = db.get(RawFetchResult, invalid_id)
        invalid.fetched_at = (checked + timedelta(seconds=1)).astimezone(timezone.utc)
        db.commit()
        rejected = {}
        selected = owner.read_intraday_index_amounts(db, checked + timedelta(seconds=2), rejected=rejected)
        assert set(selected) == {"TWSE", "TPEX"}
        assert selected["TPEX"].lineage.raw_receipt_id == result["component_receipts"]["TPEX"]
        assert rejected == {"TPEX": {"raw_result_id": invalid_id, "reason": "FUGLE_INDEX_MINUTE_NOT_CLOSED"}}
        assert not owner.read_intraday_index_amounts(db, checked - timedelta(seconds=1))
        state = read_taiwan_market_volume_state(db, requested_at=checked, current_components={}, components_checked_at=checked)
        assert state["comparison_minute"] == "09:59" and state["trade_value_complete"]
        assert state["current_cumulative_trade_value"] == 2 * sum(range(100, 160))
        assert state["same_time_baseline_5d"]["pace_ratio"] is None
        assert len(state["baseline_diagnostics"]["historical_acquisition"]["trade_dates"]) == 20
        assert not owner.read_intraday_index_amounts(db, checked + timedelta(minutes=1))

        from app.jobs import scheduler, service
        submitted = []
        monkeypatch.setattr(service, "_submit_requested_task", lambda *a, **kw: submitted.append(a))
        planned = scheduler._schedule_intraday_turnover_history(db, observed_at=checked)
        job, = planned["jobs"]
        assert len(planned["requested_dates"]) == 20 and len(submitted) == 1
        follow = scheduler._schedule_intraday_turnover_history(db, observed_at=checked + timedelta(minutes=1))
        assert follow == {"status": "in_progress", "job_id": job["job_id"]}
        assert len(submitted) == 1
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("invalid", ["stock", "missing", "duplicate", "null", "negative", "unit_clock"])
def test_history_preserves_gap_and_scope_semantics(invalid):
    day=date(2026,10,29)
    payload=response("IX0001",[day])
    if invalid=="stock":
        payload["type"]="EQUITY"
    elif invalid=="missing":
        del payload["data"][30]
    elif invalid=="duplicate":
        payload["data"].append(payload["data"][0])
    elif invalid=="unit_clock":
        payload["data"][0]["date"]="2026-10-29T09:00:00"
    else:
        payload["data"][0]["volume"]=None if invalid=="null" else -1
    if invalid in {"stock","unit_clock"}:
        with pytest.raises(ValueError):
            _daily_prefixes(json.dumps(payload), "TWSE", {day}, time(13,30))
    else:
        totals, reasons=_daily_prefixes(json.dumps(payload),"TWSE",{day},time(13,30))
        assert not totals and reasons[day]


def test_partial_venue_receipt_and_retry_reuse_saved_complete_range(monkeypatch):
    from app.market import tw_index_volume_history
    clock = [datetime.now(timezone.utc)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)
    monkeypatch.setattr(tw_index_volume_history, "datetime", Clock)
    db, engine = _db()
    days = [date(2026,10,29)]
    calls = []
    completed = []
    try:
        def acquire(kind, symbol, timeout_seconds, *, from_date, to_date):
            calls.append(symbol)
            if calls == ["IX0001","IX0043"]:
                return fugle_http.FugleHttpPayload(status_code=429, error="FUGLE_RATE_LIMITED", external_calls=1)
            raw = response(symbol, days)
            if symbol == "IX0043" and calls.count("IX0043") == 2:
                del raw["data"][5]
            return fugle_http.FugleHttpPayload(json.dumps(raw), 200, None, 1)
        monkeypatch.setattr(fugle_http, "read_fugle_http", acquire)
        def checkpoint(venue, call_count):
            assert not db.in_transaction()
            completed.append((venue,call_count))
        first=refresh_taiwan_index_volume_history(db,trade_dates=days,comparison_minute="13:30",after_venue=checkpoint)
        assert first["failures"] == {"TPEX":"FUGLE_RATE_LIMITED"}
        second=refresh_taiwan_index_volume_history(db,trade_dates=days,comparison_minute="13:30",after_venue=checkpoint)
        assert second["external_call_count"] == 1 and second["remaining_dates"] == ["2026-10-29"]
        assert second["date_limitations"]["2026-10-29"] == {"TPEX":"FUGLE_INDEX_MINUTE_PREFIX_INCOMPLETE"}
        waiting=refresh_taiwan_index_volume_history(db,trade_dates=days,comparison_minute="13:30")
        assert waiting["external_call_count"] == 0 and waiting["retryable"] and waiting["remaining_dates"]
        clock[0] = datetime.fromisoformat(second["next_retry_at"]) + timedelta(seconds=1)
        third=refresh_taiwan_index_volume_history(db,trade_dates=days,comparison_minute="13:30")
        assert not third["remaining_dates"] and third["external_call_count"] == 1
        assert third["qualified_date_count"] == 1 and calls == ["IX0001","IX0043","IX0043","IX0043"]
        assert not refresh_taiwan_index_volume_history(db,trade_dates=days,comparison_minute="13:30")["external_call_count"]
        assert completed == [("TWSE",1),("TPEX",1),("TPEX",1)]
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("failure", ["404", "sparse"])
def test_same_venue_date_and_unchanged_prefix_stop_reissuing_until_new_evidence(monkeypatch, failure):
    from app.market import tw_index_volume_history
    from app.market.indices import TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS
    db, engine = _db()
    day = date(2026, 10, 29)
    clock = [datetime.now(timezone.utc)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)
    monkeypatch.setattr(tw_index_volume_history, "datetime", Clock)
    def response_with_gap(kind, symbol, *args, **kwargs):
        body = response(symbol, [day])
        if symbol == "IX0043":
            if failure == "404":
                return fugle_http.FugleHttpPayload("Not found", 404, "FUGLE_HTTP_FAILED", 1)
            del body["data"][5]
        return fugle_http.FugleHttpPayload(json.dumps(body), 200, None, 1)
    monkeypatch.setattr(fugle_http, "read_fugle_http", response_with_gap)
    try:
        first = refresh_taiwan_index_volume_history(db, trade_dates=[day], comparison_minute="13:30")
        assert first["retryable"] and first["external_call_count"] == 2
        clock[0] += timedelta(seconds=TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS + 1)
        repeated = refresh_taiwan_index_volume_history(db, trade_dates=[day], comparison_minute="13:30")
        assert repeated["external_call_count"] == 1 and repeated["remaining_dates"] == [day.isoformat()]
        assert repeated["retryable"] is False
        tpex = read_index_volume_history(db, days={day}, minute=time(13, 30), visible_at=clock[0])["TPEX"][day]
        assert tpex["retry_status"] == "awaiting_changed_source_evidence" and tpex["previous_raw_result_id"] != tpex["raw_result_id"]
        clock[0] += timedelta(days=1)
        assert refresh_taiwan_index_volume_history(db, trade_dates=[day], comparison_minute="13:30")["external_call_count"] == 0
        prior = db.get(RawFetchResult, tpex["raw_result_id"])
        latest = {column.name: getattr(prior, column.name) for column in prior.__table__.columns if column.name != "id"}
        body = json.dumps(response("IX0043", [day]))
        latest.update(raw_text=body, content_hash=sha256(body.encode()).hexdigest(), status_code=200,
                      error_message=None, fetched_at=clock[0])
        corrected = RawFetchResult(**latest)
        db.add(corrected)
        db.commit()
        after = read_index_volume_history(db, days={day}, minute=time(13, 30), visible_at=clock[0])["TPEX"][day]
        assert after["raw_result_id"] == corrected.id and after["amount"] == sum(range(100, 371))
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("defect",["missing","digest","404"])
def test_rejected_revision_preserves_prior_qualified_receipt_and_reason(monkeypatch, defect):
    db,engine=_db()
    days=[date(2026,10,29)]
    try:
        monkeypatch.setattr(fugle_http,"read_fugle_http",lambda kind,symbol,*a,**kw:
            fugle_http.FugleHttpPayload(json.dumps(response(symbol, days)),200,None,1))
        first=refresh_taiwan_index_volume_history(db,trade_dates=days,comparison_minute="13:30")
        original=db.get(RawFetchResult,first["raw_result_ids"][1])
        newer={c.name:getattr(original,c.name) for c in original.__table__.columns if c.name!="id"}
        newer["fetched_at"]=datetime.now(timezone.utc)
        if defect=="missing":
            body=json.loads(newer["raw_text"])
            del body["data"][1]
            newer["raw_text"]=json.dumps(body)
            newer["content_hash"]=sha256(newer["raw_text"].encode()).hexdigest()
        elif defect=="digest":
            newer["content_hash"]="0"*64
        else:
            newer.update(status_code=404,raw_text="",error_message="FUGLE_HTTP_FAILED")
        rejected=RawFetchResult(**newer)
        db.add(rejected)
        db.commit()
        evidence=read_index_volume_history(db,days=set(days),minute=time(13,30),visible_at=datetime.now(timezone.utc))
        item=evidence["TPEX"][days[0]]
        assert item["amount"]==sum(range(100,371)) and item["raw_result_id"]==original.id
        assert item["latest_rejected_receipt"]["raw_result_id"]==rejected.id and item["latest_rejected_receipt"]["reason"]
    finally:
        db.close()
        engine.dispose()
