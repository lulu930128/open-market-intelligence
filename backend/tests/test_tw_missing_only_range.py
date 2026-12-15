"""Range repair uses the real canonical reader, monthly writer and cursor offline."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from app.db.models import MarketDailyPrice, MarketDailyPriceLineage, RawFetchResult, StockMaster
from app.market import backfill
from app.market.price_map_snapshot_repository import read_input_revisions
from app.market.trading_calendar import is_taiwan_trading_day
from app.market.providers import tpex
from test_tw_price_map_screening import sessions
from test_tw_history_gap_only import offline_share_report, seed_share_source
from test_tw_corporate_required_scope import cache
from r1d_test_support import isolated_job_lifecycle  # noqa: F401
from test_job_cooperative_quiescence import database, wait_idle  # noqa: F401

START, END = date(2026, 6, 1), date(2026, 8, 31)
GAPS = {date(2026, 6, 3), date(2026, 6, 5), date(2026, 8, 19)}


@pytest.fixture(params=["TWSE", "TPEX"])
def ranged(sessions, cache, monkeypatch, request):
    across_year = getattr(request.node, "callspec", SimpleNamespace(params={})).params.get("year_boundary", False)
    return _seed_range(sessions, monkeypatch, venue=request.param, across_year=across_year)


@pytest.fixture
def tpex_range(sessions, cache, monkeypatch):
    return _seed_range(sessions, monkeypatch, venue="TPEX")


def _seed_range(sessions, monkeypatch, *, venue, across_year=False, complete_window=None):
    if complete_window is not None:
        (start, end), gaps = complete_window, set()
    else:
        start, end = (date(2025, 12, 1), date(2026, 2, 27)) if across_year else (START, END)
        gaps = {date(2025, 12, 3), date(2025, 12, 5), date(2026, 2, 3)} if across_year else GAPS
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)
            if is_taiwan_trading_day(start + timedelta(days=i))]
    with sessions() as db:
        source = seed_share_source(db, venue)
        raw = RawFetchResult(source_id=source.id, fetched_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
            status_code=200, content_hash="range-original", raw_text="{}",
            parser_version="twse_stock_day_v1" if venue == "TWSE" else "tpex_dated_daily_quotes.v1")
        db.add(raw); db.flush()
        db.add(StockMaster(stock_id="1102", market=venue, instrument_type="stock", is_active=True))
        for i, day in enumerate(days):
            if day not in gaps:
                row = MarketDailyPrice(id=100+i, stock_id="1102", source_id=source.id, raw_result_id=raw.id,
                    trade_date=day, open_price=100, high_price=102, low_price=99, close_price=101,
                    trade_volume=100000, trade_value=10000000, transaction_count=100,
                    official=True, authority="exchange", finalization="final", release_status="released")
                db.add(row); db.flush()
                db.add(MarketDailyPriceLineage(daily_price_id=row.id, raw_result_id=raw.id,
                    evidence_kind="acquired", source_interval="1d", lineage_digest=f"original-{day}"))
        db.commit()
    calls, null_dates, zero_dates = [], set(), set()
    def http(url, **kwargs):
        from urllib.parse import parse_qs, urlparse
        value = parse_qs(urlparse(url).query)["date"][0] if venue == "TWSE" else kwargs["params"]["date"]
        month = int(value[4:6]) if venue == "TWSE" else int(value.split("/")[1])
        calls.append(month)
        rows = [[f"{day.year - 1911}/{day.month:02}/{day.day:02}",
                 "0" if day in zero_dates else "100000", "0" if day in zero_dates else "10000000",
                 *(["--"] * 4 if day in null_dates else ["100", "102", "99", "101"]), "0",
                 "0" if day in zero_dates else "100"]
                for day in days if day.month == month]
        return offline_share_report(venue, rows, url=url, params=kwargs.get("params"))
    monkeypatch.setattr(backfill, "http_get", http)
    monkeypatch.setattr("app.market.providers.tpex.get_response", http)
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: end)
    owner = backfill.backfill_twse_stock_day if venue == "TWSE" else backfill.backfill_tpex_trading_stock
    return SimpleNamespace(sessions=sessions, owner=owner, venue=venue, calls=calls, null_dates=null_dates, days=days,
                           start=start, end=end, gaps=gaps, zero_dates=zero_dates)


def stored(db):
    return {row.trade_date: (row.id, row.raw_result_id, row.updated_at,
            db.query(MarketDailyPriceLineage).filter_by(daily_price_id=row.id).one_or_none().lineage_digest
            if db.query(MarketDailyPriceLineage).filter_by(daily_price_id=row.id).count() else None)
            for row in db.query(MarketDailyPrice).filter_by(stock_id="1102")}


def replay_annual_reports(monkeypatch, *, venue, start, end):
    from app.market import tw_corporate_events as events
    from app.market.providers import tw_corporate_events as provider

    def http(url, *, params=None, data=None, **kwargs):
        arguments = params or data
        first, last = (arguments[key].replace("/", "") for key in ("startDate", "endDate"))
        family = next((name for (market, name), (endpoint, _) in provider.PRICE_REFERENCE_REPORTS.items()
                       if market == venue and endpoint == url), "ex_dividend")
        if venue == "TWSE":
            payload = {"stat": "OK", "strDate": first, "endDate": last, "params": arguments, "data": []}
            if family == "ex_dividend":
                payload.update(title="除權除息計算結果表", fields=["資料日期", "股票代號", "股票名稱"])
            else:
                payload["fields"] = ["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價"]
        else:
            fields = (["除權息日期", "代號", "名稱"] if family == "ex_dividend" else [
                "恢復買賣日期", "股票代號" if family == "capital_reduction" else "證券代號",
                "最後交易日之收盤價格",
                "減資恢復買賣開始日參考價格" if family == "capital_reduction" else "恢復買賣開始參考價"])
            payload = {"stat": "ok", "date": f"{first}~{last}",
                       "tables": [{"fields": fields, "data": [], "totalCount": 0}]}
        return SimpleNamespace(url=url, text=json.dumps(payload, ensure_ascii=False),
                               json=lambda: payload, raise_for_status=lambda: None)

    monkeypatch.setattr(provider, "get", http)
    monkeypatch.setattr(provider, "post", http)
    for year in range(start.year, end.year + 1):
        for family in ("capital_reduction", "par_change", "ex_dividend"):
            result = events.refresh_taiwan_annual_basis_report(
                venue=venue, family=family, end=min(end, date(year, 12, 31)), timeout_seconds=8)
            assert result["status"] == "success", result


def run(ranged, db, **kwargs):
    return ranged.owner(db, "1102", ranged.start, ranged.end, sleep_seconds=0, missing_only=True, **kwargs)


def test_three_month_range_skips_complete_month_and_replay_has_zero_io_or_churn(ranged, record_property):
    from time import perf_counter
    with ranged.sessions() as db:
        before = stored(db)
        revision = read_input_revisions(db, ["1102"])["1102"]
        started = perf_counter()
        result = run(ranged, db)
        elapsed = perf_counter() - started
        assert result["inserted_count"] == 3 and result["status"] == "success", result
        assert result["remaining_dates"] == [] and result["remaining_months"] == []
        db.expire_all()
        assert all(stored(db)[day] == value for day, value in before.items())
        repaired_revision = read_input_revisions(db, ["1102"])["1102"]
        assert repaired_revision > revision
        before = stored(db)
        replay = run(ranged, db)
        assert replay["fetched_month_count"] == replay["inserted_count"] == 0
        assert stored(db) == before
        assert read_input_revisions(db, ["1102"])["1102"] == repaired_revision
        assert db.query(RawFetchResult).count() == 1 + len(ranged.calls)
        record_property("range_receipt", json.dumps({"fixture_only": True,
            "elapsed_seconds": elapsed, "provider_months": ranged.calls, "preserved_rows": len(before) - 3,
            "revision_before": revision, "revision_after": read_input_revisions(db, ["1102"])["1102"],
            "first": result, "replay": replay}, default=str))
    assert ranged.calls == ([6, 8] if ranged.venue == "TWSE" else [6, 6, 8])
    assert [m["repair_dates"] for m in result["months"] if m["raw_result_id"]] == [
        ["2026-06-03", "2026-06-05"], ["2026-08-19"]]


def test_complete_range_fetches_more_than_two_missing_months_once(ranged):
    with ranged.sessions() as db:
        row = db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=date(2026, 7, 1)).one()
        db.query(MarketDailyPriceLineage).filter_by(daily_price_id=row.id).delete()
        db.delete(row)
        db.commit()
        receipt = run(ranged, db)
        assert receipt["status"] == "success" and receipt["inserted_count"] == 4
        assert receipt["remaining_dates"] == receipt["remaining_months"] == []
        expected_calls = [6, 7, 8] if ranged.venue == "TWSE" else [6, 6, 7, 8]
        assert ranged.calls == expected_calls
        replay = run(ranged, db)
        assert replay["fetched_month_count"] == 0 and ranged.calls == expected_calls


def test_bounded_range_cursor_survives_new_session_and_json_cold_restart(ranged):
    with ranged.sessions() as db:
        first = run(ranged, db, max_fetch_months=1)
        assert first["inserted_count"] == 2
        assert first["next_action"] == "CONTINUE_SAME_JOB"
        cursor = json.loads(json.dumps(first["resume_state"]))
    with ranged.sessions() as db:
        second = run(ranged, db, max_fetch_months=1, resume_state=cursor)
        assert second["inserted_count"] == 3  # cumulative original BackfillProgress
        assert second["remaining_months"] == []
        from app.jobs.resumption import _validate_period_identity
        _validate_period_identity("twse_price_month", second["resume_state"]["identity"])
    assert ranged.calls == ([6, 8] if ranged.venue == "TWSE" else [6, 6, 8])


@pytest.mark.parametrize("year_boundary", [True])
def test_cross_year_range_skips_complete_january(ranged, year_boundary):
    with ranged.sessions() as db:
        before = stored(db)
        receipt = run(ranged, db)
        assert receipt["status"] == "success" and receipt["inserted_count"] == 3, receipt
        db.expire_all()
        assert all(stored(db)[day] == value for day, value in before.items())
    assert ranged.calls == ([12, 2] if ranged.venue == "TWSE" else [12, 12, 2])


@pytest.mark.parametrize("zero_activity", [False, True])
def test_official_missing_prices_are_blockers_and_are_not_refetched_forever(ranged, zero_activity):
    ranged.null_dates.add(date(2026, 8, 19))
    if zero_activity:
        ranged.zero_dates.update(ranged.null_dates)
    with ranged.sessions() as db:
        result = run(ranged, db)
        assert result["status"] == "partial"
        reason = "PRICE_BASIS_EVENT_COVERAGE_REQUIRED" if zero_activity else "ALTERNATE_OFFICIAL_PRICE_REQUIRED"
        if ranged.venue == "TPEX":
            reason = "DATED_REPORT_NO_QUALIFIED_TARGET"
        assert any(reason in b["reasons"] for b in result["blocked"])
        revision = read_input_revisions(db, ["1102"])["1102"]
        replay = run(ranged, db)
        assert replay["fetched_month_count"] == 0
        assert read_input_revisions(db, ["1102"])["1102"] == revision
    assert ranged.calls == ([6, 8] if ranged.venue == "TWSE" else [6, 6, 8])


@pytest.mark.parametrize("budget", [1, 2])
def test_mid_swing_same_job_range_attempts_resume_across_sessions(ranged, monkeypatch, budget):
    from unittest.mock import Mock
    from app.db.models import JobRun, StockProfile
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs import tw_technical_input_readiness as readiness
    monkeypatch.setattr(jobs, "submit_job_task", Mock())
    # TPEx does not have the TWSE event-history owner; for this price-only
    # acceptance, both venues retain the canonical UNKNOWN and use real OHLC.
    monkeypatch.setattr(readiness, "instrument_event_history_supported", lambda venue: False)
    replay_annual_reports(monkeypatch, venue=ranged.venue, start=START, end=END)
    now = datetime(2026, 11, 13, tzinfo=timezone.utc)
    with ranged.sessions() as db:
        raw = db.query(RawFetchResult).one()
        stock = db.query(StockMaster).one()
        db.add(StockProfile(stock_id="1102", market=stock.market, source_id=raw.source_id,
                            raw_result_id=raw.id, listed_date=START))
        db.commit()
    job_ids = []
    required_calls = 2 if ranged.venue == "TWSE" else 3
    for _ in range((required_calls + budget - 1) // budget):
        with ranged.sessions() as db:
            admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="1102", basis=END,
                input_revision=read_input_revisions(db, ["1102"])["1102"], now=now,
                repair_scope="mid_swing", operation_budget=budget)
            assert admitted["submitted"], admitted
            job_ids.append(admitted["job_id"])
            jobs.start_job(db, admitted["job_id"])
            result = repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: now)
            jobs.complete_job(db, admitted["job_id"], result=result)
            assert result["dispatch"]["charged_operations"] <= budget
    assert len(set(job_ids)) == 1 and ranged.calls == ([8, 6] if ranged.venue == "TWSE" else [8, 6, 6])
    assert result["remaining"]["dates"] == {}
    assert result["status"] == "partial"  # Short listing history never fakes 60 weekly bars.
    assert result["range_checkpoint"]["state"]["completed"] >= 1
    with ranged.sessions() as db:
        assert db.query(JobRun).count() == 1
        attempts = json.loads(db.get(JobRun, job_ids[0]).result_json)["attempts"]
        assert set(attempts) == {"2026-06:daily_backfill", "2026-08:daily_backfill"}
        assert sum(a["count"] for a in attempts.values()) == required_calls
        assert all(a["count"] == 1 for month in attempts.values() for a in month["date_attempts"].values())
        assert len(stored(db)) == len(ranged.days)


@pytest.mark.parametrize("explicit_scope", [False, True])
def test_legacy_daily_tpex_batches_canonical_readback_on_same_job(database, cache, monkeypatch, explicit_scope):
    from time import perf_counter
    from sqlalchemy.orm import Session
    from app.db.models import JobRun, StockProfile
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.market.trading_calendar import previous_taiwan_trading_day

    basis = END
    days = [basis]
    while len(days) < 100:
        days.append(previous_taiwan_trading_day(days[-1], include_value=False))
    gaps = set(days[5:13])
    later_gap = days[15]
    skipped_date = basis - timedelta(days=1)
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: basis)
    calls = []

    def fetch(url, *, params, **kwargs):
        day = datetime.strptime(params["date"], "%Y/%m/%d").date()
        calls.append(day)
        row = [f"{day.year - 1911}/{day.month:02}/{day.day:02}", "100000", "10000000",
               "100", "102", "99", "101", "0", "100"]
        return offline_share_report("TPEX", [row], url=url, params=params)

    monkeypatch.setattr(tpex, "get_response", fetch)
    now = datetime.now(timezone.utc)
    with Session(database) as db:
        source = seed_share_source(db, "TPEX")
        raw = RawFetchResult(source_id=source.id, fetched_at=now - timedelta(days=1), status_code=200,
                            content_hash="legacy-archive", raw_text="{}", parser_version="tpex_dated_daily_quotes.v1")
        db.add(raw)
        db.flush()
        db.add(StockMaster(stock_id="1102", market="TPEX", instrument_type="stock", is_active=True))
        db.add(StockProfile(stock_id="1102", market="TPEX", source_id=source.id,
                            raw_result_id=raw.id, listed_date=min(days)))
        prices = [MarketDailyPrice(stock_id="1102", source_id=source.id, raw_result_id=raw.id,
            trade_date=day, open_price=100, high_price=102, low_price=99, close_price=101, trade_volume=100000,
            trade_value=10000000, transaction_count=100, official=True, authority="exchange", finalization="final",
            release_status="released") for day in days if day not in gaps]
        db.add_all(prices)
        db.flush()
        db.add_all(MarketDailyPriceLineage(daily_price_id=row.id, raw_result_id=raw.id, evidence_kind="acquired",
            source_interval="1d", lineage_digest=f"archive-{row.trade_date}") for row in prices)
        db.commit()
        # A retained pre-deployment request can include dates since covered.
        request = {"stock_id": "1102", "basis": str(basis), "gap_id": "legacy-gap",
                   "dispatch_operation_budget": 4, "dates": {str(day): ["daily_backfill"]
                       for day in gaps | {skipped_date, days[2]}}}
        if explicit_scope:
            request["repair_scope"] = "daily"
        job_id = jobs.create_job(db, job_type=repair.JOB_TYPE,
            target="1102:daily:legacy-gap", request=request).id
        original = stored(db)

    with Session(database) as db:
        jobs.start_job(db, job_id)
        started = perf_counter()
        first = repair.repair_taiwan_historical_input_job_step(db, job_id)
        print(f"legacy scope={explicit_scope} first_slice_reads={first['dispatch']['canonical_reads']} "
              f"calls={len(calls)} inserted={first['dispatch']['inserted_rows']} seconds={perf_counter()-started:.3f}")
        assert first["dispatch"]["charged_operations"] == first["dispatch"]["inserted_rows"] == len(calls) == 4
        assert len(set(calls)) == 4 and set(calls) <= gaps
        assert first["dispatch"]["canonical_reads"] == 2
        assert first["next_action"] == repair.CONTINUE
        completed = stored(db)
        assert all(completed[day] == value for day, value in original.items())
        jobs.complete_job(db, job_id, result=first)
        # Simulate a newly observed canonical gap in the isolated fixture.
        db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=later_gap).delete()
        db.commit()

    monkeypatch.setattr(jobs, "submit_job_task", lambda *args, **kwargs: None)
    with Session(database) as db:
        resumed = repair.continue_existing_historical_input_repair(db, stock_id="1102",
            now=datetime.now(timezone.utc), repair_scope="daily", basis=basis, operation_budget=8)
        assert resumed["submitted"] and resumed["job_id"] == job_id
        jobs.start_job(db, job_id)
        second = repair.repair_taiwan_historical_input_job_step(db, job_id)
        assert second["dispatch"]["canonical_reads"] == 2
        assert second["dispatch"]["inserted_rows"] == 5 and set(calls) == gaps | {later_gap}
        assert len(calls) == 9 and not second["remaining"]["dates"]
        after = stored(db)
        assert all(after[day] == value for day, value in completed.items() if day != later_gap)
        row = db.get(JobRun, job_id)
        persisted = json.loads(row.request_json)
        assert row.target == "1102:daily:legacy-gap" and db.query(JobRun).count() == 1
        assert persisted["basis"] == request["basis"] and persisted["dates"] == request["dates"]
        assert persisted.get("repair_scope") == request.get("repair_scope")
        assert all(claim["count"] == 1 and claim["receipt"]["months"][0]["raw_result_id"]
                   for attempt in second["attempts"].values() for claim in attempt["date_attempts"].values())


@pytest.mark.parametrize("interruption", ["rate_limited", "queue_yield", "claim_commit_budget"])
def test_legacy_daily_tpex_keeps_per_date_receipts_when_range_yields(tpex_range, monkeypatch, interruption):
    from app.db.models import JobRun
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair

    now = datetime.now(timezone.utc)
    calls = []
    original_fetch = tpex.get_response

    def fetch(url, *, params, **kwargs):
        day = datetime.strptime(params["date"], "%Y/%m/%d").date()
        calls.append(day)
        if interruption == "rate_limited" and len(calls) == 2:
            return SimpleNamespace(url=url, text="too many requests", status_code=429,
                                   headers={"Retry-After": "30"}, ok=False)
        return original_fetch(url, params=params, **kwargs)

    monkeypatch.setattr(tpex, "get_response", fetch)
    monkeypatch.setattr(jobs, "submit_job_task", lambda *args, **kwargs: None)
    if interruption == "queue_yield":
        monkeypatch.setattr(jobs, "history_capacity_requested", lambda: len(calls) == 1)
    with tpex_range.sessions() as db:
        job_id = jobs.create_job(db, job_type=repair.JOB_TYPE, target="1102:daily:legacy",
            request={"stock_id": "1102", "basis": str(END), "gap_id": "legacy",
                     "dates": {str(day): ["daily_backfill"] for day in GAPS},
                     "dispatch_operation_budget": 3}).id
        jobs.start_job(db, job_id)
        with monkeypatch.context() as local:
            if interruption == "claim_commit_budget":
                ticks = [0]
                commit = db.commit
                local.setattr(repair, "monotonic", lambda: ticks[0])

                def delayed_commit():
                    commit()
                    state = json.loads(db.get(JobRun, job_id).result_json)
                    if len(calls) == 1 and state["attempts"].get("2026-06:daily_backfill", {}).get("status") == "attempting":
                        ticks[0] = repair.settings.taiwan_history_completion_time_budget_seconds + 1

                local.setattr(db, "commit", delayed_commit)
            first = repair.repair_taiwan_historical_input_job_step(db, job_id, clock=lambda: now)
        jobs.complete_job(db, job_id, result=first)
        if interruption == "rate_limited":
            assert calls == [max(GAPS), min(GAPS)]
            assert first["next_action"] == repair.WAIT_RETRY
            assert first["attempts"]["2026-06:daily_backfill"]["date_attempts"][str(min(GAPS))]["classification"] == "throttled"
            retry_at = datetime.fromisoformat(first["next_retry_at"])
            assert retry_at >= now + timedelta(seconds=30)
            early = repair.continue_existing_historical_input_repair(
                db, stock_id="1102", now=retry_at - timedelta(seconds=1), basis=END, repair_scope="daily")
            assert not early["submitted"] and len(calls) == 2
            now = retry_at
        else:
            assert calls == [max(GAPS)] and first["next_action"] == repair.CONTINUE
            assert not first["next_retry_at"] and "2026-06:daily_backfill" not in first["attempts"]
            if interruption == "queue_yield":
                assert first["dispatch"]["yielded_to_queue"]
                monkeypatch.setattr(jobs, "history_capacity_requested", lambda: False)
            else:
                assert first["dispatch"]["not_dispatched"]["reason"] == "CLAIM_PERSISTENCE_EXHAUSTED_BUDGET"
        assert first["dispatch"]["canonical_reads"] == 2
        assert first["dispatch"]["inserted_rows"] == 1
        before_resume = stored(db)[max(GAPS)]
    with tpex_range.sessions() as db:
        result = repair.continue_existing_historical_input_repair(
            db, stock_id="1102", now=now, basis=END, repair_scope="daily", operation_budget=3)
        assert result["submitted"] and result["job_id"] == job_id
        jobs.start_job(db, job_id)
        completed = repair.repair_taiwan_historical_input_job_step(db, job_id, clock=lambda: now)
        assert not completed["remaining"]["dates"] and set(calls) == GAPS
        assert len(calls) == 3 + int(interruption == "rate_limited")
        assert stored(db)[max(GAPS)] == before_resume and db.query(JobRun).count() == 1
        claims = completed["attempts"]["2026-06:daily_backfill"]["date_attempts"]
        assert claims[str(min(GAPS))]["count"] == 1 + int(interruption == "rate_limited")


def test_unreleased_range_never_acquires_or_writes(ranged, monkeypatch):
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: START - timedelta(days=1))
    with ranged.sessions() as db:
        before = stored(db)
        result = run(ranged, db)
        assert result["status"] == "skipped_unreleased" and result["inserted_count"] == 0
        assert stored(db) == before
    assert ranged.calls == []


def test_monthly_report_leading_components_are_repairable_by_existing_writer(ranged):
    from app.db.models import StockProfile
    from app.market.technical_report import build_stock_technical_report

    prelisting, first_listed = ranged.days[:2]
    expected = ranged.gaps | {first_listed}
    with ranged.sessions() as db:
        raw = db.query(RawFetchResult).one()
        db.add(StockProfile(stock_id="1102", market=ranged.venue, source_id=raw.source_id,
                            raw_result_id=raw.id, listed_date=first_listed))
        db.query(MarketDailyPrice).filter(MarketDailyPrice.stock_id == "1102",
            MarketDailyPrice.trade_date.in_((prelisting, first_listed))).delete()
        db.commit()
        before = build_stock_technical_report(db=db, stock_id="1102", timeframe="monthly", to_date=ranged.end)
        quality = before["data"]["input_quality"]
        scope = quality["availability"]["methods"]["atr_dmi_adx"]["input_scope"]
        first_observed = date.fromisoformat(scope["from_time"][:10])
        first_month = first_observed.replace(day=1)
        last = date.fromisoformat(scope["to_time"][:10])
        assert first_month <= prelisting < first_listed < first_observed
        assert quality["history_coverage"]["missing_trading_day_count"] > 0

        plan = backfill._missing_price_plan(db, "1102", first_month, last)
        assert set(plan["dates"]) == expected
        assert plan["listing_boundary"]["listed_date"] == str(first_listed)
        db.rollback()
        original = stored(db)
        repair_dates = tuple(plan["dates"])
        outcome = ranged.owner(db, "1102", min(repair_dates), max(repair_dates),
                               repair_dates=repair_dates, missing_only=True, sleep_seconds=0)
        assert outcome["inserted_count"] == len(expected)
        saved = stored(db)
        assert set(saved) - set(original) == expected
        assert all(saved[day] == lineage for day, lineage in original.items())
        after = build_stock_technical_report(db=db, stock_id="1102", timeframe="monthly", to_date=ranged.end)
        assert after["data"]["input_quality"]["history_coverage"]["missing_trading_day_count"] == 0
        assert before["data"]["point_count"] == after["data"]["point_count"] == 3


@pytest.mark.parametrize("venue", ["TWSE", "TPEX"])
def test_fixed_ui_monthly_job_resumes_exact_report_components(database, cache, venue, monkeypatch):
    from unittest.mock import patch
    from sqlalchemy.orm import sessionmaker
    from app.db.models import JobRun, StockProfile
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs import tw_fixed_research as fixed_owner
    from app.jobs import tw_technical_input_readiness as readiness
    from app.market.technical_report import build_stock_technical_report

    ranged = _seed_range(sessionmaker(bind=database), monkeypatch, venue=venue)
    replay_annual_reports(monkeypatch, venue=venue, start=START, end=END)
    monkeypatch.setattr(jobs, "SessionLocal", ranged.sessions)
    monkeypatch.setattr(readiness, "instrument_event_history_supported", lambda venue: False)
    wakeups = []
    wake = fixed_owner.wake_after_monthly_history
    def capture_wake(db, job_id):
        wakeups.append((job_id, db.get(JobRun, job_id).status))
        return wake(db, job_id)
    monkeypatch.setattr(fixed_owner, "wake_after_monthly_history", capture_wake)
    cutoff = datetime.now(timezone.utc)
    prelisting, first_listed = ranged.days[:2]
    tail = ranged.days[-1]
    wanted = {str(day) for day in ranged.gaps | {first_listed, tail}}
    with ranged.sessions() as db:
        raw = db.query(RawFetchResult).one()
        db.add(StockProfile(stock_id="1102", market=ranged.venue, source_id=raw.source_id,
                            raw_result_id=raw.id, listed_date=first_listed))
        db.query(MarketDailyPrice).filter(MarketDailyPrice.stock_id == "1102",
            MarketDailyPrice.trade_date.in_((prelisting, first_listed, tail))).delete()
        db.commit()
        original = stored(db)
        before = build_stock_technical_report(db=db, stock_id="1102", timeframe="monthly", to_date=END)["data"]
        args = {"stock_id": "1102", "basis": END, "now": cutoff, "input_revision": 1, "operation_budget": 1}
        with patch.object(jobs, "submit_job_task"):
            admitted = repair.prepare_taiwan_fixed_monthly_report_history(db, **args)
            assert admitted["submitted"], admitted
            job_id = admitted["job_id"]
            with patch.object(readiness, "read_taiwan_historical_repair_input",
                              side_effect=AssertionError("duplicate canonical read")):
                active = repair.prepare_taiwan_fixed_monthly_report_history(db, **args)
            assert active["job_id"] == job_id and not active["submitted"]
        request = json.loads(db.get(JobRun, job_id).request_json)
        assert request["repair_scope"] == readiness.FIXED_MONTHLY_REPORT_SCOPE
        assert set(request["dates"]) == wanted and all(ops == ["daily_backfill"] for ops in request["dates"].values())
        requirement = request["requirement"]
        assert requirement["methods"]["1mo"] == before["input_quality"]["report_method_ids"]
        assert requirement["windows"]["1mo"]["read_limit"] == 120
        assert 3 < requirement["windows"]["1mo"]["minimum_sessions"] < 120
        fixed = readiness.read_taiwan_historical_repair_input(db, stock_id="1102", to_date=END,
            research_mode="historical_reconstruction", repair_scope="fixed_postclose")
        assert fixed["requirement_identity"] != request["requirement_identity"]
        assert fixed["requirement"]["windows"]["1mo"]["read_limit"] < 120
        jobs.start_job(db, job_id)
        first = repair.repair_taiwan_historical_input_job_step(db, job_id)
        assert first["next_action"] == repair.CONTINUE and first["remaining"]["dates"]
        db.get(JobRun, job_id).result_json = json.dumps(first)
        db.commit()

    task = repair.run_taiwan_historical_input_repair_job
    jobs._persist_job_pause(job_id, task, (), "default", {"safe_point": "not_started"}, reason="work_slice")
    with ranged.sessions() as db:
        assert db.get(JobRun, job_id).status == "paused"
        assert jobs.recover_paused_jobs(db) == 1
    wait_idle(timeout=90)
    with ranged.sessions() as db:
        retained = repair.summarize_historical_input_job(db.get(JobRun, job_id), now=cutoff)
        assert db.query(JobRun).filter_by(job_type=repair.JOB_TYPE).count() == 1
        assert retained["requirement_identity"] == request["requirement_identity"] == first["requirement_identity"]
        assert retained["remaining"]["dates"] == {}
        assert retained["repair_status"] == "partial" and retained["next_action"] == "REVIEW_CANONICAL_BLOCKERS"
        receipt = retained["input_receipt"]["intervals"]["1mo"]
        assert receipt["from_date"] == str(first_listed) and receipt["to_date"] == str(END)
        assert receipt["completed_bars"] == 3
        after = build_stock_technical_report(db=db, stock_id="1102", timeframe="monthly", to_date=END)["data"]
        assert after["input_quality"]["history_coverage"]["missing_trading_day_count"] == 0
        saved = stored(db)
        assert {str(day) for day in set(saved) - set(original)} == wanted
        assert all(saved[day] == lineage for day, lineage in original.items())
        assert prelisting not in saved
    assert ranged.calls == ([8, 6] if ranged.venue == "TWSE" else [8, 8, 6, 6, 6])
    assert wakeups == [(job_id, "success")]


def test_fixed_ui_monthly_keeps_early_components_without_verified_listing(ranged):
    from app.jobs import tw_technical_input_readiness as readiness

    first_observed = date(2026, 6, 23)
    missing = {day for day in ranged.days if day < first_observed}
    with ranged.sessions() as db:
        db.query(MarketDailyPrice).filter(MarketDailyPrice.stock_id == "1102",
            MarketDailyPrice.trade_date < first_observed).delete()
        db.commit()
        value = readiness.read_taiwan_historical_repair_input(db, stock_id="1102", to_date=END,
            research_mode="historical_reconstruction", repair_scope=readiness.FIXED_MONTHLY_REPORT_SCOPE)
        assert value["listing_boundary"] is None and value["repair_from_date"] == START
        plan = readiness.plan_taiwan_historical_input_repair(value, to_date=END)
        actual = {date.fromisoformat(day) for day, ops in plan["dates"].items() if "daily_backfill" in ops}
        assert actual == missing | ranged.gaps


def test_fixed_ui_monthly_repairs_volume_only_for_required_method_windows(sessions, cache, monkeypatch):
    from hashlib import sha256
    from unittest.mock import patch
    from app.db.models import SourceRegistry
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs import tw_technical_input_readiness as readiness
    from app.market.providers.tw_official_daily import TPEX_DAILY_PARSER_VERSION
    from app.market.technical_report import build_stock_technical_report
    from app.sources.defaults import TPEX_DAILY_QUOTES_SOURCE_NAME

    old, recent = date(2024, 3, 5), date(2026, 8, 19)
    start = old.replace(day=1)
    ranged = _seed_range(sessions, monkeypatch, venue="TPEX", complete_window=(start, END))
    replay_annual_reports(monkeypatch, venue="TPEX", start=start, end=END)
    args = {"stock_id": "1102", "basis": END, "now": datetime.now(timezone.utc), "input_revision": 1}
    with ranged.sessions() as db:
        source = db.query(SourceRegistry).filter_by(source_name=TPEX_DAILY_QUOTES_SOURCE_NAME).one()
        for day in (old, recent):
            payload = json.dumps([{"Date": f"{day.year - 1911}{day:%m%d}", "SecuritiesCompanyCode": "1102",
                "CompanyName": "test", "Open": "100", "High": "102", "Low": "99", "Close": "101",
                "Change": "0", "TradingShares": "100000", "TransactionAmount": "10000000", "TransactionNumber": "100"}])
            raw = RawFetchResult(source_id=source.id, fetched_at=args["now"], status_code=200, url=tpex.DAILY_QUOTES_URL,
                parser_version=TPEX_DAILY_PARSER_VERSION, raw_text=payload, content_hash=sha256(payload.encode()).hexdigest())
            db.add(raw)
            db.flush()
            row = db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=day).one()
            db.query(MarketDailyPriceLineage).filter_by(daily_price_id=row.id).delete()
            row.source_id, row.raw_result_id, row.price_change = source.id, raw.id, 0
        db.commit()

        def observation():
            return readiness.read_taiwan_historical_repair_input(db, stock_id="1102", to_date=END,
                research_mode="historical_reconstruction", repair_scope=readiness.FIXED_MONTHLY_REPORT_SCOPE)

        value = observation()
        assert value["history_coverage"]["missing_trading_day_count"] == 0
        assert all(state["state"] == "TRADED_WITH_PRICE" and state["market_open"] is True
                   for state in value["day_states"] if state["trade_date"] in {str(old), str(recent)})
        assert value["quantity_repair_dates"] == [str(recent)]
        plan = readiness.plan_taiwan_historical_input_repair(value, to_date=END)
        assert plan["dates"] == {str(recent): ["daily_backfill"]}
        with patch.object(jobs, "submit_job_task"):
            job_id = repair.prepare_taiwan_fixed_monthly_report_history(db, **args)["job_id"]
        jobs.start_job(db, job_id)
        outcome = repair.repair_taiwan_historical_input_job_step(db, job_id)
        assert outcome["dispatch"]["inserted_rows"] == 1 and ranged.calls == [8]
        assert not observation()["quantity_repair_dates"] and not outcome["remaining"]["dates"]
        report = build_stock_technical_report(db=db, stock_id="1102", timeframe="monthly", to_date=END)
        methods = report["data"]["input_quality"]["availability"]["methods"]
        assert any("TW_TECHNICAL_SEED_VOLUME_MISSING" in methods[name]["reason_codes"] for name in ("pvo", "obv"))
        assert all("TW_TECHNICAL_WINDOW_VOLUME_MISSING" not in methods[name]["reason_codes"] for name in ("volume_ma", "mfi"))


def test_prelisting_and_unknown_calendar_remain_blocked(ranged, monkeypatch):
    from app.db.models import StockProfile
    with ranged.sessions() as db:
        raw = db.query(RawFetchResult).one()
        stock = db.query(StockMaster).one()
        db.add(StockProfile(stock_id="1102", market=stock.market, source_id=raw.source_id,
            raw_result_id=raw.id, listed_date=date(2026, 8, 1)))
        db.commit()
        result = run(ranged, db)
        assert result["inserted_count"] == 1 and ranged.calls == [8]
        assert any("REPAIR_BEFORE_VERIFIED_LISTING" in b["reasons"] for b in result["blocked"])
    # Calendar classification is projected from the canonical state owner.
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_daily_day_state import TaiwanDailyState
    original = TaiwanBarService.read_bars
    def unknown(self, **kw):
        series = original(self, **kw)
        return series.model_copy(update={"day_states": tuple(s.model_copy(update={
            "market_open": None, "state": TaiwanDailyState.MISSING_EVIDENCE,
            "blockers": ("MARKET_CALENDAR_COVERAGE_UNKNOWN",)}) for s in series.day_states)})
    monkeypatch.setattr(TaiwanBarService, "read_bars", unknown)
    with ranged.sessions() as db:
        result = run(ranged, db)
        assert result["fetched_month_count"] == 0
        assert any("MARKET_CALENDAR_COVERAGE_UNKNOWN" in b["reasons"] for b in result["blocked"])
    assert ranged.calls == [8]


def test_mid_swing_process_loss_retains_first_raw_and_second_claim(ranged, monkeypatch):
    from unittest.mock import Mock
    from app.db.models import JobRun, StockProfile
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs import tw_technical_input_readiness as readiness
    monkeypatch.setattr(jobs, "submit_job_task", Mock())
    monkeypatch.setattr(readiness, "instrument_event_history_supported", lambda venue: False)
    replay_annual_reports(monkeypatch, venue=ranged.venue, start=START, end=END)
    now = datetime(2026, 11, 13, tzinfo=timezone.utc)
    real = backfill.http_get if ranged.venue == "TWSE" else tpex.get_response
    def lose_process(*args, **kw):
        if ranged.calls:
            raise SystemExit("isolated cold process loss")
        return real(*args, **kw)
    monkeypatch.setattr(backfill, "http_get", lose_process)
    monkeypatch.setattr(tpex, "get_response", lose_process)
    with ranged.sessions() as db:
        raw = db.query(RawFetchResult).one()
        db.add(StockProfile(stock_id="1102", market=db.query(StockMaster).one().market,
            source_id=raw.source_id, raw_result_id=raw.id, listed_date=START))
        db.commit()
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="1102", basis=END,
            input_revision=1, now=now, repair_scope="mid_swing", operation_budget=2)
        with pytest.raises(SystemExit):
            repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: now)
    with ranged.sessions() as db:
        saved = json.loads(db.get(JobRun, admitted["job_id"]).result_json)
        first = saved["attempts"]["2026-08:daily_backfill"]
        uncertain = saved["attempts"]["2026-06:daily_backfill"]
        assert first["receipt"]["months"][0]["raw_result_id"]
        assert uncertain["status"] == "attempting"
        plan = {"dates": {day: ["daily_backfill"] for day in uncertain["dates"]}}
        assert repair._next_step(plan, saved, now) is None
        before = stored(db)
        monkeypatch.setattr(backfill, "http_get", real)
        monkeypatch.setattr(tpex, "get_response", real)
        out = repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"],
            clock=lambda: now + timedelta(hours=7))
        assert out["remaining"]["dates"] == {}
        assert out["attempts"]["2026-06:daily_backfill"]["count"] == (2 if ranged.venue == "TWSE" else 3)
        db.expire_all()
        assert all(stored(db)[day] == value for day, value in before.items())
        assert db.query(JobRun).count() == 1
    assert ranged.calls == ([8, 6] if ranged.venue == "TWSE" else [8, 6, 6])


def test_fourth_retry_after_uses_original_job_and_canonical_writer(ranged, monkeypatch):
    from unittest.mock import Mock
    from app.db.models import JobRun, StockProfile
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs import tw_technical_input_readiness as readiness

    day = max(ranged.gaps)
    replay_annual_reports(monkeypatch, venue=ranged.venue, start=START, end=END)
    monkeypatch.setattr(jobs, "submit_job_task", Mock())
    monkeypatch.setattr(readiness, "instrument_event_history_supported", lambda venue: False)
    with ranged.sessions() as db:
        raw = db.query(RawFetchResult).one()
        db.add(StockProfile(stock_id="1102", market=ranged.venue, source_id=raw.source_id,
                            raw_result_id=raw.id, listed_date=START))
        db.commit()
        older = tuple(sorted(ranged.gaps - {day}))
        ranged.owner(db, "1102", min(older), max(older), repair_dates=older, sleep_seconds=0, missing_only=True)
        assert day not in stored(db)
    calls = []
    original_http = backfill.http_get if ranged.venue == "TWSE" else tpex.get_response
    def http(url, **kwargs):
        calls.append(url)
        if len(calls) <= 3:
            return SimpleNamespace(url=url, status_code=429, text="retry later",
                                   headers={"Retry-After": "30"}, ok=False)
        return original_http(url, **kwargs)

    monkeypatch.setattr(backfill, "http_get", http)
    monkeypatch.setattr(tpex, "get_response", http)
    now = datetime.now(timezone.utc)
    ids = set()
    for index in range(4):
        with ranged.sessions() as db:
            admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="1102", basis=END,
                input_revision=1, now=now, repair_scope="mid_swing")
            assert admitted["submitted"]
            ids.add(admitted["job_id"])
            jobs.start_job(db, admitted["job_id"])
            out = repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: now)
            jobs.complete_job(db, admitted["job_id"], result=out)
            if index < 3:
                assert out["next_action"] == "WAIT_RETRY" and day not in stored(db)
                due = datetime.fromisoformat(out["next_retry_at"])
                assert now + timedelta(seconds=30) <= due < now + timedelta(seconds=35)
                early = repair.admit_taiwan_historical_input_repair(db, stock_id="1102", basis=END,
                    input_revision=1, now=due - timedelta(seconds=1), repair_scope="mid_swing")
                assert not early["submitted"]
                now = due
    with ranged.sessions() as db:
        assert len(ids) == db.query(JobRun).count() == 1
        assert len(calls) == 4 and day in stored(db) and str(day) not in out["remaining"]["dates"]
        attempt = out["attempts"][day.strftime("%Y-%m") + ":daily_backfill"]
        claim = attempt["date_attempts"][str(day)]
        assert claim["count"] == 4 and claim["classification"] == "acquired" and attempt["successful_receipts"]


def test_point_in_time_frozen_policy_survives_two_slices_and_pause(ranged, monkeypatch):
    from unittest.mock import patch
    from app.db.models import JobRun, StockProfile
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs import tw_technical_input_readiness as readiness
    from app.research.observation_screening import read_settings

    replay_annual_reports(monkeypatch, venue=ranged.venue, start=START, end=END)
    monkeypatch.setattr(jobs, "SessionLocal", ranged.sessions)
    monkeypatch.setattr(readiness, "instrument_event_history_supported", lambda venue: False)
    cutoff = datetime.now(timezone.utc)
    with ranged.sessions() as db:
        original = db.query(RawFetchResult).one()
        db.add(StockProfile(stock_id="1102", market=ranged.venue, source_id=original.source_id,
                            raw_result_id=original.id, listed_date=START))
        db.commit()
        frozen = read_settings(db).model_dump(mode="json")
    observed = []
    canonical = readiness.read_taiwan_historical_repair_input
    def capture(*args, **kw):
        result = canonical(*args, **kw)
        observed.append((kw["research_mode"], kw["knowledge_cutoff"], deepcopy(kw["frozen_policy"]),
                         result["requirement_identity"], result["input_receipt"]["knowledge_cutoff"]))
        return result
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", capture)

    with ranged.sessions() as db, patch.object(jobs, "submit_job_task"):
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="1102", basis=END,
            input_revision=1, now=cutoff, operation_budget=1, repair_scope="screening_daily",
            research_mode="point_in_time", knowledge_cutoff=cutoff, frozen_policy=frozen)
        assert admitted["submitted"]
        job_id = admitted["job_id"]
        jobs.start_job(db, job_id)
        first = repair.repair_taiwan_historical_input_job_step(db, job_id)
        assert first["next_action"] == repair.CONTINUE
        db.get(JobRun, job_id).result_json = json.dumps(first)
        db.commit()
    task = repair.run_taiwan_historical_input_repair_job
    jobs._persist_job_pause(job_id, task, (), "default", {"safe_point": "not_started"}, reason="work_slice")
    with ranged.sessions() as db:
        paused = repair.summarize_historical_input_job(db.get(JobRun, job_id), now=cutoff)
        assert paused["receipt_source"] == "paused.previous_result"
        assert paused["knowledge_cutoff"] == cutoff.isoformat()
    jobs._restore_paused_job(job_id, task, (), "default")
    with ranged.sessions() as db:
        jobs.start_job(db, job_id)
        second = repair.repair_taiwan_historical_input_job_step(db, job_id)
        jobs.complete_job(db, job_id, result=second)
        persisted = json.loads(db.get(JobRun, job_id).request_json)
        assert persisted["frozen_policy"] == frozen and persisted["knowledge_cutoff"] == cutoff.isoformat()
        assert db.query(JobRun).count() == 1 and second["remaining"]["dates"]
    assert len(ranged.calls) == 2 and len(observed) >= 5
    identity = first["requirement_identity"]
    assert second["requirement_identity"] == identity and second["status"] == "partial"
    assert all(row == ("point_in_time", cutoff, frozen, identity, cutoff.isoformat()) for row in observed)


@pytest.mark.parametrize("scope", ["screening_daily", "fixed_postclose", "fixed_monthly_report"])
def test_multiyear_repair_job_service_rearms_original_consumer_demand(database, cache, monkeypatch, scope):
    from urllib.parse import parse_qs, urlparse
    from unittest.mock import patch
    from sqlalchemy.orm import Session
    from app.db.models import JobRun, StockProfile
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs import tw_technical_input_readiness as readiness

    basis = date(2026, 8, 31)
    now = datetime.now(timezone.utc)
    requirement = readiness.mid_swing_history_requirement(basis, daily_only=scope == "screening_daily",
                                                          include_monthly=scope == "fixed_postclose")
    monthly_report = scope == readiness.FIXED_MONTHLY_REPORT_SCOPE
    start = date(2020, 8, 1) if monthly_report else requirement["from_date"] - timedelta(days=35)
    sessions = [start + timedelta(days=offset) for offset in range((basis - start).days + 1)
                if is_taiwan_trading_day(start + timedelta(days=offset))]
    wanted = {sessions[len(sessions) // divider] for divider in (2, 3, 4)}
    assert len({day.strftime("%Y-%m") for day in wanted}) == 3
    replay_annual_reports(monkeypatch, venue="TWSE", start=start, end=basis)
    pit_cutoff = datetime.now(timezone.utc)
    # Missing and uncertain tradability can be clarified by positive official OHLC.
    monkeypatch.setattr(readiness, "instrument_event_history_supported", lambda venue: False)
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: basis)

    with Session(database) as db:
        source = seed_share_source(db, "TWSE")
        raw = RawFetchResult(source_id=source.id, fetched_at=now - timedelta(days=1), status_code=200,
                            content_hash="retained-test-archive", raw_text="{}", parser_version="twse_stock_day_v1")
        db.add(raw)
        db.flush()
        db.add(StockProfile(stock_id="1101", market="TWSE", source_id=source.id, raw_result_id=raw.id,
                            listed_date=min(sessions)))
        # Canonical preexisting bars carry independent immutable lineage.
        prices = [MarketDailyPrice(stock_id="1101", source_id=source.id, raw_result_id=raw.id,
            trade_date=day, open_price=100, high_price=102, low_price=99, close_price=101, trade_volume=100000,
            trade_value=10000000, transaction_count=100, official=True, authority="exchange", finalization="final",
            release_status="released") for day in sessions if day not in wanted]
        db.add_all(prices)
        db.flush()
        db.add_all(MarketDailyPriceLineage(daily_price_id=row.id, raw_result_id=raw.id, evidence_kind="acquired",
            source_interval="1d", lineage_digest=f"retained-{row.trade_date}") for row in prices)
        db.commit()

    calls = []
    def fetch(url, **kw):
        month = parse_qs(urlparse(url).query)["date"][0][:6]
        calls.append(month)
        body = {"stat": "OK", "title": "1101 各日成交資訊", "fields": backfill._TWSE_MONTH_FIELDS,
                "data": [[f"{day.year - 1911}/{day.month:02}/{day.day:02}", "100000", "10000000",
                          "100", "102", "99", "101", "0", "100"]
                         for day in sessions if day.strftime("%Y%m") == month]}
        return SimpleNamespace(url=url, text=json.dumps(body), headers={}, status_code=200, ok=True)

    monkeypatch.setattr(backfill, "http_get", fetch)
    with Session(database) as db, patch.object(jobs, "submit_job_task"):
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="1101", basis=basis,
            now=now, input_revision=0, repair_scope=scope, operation_budget=1, research_mode="historical_reconstruction")
        assert admitted["submitted"]
        job_id = admitted["job_id"]
    with Session(database) as db, patch.object(readiness, "read_taiwan_historical_repair_input",
                                                side_effect=AssertionError("duplicate canonical read")):
        active = repair.prepare_taiwan_mid_swing_history(db, stock_id="1101", basis=basis, now=now,
            input_revision=0, repair_scope=scope, research_mode="historical_reconstruction",
            budget={"remaining_calls": 1, "deadline": None}, persist=lambda: None)
        assert active["job_id"] == job_id and not active["canonical_read_observed"]
    with Session(database) as db:
        jobs.start_job(db, job_id)
        first = repair.repair_taiwan_historical_input_job_step(db, job_id)
        assert first["next_action"] == repair.CONTINUE and len(calls) == 1
        # Leave the worker running in the durable ledger, as after process loss.
        db.rollback()
        assert jobs.mark_interrupted_jobs(db) == 0
        assert db.get(JobRun, job_id).status == "paused"
    with Session(database) as db:
        jobs.recover_paused_jobs(db)
    wait_idle(timeout=90)
    with Session(database) as db:
        row = db.get(JobRun, job_id)
        final = repair.summarize_historical_input_job(row, now=datetime.now(timezone.utc))
        assert row.status == "success"
        assert final["repair_status"] == "repaired", (final["remaining"], final["after"])
        assert final["job_basis"] == str(basis) and final["research_mode"] == "historical_reconstruction"
        assert final["requirement_identity"] == first["requirement_identity"]
        assert not final["remaining"]["dates"] and final["input_receipt"]["basis"] == str(basis)
        if monthly_report:
            from app.market.technical_report import build_stock_technical_report

            window = final["input_receipt"]["intervals"]["1mo"]
            assert 60 <= window["completed_bars"] < window["seed_read_limit"] == 120
            assert final["next_action"] == "USE_CURRENT_CANONICAL_INPUTS"
            report = build_stock_technical_report(db=db, stock_id="1101", timeframe="monthly", to_date=basis)
            assert report["data"]["input_quality"]["decision_usable"] is True
            with patch.object(jobs, "submit_job_task") as submit:
                ready = repair.prepare_taiwan_fixed_monthly_report_history(db, stock_id="1101", basis=basis,
                    now=datetime.now(timezone.utc), input_revision=1)
                assert ready["status"] == "ready" and not ready["submitted"]
                submit.assert_not_called()
        assert db.query(JobRun).filter_by(job_type=repair.JOB_TYPE).count() == 1
        assert set(calls) == {day.strftime("%Y%m") for day in wanted} and len(calls) == len(wanted)
        attempt = json.loads(row.result_json)["attempts"]
        assert all(entry["count"] == 1 and entry["successful_receipts"] for entry in attempt.values())
        pit, pit_plan = repair._read_plan(db, {"stock_id": "1101", "basis": str(basis), "repair_scope": scope,
            "research_mode": "point_in_time", "knowledge_cutoff": pit_cutoff.isoformat()})
        assert pit["input_receipt"]["knowledge_cutoff"] == pit_cutoff.isoformat()
        assert pit["requirement_identity"] != final["requirement_identity"] and not pit_plan["decision_usable"]


@pytest.mark.parametrize("venue", ["twse", "tpex"])
def test_existing_post_defaults_to_missing_only_and_retains_explicit_correction(monkeypatch, venue):
    from app.routers import market, jobs
    monkeypatch.setattr(market, "_queue_backfill_job", lambda **kw: kw)
    endpoint = getattr(market, f"backfill_{venue}_stock_daily_prices")
    args = dict(stock_id="1102", start_date=START, end_date=END, background_tasks=None, db=None)
    queued = endpoint(**args)
    assert queued["request"]["missing_only"] is queued["task_args"][-1] is True
    correction = endpoint(**args, missing_only=False)
    assert correction["request"]["missing_only"] is correction["task_args"][-1] is False
    monkeypatch.setattr(jobs, "_request_dict", lambda _: {**args, "sleep_seconds": 0})
    task, old_args, _ = jobs._retry_config(SimpleNamespace(job_type=f"market.{venue}_daily_price_backfill", target="1102"))
    assert old_args[-1] is False  # Saved legacy requests never silently change mode.


@pytest.mark.parametrize("bad", [[], ["invalid"], ["2026-06-03", "2026-06-03"], [{}], ["2030-01-01"]])
def test_range_identity_codec_rejects_malformed_dates(bad):
    from app.jobs.resumption import _validate_period_identity
    with pytest.raises(ValueError, match="JOB_RESUME_PERIOD_IDENTITY_INVALID"):
        _validate_period_identity("twse_price_month", ["1102", 1, str(START), str(END), str(END),
            {"missing_only": True, "repair_dates": bad}])


def test_original_jobservice_range_recovers_in_new_process_without_refetch(ranged, tmp_path, monkeypatch):
    import os
    from pathlib import Path
    import sqlite3
    import subprocess
    import sys
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.jobs import service, backfill_tasks
    from test_job_cooperative_quiescence import wait_idle
    target = tmp_path / "range-cold.sqlite"
    connection = ranged.sessions.kw["bind"].raw_connection()
    try:
        with sqlite3.connect(target) as destination:
            connection.driver_connection.backup(destination)
    finally:
        connection.close()
    engine = create_engine("sqlite:///" + target.as_posix())
    monkeypatch.setattr(service, "SessionLocal", lambda: Session(engine))
    monkeypatch.setattr(service.settings, "job_worker_max_concurrency", 1)
    venue = "twse" if ranged.owner is backfill.backfill_twse_stock_day else "tpex"
    task = getattr(backfill_tasks, f"run_{venue}_daily_price_job")
    real = backfill.http_get if venue == "twse" else tpex.get_response
    def pause_after_acquisition(*args, **kw):
        result = real(*args, **kw)
        service.request_job_pause()
        return result
    monkeypatch.setattr(backfill if venue == "twse" else tpex, "http_get" if venue == "twse" else "get_response", pause_after_acquisition)
    try:
        with Session(engine) as db:
            job = service.create_job(db, job_type=f"market.{venue}_daily_price_backfill", target="1102")
            job_id = job.id
        service.submit_job_task(task, job_id, "1102", START, END, None, 0.0, False, True)
        wait_idle(timeout=30)
        with Session(engine) as db:
            job = service.get_job(db, job_id)
            assert job.status == "paused", job.error_message
            obligation = service.read_paused_job_obligations(db)[job_id]
            assert obligation["checkpoint"]["state"]["completed"] == 1
            assert len(stored(db)) == len(ranged.days) - 1
        assert ranged.calls == ([6] if venue == "twse" else [6, 6])
        child = '''
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path('backend/tests').resolve()))
import g3_offline_guard
g3_offline_guard.install()
from datetime import date
from types import SimpleNamespace
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.jobs import service
from app.market import backfill, tw_corporate_events
from app.market.providers import tpex
from test_tw_history_gap_only import offline_share_report
from app.db.models import JobRun, MarketDailyPrice, RawFetchResult
from test_job_cooperative_quiescence import wait_idle
engine = create_engine(sys.argv[1])
service.SessionLocal = lambda: Session(engine)
service.settings.job_worker_max_concurrency = 1
tw_corporate_events.read_taiwan_corporate_event_cache = lambda **kw: tw_corporate_events._empty_cache()
backfill.expected_daily_price_date = lambda: date(2026, 8, 31)
calls = []
def http(url, **kw):
    assert ('date=20260801' in url) if sys.argv[2] == 'twse' else kw['params']['date'] == '2026/08/19'
    calls.append(8)
    rows = [['115/08/19', '100000', '10000000', '100', '102', '99', '101', '0', '100']]
    return offline_share_report(sys.argv[2].upper(), rows, url=url, params=kw.get('params'))
backfill.http_get = tpex.get_response = http
with Session(engine) as db:
    assert service.recover_paused_jobs(db) == 1
wait_idle(timeout=30)
with Session(engine) as db:
    job = db.query(JobRun).one()
    assert job.id == int(sys.argv[3]) and job.status == 'success', job.error_message
    result = json.loads(job.result_json)
    assert result['inserted_count'] == 3 and result['status'] == 'success', result
    assert db.query(RawFetchResult).count() == (3 if sys.argv[2] == 'twse' else 4)
assert calls == [8], calls
service.shutdown_job_executor(wait=True)
print(json.dumps({'job_id': job.id, 'calls': calls, 'inserted_count': result['inserted_count']}))
'''
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, "-B", "-c", child, str(engine.url), venue, str(job_id)],
            cwd=root, env={**os.environ, "PYTHONPATH": str(root / "backend")}, capture_output=True, text=True, timeout=45)
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["job_id"] == job_id
        with Session(engine) as db:
            assert len(stored(db)) == len(ranged.days)
    finally:
        wait_idle(timeout=30)
        engine.dispose()


@pytest.mark.parametrize("has_price", [False, True])
def test_twse_activity_tries_distinct_month_once_then_rereads(sessions, cache, monkeypatch, has_price):
    fixture = _seed_range(sessions, monkeypatch, venue="TWSE")
    day = date(2026, 8, 19)
    fixture.null_dates.add(day)
    with fixture.sessions() as db:
        run(fixture, db)
        daily = db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=day).one()
        assert daily.close_price is None
        # Model an unpriced primary with no matching per-symbol URL receipt.
        db.get(RawFetchResult, daily.raw_result_id).url = "https://example.invalid/market-wide"
        db.commit()
        if has_price:
            fixture.null_dates.clear()
        run(fixture, db)
        db.expire_all()
        assert daily.close_price == (101 if has_price else None)
        receipt = run(fixture, db)
        assert fixture.calls == [6, 8, 8]
        assert receipt["fetched_month_count"] == 0
        if not has_price:
            assert any("PROVIDER_REQUIRED_OHLC_MISSING" in b["reasons"] for b in receipt["blocked"])
