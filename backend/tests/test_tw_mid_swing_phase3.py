"""Phase 3 regressions over the existing scheduler/owner seams; no live IO."""
from datetime import datetime, date, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.db.models import JobRun
from app.jobs import taiwan_historical_input_repair as repair, scheduler
from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots as ORIGINAL_PRODUCE
from app.market import tw_swing_prefilter as prefilter
from app.market.tw_swing_screening import SwingReason
from app.market.stock_price_map_schemas import METHODOLOGY_VERSION
from test_taiwan_mid_swing_scheduler import harness, valid_result
from test_tw_price_map_screening import sessions, NOW

ORIGINAL_CHEAP = prefilter.build_tw_swing_discovery_snapshot
ORIGINAL_PREPARE = repair.prepare_taiwan_mid_swing_history


def make_job(db, symbol, *, status="success", domain="partial", action="NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB", retry=None):
    plan = {"dates": {"2026-08-20": ["daily_backfill"]}, "blocked": []}
    state = {"status": domain, "remaining": plan, "next_action": action, "attempts": {}}
    if retry:
        state["attempts"] = {"2026-08:daily_backfill": {"dates": ["2026-08-20"], "count": 1,
            "status": "attempted", "retry_at": retry.isoformat(), "receipt": {"status": "unresolved"}}}
    if domain == "repaired" or action == "REVIEW_CANONICAL_BLOCKERS":
        plan["dates"] = {}
    job = JobRun(job_type=repair.JOB_TYPE, target=symbol + ":daily:fixture", status=status,
        request_json=json.dumps({"stock_id": symbol, "basis": "2026-09-11", "repair_scope": "mid_swing", "dates": plan["dates"]}),
        result_json=json.dumps(state))
    db.add(job)
    db.commit()
    return job


def install_unprepared_cheap(harness, monkeypatch, *, gap=False):
    phase = {"gap": gap}

    def cheap(db, *, request, **kwargs):
        rows = []
        for symbol in request.stock_ids:
            published = any(call["stock_ids"] == (symbol,) for call in harness.publications)
            reasons = () if published else (SwingReason.DAILY_HISTORY_GAP,) if phase["gap"] else (
                SwingReason.SNAPSHOT_REVISION_STALE, SwingReason.SNAPSHOT_NOT_USABLE,
                SwingReason.CORPORATE_ACTION_UNKNOWN)
            rows.append(SimpleNamespace(stock_id=symbol, market="TWSE", daily_usable=not phase["gap"],
                status="eligible" if published else "limited", reason_codes=reasons))
        return SimpleNamespace(checkpoint=SimpleNamespace(rows=rows, model_dump=lambda **kw: {}),
            top_stock_ids=tuple(row.stock_id for row in rows if row.status == "eligible"))

    monkeypatch.setattr(prefilter, "build_tw_swing_discovery_snapshot", cheap)
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    return phase


def test_stale_without_gap_reaches_original_producer_before_detail(harness, monkeypatch):
    install_unprepared_cheap(harness, monkeypatch)
    result = harness.run()
    assert harness.publications, "stale snapshots must not exclude their own preparation"
    assert harness.discover.call_count == 1
    assert result["progress"]["valid_completed"] == 1
    assert result["progress"]["valid_no_setup"] == 1


def test_same_stock_gap_then_stale_without_gap_automatically_resumes(harness, monkeypatch):
    phase = install_unprepared_cheap(harness, monkeypatch, gap=True)
    harness.repair.return_value = {"status": "continued", "pending": True, "job_id": 17}
    harness.run()
    assert harness.read()["deferred"]["2330"]["repair"]["job_id"] == 17
    assert not harness.publications and not harness.discover.called
    # Canonical repair completed. The new cheap row is STILL limited/stale,
    # and can become eligible only after the scheduler calls the producer.
    phase["gap"] = False
    harness.repair.return_value = {"status": "ready", "pending": False}
    harness.now += timedelta(minutes=5)
    result = harness.run()
    assert harness.publications and harness.discover.call_count == 1
    assert result["progress"]["unique_detail_attempted"] == 1
    assert result["progress"]["valid_completed"] == 1


def test_due_owner_rotates_past_active_cooldown_and_blocked(sessions):
    with sessions() as db:
        for symbol in ("1309", "1310"):
            make_job(db, symbol)
        make_job(db, "1311", retry=NOW + timedelta(hours=6), action="WAIT_RETRY")
        make_job(db, "1312", action="REVIEW_CANONICAL_BLOCKERS")
        make_job(db, "1313", status="running")
        ids = [str(value) for value in range(1309, 1314)]
        first = repair.read_due_mid_swing_history_repairs(db, stock_ids=ids, now=NOW)
        second = repair.read_due_mid_swing_history_repairs(db, stock_ids=ids, now=NOW, after_stock="1309")
        assert first["stock_ids"] == ["1309", "1310"] and second["stock_ids"] == ["1310", "1309"]
        assert db.query(JobRun).count() == 5


def test_cooldown_page_advances_to_due_fifty_first_job(harness, sessions, monkeypatch):
    harness.symbols = [str(value) for value in range(1309, 1360)]
    with sessions() as db:
        for symbol in harness.symbols[:50]:
            make_job(db, symbol, retry=harness.now + timedelta(hours=6), action="WAIT_RETRY")
        make_job(db, harness.symbols[50])
    # Establish the same existing checkpoint owner, without a scheduler run or
    # snapshot warmup; this represents its crash/restart continuation ledger.
    harness.symbols = ["1309"]
    harness.repair.return_value = {"status": "active", "pending": True}
    harness.run()
    state = harness.read()
    harness.symbols = [str(value) for value in range(1309, 1360)]
    state["universe_stock_ids"] = harness.symbols
    state["cursor"] = len(harness.symbols)
    for symbol in harness.symbols:
        state["deferred"][symbol] = {"reason": "MID_SWING_HISTORY_REPAIR_PENDING", "research_attempts": 0,
            "operation_pending": True, "next_check_at": (harness.now + timedelta(hours=6)).isoformat()}
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(scheduler, "SessionLocal", sessions)
    harness.repair.reset_mock()
    harness.now += timedelta(minutes=5)
    harness.run()
    assert not harness.repair.called
    assert harness.read()["last_repair_probe"]["examined"] == 50
    assert harness.read()["repair_cursor_stock"] == harness.symbols[49]
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.repair.call_args.kwargs["stock_id"] == harness.symbols[50]


@pytest.mark.parametrize("job_status,domain,receipt,expected", [
    ("error", "partial", {"status": "error", "error_type": "TimeoutError"}, 1),
    ("success", "partial", {"status": "unresolved"}, 0),
    ("success", "repaired", {"status": "error", "error_type": "TimeoutError"}, 0),
])
def test_raw_job_error_is_failed_but_partial_and_historical_are_not(sessions, job_status, domain, receipt, expected):
    with sessions() as db:
        job = make_job(db, "1309", status=job_status, domain=domain)
        value = json.loads(job.result_json)
        value["attempts"] = {"2026-08:daily_backfill": {"dates": ["2026-08-20"], "count": 1,
            "status": "attempted", "retry_at": (NOW - timedelta(hours=1)).isoformat(), "receipt": receipt}}
        job.result_json = json.dumps(value)
        latest = repair.summarize_historical_input_job(job, now=NOW)
        checkpoint = {"strategy_profile": "mid_swing", "universe_stock_ids": ["1309"], "cursor": 1,
            "checked_symbols": [], "deferred": {"1309": {"reason": "QUALITY_BLOCKED", "research_attempts": 0,
                "repair": {"latest_job": latest}}}}
        scheduler._project_taiwan_swing_progress(checkpoint, NOW)
        assert checkpoint["progress"]["repair_failed"] == expected
        assert checkpoint["progress"]["valid_completed"] == 0


def test_scheduler_reserves_existing_due_work_and_new_ready_neighbours(harness, monkeypatch):
    harness.symbols = [str(value) for value in range(1309, 1317)]
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 4)
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_external_calls", 2)
    backlog = ["1310", "1311"]
    visits = []

    def obligations(db, *, after_stock, **kwargs):
        return {"stock_ids": [symbol for symbol in backlog if symbol > after_stock] + [symbol for symbol in backlog if symbol <= after_stock],
                "examined": 2, "after_stock": backlog[-1]}

    monkeypatch.setattr(repair, "read_due_mid_swing_history_repairs", obligations)

    def prepare(db, *, stock_id, budget, **kwargs):
        visits.append((stock_id, budget["remaining_calls"]))
        if stock_id in backlog:
            if budget["remaining_calls"]:
                budget["remaining_calls"] -= 1
            return {"status": "continued", "pending": True, "job_id": int(stock_id)}
        if stock_id == "1312":
            return {"status": "cooldown_or_exhausted", "pending": True, "next_retry_at": (harness.now + timedelta(hours=6)).isoformat()}
        if stock_id == "1313":
            return {"status": "not_repairable", "pending": False,
                "blocked": [{"reasons": ["ALTERNATE_OFFICIAL_PRICE_REQUIRED"]}],
                "blocked_reason_counts": {"ALTERNATE_OFFICIAL_PRICE_REQUIRED": 1}}
        return {"status": "ready", "pending": False}

    harness.repair.side_effect = prepare
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    for priority in ("1310", "1311"):
        visits.clear()
        harness.now += timedelta(minutes=5)
        harness.run()
        assert visits[0] == (priority, 2)
    state = harness.read()
    assert state["progress"]["valid_completed"] >= 3
    assert state["cursor"] == len(harness.symbols)
    assert state["deferred"]["1312"]["research_attempts"] == 0
    assert state["deferred"]["1313"]["reason"] == "MID_SWING_HISTORY_BLOCKED"
    assert state["deferred"]["1313"]["research_attempts"] == 0


def test_unresolved_event_does_not_cool_unattempted_daily_operation(sessions):
    with sessions() as db:
        job = make_job(db, "1309")
        state = json.loads(job.result_json)
        plan = {"dates": {"2026-08-20": ["instrument_event_refresh", "daily_backfill"]}}
        state["attempts"] = {"2026-08:instrument_event_refresh": {"dates": ["2026-08-20"], "count": 1,
            "status": "attempted", "retry_at": (NOW + timedelta(hours=6)).isoformat(),
            "receipt": {"status": "unresolved", "reason": "OFFICIAL_INSTRUMENT_HISTORY_NOT_IN_RESPONSE"}}}
        assert repair._next_step(plan, state, NOW)[1] == "daily_backfill"


@pytest.mark.parametrize("status,domain,action,retry,expected", [
    ("running", "partial", "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB", False, "active"),
    ("success", "partial", "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB", False, "due"),
    ("success", "partial", "WAIT_RETRY", True, "cooldown"),
    ("success", "partial", "REVIEW_CANONICAL_BLOCKERS", False, "blocked"),
    ("success", "repaired", "WAIT_ORIGINAL_PRICE_MAP_PRODUCER", False, "repaired"),
])
def test_job_summary_separates_lifecycle_domain_and_operation(sessions, status, domain, action, retry, expected):
    with sessions() as db:
        job = make_job(db, "1309", status=status, domain=domain, action=action,
                       retry=NOW + timedelta(hours=6) if retry else None)
        result = repair.summarize_historical_input_job(job, now=NOW)
        assert result["continuation_status"] == expected
        assert not result["current_operation_error"]
        assert result["observed_at"] == NOW.isoformat()
        assert "dates" not in result and len(result["recent_operations"]) <= 3
        json.dumps(result, allow_nan=False)


def test_repaired_job_historical_errors_do_not_count_as_current_failure(sessions):
    with sessions() as db:
        job = make_job(db, "1309", domain="repaired", action="WAIT_ORIGINAL_PRICE_MAP_PRODUCER")
        state = json.loads(job.result_json)
        state["attempts"] = {"2026-08:instrument_event_refresh": {"status": "error", "count": 1,
            "dates": ["2026-08-20"], "receipt": {"status": "unresolved", "error_type": "TimeoutError"}}}
        job.result_json = json.dumps(state)
        summary = repair.summarize_historical_input_job(job, now=NOW)
        assert summary["historical_operation_error"] and not summary["current_operation_error"]
        checkpoint = {"strategy_profile": "mid_swing", "universe_stock_ids": ["1309"], "cursor": 1,
            "checked_symbols": ["1309"], "deferred": {"1309": {"reason": "NO_SETUP", "research_attempts": 1,
                "detail_outcome": "valid_no_setup", "research_evaluated": True, "repair": {"latest_job": summary}}}}
        scheduler._project_taiwan_swing_progress(checkpoint, NOW)
        assert checkpoint["progress"]["repair_failed"] == 0
        assert checkpoint["progress"]["repair_historical_error"] == 1
        assert checkpoint["progress"]["valid_completed"] == 1


@pytest.mark.parametrize("reason", [SwingReason.SOURCE_TIME_UNKNOWN, SwingReason.SOURCE_AFTER_CUTOFF,
                                  SwingReason.SHORT_PRICE_CAP])
def test_snapshot_merged_limits_do_not_add_daily_or_direction_gates(reason):
    row = SimpleNamespace(status="limited", daily_usable=True,
        reason_codes=(reason, SwingReason.SNAPSHOT_REVISION_STALE, SwingReason.CORPORATE_ACTION_UNKNOWN))
    assert prefilter.swing_preparation_candidate(row)
    row.status = "excluded"
    assert not prefilter.swing_preparation_candidate(row)


@pytest.mark.parametrize("blocked_stage", ["history", "input"])
def test_blocked_new_source_is_consumed_once_then_waits(harness, monkeypatch, blocked_stage):
    def cheap(db, *, request, **kwargs):
        row = SimpleNamespace(stock_id="2330", market="TWSE", daily_usable=blocked_stage != "history", status="limited",
            reason_codes=(SwingReason.DAILY_HISTORY_GAP,) if blocked_stage == "history" else (
                SwingReason.SNAPSHOT_REVISION_STALE, SwingReason.CORPORATE_ACTION_UNKNOWN))
        return SimpleNamespace(checkpoint=SimpleNamespace(rows=[row], model_dump=lambda **kw: {}), top_stock_ids=())
    monkeypatch.setattr(prefilter, "build_tw_swing_discovery_snapshot", cheap)
    if blocked_stage == "history":
        harness.repair.return_value = {"status": "not_repairable", "pending": False,
            "blocked": [{"reasons": ["ALTERNATE_OFFICIAL_PRICE_REQUIRED"]}],
            "blocked_reason_counts": {"ALTERNATE_OFFICIAL_PRICE_REQUIRED": 1}}
    harness.run()
    harness.versions = "v2"
    harness.now += timedelta(minutes=5)
    harness.run()
    row = harness.read()["deferred"]["2330"]
    assert not row["source_change_pending"] and row["input_revision"] == "v2"
    assert row["research_attempts"] == 0 and not row["detail_pending"]
    calls = (harness.repair.call_count, len(harness.publications))
    harness.now += timedelta(minutes=5)
    harness.run()
    assert (harness.repair.call_count, len(harness.publications)) == calls


def test_evaluated_eligible_new_version_deadline_tail_is_not_consumed(harness, monkeypatch):
    from app.jobs import taiwan_price_map_snapshot_scheduler as producer
    harness.symbols = ["1309", "1310", "1311"]
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    assert harness.discover.call_count == 3
    timer = {"value": 0, "exhaust": True}
    monkeypatch.setattr("time.monotonic", lambda: timer["value"])
    publish = producer.produce_taiwan_price_map_snapshots
    def deadline(**kwargs):
        result = publish(**kwargs)
        if timer["exhaust"]:
            timer["value"] = 61
        return result
    monkeypatch.setattr(producer, "produce_taiwan_price_map_snapshots", deadline)
    harness.versions = "v2"
    harness.now += timedelta(minutes=5)
    harness.run()
    tail = harness.read()["deferred"]["1311"]
    assert tail["research_evaluated"] and tail["source_change_pending"]
    assert tail["input_revision"] == "v1" and harness.discover.call_count == 3
    timer["exhaust"] = False
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 6
    assert all(not item["source_change_pending"] and item["input_revision"] == "v2"
               for item in harness.read()["deferred"].values())


def test_optional_monthly_uses_only_after_required_detail_and_reuses_checkpoint(harness, monkeypatch):
    from app.jobs import taiwan_price_map_snapshot_scheduler as producer
    order = []
    harness.symbols = ["1309", "1310"]

    def publish(**kwargs):
        order.append(("producer", kwargs["stock_ids"][0], kwargs["timeframes"]))
        assert kwargs["allow_historical_repair"] is False
        return {"pending_timeframes": [], "published": len(kwargs["timeframes"]), "publication_status_counts": {
            "partial" if kwargs["timeframes"] == ("monthly",) else "ready": len(kwargs["timeframes"])}}

    def discover(db, request):
        order.append(("detail", request.stock_ids[0]))
        return valid_result(request.stock_ids[0], no_setup=True)

    monkeypatch.setattr(producer, "produce_taiwan_price_map_snapshots", publish)
    harness.discover.side_effect = discover
    result = harness.run()
    assert result["progress"]["valid_completed"] == 2
    assert [entry[0] for entry in order] == ["producer", "detail", "producer", "detail", "producer", "producer"]
    assert all(entry[2] == ("monthly",) for entry in order[-2:])
    assert all(row["optional_monthly"]["status"] == "published" for row in harness.read()["deferred"].values())
    count = len(order)
    harness.now += timedelta(minutes=5)
    harness.run()
    assert len(order) == count


def test_optional_monthly_resume_does_not_directly_call_detail(harness, monkeypatch):
    from app.jobs import taiwan_price_map_snapshot_scheduler as producer
    timer = {"value": 0}
    # Fixed source token isolates the monthly continuation itself. A real new
    # monthly publication may trigger the existing <=2/day source recheck.
    monkeypatch.setattr(scheduler, "_taiwan_swing_source_versions", lambda *a, **kw: {"2330": "v1"})
    monkeypatch.setattr("time.monotonic", lambda: timer["value"])
    frames = []
    monkeypatch.setattr(producer, "produce_taiwan_price_map_snapshots", lambda **kw: frames.append(kw["timeframes"]) or {"pending_timeframes": []})
    def discover(db, request):
        timer["value"] = 61
        return valid_result("2330", no_setup=True)
    harness.discover.side_effect = discover
    harness.run()
    assert frames == [("daily", "weekly")]
    assert harness.read()["deferred"]["2330"]["optional_monthly"]["status"] == "budget_deferred"
    harness.now += timedelta(minutes=5)
    harness.run()
    assert frames[-1] == ("monthly",) and harness.discover.call_count == 1


def test_true_activity_without_price_stays_blocked_without_enqueue(sessions, monkeypatch):
    from app.jobs import tw_technical_input_readiness as readiness, service as jobs
    from test_taiwan_historical_input_repair import quality
    value = quality(["2026-08-20"])
    value["repair_scope"] = "mid_swing"
    value["day_states"][0].update(state="TRADE_ACTIVITY_WITHOUT_PRICE", blockers=["ALTERNATE_OFFICIAL_PRICE_REQUIRED"])
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", lambda *a, **kw: value)
    submit = Mock(side_effect=AssertionError("unavailable official price cannot enqueue a fictitious action"))
    monkeypatch.setattr(jobs, "submit_job_task", submit)
    with sessions() as db:
        result = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=date(2026, 9, 11),
            input_revision=0, now=NOW, repair_scope="mid_swing")
        assert result["status"] == "not_repairable" and result["next_action"] == "REVIEW_CANONICAL_BLOCKERS"
        assert result["blocked_reason_counts"] == {"ALTERNATE_OFFICIAL_PRICE_REQUIRED": 1}
        assert db.query(JobRun).count() == 0 and not submit.called


def test_same_stock_real_job_raw_canonical_snapshot_to_discovery(harness, sessions, monkeypatch):
    """One stock through real owners; only transport/build/research inputs injected.

    The simulated executor drains between ticks, as an asynchronous JobService
    worker would. No admission, snapshot warmup or discovery is called by test.
    Numerical Price Map/F01 strategy tests remain in their existing modules.
    """
    import socket
    from urllib.parse import parse_qs, urlparse
    from app.db.models import MarketDailyPrice, RawFetchResult, SourceRegistry, StockMaster, TaiwanPriceMapSnapshot
    from app.jobs import service as jobs, tw_technical_input_readiness as readiness
    from app.jobs import taiwan_price_map_snapshot_scheduler as producer
    from app.market import backfill, tw_corporate_events
    from app.market.trading_calendar import is_taiwan_trading_day, TAIWAN_TZ
    from app.research import stock_nomination as nomination
    from app.sources.defaults import TWSE_DAILY_TRADING_SOURCE_NAME
    from test_taiwan_mid_swing_scheduler import ORIGINAL_DISCOVER
    from test_taiwan_historical_input_repair import step
    from test_tw_price_map_screening import payload

    harness.now = datetime(2026, 11, 10, 18, tzinfo=TAIWAN_TZ)
    class ReceiptClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return harness.now.astimezone(tz) if tz else harness.now.replace(tzinfo=None)
    # The fixture's simulated cutoff must also own Raw receipt/read clocks.
    # Otherwise running after 18:00 correctly hides new Raw from as-of reads.
    monkeypatch.setattr(backfill, "datetime", ReceiptClock)
    monkeypatch.setattr(readiness, "datetime", ReceiptClock)
    basis, missing = harness.now.date(), date(2026, 11, 5)
    days = []
    cursor = basis
    while len(days) < 350:
        if is_taiwan_trading_day(cursor):
            days.append(cursor)
        cursor -= timedelta(days=1)
    with sessions() as db:
        source = SourceRegistry(source_name=TWSE_DAILY_TRADING_SOURCE_NAME, source_type="official", category="market", reliability_level="official")
        db.add(source); db.flush()
        raw = RawFetchResult(source_id=source.id, fetched_at=(harness.now - timedelta(hours=2)).astimezone(timezone.utc),
            url="https://www.twse.com.tw/exchangeReport/STOCK_DAY", status_code=200,
            content_hash="phase3-original", parser_version="twse_stock_day_v1", raw_text="{}")
        db.add(raw); db.flush()
        db.add(StockMaster(stock_id="2330", stock_name="2330", market="TWSE", instrument_type="stock", is_active=True))
        for day in days:
            if day != missing:
                db.add(MarketDailyPrice(stock_id="2330", source_id=source.id, raw_result_id=raw.id, trade_date=day,
                    open_price=100, high_price=101, low_price=99, close_price=100,
                    trade_volume=100000, trade_value=10000000, transaction_count=100))
        db.commit()
    monkeypatch.setattr(socket.socket, "connect", Mock(side_effect=AssertionError("external transport forbidden")))
    monkeypatch.setattr(tw_corporate_events, "read_taiwan_corporate_event_cache", lambda **kw: tw_corporate_events._empty_cache())
    monkeypatch.setattr(scheduler, "SessionLocal", sessions)
    monkeypatch.setattr(jobs, "SessionLocal", sessions)
    monkeypatch.setattr(repair, "prepare_taiwan_mid_swing_history", ORIGINAL_PREPARE)
    queue, job_ids, http_months = [], [], []
    monkeypatch.setattr(jobs, "submit_job_task", lambda task, job_id, *a, **kw: queue.append(job_id))
    monkeypatch.setattr(readiness, "refresh_taiwan_instrument_event_history", lambda **kw: {
        "status": "unresolved", "reason": "OFFICIAL_INSTRUMENT_HISTORY_NOT_IN_RESPONSE"})
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: basis)

    def http_get(url, **kwargs):
        month = parse_qs(urlparse(url).query)["date"][0]
        http_months.append(month)
        assert kwargs["timeout"] == 8
        return SimpleNamespace(text=json.dumps({"stat": "OK", "data": [
            [f"{missing.year-1911}/{missing.month:02}/{missing.day:02}", "100000", "10000000", "100", "101", "99", "100", "0", "100"]]}),
            headers={"content-type": "application/json"}, status_code=200, ok=True)

    monkeypatch.setattr(backfill, "http_get", http_get)
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    monkeypatch.setattr(prefilter, "read_price_map_external_revision", lambda: "corp")

    def build(**kwargs):
        assert kwargs["stock_id"] == "2330"
        return {**payload(stock_id="2330"), "structure_timeframe": kwargs["timeframe"],
            "structure_input_usable": True,
            "reference": {"trade_date": str(basis), "price": 100},
            "corporate_action": {"coverage_status": "complete", "affected_dates": [], "adjustment_applied": False}}

    def publish(**kwargs):
        value = ORIGINAL_PRODUCE(session_factory=sessions, builder=build, clock=lambda: harness.now, **kwargs)
        harness.publications.append(kwargs)
        return value

    monkeypatch.setattr(producer, "produce_taiwan_price_map_snapshots", publish)
    monkeypatch.setattr(prefilter, "build_tw_swing_discovery_snapshot", ORIGINAL_CHEAP)

    def research_inputs(db, *, request, **kwargs):
        cheap = ORIGINAL_CHEAP(db, request=request, with_detail=False)
        assert cheap.coverage.eligible == 1 and cheap.coverage.daily_usable == 1
        return SimpleNamespace(status="ready", snapshot_id=cheap.snapshot_id, feature_revision=cheap.feature_revision,
            checkpoint=cheap.checkpoint, limitations=cheap.limitations,
            coverage=cheap.coverage.model_copy(update={"quality_complete": True}),
            detail_batches=[SimpleNamespace(request=request.detail_request(request.stock_ids))])

    monkeypatch.setattr(nomination, "build_tw_swing_discovery_snapshot", research_inputs)
    monkeypatch.setattr(nomination, "create_nominations", lambda db, request, **kwargs: {"scenarios": [
        {"stock_id": "2330", "direction": direction, "status": "DATA_BLOCKED", "decision_usable": False,
         "research_outcome": "valid_no_setup", "reason_codes": ["NO_SETUP"], "proposal": None, "deduplicated": False}
        for direction in ("long", "short")]})
    monkeypatch.setattr(nomination, "utc_now", lambda: harness.now)
    monkeypatch.setattr(nomination, "discover_trade_proposals", ORIGINAL_DISCOVER)
    for _ in range(4):
        result = harness.run()
        while queue:
            job_id = queue.pop(0)
            job_ids.append(job_id)
            step(sessions, job_id, now=harness.now)
        if result["progress"]["valid_completed"]:
            break
        harness.now += timedelta(minutes=5)
    else:
        saved = harness.read()
        pytest.fail("same-stock scheduler chain did not converge: " + json.dumps({
            "row": saved["deferred"].get("2330"), "errors": saved.get("errors"),
            "cheap": saved.get("checkpoint"), "worker_jobs": job_ids}, default=str))
    assert len(job_ids) == 2 and len(set(job_ids)) == 1
    assert http_months == ["20261101"]
    assert result["progress"]["valid_completed"] == result["progress"]["valid_no_setup"] == 1
    row = harness.read()["deferred"]["2330"]
    assert row["repair"]["status"] == "ready" and "latest_job" not in row["repair"]
    assert row["repair_handoff"]["job_id"] == job_ids[0]
    assert row["mid_swing_coverage"]["considered"] == 2 and row["research_attempts"] == 1
    with sessions() as db:
        assert db.query(JobRun).count() == 1
        assert db.query(MarketDailyPrice).filter_by(stock_id="2330", trade_date=missing).one().close_price == 100
        assert db.get(JobRun, job_ids[0]).status == "success"
        for frame in ("daily", "weekly"):
            snapshot = db.get(TaiwanPriceMapSnapshot, ("2330", frame))
            assert snapshot.status == "ready" and snapshot.methodology_version == METHODOLOGY_VERSION
        assert db.query(RawFetchResult).count() == 2
    harness.now += timedelta(minutes=5)
    harness.run()
    assert not queue and http_months == ["20261101"]
