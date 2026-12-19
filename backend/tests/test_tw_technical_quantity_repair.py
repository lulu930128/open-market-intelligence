from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Barrier

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai.agentic_execution import execute_tool_plan
from app.ai.agentic_planning import plan_tw_stock_tools
from app.db.models import JobRun, SourceRegistry, StockMaster
from app.jobs import backfill_tasks, service
from app.market.tw_technical_service import TaiwanTechnicalService
from app.market import backfill
from app.utils.backfill_checkpoint import BackfillProgress, validate_period_state
from test_tw_technical_service import _series


@pytest.fixture
def isolated_owner(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'quantity.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        JobRun.__table__.create(connection)
        StockMaster.__table__.create(connection)
        SourceRegistry.__table__.create(connection)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add(StockMaster(stock_id="3105", stock_name="fixture", market="TPEX", instrument_type="stock"))
    submissions = []
    def missing_days(db, stock_id, start, end):
        return {"dates": [start + timedelta(days=i) for i in range((end-start).days+1)], "blocked": []}
    monkeypatch.setattr("app.market.backfill._missing_price_plan", missing_days)
    monkeypatch.setattr(service, "submit_job_task", lambda *args: submissions.append(args))
    yield sessions, submissions
    engine.dispose()


def dispatch(db, gap, *, allow=True, trust=True):
    budget = {"max_calls": 1, "max_total_seconds": 10, "max_external_fetches": 1}
    plan, _ = plan_tw_stock_tools(question="PVO", stock_id="3105", target={"id": "3105"},
        gaps={"daily_quantity_gap": gap}, budget=budget, can_call_llm=False,
        requested_capabilities=("technical.indicators",))
    runs, _ = execute_tool_plan(db=db, plan=plan, budget=budget, can_external_fetch=allow,
        tw_quantity_demand=("3105", gap) if trust else None)
    return runs


def test_method_scope_dispatch_uses_native_owner_and_coalesces(isolated_owner):
    sessions, submissions = isolated_owner
    series = _series()
    bars = list(series.bars)
    bars[2] = bars[2].model_copy(update={"volume": None, "volume_status": "missing"})
    series = series.model_copy(update={"bars": tuple(bars)})
    service_ = TaiwanTechnicalService()
    assert not service_.calculate(series, method_ids={"rsi", "volume_ma"}).availability.daily_quantity_gap
    gap = service_.calculate(series, method_ids={"pvo"}).input_quality["availability"]["daily_quantity_gap"]
    with sessions() as db:
        assert not dispatch(db, None)
        assert dispatch(db, gap, allow=False)[0]["status"] == "blocked"
        assert dispatch(db, gap, trust=False)[0]["status"] == "blocked"
        assert db.query(JobRun).count() == 0
    ready = Barrier(2)
    def ask():
        with sessions() as db:
            ready.wait()
            return dispatch(db, gap)[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = list(pool.map(lambda _: ask(), range(2)))
    assert len(submissions) == 1
    task, job_id, stock, start, end, source, sleep, skip, missing = submissions[0]
    assert task is backfill_tasks.run_tpex_daily_price_job
    assert stock == "3105" and start == date.fromisoformat(gap["from_date"]) and end == date.fromisoformat(gap["to_date"])
    assert (source, skip, missing) == (None, False, True)
    assert {run["job"]["job_id"] for run in runs} == {job_id}
    assert {run["job"]["deduplicated"] for run in runs} == {True, False}
    assert all(run["result_summary"]["unadmitted_from"] is None for run in runs)
    assert all(run["result_summary"]["external_call_count"] == 0 and run["evidence_status"] == "pending" for run in runs)
    assert all(run["request_status"] == "background_in_progress" for run in runs)


def test_partial_overlap_reuses_paused_owner_and_dispatches_only_residual(isolated_owner):
    sessions, submissions = isolated_owner
    with sessions() as db:
        mid = dispatch(db, {"from_date": "2024-05-02", "to_date": "2024-05-14"})[0]["job"]
        db.get(JobRun, mid["job_id"]).status = "paused"
        db.commit()
        gap = {"from_date": "2024-05-01", "to_date": "2024-05-15"}
        jobs = dispatch(db, gap)[0]["result_summary"]["jobs"]
        assert [(job["from_date"], job["to_date"]) for job in jobs] == [
            ("2024-05-01", "2024-05-01"), ("2024-05-02", "2024-05-14"), ("2024-05-15", "2024-05-15")]
        assert jobs[1]["deduplicated"] and jobs[1]["status"] == "paused"
        assert all(job["deduplicated"] for job in dispatch(db, gap)[0]["result_summary"]["jobs"])
        assert len(submissions) == 3


def test_qualified_month_tail_after_active_range_does_not_enqueue(isolated_owner, monkeypatch):
    sessions, submissions = isolated_owner
    with sessions() as db:
        existing = dispatch(db, {"from_date": "2023-01-03", "to_date": "2025-04-07"})[0]["job"]
        checked = []
        def qualified_tail(reader, stock_id, start, end):
            checked.append((start, end))
            assert not reader.in_transaction()
            return {"dates": [], "blocked": []}
        monkeypatch.setattr(backfill, "_missing_price_plan", qualified_tail)
        target = {"from_date": "2023-01-03", "to_date": "2025-04-30"}
        for _ in range(2):
            summary = dispatch(db, target)[0]["result_summary"]
            assert [job["job_id"] for job in summary["jobs"]] == [existing["job_id"]]
            assert summary["unadmitted_from"] is None
        assert checked == [(date(2025, 4, 8), date(2025, 4, 30))] * 2
        assert len(submissions) == 1


def test_qualified_period_components_do_not_enqueue_and_partial_is_pollable(isolated_owner, monkeypatch):
    sessions, submissions = isolated_owner
    with sessions() as db:
        gap = {"from_date": "2024-05-01", "to_date": "2024-05-31"}
        run = dispatch(db, gap)[0]
        job = db.get(JobRun, run["job"]["job_id"])
        job.status = "success"
        job.result_json = '{"status":"partial_success","remaining_dates":["2024-05-14"]}'
        db.commit()
        assert service.serialize_job(job)["public_status"] == "partial"
        from app.ai.refresh_status import read_refresh_status
        poll = read_refresh_status(db=db, job_id=job.id)
        assert poll["status"] == "partial" and poll["result_summary"]["remaining_date_count"] == 1
        assert poll["result_summary"]["remaining_date_count_basis"] == "original_job_receipt"
        assert poll["result_summary"]["remaining_date_count_as_of"] == (poll["finished_at"] or poll["updated_at"])
        assert poll["resume"] is None and poll["resume_requirements"]["reason_code"] == "ORIGINAL_REQUEST_CONTEXT_REQUIRED"
        assert poll["date_range"] == {"from": "2024-05-01", "to": "2024-05-31"}
        monkeypatch.setattr(backfill, "_missing_price_plan", lambda *args: {"dates": [], "blocked": []})
        reread = dispatch(db, gap)[0]
        assert reread["evidence_status"] == "rebuild_required"
        assert len(submissions) == 1


def test_tpex_retry_waits_and_preserves_the_same_period_ledger(monkeypatch, isolated_owner):
    from unittest.mock import Mock
    from app.jobs.cooperative import JobPaused, JobStopToken, current_job_stop, period_checkpoint_arguments
    from app.jobs.resumption import period_binding
    from threading import Event

    target = date(2024, 5, 7)
    prior = {"repair_dates": [str(target)], "status": "error", "retry_at": 2000000000.0}
    row = {"month": "2024-05", "remaining_dates": [str(target)], "daily_receipts": [prior],
           "status": "error", "parsed_count": 3, "inserted_count": 3, "skipped_count": 0,
           "external_call_count": 4, "blocked": [], "raw_result_ids": [8, 9, 10]}
    identity = ("app.jobs.backfill_tasks", "run_tpex_daily_price_job")
    args = ("3105", target, target, None, 0.8, False, True)
    tok = current_job_stop.set(JobStopToken(Event(), task_identity=identity, task_args=args, job_id=71))
    sessions, _ = isolated_owner
    try:
        with sessions() as db:
            params = period_checkpoint_arguments(db, "tpex_price_month", yield_after_period=True)
            ledger = BackfillProgress(owner="tpex_price_month", identity=["3105"], items=["2024-05-01"],
                counters=("total_parsed_count", "total_inserted_count", "total_skipped_count",
                          "skipped_existing_month_count", "fetched_month_count"), **params)
            ledger.results.append(row)
            ledger.totals.update(total_parsed_count=3, total_inserted_count=3, fetched_month_count=1)
            ledger.advance(notify=False)
            owner = Mock(return_value={"months": [{"daily_receipts": [{"repair_dates": [str(target)], "status": "success"}],
                "remaining_dates": [], "blocked": [], "raw_result_ids": [11],
                "inserted_count": 1, "parsed_count": 1, "external_call_count": 1}]})
            monkeypatch.setattr(backfill, "backfill_tpex_trading_stock", owner)
            monkeypatch.setattr(backfill, "utc_now", lambda: datetime.fromtimestamp(1999999999, timezone.utc))
            with pytest.raises(JobPaused) as paused:
                backfill._resume_tpex_transport_dates(db, "3105", ledger, timeout_seconds=120)
            owner.assert_not_called()
            assert paused.value.reason == "tpex_daily_provider_retry"
            assert paused.value.checkpoint["binding"] == period_binding(identity, args)
            monkeypatch.setattr(backfill, "utc_now", lambda: datetime.fromtimestamp(2000000000, timezone.utc))
            backfill._resume_tpex_transport_dates(db, "3105", ledger, timeout_seconds=120)
            assert owner.call_args.kwargs["repair_dates"] == (target,)
            assert row["daily_receipts"][0] is prior and row["raw_result_ids"] == [8, 9, 10, 11]
            assert row["canonical_qualified"] and ledger.totals["total_inserted_count"] == 4
            validate_period_state(ledger.state)
            backfill._resume_tpex_transport_dates(db, "3105", ledger, timeout_seconds=120)
            owner.assert_called_once()
    finally:
        current_job_stop.reset(tok)


def test_partial_admission_keeps_confirmed_id_after_writer_error(isolated_owner, monkeypatch):
    from sqlalchemy.exc import OperationalError
    import sqlite3
    sessions, _ = isolated_owner
    with sessions() as db:
        existing = dispatch(db, {"from_date": "2024-05-01", "to_date": "2024-05-10"})[0]["job"]
        def unavailable(*args, **kwargs):
            raise OperationalError("fixture", {}, sqlite3.OperationalError("database is locked"))
        monkeypatch.setattr(service, "enqueue_job", unavailable)
        run = dispatch(db, {"from_date": "2024-05-01", "to_date": "2024-05-20"})[0]
        summary = run["result_summary"]
        assert summary["unconfirmed"]["status"] == "admission_unconfirmed"
        assert summary["unadmitted_from"] == "2024-05-11"
        assert [job["job_id"] for job in summary["jobs"]] == [existing["job_id"]]
        assert run["duration_ms"] > 0


def test_compact_quantity_jobs_preserves_every_pollable_id_and_range():
    from app.ai.decision_envelope_v4 import _compact_fill_jobs
    jobs = [{"job_id": i, "from_date": f"2024-05-0{i}", "to_date": "2024-05-31"} for i in range(1, 7)]
    assert _compact_fill_jobs({"jobs": jobs}, limit=4) == jobs


def test_tpex_due_wakeup_needs_no_other_worker(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.jobs.resumption import describe
    from threading import Event
    from time import time
    fired = Event()
    scheduler = BackgroundScheduler()
    monkeypatch.setattr(service, "_resume_ready_tasks", fired.set)
    day = date(2024, 5, 7)
    args = ("3105", day, day, None, 0.8, False, True)
    retry = describe(backfill_tasks.run_tpex_daily_price_job, args, "default")
    retry["checkpoint"] = {
        "owner": "tpex_price_month",
        "state": {"results": [{"provider_retry_at": time() + .15}]},
    }
    monkeypatch.setattr(service, "_paused_tasks", {123: retry})
    scheduler.start(paused=True)
    try:
        service.attach_tpex_retry_scheduler(scheduler)
        assert [job.id for job in scheduler.get_jobs()] == ["tpex_daily_retry_123"]
        scheduler.resume()
        assert fired.wait(3)
        assert not scheduler.get_jobs()
    finally:
        service.detach_tpex_retry_scheduler(scheduler)
        scheduler.shutdown()


@pytest.mark.parametrize(("symbol", "venue"), [("2330", "TWSE"), ("3105", "TPEX")])
def test_native_quantity_job_http_status_validates_both_venues(isolated_owner, symbol, venue):
    from fastapi import FastAPI
    import asyncio
    import json
    from app.routers import ai

    sessions, _ = isolated_owner
    job_type = f"market.{venue.lower()}_daily_price_backfill"
    request = dict(stock_id=symbol, start_date="2024-05-01", end_date="2024-05-31",
                   missing_only=True, skip_existing_months=False)
    with sessions() as db:
        if symbol == "2330":
            db.add(StockMaster(stock_id=symbol, stock_name="fixture", market=venue, instrument_type="stock"))
            db.commit()
        allowed = service.create_job(db, job_type=job_type, target=symbol, request=request).id
        hidden = service.create_job(db, job_type=job_type, target=symbol,
                                    request={**request, "missing_only": False}).id

    def database():
        with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(ai.router, prefix="/api/ai")
    app.dependency_overrides[ai.get_db] = database
    async def read(job_id):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        await app({"type": "http", "http_version": "1.1", "method": "GET",
                   "scheme": "http", "path": f"/api/ai/refresh-status/{job_id}",
                   "query_string": b"", "headers": []}, receive, send)
        status = next(item["status"] for item in messages if item["type"] == "http.response.start")
        body = b"".join(item["body"] for item in messages if item["type"] == "http.response.body")
        return status, json.loads(body)

    status, value = asyncio.run(read(allowed))
    assert status == 200 and value["job_type"] == job_type and value["job_id"] == allowed
    assert value["date_range"] == {"from": "2024-05-01", "to": "2024-05-31"}
    assert asyncio.run(read(hidden))[0] == 404
