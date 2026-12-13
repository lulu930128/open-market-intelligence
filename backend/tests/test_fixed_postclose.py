"""Isolated post-close acceptance. No live providers, scheduler startup or production database."""
from datetime import date, datetime, timedelta, timezone
import json
from time import perf_counter

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.db.models import AppSetting, Base, FixedResearchResult as Result, FixedResearchSession as Day, StockMaster
from app.db.session import get_db
from app.jobs import scheduler, tw_fixed_research as fixed
from app.market.trading_calendar import TAIWAN_TZ
from app.research import fixed_history, fixed_postclose, fixed_roster, observation_screening as observation
from app.routers import research_trade_journal, settings
from test_research_trade_journal_http import OfflineClient
from test_research_trade_journal import migration, MIGRATION_PATH
from test_taiwan_mid_swing_scheduler import harness as general_harness
from app.jobs.tw_fixed_research import dispatch_day as actual_dispatch_day
from test_tw_swing_screening import _evidence, REQUESTED_AT, CUTOFF

NOW = datetime(2026, 11, 20, 16, tzinfo=TAIWAN_TZ)  # Friday
IDS = ("3711", "2327", "2408", "3008", "3037", "8046", "1303")


@pytest.fixture
def factory(tmp_path):
    engine = create_engine("sqlite:///" + (tmp_path / "fixed.sqlite").as_posix())
    Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables
        if t not in (Result.__table__, Day.__table__)])
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        migration(MIGRATION_PATH.with_name("20261126_0109_fixed_postclose_research.py")).upgrade()
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as db:
        db.add_all([StockMaster(stock_id=s, market="TWSE", instrument_type="stock") for s in (*IDS, "2330")])
    yield sessions
    engine.dispose()


def client_for(factory):
    app = FastAPI()
    app.include_router(settings.router, prefix="/settings")
    app.include_router(research_trade_journal.router, prefix="/journal")
    def dependency():
        with factory() as db:
            yield db
    app.dependency_overrides[get_db] = dependency
    return OfflineClient(app)


def test_settings_round_trip_validation_and_empty_survives_restart(factory):
    api = client_for(factory)
    url = "/settings/observation-screening/fixed-stocks"
    with factory.begin() as db:
        old = observation.TaiwanObservationSettings(automatic_analysis=False)
        db.add(AppSetting(setting_key=observation.SETTING_KEY, value_json=json.dumps(old.model_dump(mode="json"))))
    initial = api.get(url).body
    assert [x["stock_id"] for x in initial["stocks"]] == list(IDS)
    assert api.request("PUT", url, body={"expected_revision": initial["revision"]}).status_code == 422
    assert api.request("PUT", url, body={"expected_revision": initial["revision"], "stocks": [{"stock_id": "9999"}]}).status_code == 422
    update = {"expected_revision": initial["revision"], "stocks": [
        {"stock_id": "3711", "enabled": False}, {"stock_id": "2330"}, {"stock_id": "2330"}]}
    saved = api.request("PUT", url, body=update)
    assert saved.status_code == 200 and saved.body == api.get(url).body
    assert [s["enabled"] for s in saved.body["stocks"]] == [False, True]
    assert api.request("PUT", url, body=update).status_code == 409
    assert api.request("PUT", url, body={"stocks": [], "expected_revision": saved.body["revision"]}).status_code == 200
    assert client_for(factory).get(url).body["stocks"] == []
    with factory() as db:
        assert observation.read_settings(db) == old


def test_wal_roster_validation_and_cas_under_continuous_writes(factory, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event
    import sqlite3

    engine = factory.kw["bind"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    url = "/settings/observation-screening/fixed-stocks"
    api = client_for(factory)
    revision = api.get(url).body["revision"]
    with factory() as db:
        initial_history = fixed_roster.read_timeline(db)
    validated, release, stop = Barrier(2), Event(), Event()
    both_checking, pressure_ready = Event(), Event()
    original = fixed_roster.list_taiwan_stock_universe

    def validation(*args, **kwargs):
        stocks = original(*args, **kwargs)
        validated.wait(timeout=5)
        both_checking.set()
        assert release.wait(5)
        return stocks

    def market_writes():
        count = 0
        with sqlite3.connect(engine.url.database, timeout=3) as writer:
            while not stop.is_set():
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE stock_master SET stock_name=? WHERE stock_id='2330'", (str(count),))
                writer.commit()
                count += 1
                if count >= 20:
                    pressure_ready.set()
        return count

    monkeypatch.setattr(fixed_roster, "list_taiwan_stock_universe", validation)
    with ThreadPoolExecutor(max_workers=3) as pool:
        saves = [pool.submit(api.request, "PUT", url, body={"expected_revision": revision,
                 "stocks": [{"stock_id": code}]}) for code in ("2330", "3711")]
        try:
            assert both_checking.wait(5)
            pressure = pool.submit(market_writes)
            assert pressure_ready.wait(5)
            release.set()
            replies = [future.result(timeout=8) for future in saves]
            assert sorted(r.status_code for r in replies) == [200, 409]
        finally:
            release.set()
            stop.set()
        print("Independent WAL commits:", pressure.result())
    winner = next(r.body for r in replies if r.status_code == 200)
    assert api.get(url).body["stocks"] == winner["stocks"]
    with factory() as db:
        history = fixed_roster.read_timeline(db)
        assert history[:-1] == initial_history
        assert fixed_roster.roster_on(history).revision == winner["revision"]


def test_roster_busy_before_admission_rechecks_revision_without_retry(factory, monkeypatch):
    api = client_for(factory)
    url = "/settings/observation-screening/fixed-stocks"
    revision = api.get(url).body["revision"]
    original = fixed_roster.run_with_sqlite_write_retry
    attempts = []

    def competing_save(db, action, **kwargs):
        attempts.append(action)
        with monkeypatch.context() as patch:
            patch.setattr(fixed_roster, "run_with_sqlite_write_retry", original)
            assert api.request("PUT", url, body={"expected_revision": revision,
                               "stocks": [{"stock_id": "2330"}]}).status_code == 200
        raise fixed_roster.SqliteWriteBusyError("admission busy")

    monkeypatch.setattr(fixed_roster, "run_with_sqlite_write_retry", competing_save)
    reply = api.request("PUT", url, body={"expected_revision": revision, "stocks": [{"stock_id": "3711"}]})
    assert reply.status_code == 409 and len(attempts) == 1
    assert api.get(url).body["stocks"][0]["stock_id"] == "2330"


def test_wal_failed_statement_rolls_back_and_lost_ack_is_read_back(factory, monkeypatch):
    engine = factory.kw["bind"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    api = client_for(factory)
    url = "/settings/observation-screening/fixed-stocks"
    before = api.get(url).body
    with factory() as db:
        initial_history = fixed_roster.read_timeline(db)
    request = {"expected_revision": before["revision"], "stocks": [{"stock_id": "2330"}]}

    def fail_after_write(conn, cursor, statement, *args):
        if statement.startswith(("INSERT INTO app_setting", "UPDATE app_setting")):
            raise RuntimeError("injected before commit")

    event.listen(engine, "after_cursor_execute", fail_after_write)
    try:
        with pytest.raises(RuntimeError, match="injected before commit"):
            api.request("PUT", url, body=request)
    finally:
        event.remove(engine, "after_cursor_execute", fail_after_write)
    assert api.get(url).body == before
    with monkeypatch.context() as m:
        def lost_response(*args):
            raise ConnectionError("response lost after commit")
        m.setattr(fixed_roster, "project", lost_response)
        with pytest.raises(ConnectionError, match="response lost after commit"):
            api.request("PUT", url, body=request)
    saved = client_for(factory).get(url).body
    assert saved["stocks"] == [{"stock_id": "2330", "enabled": True}]
    with factory() as db:
        changes = fixed_roster.read_timeline(db)
        assert changes[:-1] == initial_history and fixed_roster.roster_on(changes).revision == saved["revision"]


def test_wal_busy_before_mutation_and_stock_deactivation(factory, monkeypatch):
    import sqlite3
    engine = factory.kw["bind"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    def short_fixture_wait(dbapi_connection, *_):
        dbapi_connection.execute("PRAGMA busy_timeout=50")
    event.listen(engine, "checkout", short_fixture_wait)
    api = client_for(factory)
    url = "/settings/observation-screening/fixed-stocks"
    initial = api.get(url).body
    request = {"stocks": [{"stock_id": "2330"}], "expected_revision": initial["revision"]}
    with sqlite3.connect(engine.url.database) as holder:
        holder.execute("BEGIN IMMEDIATE")
        response = api.request("PUT", url, body=request)
        assert response.status_code == 503 and response.body["detail"] == "FIXED_ROSTER_WRITE_BUSY"
    assert api.get(url).body == initial
    validate = fixed_roster.list_taiwan_stock_universe
    def deactivate(*args, **kwargs):
        members = validate(*args, **kwargs)
        with factory.begin() as other:
            other.query(StockMaster).filter_by(stock_id="2330").one().is_active = False
        return members
    monkeypatch.setattr(fixed_roster, "list_taiwan_stock_universe", deactivate)
    response = api.request("PUT", url, body=request)
    assert response.status_code == 422 and response.body["detail"] == "INVALID_ACTIVE_TAIWAN_STOCK:2330"
    assert api.get(url).body == initial


def test_cached_fundamentals_keep_partial_fields_and_exclude_future_receipts(factory):
    from app.db.models import MonthlyRevenue, RawFetchResult
    with factory.begin() as db:
        for i, received in enumerate([NOW - timedelta(days=1), NOW + timedelta(days=1)], start=1):
            db.add(RawFetchResult(id=i, source_id=1, fetched_at=received.astimezone(timezone.utc)))
            db.flush()
            db.add(MonthlyRevenue(source_id=1, raw_result_id=i, stock_id=IDS[0], report_date=NOW.date(),
                period=date(2026, i, 1), monthly_revenue=0))
    with factory() as db:
        result = fixed_postclose._fundamentals(db, IDS[0], NOW.date(), NOW)["monthly_revenue"]
    assert result["status"] == "partial" and result["raw_result_id"] == 1
    assert result["monthly_revenue"] == 0 and result["missing"] == ["year_over_year_pct"]


def snapshot(symbol, basis, *, blocked=False):
    reasons = ["DAILY_BASIS_MISMATCH"] if blocked else []
    families = {f: {"status": "no_match", "reasons": ["NO_MATCH"]} for f in
        ("reversal", "trend", "range", "volume", "accumulation_launch")}
    return {"status": "DATA_BLOCKED" if blocked else "NO_SETUP", "stock_name": symbol,
        "basis": str(basis), "cutoff": NOW.isoformat(), "reason_codes": reasons, "observations": [],
        "directions": fixed_postclose.direction_results({"families": families, "decision_usable": not blocked,
            "missing": reasons}), "execution_ready": False}


@pytest.fixture
def completion_factory(tmp_path):
    from app.db.models import FinancialMetricQuarterly, InstitutionalTradeDaily, JobRun, RawFetchResult, SourceRegistry
    engine = create_engine("sqlite:///" + (tmp_path / "fixed_completion.sqlite").as_posix())
    tables = [AppSetting, Day, Result, StockMaster, JobRun, SourceRegistry, RawFetchResult,
              InstitutionalTradeDaily, FinancialMetricQuarterly]
    Base.metadata.create_all(engine, tables=[model.__table__ for model in tables])
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.mark.parametrize("kind", ["qualified_flow", "missing_date", "legacy_warning", "real_gate", "disabled", "lost_qualification"])
def test_terminal_report_resumes_same_fixed_job_only_for_recovered_context(completion_factory, monkeypatch, tmp_path, kind):
    from app.db.models import InstitutionalTradeDaily, JobRun, RawFetchResult, SourceRegistry
    from app.market.tw_swing_screening import SwingScreenRequest, _read_institutional
    from app.settings.store import save_setting_payload

    factory = completion_factory
    day = date(2026, 11, 27)
    dates = tuple(day - timedelta(days=i) for i in reversed(range(5)))
    cutoff = datetime(2026, 11, 28, 17, tzinfo=TAIWAN_TZ)
    now = cutoff + timedelta(minutes=20)
    symbol = "3105"
    key = (day, symbol)
    with factory() as db:
        roster = fixed_roster.Roster(stocks=(fixed_roster.FixedStock(stock_id=symbol),))
        save_setting_payload(db, fixed_roster.KEY, {"changes": [{"day": str(day), "roster": roster.model_dump(mode="json")}]})
        fixed._ensure_day(db, day, roster, observation.read_settings(db), cutoff)
        db.flush()
        src = SourceRegistry(id=9, source_name="fixture official", source_type="official", category="market")
        db.add(src)
        db.flush()
        db.add(StockMaster(stock_id=symbol, market="TPEX", instrument_type="stock"))
        for i, trade_date in enumerate(dates):
            db.add(RawFetchResult(id=i+1, source_id=9, fetched_at=cutoff.astimezone(timezone.utc)))
            if kind == "missing_date" and i == 1:
                continue
            db.add(InstitutionalTradeDaily(stock_id=symbol, source_id=9, raw_result_id=i+1, trade_date=trade_date,
                investment_trust_net=None if i == 1 else 0, foreign_investor_net=-423378 if i == 1 else 0,
                created_at=cutoff.astimezone(timezone.utc), updated_at=cutoff.astimezone(timezone.utc)))
        report = snapshot(symbol, day)
        report.update(stock_id=symbol, status="OBSERVED", cutoff=cutoff.isoformat(), institutional={
            "status":"unknown", "trade_dates":list(map(str, dates)), "foreign_net_shares":None, "trust_net_shares":None})
        if kind == "missing_date":
            from app.market.tw_bar_service import TaiwanBarService
            from types import SimpleNamespace
            from unittest.mock import Mock
            report["institutional"]["trade_dates"].remove(str(dates[1]))
            bar_window = Mock(return_value=SimpleNamespace(expected_sessions=dates))
            monkeypatch.setattr(TaiwanBarService, "read_bars", bar_window)
        if kind in {"legacy_warning", "real_gate"}:
            reasons = ["SHORT_PRICE_CAP"] + (["WEEKLY_SNAPSHOT_NOT_USABLE"] if kind == "real_gate" else [])
            report["observations"] = [{"creation_id":"old-frozen", "revision_id":"revision", "plan_ready":True,
                "plan_status":"QUALIFICATION_BLOCKED", "reason_codes":reasons}]
        row = db.get(Result, key)
        row.status, row.result_json = "OBSERVED", json.dumps(report)
        row.summary_json = json.dumps({"cutoff":cutoff.isoformat(),"invocation":"scheduled"})
        job = fixed.jobs.create_job(db, job_type=fixed.JOB_TYPE, target=f"{day}:{symbol}", request={})
        job_id = job.id
        fixed.jobs.complete_job(db, job_id, result={"status":"OBSERVED"})
    pending = []
    monkeypatch.setattr(fixed.jobs, "_submit_requested_task", lambda task, job_id, args, request: pending.append((task,job_id)))
    monkeypatch.setattr(fixed.jobs, "SessionLocal", factory)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    monkeypatch.setattr(scheduler, "_taiwan_swing_source_versions", lambda d,symbols,**kw:dict.fromkeys(symbols,"current"))
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return now.astimezone(tz)
    monkeypatch.setattr(fixed,"datetime",Clock)
    def evaluate(db, *, stock_id, basis, policy, **kw):
        assert policy.revision == db.get(Day,basis).policy_revision
        flow = _read_institutional(db, SwingScreenRequest(stock_ids=(symbol,), as_of_trade_date=basis, requested_at=kw["cutoff"]), symbol, dates)
        return {**snapshot(stock_id, basis), "cutoff":kw["cutoff"].isoformat(), "institutional":flow.model_dump(mode="json"),
                "observations": []}
    monkeypatch.setattr(fixed_postclose,"evaluate",evaluate)
    def notification():
        return fixed.wake_after_institutional(factory,stock_ids=[symbol],trade_dates=[dates[1]],now=now)
    def scheduled():
        return fixed.dispatch_day(factory=factory,basis=day,now=now,directory=tmp_path,scheduled=True,
            write_checkpoint=lambda p,v:p.write_text(json.dumps(v)))["dispatched"]
    assert notification() == 0
    with factory() as db:
        assert json.loads(db.get(Result,key).result_json) == report
        if kind == "disabled":
            disabled = fixed_roster.Roster(stocks=(fixed_roster.FixedStock(stock_id=symbol,enabled=False),))
            save_setting_payload(db, fixed_roster.KEY, {"changes":[{"day":str(day),"roster":disabled.model_dump(mode="json")}]})
        if kind == "missing_date":
            db.add(InstitutionalTradeDaily(stock_id=symbol, source_id=9, raw_result_id=2, trade_date=dates[1],
                investment_trust_net=0, foreign_investor_net=-423378,
                created_at=(now-timedelta(seconds=1)).astimezone(timezone.utc),
                updated_at=(now-timedelta(seconds=1)).astimezone(timezone.utc)))
        elif kind in {"qualified_flow","lost_qualification","disabled"}:
            flow_row = db.scalar(select(InstitutionalTradeDaily).where(InstitutionalTradeDaily.trade_date==dates[1]))
            flow_row.investment_trust_net = 0
            flow_row.updated_at = (now-timedelta(seconds=1)).astimezone(timezone.utc)
        db.commit()
    if kind in {"real_gate","disabled"}:
        assert scheduled() == 0 and not pending
        return
    assert fixed.wake_after_institutional(factory,stock_ids=[symbol],trade_dates=[day+timedelta(days=1)],now=now)==0
    assert (notification() if kind=="lost_qualification" else scheduled()) == 1
    assert scheduled() == 0 and pending == [(fixed.run_research, job_id)]
    with factory() as db:
        row = db.get(Result,key)
        assert row.status == "OBSERVED" and json.loads(row.result_json) == report
        if kind == "lost_qualification":
            flow_row = db.scalar(select(InstitutionalTradeDaily).where(InstitutionalTradeDaily.trade_date==dates[1]))
            flow_row.investment_trust_net = None
            db.commit()
    task,ident = pending[0]
    task(ident)
    with factory() as db:
        row = db.get(Result,key)
        result = json.loads(row.result_json)
        assert db.get(JobRun,job_id).status == "success"
        if kind=="lost_qualification":
            assert result == report and row.status=="OBSERVED"
        else:
            assert row.status=="NO_SETUP" and result["cutoff"]==now.isoformat()
            if kind in {"qualified_flow", "missing_date"}:
                assert result["institutional"]["trust_net_shares"] == 0
                assert result["institutional"]["foreign_net_shares"] == -423378
    assert scheduled() == 0 and len(pending)==1
    if kind == "missing_date":
        assert bar_window.call_count == 1 and bar_window.call_args.kwargs["requested_at"] == cutoff


def test_fixed_quarter_recovers_once_at_original_cutoff_without_replacing_research(completion_factory, monkeypatch):
    from app.db.models import FinancialMetricQuarterly, RawFetchResult
    factory = completion_factory
    symbol = IDS[0]
    day = NOW.date()
    key = (day, symbol)
    cutoff = NOW - timedelta(minutes=10)
    old = {**snapshot(symbol, day), "cutoff": cutoff.isoformat(), "fundamentals": {
        "quarterly_financials": {"period": "2026Q1", "raw_result_id": 1}, "monthly_revenue": {"unchanged": True}}}
    with factory.begin() as db:
        fixed._ensure_day(db, day, fixed_roster.Roster(stocks=(fixed_roster.FixedStock(stock_id=symbol),)),
                          observation.read_settings(db), NOW)
        db.flush()
        row = db.get(Result, key)
        row.status, row.attempts = "OBSERVED", 4
        row.result_json, row.summary_json = json.dumps(old), json.dumps({"cutoff": cutoff.isoformat()})
        for q, received in [(1, NOW-timedelta(days=45)), (3, NOW-timedelta(days=6)), (4, NOW)]:
            db.add(RawFetchResult(id=q, source_id=1, fetched_at=received.astimezone(timezone.utc)))
            db.add(FinancialMetricQuarterly(stock_id=symbol, source_id=1, raw_result_id=q,
                fiscal_year=2026, quarter=q, period=f"2026Q{q}", eps=q))
    from unittest.mock import Mock
    read = Mock(wraps=fixed_postclose._visible_quarter)
    monkeypatch.setattr(fixed_postclose, "_visible_quarter", read)
    monkeypatch.setattr(fixed, "dispatch_one", Mock(side_effect=AssertionError("quarter does not rerun screening")))
    for _ in range(2):
        assert fixed._resume_finished(factory, now=NOW, review_plans=True) == 0
    assert read.call_count == 1
    with factory() as db:
        row = db.get(Result, key)
        report = json.loads(row.result_json)
        new = report["fundamentals"].pop("quarterly_financials")
        old["fundamentals"].pop("quarterly_financials")
        assert report == old and (row.attempts, row.status) == (4, "OBSERVED")
        assert new["period"] == "2026Q3" and new["raw_result_id"] == 3 and new["released_at"] is None
        assert "PUBLICATION_DATE_UNKNOWN" in new["reason_codes"]
        assert json.loads(row.summary_json)["result_bytes"] == len(row.result_json.encode("utf-8"))
    fixed.dispatch_one.assert_not_called()


def test_late_quarter_is_dated_background_only_for_current_basis(completion_factory, monkeypatch):
    from app.db.models import FinancialMetricQuarterly, RawFetchResult
    factory = completion_factory
    cutoff = NOW - timedelta(minutes=40)
    basis = NOW.date()
    codes = IDS[:3]
    modes = ["current_basis", "point_in_time", "historical_reconstruction"]
    with factory.begin() as db:
        roster = fixed_roster.Roster(stocks=tuple(fixed_roster.FixedStock(stock_id=code) for code in codes))
        fixed._ensure_day(db, basis, roster, observation.read_settings(db), NOW)
        for q, stamp in [(2, cutoff - timedelta(days=15)), (3, cutoff + timedelta(minutes=25))]:
            db.add(RawFetchResult(id=q, source_id=1, fetched_at=stamp.astimezone(timezone.utc)))
            for code in codes:
                db.add(FinancialMetricQuarterly(stock_id=code, source_id=1, raw_result_id=q,
                    fiscal_year=2026, quarter=q, period=f"2026Q{q}", eps=q))
        db.flush()
        for code, mode in zip(codes, modes):
            row = db.get(Result, (basis, code))
            row.status, row.attempts = "OBSERVED", 4
            row.summary_json = json.dumps({"cutoff": cutoff.isoformat()})
            row.result_json = json.dumps({"basis": str(basis), "context": {"mode": mode}, "cutoff": cutoff.isoformat(),
                "observations": [], "fundamentals": {"quarterly_financials": {"period": "2026Q1"}}})
    from unittest.mock import Mock
    read = Mock(wraps=fixed_postclose._visible_quarter)
    monkeypatch.setattr(fixed_postclose, "_visible_quarter", read)
    for _ in range(2):
        assert fixed._resume_finished(factory, now=NOW, review_plans=True) == 0
    assert read.call_count == 4
    with factory() as db:
        for code, mode in zip(codes, modes):
            row = db.get(Result,(basis, code))
            report = json.loads(row.result_json)
            assert row.attempts == 4 and report["cutoff"] == cutoff.isoformat()
            assert report["fundamentals"]["quarterly_financials"]["period"] == "2026Q2"
            current = report["fundamentals"].get("current_comparable_quarterly_financials")
            if mode == "current_basis":
                assert current["period"] == "2026Q3" and current["raw_result_id"] == 3
                assert current["released_at"] is None and current["research_cutoff"] == cutoff.isoformat()
                assert current["knowledge_cutoff"] == NOW.isoformat() and "PUBLICATION_DATE_UNKNOWN" in current["reason_codes"]
            else:
                assert current is None

    # Older reports stored the full financial contract's unrelated revenue quality.
    with factory.begin() as db:
        row = db.get(Result, (basis, codes[0]))
        expected = json.loads(row.result_json)
        old = json.loads(row.result_json)
        for name in ("quarterly_financials", "current_comparable_quarterly_financials"):
            quality = old["fundamentals"][name]["quality"]
            quality["continuity"] = "missing"
            quality["revenue_continuity"] = {"issues": ["monthly_revenue_missing"]}
            quality["issues"].append("monthly_revenue_missing")
        row.result_json = json.dumps(old)
        row.summary_json = json.dumps({**json.loads(row.summary_json), "quarter_receipt_checked": True})
    fixed._resume_finished(factory, now=NOW, review_plans=True)
    with factory() as db:
        assert json.loads(db.get(Result, (basis, codes[0])).result_json) == expected
    assert read.call_count == 4


def test_real_scheduler_fixed_first_general_fairness_catchup_and_retry(tmp_path, factory, monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "SessionLocal", factory)
    def ordinary(*args):
        calls.append("general")
        raise OrdinarySlot
    class OrdinarySlot(Exception):
        pass
    monkeypatch.setattr(scheduler, "_select_taiwan_research_checkpoint", ordinary)
    monkeypatch.setattr(fixed, "_prepare", lambda **kw: {"history": {"job_id": 42}})
    def evaluate(db, *, stock_id, basis, **kw):
        blocked = stock_id == IDS[0] and stock_id not in calls
        calls.append(stock_id)
        return snapshot(stock_id, basis, blocked=blocked)
    monkeypatch.setattr(fixed_postclose, "evaluate", evaluate)
    token = ["a"]
    def direct(factory, key, *, now, scheduled):
        fixed.evaluate_obligation(factory=factory, key=key, clock=lambda: now,
            source_versions=lambda day, ids: {code: token[0] for code in ids}, force=False, scheduled=scheduled)
        return True
    monkeypatch.setattr(fixed, "dispatch_one", direct)
    monkeypatch.setattr(scheduler, "_taiwan_swing_source_versions", lambda day, ids, **kw: dict.fromkeys(ids, token[0]))
    def tick(stamp):
        try:
            return scheduler.run_taiwan_mid_swing_research(now=stamp)
        except OrdinarySlot:
            return None
    assert tick(NOW.replace(hour=12))["status"] == "WAIT_RELEASE"
    tick(NOW)
    assert calls == [*IDS, "general"]
    api = client_for(factory)
    def rows(day):
        return api.get("/journal/fixed-postclose", basis=str(day)).body["items"]
    assert len(rows(NOW.date())) == 7
    detail = api.get("/journal/fixed-postclose", basis=str(NOW.date()), stock_id=IDS[0]).body
    assert detail["market"] == "TW"
    assert detail["session"]["enabled_stock_ids"] == list(IDS)
    assert detail["session"]["status_counts"] == {"NO_SETUP": 6, "DATA_BLOCKED": 1}
    assert detail["items"][0]["report"]["preparation"]["history"]["job_id"] == 42
    token[0] = "b"
    for i in range(1, 16):
        tick(NOW + timedelta(minutes=5*i))
    assert calls[:7] == list(IDS)
    assert calls[7] == "general" and calls.count("general") >= 7
    assert all(r["status"] == "NO_SETUP" for r in rows(NOW.date()))
    assert rows(NOW.date())[0]["attempts"] == 2
    assert len(detail["items"][0]["report"]["directions"]) == 9
    assert detail["items"][0]["invocation"] == "explicit"
    with monkeypatch.context() as m:
        m.setattr(scheduler.settings, "taiwan_mid_swing_closed_day_continuation", False)
        assert tick(NOW + timedelta(days=1))["status"] == "NO_SESSION"
    # New session factory and same durable cursor across a weekend and missed Monday.
    monkeypatch.setattr(scheduler, "SessionLocal", sessionmaker(bind=factory.kw["bind"]))
    tue = NOW + timedelta(days=4)
    with factory() as db:
        fixed_roster.save_roster(db, fixed_roster.RosterUpdate(stocks=(fixed_roster.FixedStock(stock_id="2330"),),
            expected_revision=fixed_roster.Roster().revision), now=tue)
    tick(tue)
    assert len(rows(date(2026, 11, 23))) == 7
    assert [r["stock_id"] for r in rows(tue.date())] == ["2330"]
    assert not rows(date(2026, 11, 21)) and not rows(date(2026, 11, 22))
    with factory() as db:
        assert len(db.scalars(select(Result)).all()) == 15
        assert len(db.scalars(select(Day)).all()) == 3
    assert [r["basis"] for r in api.get("/journal/fixed-postclose", stock_id=IDS[0]).body["items"]] == [
        "2026-11-23", "2026-11-20"]


def test_real_empty_canonical_inputs_leave_partial_evidence(factory, monkeypatch):
    monkeypatch.setattr(fixed_postclose, "get_taiwan_stock_event_history", lambda *a, **kw:
        {"cache_status": "missing", "coverage_evidence_status": "missing", "results": [], "sources": {}})
    statements = []
    event.listen(factory.kw["bind"], "before_cursor_execute", lambda *args: statements.append(args[2].split()[0]))
    started = perf_counter()
    with factory() as db:
        report = fixed_postclose.evaluate(db, stock_id=IDS[0], basis=NOW.date(), cutoff=NOW,
            historical=False, policy=observation.read_settings(db))
    assert report["status"] == "DATA_BLOCKED" and report["observations"] == []
    assert set(report["timeframes"]) == {"daily", "weekly", "monthly"}
    assert report["reason_codes"] and not report["execution_ready"]
    assert all(s["status"] == "DATA_BLOCKED" for s in report["directions"].values())
    assert report["price_map"]["status"] == "missing"
    assert report["fundamentals"]["monthly_revenue"]["status"] == "unavailable"
    assert not set(statements) & {"INSERT", "UPDATE", "DELETE"}
    print(f"empty fixture: {len(statements)} SQL statements, {perf_counter() - started:.3f}s, "
          f"{len(json.dumps(report, ensure_ascii=False).encode('utf-8'))} result bytes")


def test_historical_fixed_research_reads_each_frame_at_its_original_basis(factory, monkeypatch):
    from datetime import timedelta
    from app.market.stock_price_map import reconstruct_tw_price_map
    from unittest.mock import Mock
    from sqlalchemy import text
    rebuilt = Mock(wraps=reconstruct_tw_price_map)
    monkeypatch.setattr(fixed_postclose, "reconstruct_tw_price_map", rebuilt)
    monkeypatch.setattr(fixed_postclose.mid_swing, "read_period_maps",
        Mock(side_effect=AssertionError("Current publications are unrelated to historical fixed research")))
    with factory() as db:
        policy = observation.read_settings(db)
        cutoff = NOW + timedelta(days=1)
        db.execute(text("PRAGMA query_only=ON"))
        result = fixed_postclose.evaluate(db, stock_id=IDS[0], basis=NOW.date(), cutoff=cutoff, policy=policy, historical=True)
        assert result["status"] == "DATA_BLOCKED"
        frames = [result["price_map"], *result["price_map"]["period_maps"].values()]
        assert len(frames) == 3 and all(frame["published_at"] is None and frame["computed_at"] for frame in frames)
        assert {c.kwargs["timeframe"] for c in rebuilt.call_args_list} == {"daily", "weekly", "monthly"}
        assert all(c.args[1:4] == (IDS[0], NOW.date(), cutoff) for c in rebuilt.call_args_list)


@pytest.mark.parametrize("partial,weekly_gap", [(False, False), (True, False), (False, True)])
def test_cash_turnover_never_filters_research_and_partial_map_blocks_plan(factory, monkeypatch, partial, weekly_gap):
    from unittest.mock import Mock
    symbol = "3711"
    item = _evidence(symbol)
    if partial:
        item = item.model_copy(update={"price_map": item.price_map.model_copy(update={"status": "partial"})})
    monkeypatch.setattr(fixed_postclose, "read_tw_swing_evidence", lambda *a, **kw: (item,))
    monkeypatch.setattr(fixed_postclose, "get_taiwan_stock_event_history", lambda *a, **kw: {})
    # Simulate qualified multi-timeframe methods. The actual F01 map/liquidity qualification runs below.
    monkeypatch.setattr(fixed_postclose, "build_tw_stock_technical_evidence", lambda **kw: {"indicators": {
        "timeframes": {f: {"decision_usable": not (weekly_gap and f == "weekly"),
            "completed": {"time": str(CUTOFF)}} for f in ("daily", "weekly", "monthly")}}})
    policy = observation.TaiwanObservationSettings()
    policy = policy.model_copy(update={"screening": policy.screening.model_copy(update={"minimum_turnover_twd": 10**9})})
    signal = {"family": "trend", "research_category": "RIGHT_LONG", "direction": 1,
        "event_id": "fixture", "plan_ready": True, "reason_codes": []}
    score = Mock(return_value={"signals": [signal] if partial or weekly_gap else [], "decision_usable": True, "missing": [],
        "input_revision": 1, "technical_parameter_revision": "fixture", "stock_name": symbol,
        "families": {f: {"status": "no_match", "reasons": ["NO_MATCH"]} for f in
            ("reversal", "range", "trend", "volume", "accumulation_launch")}})
    monkeypatch.setattr(observation, "_evaluate_screening", score)
    save = Mock(return_value={"candidates": [{"direction": "long", "proposal": {"proposal": {
        "creation_id": "example", "revision_id": "first", "strategy": {"screening": signal}}}}]})
    monkeypatch.setattr(observation, "save_observation", save)
    with factory() as db:
        result = fixed_postclose.evaluate(db, stock_id=symbol, basis=CUTOFF, cutoff=REQUESTED_AT, policy=policy, historical=False)
    assert score.call_count == 1 and len(result["directions"]) == 9
    assert "LIQUIDITY_BELOW_MINIMUM" in result["qualification"]["reason_codes"]
    if partial or weekly_gap:
        blocker = "SNAPSHOT_NOT_USABLE" if partial else "WEEKLY_TECHNICAL_NOT_USABLE"
        assert result["status"] == "DATA_BLOCKED" and blocker in result["reason_codes"]
        assert result["directions"]["RIGHT_LONG"]["status"] == "OBSERVED"
        assert result["observations"][0]["plan_status"] == "QUALIFICATION_BLOCKED"
        assert blocker in result["observations"][0]["reason_codes"]
    else:
        assert result["status"] == "NO_SETUP" and not save.called


def test_missed_session_uses_pre_change_policy_and_preserves_removed_members(factory, monkeypatch):
    after = NOW + timedelta(days=4)
    initial = observation.TaiwanObservationSettings()
    changed = initial.model_copy(update={"automatic_analysis": False})
    monkeypatch.setattr(observation, "utc_now", lambda: after)
    with factory() as db:
        observation.update_settings(db, changed)
        assert fixed_roster.policy_on(db, NOW.date(), changed).revision == initial.revision
        assert fixed_roster.policy_on(db, after.date(), changed).revision == changed.revision
        fixed_roster.save_roster(db, fixed_roster.RosterUpdate(stocks=(), expected_revision=fixed_roster.Roster().revision), now=after)
        changes = fixed_roster.read_timeline(db)
        assert not fixed_roster.roster_on(changes, after.date()).stocks
        assert tuple(s.stock_id for s in fixed_roster.roster_on(changes, NOW.date()).stocks) == IDS


def test_claim_crash_recovery_revision_probe_and_same_day_pause(factory, tmp_path, monkeypatch):
    from unittest.mock import Mock
    sym = IDS[0]
    def roster(enabled, revision):
        with factory() as db:
            return fixed_roster.save_roster(db, fixed_roster.RosterUpdate(expected_revision=revision,
                stocks=(fixed_roster.FixedStock(stock_id=sym, enabled=enabled),)), now=NOW)["revision"]
    rev = roster(True, fixed_roster.Roster().revision)
    token = ["a"]
    prepare = Mock(return_value={"history": {"job_id": 51}})
    monkeypatch.setattr(fixed, "_prepare", prepare)
    class LostOwner(BaseException):
        pass
    score = Mock(side_effect=LostOwner)
    monkeypatch.setattr(fixed_postclose, "evaluate", score)
    def slot(minutes):
        stamp = NOW + timedelta(minutes=minutes)
        with factory.begin() as db:
            fixed._ensure_day(db, NOW.date(), fixed_roster.roster_on(fixed_roster.read_timeline(db)),
                observation.read_settings(db), stamp)
        return fixed.evaluate_obligation(factory=factory, key=(NOW.date(), sym), scheduled=False, force=False,
            source_versions=lambda day, ids: {sym: token[0]}, clock=lambda: stamp)
    with pytest.raises(LostOwner):
        slot(0)
    with pytest.raises(LostOwner):
        slot(5)
    score.side_effect = None
    score.return_value = snapshot(sym, NOW.date(), blocked=True)
    assert slot(10)["status"] == "DATA_BLOCKED"
    assert slot(15)["reason"] == "UNCHANGED_RESEARCH_INPUTS"
    assert slot(70)["reason"] == "UNCHANGED_RESEARCH_INPUTS"
    assert score.call_count == 3
    rev = roster(False, rev)
    assert slot(75)["status"] == "PAUSED"
    with factory() as db:
        assert db.get(Result, (NOW.date(), sym)).status == "PAUSED"
    roster(True, rev)
    token[0] = "b"
    score.return_value = snapshot(sym, NOW.date())
    assert slot(80)["status"] == "NO_SETUP"
    with factory() as db:
        assert db.scalar(select(Result)).attempts == 4
        assert len(fixed_history.history(db, basis=NOW.date())["items"]) == 1


def test_0108_upgrade_downgrade_and_baseline_created_tables(tmp_path):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect, text
    cfg = Config("alembic.ini")
    url = "sqlite:///" + (tmp_path / "adoption.sqlite").as_posix()
    cfg.attributes["database_url"] = url
    engine = create_engine(url)
    AppSetting.__table__.create(engine)
    command.stamp(cfg, "20261126_0108")
    command.upgrade(cfg, "20261126_0109")
    with engine.begin() as connection:
        assert connection.scalar(text("select version_num from alembic_version")) == "20261126_0109"
        assert len(inspect(connection).get_indexes(Result.__tablename__)) == 2
    command.downgrade(cfg, "20261126_0108")
    assert not inspect(engine).has_table(Result.__tablename__)
    # The repository's empty-DB baseline takes its tables from current declarative metadata.
    Base.metadata.create_all(engine, tables=[Day.__table__, Result.__table__])
    command.upgrade(cfg, "20261126_0109")
    with engine.connect() as connection:
        assert connection.scalar(text("select count(*) from app_setting where setting_key='tw_fixed_postclose_adoption'")) == 1
    engine.dispose()


def test_program_receipt_is_reconciled_before_claiming_a_setup(factory, monkeypatch):
    from app.jobs import tw_program_nomination
    symbol = IDS[0]
    naive = NOW.astimezone(fixed.timezone.utc).replace(tzinfo=None)
    with factory.begin() as db:
        fixed._ensure_day(db, NOW.date(), fixed_roster.Roster(), observation.read_settings(db), naive)
    with factory.begin() as db:
        row = db.get(Result, (NOW.date(), symbol))
        row.status = "WAIT_ANALYSIS"
        row.summary_json = "{}"
        row.result_json = json.dumps({"observations": [{"creation_id": "example", "job_id": 9}], "reason_codes": []})
    receipt = {"job_status": "running", "status": None, "reason_codes": [], "proposal_refs": []}
    monkeypatch.setattr(tw_program_nomination, "analysis_outcome", lambda *args: receipt)
    key = NOW.date(), symbol
    assert fixed._settle_analysis(factory, key, naive)["status"] == "WAIT_ANALYSIS"
    receipt.update(job_status="success", status="data_blocked", reason_codes=["PRICE_MAP_NOT_READY"])
    assert fixed._settle_analysis(factory, key, naive)["status"] == "DATA_BLOCKED"
    with factory() as db:
        assert "PRICE_MAP_NOT_READY" in json.loads(db.get(Result, key).result_json)["reason_codes"]


def test_fixed_reconciliation_follows_pending_successor_to_historical_journal(factory, monkeypatch):
    from app.jobs import tw_program_nomination
    symbol = IDS[0]
    key = NOW.date(), symbol
    naive = NOW.astimezone(fixed.timezone.utc).replace(tzinfo=None)
    with factory.begin() as db:
        fixed._ensure_day(db, key[0], fixed_roster.Roster(), observation.read_settings(db), naive)
        row = db.get(Result, key)
        row.status, row.summary_json = "WAIT_ANALYSIS", "{}"
        row.result_json = json.dumps({"observations": [{"creation_id": "source", "job_id": 9}], "reason_codes": []})
    historical = {"creation_id": "historical-observation", "revision_id": "frozen"}
    outcomes = {"source": {"job_status": "success", "status": "superseded", "successor_refs": [{"creation_id": "new"}]},
                "new": {"job_status": "running", "status": None, "reason_codes": []}}
    monkeypatch.setattr(tw_program_nomination, "analysis_outcome", lambda db, identity: outcomes[identity])
    assert fixed._settle_analysis(factory, key, naive)["status"] == "WAIT_ANALYSIS"
    outcomes["new"].update(job_status="success", status="historical_research", historical_refs=[historical])
    assert fixed._settle_analysis(factory, key, naive)["status"] == "OBSERVED"
    with factory() as db:
        report = json.loads(db.get(Result, key).result_json)
        assert report["historical_refs"] == [historical]
        assert report["reason_codes"] == ["HISTORICAL_ENTRY_SESSION_PASSED"]


def test_seven_empty_stock_histories_persist_real_owner_blockers(factory, tmp_path, monkeypatch):
    monkeypatch.setattr(fixed_postclose, "get_taiwan_stock_event_history", lambda *a, **kw:
        {"cache_status": "missing", "results": [], "sources": {}})
    monkeypatch.setattr(fixed, "_prepare", lambda **kw: {"history": {"status": "fixture_external_io_disabled"}})
    monkeypatch.setattr(scheduler, "SessionLocal", factory)
    started = perf_counter()
    with factory.begin() as db:
        fixed._ensure_day(db, NOW.date(), fixed_roster.Roster(), observation.read_settings(db), NOW)
    for symbol in IDS:
        receipt = fixed.evaluate_obligation(factory=factory, key=(NOW.date(), symbol), scheduled=False, force=False,
            source_versions=scheduler._taiwan_swing_source_versions, clock=lambda: NOW)
        assert (receipt["stock_id"], receipt["status"]) == (symbol, "DATA_BLOCKED")
    with factory() as db:
        overview = fixed_history.history(db, basis=NOW.date())
        assert overview["session"]["status_counts"] == {"DATA_BLOCKED": 7}
        for row in overview["items"]:
            detail = fixed_history.history(db, basis=NOW.date(), stock_id=row["stock_id"])["items"][0]["report"]
            assert "DAILY_NOT_COMPUTED" in detail["reason_codes"] and detail["invocation"] == "explicit"
            assert len(detail["directions"]) == 9 and not detail["observations"]
        print("seven-stock fixture:", round(perf_counter()-started, 3), "seconds;",
              sum(row["result_bytes"] for row in overview["items"]), "stored result bytes")

@pytest.mark.parametrize("count", [7, 30, 150])
def test_jobservice_drains_saved_roster_in_one_activation(count, factory, monkeypatch, tmp_path):
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    from time import monotonic, sleep
    from app.db import session as database
    from app.db.models import JobRun
    from app.jobs import service as jobs
    from sqlalchemy import func, text

    # Synthetic stock codes must use this fixture's venue evidence, including for CAS validation.
    from app.config import settings as config
    monkeypatch.setattr(config, "tw_corporate_event_cache_path", tmp_path / "corporate-events.json")
    from app.jobs import taiwan_historical_input_repair as history_repair
    monkeypatch.setattr(history_repair, "prepare_taiwan_fixed_monthly_report_history",
                        lambda *args, **kwargs: {"status": "ready", "pending": False})
    codes = list(IDS) + [str(6000+i) for i in range(count-len(IDS))]
    with factory() as db:
        db.execute(text("PRAGMA journal_mode=WAL"))
        db.add_all(StockMaster(stock_id=s, market="TWSE", instrument_type="stock") for s in codes[len(IDS):])
        db.commit()
        saved = fixed_roster.save_roster(db, fixed_roster.RosterUpdate(expected_revision=fixed_roster.Roster().revision,
            stocks=tuple(fixed_roster.FixedStock(stock_id=s) for s in codes)), now=NOW)
        assert len(saved["stocks"]) == count
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(scheduler, "_taiwan_swing_source_versions", lambda day, ids, **kw: dict.fromkeys(ids, "fixture"))
    locks = []
    event.listen(factory.kw["bind"], "handle_error", lambda ctx: locks.append(str(ctx.original_exception))
        if "locked" in str(ctx.original_exception).lower() else None)
    active, peak, lock, calls = set(), [], Lock(), Counter()
    overlap = Event()
    def evaluate(db, *, stock_id, basis, **kw):
        with lock:
            assert id(db) not in active
            active.add(id(db))
            peak.append(len(active))
            calls[stock_id] += 1
            if len(active) > 1:
                overlap.set()
        try:
            assert db.get(Result, (basis, stock_id))
            assert overlap.wait(90), "another independent evaluation never acquired capacity"
            return snapshot(stock_id, basis)
        finally:
            with lock:
                active.remove(id(db))
    monkeypatch.setattr(fixed_postclose, "evaluate", evaluate)
    started = monotonic()
    receipt = fixed.dispatch_day(factory=factory, basis=NOW.date(), now=NOW, directory=tmp_path,
        write_checkpoint=scheduler._write_taiwan_swing_checkpoint, scheduled=True)
    # Terminal members may already have continued the same JobRun for the monthly report.
    assert receipt["open"] == count and count <= receipt["dispatched"] <= 2 * count
    assert receipt["failures"] == []
    # Race a second caller against running and settled tasks. No duplicate JobRun or evaluation.
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda code: fixed.dispatch_one(factory, (NOW.date(), code), now=NOW, scheduled=True), codes))
    while True:
        with factory() as db:
            jobs_done = db.scalar(select(func.count()).select_from(JobRun).where(JobRun.status == "success"))
            if jobs_done == count:
                assert db.scalar(select(func.count()).select_from(Result).where(Result.status == "NO_SETUP")) == count
                assert db.scalar(select(func.count()).select_from(JobRun)) == count
                break
        assert monotonic()-started < 90, (jobs_done, count)
        sleep(0.02)
    assert calls == Counter(codes) and max(peak) > 1
    print(f"single-activation roster={count} seconds={monotonic()-started:.3f} max_parallel={max(peak)} sqlite_lock_errors={len(locks)}")
    with factory() as db:
        empty = fixed_roster.save_roster(db, fixed_roster.RosterUpdate(expected_revision=saved["revision"], stocks=()), now=NOW)
        assert empty["stocks"] == []

@pytest.mark.parametrize("symbols,scenario", [(IDS[:1], "clean"), (IDS[:2], "clean"), (IDS[:1], "queue"), (IDS[:1], "retry"), (IDS[:1], "rate")],
                         ids=["one-stock", "two-stocks", "waiting-general", "transport-retry", "rate-limit"])
def test_66_months_continue_same_job_and_wake_same_fixed_obligation(factory, tmp_path, monkeypatch, symbols, scenario, request):
    from time import monotonic, sleep
    from urllib.parse import parse_qs, urlparse
    from types import SimpleNamespace
    from sqlalchemy import text
    from app.db import session as database
    from app.db.models import JobRun, MarketDailyPrice
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs import tw_technical_input_readiness as readiness
    from app.market import backfill
    from test_taiwan_historical_input_repair import quality
    from app.market.trading_calendar import is_taiwan_trading_day

    days = {}
    basis = NOW.date()
    for i in range(66):
        year, month = divmod(basis.year*12+basis.month-1-i, 12)
        day = next(date(year, month+1, n) for n in range(1, 19) if is_taiwan_trading_day(date(year, month+1, n)))
        days[day.strftime("%Y%m")] = day
    first = min(days.values())
    with factory.begin() as db:
        from app.db.models import SourceRegistry
        from app.sources.defaults import TWSE_DAILY_TRADING_SOURCE_NAME
        db.execute(text("PRAGMA journal_mode=WAL"))
        db.add(SourceRegistry(source_name=TWSE_DAILY_TRADING_SOURCE_NAME, source_type="official",
            category="market", reliability_level="official"))
        fixed._ensure_day(db, basis, fixed_roster.Roster(stocks=tuple(fixed_roster.FixedStock(stock_id=s) for s in symbols)),
            observation.read_settings(db), NOW)
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    monkeypatch.setattr(database, "SessionLocal", factory)
    if scenario in {"retry", "rate"}:
        from apscheduler.schedulers.background import BackgroundScheduler
        timer = BackgroundScheduler(timezone="UTC")
        timer.start()
        jobs.attach_tpex_retry_scheduler(timer)
        def detach():
            jobs.detach_tpex_retry_scheduler(timer)
            timer.shutdown()
        request.addfinalizer(detach)
    monkeypatch.setattr(scheduler, "_taiwan_swing_source_versions", lambda day, ids, **kw: dict.fromkeys(ids, "stable"))
    monkeypatch.setattr(readiness, "mid_swing_history_requirement", lambda *a, **kw: {"from_date": first})
    def need(db, symbol):
        saved = set(db.scalars(select(MarketDailyPrice.trade_date).where(MarketDailyPrice.stock_id == symbol)))
        return sorted(str(day) for day in set(days.values())-saved)
    def read(db, **kw):
        missing = need(db, kw["stock_id"])
        return {**quality((), unknown=False), "coverage_status": "partial" if missing else "complete",
            "repair_scope": "fixed_postclose", "technical_decision_usable": not missing, "monthly_decision_usable": not missing,
            "analysis_bases": [{"period": period, "status": "ready"} for period in ("daily", "weekly", "monthly")],
            "weekly_decision_usable": not missing, "quantity_repair_dates": missing, "repair_from_date": first}
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", read)
    # The fixture supplies the missing method dates. Market eligibility, official HTTP
    # parser, raw receipt, canonical range writer, monthly claims and readback are real.
    errors, calls, serviced_general = [], [], []
    call_times = []
    event.listen(factory.kw["bind"], "handle_error", lambda ctx: errors.append(str(ctx.original_exception))
        if "locked" in str(ctx.original_exception).lower() else None)
    def http(url, **kw):
        day = days[parse_qs(urlparse(url).query)["date"][0][:6]]
        symbol = parse_qs(urlparse(url).query)["stockNo"][0]
        calls.append((symbol, day))
        call_times.append(monotonic())
        if scenario == "queue" and len(calls) == 1:
            # A real queued default Future arrives while the writer owns its first month.
            jobs.submit_job_task(lambda _id: serviced_general.append(len(calls)), 0)
        if scenario == "retry" and len(calls) == 1:
            raise TimeoutError("fixture TWSE monthly transport failed")
        if scenario == "rate" and len(calls) == 1:
            return SimpleNamespace(text="too many requests", status_code=429, ok=False,
                                   headers={"content-type": "text/plain", "Retry-After": "3"})
        return SimpleNamespace(text=json.dumps({"stat":"OK","title":symbol+" 各日成交資訊",
            "fields":["日期","成交股數","成交金額","開盤價","最高價","最低價","收盤價","漲跌價差","成交筆數"],
            "data":[[f"{day.year-1911}/{day.month:02}/{day.day:02}","100000","10000000","100","101","99","100","0","100"]]}),
            headers={"content-type":"application/json"}, status_code=200, ok=True)
    monkeypatch.setattr(backfill, "http_get", http)
    if scenario == "retry":
        monkeypatch.setattr(repair.settings, "scheduler_market_daily_repair_base_backoff_seconds", 1)
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: basis)
    monkeypatch.setattr(fixed_postclose, "evaluate", lambda db, stock_id, **kw: snapshot(stock_id, basis, blocked=bool(need(db, stock_id))))
    monkeypatch.setattr("app.jobs.taiwan_price_map_snapshot_scheduler.produce_taiwan_price_map_snapshots",
        lambda **kw: {"published":0})
    from time import process_time
    cpu = process_time()
    for symbol in symbols:
        assert fixed.dispatch_one(factory, (basis, symbol), now=NOW, scheduled=False)
    started = monotonic()
    while True:
        with factory() as db:
            rows = [db.get(Result, (basis, code)) for code in symbols]
            if all(r.status == "NO_SETUP" for r in rows):
                assert all(r.attempts == 2 for r in rows)
                assert len(set(calls)) == 66 * len(symbols)
                assert len(calls) == len(set(calls)) + int(scenario in {"retry", "rate"})
                if scenario == "rate":
                    assert call_times[1] - call_times[0] >= 3
                if scenario == "queue":
                    assert serviced_general == [1]
                history = db.scalars(select(JobRun).where(JobRun.job_type == repair.JOB_TYPE)).all()
                assert len(history) == len(symbols)
                for job in history:
                    receipt = json.loads(job.result_json)
                    assert receipt["status"] == "repaired" and not receipt["remaining"]["dates"]
                    assert len(receipt["attempts"]) == 66
                    if scenario == "retry":
                        retried = [a for a in receipt["attempts"].values() if a.get("first_failure")]
                        assert len(retried) == 1 and retried[0]["count"] == 2
                        assert "fixture TWSE monthly transport failed" in json.dumps(retried[0]["first_failure"])
                        assert retried[0]["first_failure"]["receipt"]["months"][0]["fetch_log_id"]
                assert len(db.scalars(select(JobRun).where(JobRun.job_type == fixed.JOB_TYPE)).all()) == len(symbols)
                print(f"history_jobs={[j.id for j in history]} calls={len(calls)} fixed_attempts={[r.attempts for r in rows]} "
                    f"seconds={monotonic()-started:.3f} cpu={process_time()-cpu:.3f} database_lock_errors={len(errors)} "
                    f"default_workers={jobs.settings.job_worker_max_concurrency}")
                break
            assert not any(json.loads(r.summary_json or "{}").get("repair_status") == "readback_failure" for r in rows), [
                j.result_json for j in db.scalars(select(JobRun).where(JobRun.job_type == repair.JOB_TYPE))]
            assert monotonic()-started < 150, [(j.id,j.status,j.error_message,json.loads(j.result_json or "{}").get("next_action")) for j in db.scalars(select(JobRun))]
        sleep(0.08)

def test_fixed_monthly_volume_and_annual_scope_requirements(factory, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from app.jobs import tw_technical_input_readiness as planner
    from app.market import tw_corporate_events as events
    from app.market.providers import tw_corporate_events as provider
    from app.market_data.contracts import InstrumentKey
    basis = NOW.date()
    monkeypatch.setattr("app.market.trading_calendar.has_taiwan_calendar_year", lambda year: True)
    requirement = planner.mid_swing_history_requirement(basis, include_monthly=True)
    assert requirement["required_monthly_bars"] and requirement["from_date"] < planner.mid_swing_history_requirement(basis)["from_date"]
    observed = {"repair_scope": "fixed_postclose", "venue": "TWSE", "quantity_repair_dates": ["2026-11-17"],
        "repair_from_date": date(2025,12,1), "coverage_status":"complete", "technical_decision_usable":True,
        "weekly_decision_usable":True, "monthly_decision_usable":False, "analysis_bases":[{
        "period": "monthly", "required_from":"2025-12-01", "required_to":"2026-11-20", "status":"partial",
        "missing_inputs": [
            *events._coverage_inputs({family: {"gaps": [{"from_date": "2025-12-01", "to_date": str(basis)}]}
                for family in ("ex_dividend", "par_change", "capital_reduction")}, venue="TWSE"),
            events._missing_input("event_adjustment_inputs", "ex_dividend", date(2026, 11, 19),
                                  date(2026, 11, 19), "corporate_event_refresh"),
            events._missing_input("previous_canonical_close", "ex_dividend", date(2026, 11, 17),
                                  date(2026, 11, 17), "daily_backfill")]}]}
    plan = planner.plan_taiwan_historical_input_repair(observed,to_date=basis)
    assert not plan["decision_usable"] and not plan["blocked"]
    assert "daily_backfill" in plan["dates"]["2026-11-17"]
    assert plan["dates"]["2026-11-19"] == ["corporate_event_refresh"]
    for day in ["2025-12-31","2026-11-20"]:
        assert set(plan["dates"][day]) == {"annual_ex_dividend","annual_par_change","annual_capital_reduction"}
    calls = []
    def http(url, **kw):
        calls.append(kw["target"])
        params=kw["params"]
        return SimpleNamespace(url=url,text=json.dumps({"stat":"OK","params":params,"data":[],
            "strDate":params["startDate"],"endDate":params["endDate"],
            "fields":["恢復買賣日期","股票代號","停止買賣前收盤價格","恢復買賣參考價"]}),raise_for_status=lambda:None)
    monkeypatch.setattr(provider,"get",http)
    path=tmp_path/"events.json"
    for expected in (1,0):
        receipt=events.refresh_taiwan_annual_basis_report(venue="TWSE",family="par_change",end=basis,
            timeout_seconds=8,cache_path=path)
        assert receipt["request_count"] == expected and receipt["status"] == "success"
    assert len(calls)==1
    for symbol in IDS:
        instrument=InstrumentKey(market="TW",venue="TWSE",symbol=symbol,instrument_type="stock")
        raw=events.read_taiwan_instrument_event_evidence(instrument=instrument,available_at=datetime.now(timezone.utc),path=path)
        covered,_=events._price_basis_window_coverage(raw,date(basis.year,1,1),basis)
        assert "par_change" in covered and "price_basis_change" not in covered


@pytest.mark.parametrize("enabled", [False, True])
def test_general_tick_completes_with_fixed_workers(general_harness, factory, monkeypatch, tmp_path, enabled):
    from app.db import session as database
    from app.jobs import service as jobs
    from sqlalchemy import func
    from time import monotonic, sleep, process_time
    harness = general_harness
    harness.symbols = [str(7000+i) for i in range(30)]
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(fixed_postclose, "evaluate", lambda db, stock_id, basis, **kw: snapshot(stock_id, basis))
    if enabled:
        def dispatch(**kw):
            return actual_dispatch_day(**{**kw, "factory":factory})
        monkeypatch.setattr(fixed, "dispatch_day", dispatch)
    start,cpu=monotonic(),process_time()
    harness.run()
    wall=monotonic()-start
    researched = sum(bool(item.get("research_evaluated")) for item in harness.read()["deferred"].values())
    assert researched > 0
    print(f"general overlap fixed={enabled} evaluated={researched} seconds={wall:.4f} cpu={process_time()-cpu:.3f}")
    if enabled:
        while True:
            with factory() as db:
                if db.scalar(select(func.count()).select_from(Result).where(Result.status=="NO_SETUP"))==len(IDS):
                    break
            assert monotonic()-start < 30
            sleep(0.02)

def test_old_completed_checkpoint_reopens_only_unfinished_families():
    state={"status":"completed","cursor":81,"deferred":{
        "2887":{"detail_outcome":"valid_no_setup","research_attempts":2,"repair":{"job_id":87},
            "observation_assessment":{"families":{"volume":{"status":"no_match"},"trend":{"status":"data_blocked","reasons":["GAP"]}}}},
        "2330":{"detail_outcome":"valid_no_setup","research_evaluated":True,
            "observation_assessment":{"families":{"volume":{"status":"no_match"}}}}}}
    scheduler._reopen_incomplete_screening(state)
    assert state["cursor"]==81 and state["status"]=="partial"
    blocked=state["deferred"]["2887"]
    assert blocked["detail_pending"] and blocked["repair"]=={"job_id":87} and blocked["research_attempts"]==2
    assert state["deferred"]["2330"]["detail_outcome"]=="valid_no_setup"
    scheduler._reopen_incomplete_screening(state)
    assert blocked["detail_outcome"]=="data_blocked"


def test_fixed_db_read_failure_keeps_old_evidence_then_retries(factory, monkeypatch):
    from sqlalchemy import text
    symbol=IDS[0]
    key=(NOW.date(), symbol)
    with factory.begin() as db:
        fixed._ensure_day(db, key[0], fixed_roster.Roster(), observation.read_settings(db),NOW)
    token=["original"]
    run=lambda: fixed.evaluate_obligation(factory=factory,key=key,clock=lambda:NOW,force=False,
        scheduled=True,source_versions=lambda day,ids:dict.fromkeys(ids,token[0]))
    monkeypatch.setattr(fixed,"_prepare",lambda **kw: {"history":{"status":"not_repairable"}})
    monkeypatch.setattr(fixed_postclose,"evaluate",lambda db, **kw:snapshot(symbol,key[0],blocked=True))
    assert run()["status"]=="DATA_BLOCKED"
    with factory() as db:
        prior=db.get(Result,key).result_json
    token[0]="correction"
    monkeypatch.setattr(fixed_postclose,"evaluate",lambda db,**kw:db.execute(text("SELECT * FROM missing_fixture_table")))
    assert run()["status"]=="DATA_BLOCKED"
    with factory() as db:
        row=db.get(Result,key)
        assert row.result_json==prior and "FIXED_RESEARCH_FAILED:OperationalError" in json.loads(row.summary_json)["reason_codes"]
    monkeypatch.setattr(fixed_postclose,"evaluate",lambda db, **kw:snapshot(symbol,key[0]))
    assert run()["status"]=="NO_SETUP"
    with factory() as db:
        assert db.get(Result,key).attempts==3


def test_fixed_retry_classifies_transport_and_exhaustive_report():
    from app.jobs import taiwan_historical_input_repair as repair
    plan={"repair_scope":"fixed_postclose","dates":{"2026-11-20":["annual_par_change"]}}
    claim={"count":8,"status":"error","retry_at":NOW.isoformat(),"receipt":{"status":"error","error_type":"TimeoutError"}}
    state={"attempts":{"2026-11:annual_par_change":{"date_attempts":{"2026-11-20":claim}}}}
    assert repair._next_step(plan,state,NOW-timedelta(seconds=1)) is None
    assert repair._next_step(plan,state,NOW)[1]=="annual_par_change"
    claim.update(status="attempted",receipt={"family":"par_change","status":"success"})
    assert repair._next_step(plan,state,NOW) is None and not repair._retry_times(plan,state)
    claim.update(count=1, receipt={"status":"partial","request_count":0,"reason":"OFFICIAL_SCOPE_INCOMPLETE"})
    assert repair._next_step(plan,state,NOW) is None
    due = NOW + timedelta(minutes=2)
    state["operation_retry_at"] = {"daily_backfill": due.isoformat()}
    plan["dates"] = {"2026-11-18": ["annual_par_change", "daily_backfill"], "2026-10-20": ["daily_backfill"]}
    assert repair._next_step(plan, state, NOW)[1] == "annual_par_change"
    plan["dates"]["2026-11-18"] = ["daily_backfill"]
    assert repair._next_step(plan, state, NOW) is None
    assert set(repair._retry_times(plan, state)) == {due.isoformat()}
    assert repair._next_step(plan, state, due)[1] == "daily_backfill"


@pytest.mark.parametrize("report_shape", ["full_report", "official_no_data"])
def test_fixed_historical_basis_reuses_whole_venue_year(tmp_path, monkeypatch, report_shape):
    from test_tw_event_owner_wp1 import _cash_response
    from types import SimpleNamespace
    from urllib.parse import urlencode
    from app.market import tw_corporate_events as events
    from app.market.providers import tw_corporate_events as provider
    calls = []
    path = tmp_path / "annual.json"
    raw = {"stat": "很抱歉，沒有符合條件的資料!"}
    # This receipt belongs to a different request window.
    monkeypatch.setattr(provider, "get", lambda url, **kw: SimpleNamespace(
                        url=url+"?startDate=20260104&endDate=20260104&response=json", text=json.dumps(raw),
                        json=lambda: raw, raise_for_status=lambda: None))
    def refresh(basis):
        return events.refresh_taiwan_annual_basis_report(venue="TWSE", family="ex_dividend", end=basis,
                                                        timeout_seconds=8, cache_path=path)
    failed = refresh(date(2025, 3, 10))
    assert failed["status"] == "error" and failed["failure_details"]
    def scoped_report(url, **options):
        calls.append(options["params"])
        if report_shape == "official_no_data":
            return SimpleNamespace(url=url+"?"+urlencode(options["params"]), status_code=200,
                                  text=json.dumps(raw), json=lambda: raw, raise_for_status=lambda: None)
        return _cash_response(date(2025, 1, 1), date(2025, 12, 31), [])
    monkeypatch.setattr(provider, "get", scoped_report)
    assert refresh(date(2025, 3, 10))["request_count"] == 1
    assert refresh(date(2025, 11, 20))["acquisition_reused"] is True
    assert calls == [{"startDate": "20250101", "endDate": "20251231", "response": "json"}]
    entry = json.loads(path.read_text("utf-8"))["providers"]["twse_ex_dividend_history"]
    assert entry["coverage_years"] == [2025] and entry["coverage_end"] == "2025-12-31"


def test_empty_fixed_canonical_reader_plans_all_periods(factory):
    from app.jobs import tw_technical_input_readiness as readiness
    with factory() as db:
        evidence = readiness.read_taiwan_historical_repair_input(db, stock_id=IDS[0],
            to_date=NOW.date(), repair_scope="fixed_postclose")
    plan = readiness.plan_taiwan_historical_input_repair(evidence, to_date=NOW.date())
    assert set(b["period"] for b in evidence["analysis_bases"]) == {"daily", "weekly", "monthly"}
    assert not plan["decision_usable"] and not readiness._ready(evidence)
    assert "daily_backfill" in {action for actions in plan["dates"].values() for action in actions}
    assert min(plan["dates"]) < str(NOW.date() - timedelta(days=365))
    print(f"canonical cold planner: {len(plan['dates'])} dates, "
          f"{len({d[:7] for d in plan['dates']})} distinct months, {len(plan['blocked'])} blockers")


def test_publication_during_evaluation_rearms_same_claim_without_tick(factory, monkeypatch):
    from time import monotonic, sleep
    from app.db import session as database
    from app.db.models import JobRun
    from app.jobs import service as jobs

    symbol, basis = IDS[0], NOW.date()
    with factory.begin() as db:
        fixed._ensure_day(db, basis, fixed_roster.Roster(stocks=(fixed_roster.FixedStock(stock_id=symbol),)),
                          observation.read_settings(db), NOW)
    token = ["original"]
    calls = []
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    monkeypatch.setattr(scheduler, "_taiwan_swing_source_versions", lambda day, ids, **kw: dict.fromkeys(ids, token[0]))

    def evaluate(db, **kw):
        calls.append(token[0])
        token[0] = "published"
        return snapshot(symbol, basis)

    monkeypatch.setattr(fixed_postclose, "evaluate", evaluate)
    assert fixed.dispatch_one(factory, (basis, symbol), now=NOW, scheduled=True)
    deadline = monotonic() + 30
    while monotonic() < deadline:
        with factory() as db:
            row = db.get(Result, (basis, symbol))
            job = db.scalars(select(JobRun)).one()
            if row.status == "NO_SETUP" and job.status == "success":
                assert row.attempts == 2 and calls == ["original", "published"]
                return
        sleep(0.02)
    pytest.fail("Updated evidence did not wake its original fixed research job")
