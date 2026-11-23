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

START, END = date(2026, 6, 1), date(2026, 8, 31)
GAPS = {date(2026, 6, 3), date(2026, 6, 5), date(2026, 8, 19)}


@pytest.fixture(params=["TWSE", "TPEX"])
def ranged(sessions, cache, monkeypatch, request):
    venue = request.param
    across_year = getattr(request.node, "callspec", SimpleNamespace(params={})).params.get("year_boundary", False)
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


def test_unreleased_range_never_acquires_or_writes(ranged, monkeypatch):
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: START - timedelta(days=1))
    with ranged.sessions() as db:
        before = stored(db)
        result = run(ranged, db)
        assert result["status"] == "skipped_unreleased" and result["inserted_count"] == 0
        assert stored(db) == before
    assert ranged.calls == []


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
