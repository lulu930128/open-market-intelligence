"""Offline throughput contracts: retained receipts, fixed budgets and real JobRun state."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import json
from copy import deepcopy
from unittest.mock import Mock
from threading import Event, Thread

import pytest

from app.db.models import JobRun
from app.jobs import taiwan_historical_input_repair as repair
from app.jobs import tw_technical_input_readiness as readiness
from app.market import tw_corporate_events as events
from app.market.providers import tw_trading_status as adapter
from test_taiwan_historical_input_repair import sessions, quality, NOW, BASIS, INSTRUMENT, mock_price_range_from_step
from test_historical_tradability import NOTICE, URL, FETCHED
from test_taiwan_mid_swing_scheduler import harness


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    monkeypatch.setattr(socket.socket, "connect", Mock(side_effect=AssertionError("network forbidden")))


def receipt(text, fetched=FETCHED):
    digest = sha256(text.encode()).hexdigest()
    return {"receipt_id": "tw.instrument_event:" + digest, "url": URL, "raw_text": text,
            "content_hash": digest, "fetched_at": fetched.isoformat()}


def fake_clock(monkeypatch, now):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(events, "datetime", Clock)


def test_shared_announcement_receipt_reparses_symbols_without_new_io_or_new_time(tmp_path, monkeypatch):
    fake_clock(monkeypatch, FETCHED)
    target = tmp_path / "events.json"
    text = "<table><tr><td>" + NOTICE + "</td></tr><tr><td>" + NOTICE.replace("2330", "2317") + "</td></tr></table>"
    raw = receipt(text)
    def fetch(**kw):
        return adapter.parse_taiwan_instrument_event_receipt(instrument=kw["instrument"],
            start_date=kw["start_date"], end_date=kw["end_date"], receipt=raw, request_count=1)
    fetch = Mock(side_effect=fetch)
    monkeypatch.setattr(adapter, "fetch_taiwan_instrument_events", fetch)
    args = dict(start_date=FETCHED.date() - timedelta(days=10), end_date=FETCHED.date(), cache_path=target)
    first = events.refresh_taiwan_instrument_event_history(instrument=INSTRUMENT, **args)
    before = events.read_taiwan_corporate_event_cache(path=target)["providers"]["twse_instrument_history"]
    fake_clock(monkeypatch, FETCHED + timedelta(minutes=5))
    second_instrument = INSTRUMENT.model_copy(update={"symbol": "2317"})
    second = events.refresh_taiwan_instrument_event_history(instrument=second_instrument, **args)
    after = events.read_taiwan_corporate_event_cache(path=target)["providers"]["twse_instrument_history"]
    assert first["request_count"] == fetch.call_count == 1
    assert second["request_count"] == 0 and second["acquisition_reused"]
    assert after["fetched_at"] == before["fetched_at"]
    assert after["last_attempt_at"] == before["last_attempt_at"]
    assert {x["stock_id"] for x in after["entries"]} == {"2330", "2317"}
    assert {datetime.fromisoformat(x["lineage"]["fetched_at"]) for x in after["entries"]} == {FETCHED}
    assert not events.read_taiwan_instrument_event_evidence(instrument=second_instrument,
        available_at=FETCHED - timedelta(seconds=1), path=target)["events"]


@pytest.mark.parametrize("kind", ["expired", "future", "tampered", "untrusted", "malformed"])
def test_unqualified_receipt_cannot_suppress_acquisition(tmp_path, monkeypatch, kind):
    fake_clock(monkeypatch, FETCHED)
    raw = receipt(NOTICE)
    if kind == "expired": raw["fetched_at"] = (FETCHED - timedelta(minutes=30)).isoformat()
    if kind == "future": raw["fetched_at"] = (FETCHED + timedelta(seconds=1)).isoformat()
    if kind == "tampered": raw["raw_text"] += "modified"
    if kind == "untrusted": raw["url"] = "https://example.invalid/"
    if kind == "malformed": raw["raw_text"] = 123
    target = tmp_path / "events.json"
    target.write_text(json.dumps({"schema_version": 1, "providers": {
        "twse_instrument_history": {"raw_receipts": [raw], "entries": []}}}), encoding="utf-8")
    fetch = Mock(return_value={"status": "unresolved", "entries": [], "request_count": 1})
    monkeypatch.setattr(adapter, "fetch_taiwan_instrument_events", fetch)
    events.refresh_taiwan_instrument_event_history(instrument=INSTRUMENT, start_date=FETCHED.date(),
        end_date=FETCHED.date(), cache_path=target)
    fetch.assert_called_once()


def test_empty_reused_page_is_not_negative_coverage(tmp_path, monkeypatch):
    fake_clock(monkeypatch, FETCHED)
    target = tmp_path / "events.json"
    raw = receipt("<table><tr><td>No relevant history</td></tr></table>")
    batch = adapter.parse_taiwan_instrument_event_receipt(instrument=INSTRUMENT,
        start_date=FETCHED.date(), end_date=FETCHED.date(), receipt=raw, request_count=1)
    fetch = Mock(return_value=batch)
    monkeypatch.setattr(adapter, "fetch_taiwan_instrument_events", fetch)
    args = dict(instrument=INSTRUMENT, start_date=FETCHED.date(), end_date=FETCHED.date(), cache_path=target)
    events.refresh_taiwan_instrument_event_history(**args)
    initial = target.read_bytes()
    second = events.refresh_taiwan_instrument_event_history(**args)
    assert fetch.call_count == 1 and second["request_count"] == 0
    assert second["status"] == "unresolved" and target.read_bytes() == initial
    evidence = events.read_taiwan_instrument_event_evidence(instrument=INSTRUMENT, available_at=FETCHED, path=target)
    assert not evidence["events"] and not evidence["windows"]


def test_unsupported_status_owner_does_not_block_real_daily_acquisition():
    value = {**quality(), "instrument_event_history_supported": False}
    plan = readiness.plan_taiwan_historical_input_repair(value, to_date=BASIS)
    assert all(actions == ["daily_backfill"] for actions in plan["dates"].values())
    assert len(plan["unsupported_operations"]) == 2
    assert not plan["decision_usable"]
    assert all("HISTORICAL_INSTRUMENT_STATUS_UNKNOWN" in s["blockers"] for s in value["day_states"])


@pytest.mark.parametrize("omit_session", [False, True])
def test_only_complete_canonical_day_range_skips_duplicate_history_read(monkeypatch, omit_session):
    monkeypatch.setattr("app.market.tw_company_profile.read_taiwan_company_profile", lambda *a, **kw: None)
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_daily_day_state import resolve_taiwan_daily_day_state
    from app.market.trading_calendar import is_taiwan_trading_day
    from test_tw_swing_screening import _evidence, CUTOFF
    bars = _evidence("1309").bars
    start = readiness.mid_swing_history_requirement(CUTOFF)["from_date"]
    dates = [start + timedelta(days=i) for i in range((CUTOFF - start).days + 1)]
    missing = bars.expected_sessions[-5]  # Inside the actual seed even when the maximum read limit is unused.
    states = tuple(resolve_taiwan_daily_day_state(instrument=bars.instrument, trade_date=day,
        market_open=is_taiwan_trading_day(day)) for day in dates if not omit_session or day != missing)
    reader = Mock(return_value=bars.model_copy(update={"day_states": states}))
    monkeypatch.setattr(TaiwanBarService, "read_bars", reader)
    readiness.read_taiwan_historical_repair_input(Mock(), stock_id="1309", to_date=CUTOFF, repair_scope="mid_swing")
    assert reader.call_count == (3 if omit_session else 2)
    assert len({call.kwargs["requested_at"] for call in reader.call_args_list}) == 1


def prepare_fixture(monkeypatch, pending, calls, *, reuse=False):
    mock_price_range_from_step(monkeypatch)
    def read(*args, **kwargs):
        return {**quality(pending), "instrument_event_history_supported": reuse,
                "repair_scope": kwargs.get("repair_scope", "daily")}
    reads = Mock(side_effect=read)
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", reads)
    def execute(db, **kwargs):
        assert not db.in_transaction()
        calls.append((kwargs["operation"], list(kwargs["days"])))
        if kwargs["operation"] == "daily_backfill":
            pending.remove(kwargs["days"][0])
            return {"status": "success", "months": [{"inserted_count": 1}]}
        return {"status": "unresolved", "acquisition_reused": True, "request_count": 0}
    monkeypatch.setattr(readiness, "execute_taiwan_historical_input_step", execute)
    monkeypatch.setattr(repair.jobs, "submit_job_task", Mock())
    return reads


def test_batch_reserves_whole_budget_and_reread_is_next_preread(sessions, monkeypatch):
    pending, calls = ["2026-08-20", "2026-07-20"], []
    reads = prepare_fixture(monkeypatch, pending, calls)
    budget = {"remaining_calls": 2, "batch_steps": 2, "deadline": float("inf")}
    with sessions() as db:
        admitted = repair.prepare_taiwan_mid_swing_history(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, budget=budget, persist=lambda: None)
        assert budget["remaining_calls"] == 0 and admitted["reserved_operations"] == 2
        reads.reset_mock()
        result = repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: NOW)
        assert result["status"] == "repaired" and len(calls) == 2
        assert reads.call_count == 2  # Range owns monthly canonical checks; full technical read only before/after.
        assert result["dispatch"]["charged_operations"] == 2
        assert result["dispatch"]["inserted_rows"] == 2


def test_zero_io_reuse_advances_without_spending_reserved_operation(sessions, monkeypatch):
    pending, calls = ["2026-08-20"], []
    prepare_fixture(monkeypatch, pending, calls, reuse=True)
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW)
        result = repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: NOW)
        assert [x[0] for x in calls] == ["instrument_event_refresh", "daily_backfill"]
        assert result["dispatch"]["charged_operations"] == 1
        assert result["dispatch"]["reused_acquisitions"] == 1
        assert result["status"] == "repaired"


def test_mid_range_keeps_budget_for_intervening_reused_event(sessions, monkeypatch):
    pending, calls = ["2026-08-20", "2026-07-20"], []
    prepare_fixture(monkeypatch, pending, calls, reuse=True)
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, repair_scope="mid_swing", operation_budget=2)
        result = repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: NOW)
        assert [operation for operation, _ in calls] == ["instrument_event_refresh", "daily_backfill"] * 2
        assert result["status"] == "repaired"
        assert result["dispatch"]["charged_operations"] == 2
        assert result["dispatch"]["reused_acquisitions"] == 2
        assert result["dispatch"]["steps"] == 4


def test_crash_on_second_operation_preserves_first_receipt_and_uncertain_claim(sessions, monkeypatch):
    pending, calls = ["2026-08-20", "2026-07-20"], []
    prepare_fixture(monkeypatch, pending, calls)
    real = readiness.execute_taiwan_historical_input_step
    def execute(db, **kw):
        if calls: raise SystemExit("simulated process loss")
        return real(db, **kw)
    monkeypatch.setattr(readiness, "execute_taiwan_historical_input_step", execute)
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, repair_scope="mid_swing", operation_budget=2)
        with pytest.raises(SystemExit):
            repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: NOW)
    with sessions() as db:
        state = json.loads(db.get(JobRun, admitted["job_id"]).result_json)
        assert state["attempts"]["2026-08:daily_backfill"]["receipt"]["status"] == "success"
        assert state["attempts"]["2026-07:daily_backfill"]["status"] == "attempting"
        assert repair._next_step({"dates": {"2026-07-20": ["daily_backfill"]}}, state, NOW) is None


def test_batch_stops_after_error_and_respects_remaining_reservation(sessions, monkeypatch):
    pending, calls = ["2026-08-20", "2026-07-20"], []
    prepare_fixture(monkeypatch, pending, calls)
    io = Mock(side_effect=TimeoutError("offline"))
    monkeypatch.setattr(readiness, "execute_taiwan_historical_input_step", io)
    with sessions() as db:
        result = repair.prepare_taiwan_mid_swing_history(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, budget={"remaining_calls": 1, "batch_steps": 2, "deadline": float("inf")},
            persist=lambda: None)
        assert result["reserved_operations"] == 1
        out = repair.repair_taiwan_historical_input_job_step(db, result["job_id"], clock=lambda: NOW)
        assert io.call_count == out["dispatch"]["charged_operations"] == 1
        assert out["status"] == "partial"


@pytest.mark.parametrize("expire_during", ["initial_read", "first_operation"])
def test_deadline_never_starts_another_operation(sessions, monkeypatch, expire_during):
    pending, calls = ["2026-08-20", "2026-07-20"], []
    reads = prepare_fixture(monkeypatch, pending, calls)
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, repair_scope="mid_swing", operation_budget=2)
        ticks = [0]
        monkeypatch.setattr(repair, "monotonic", lambda: ticks[0])
        original_read, original_execute = reads.side_effect, readiness.execute_taiwan_historical_input_step
        if expire_during == "initial_read":
            def read(*args, **kwargs):
                ticks[0] = 31
                return original_read(*args, **kwargs)
            reads.side_effect = read
        else:
            def execute(*args, **kwargs):
                ticks[0] = 31
                return original_execute(*args, **kwargs)
            monkeypatch.setattr(readiness, "execute_taiwan_historical_input_step", execute)
        out = repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: NOW)
        assert len(calls) == (0 if expire_during == "initial_read" else 1)
        assert out["dispatch"]["deadline_reached"] and out["status"] == "partial"


def test_zero_io_steps_still_have_finite_dispatch_bound(sessions, monkeypatch):
    pending, calls = ["2026-08-20", "2026-07-20", "2026-06-19", "2026-05-20", "2026-04-20"], []
    prepare_fixture(monkeypatch, pending, calls, reuse=True)
    original_plan = readiness.plan_taiwan_historical_input_repair
    def event_only(*args, **kwargs):
        plan = original_plan({**args[0], "earliest_available_trade_date": "2026-04-01"}, **kwargs)
        plan["dates"] = {day: ["instrument_event_refresh"] for day in plan["dates"]}
        return plan
    monkeypatch.setattr(readiness, "plan_taiwan_historical_input_repair", event_only)
    io = Mock(return_value={"status": "unresolved", "acquisition_reused": True, "request_count": 0})
    monkeypatch.setattr(readiness, "execute_taiwan_historical_input_step", io)
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, repair_scope="mid_swing", operation_budget=2)
        out = repair.repair_taiwan_historical_input_job_step(db, admitted["job_id"], clock=lambda: NOW)
        assert io.call_count == out["dispatch"]["steps"] == 4
        assert out["dispatch"]["charged_operations"] == 0 and out["status"] == "partial"


@pytest.mark.parametrize("existing_attempt", [False, True])
def test_claim_commit_exhaustion_never_dispatches_or_spends_attempt(sessions, monkeypatch, existing_attempt):
    pending, calls = ["2026-08-20"], []
    prepare_fixture(monkeypatch, pending, calls)
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, repair_scope="mid_swing", operation_budget=2)
        key = "2026-08:daily_backfill"
        prior = {"count": 1, "dates": pending[:], "status": "error",
                 "retry_at": (NOW - timedelta(hours=1)).isoformat(), "receipt": {"error_type": "TimeoutError"}}
        initial = {key: prior} if existing_attempt else {}
        job = db.get(JobRun, admitted["job_id"])
        job.result_json = json.dumps({"attempts": initial})
        db.commit()
        ticks = [0]
        monkeypatch.setattr(repair, "monotonic", lambda: ticks[0])
        commit = db.commit
        def delayed_commit():
            commit()
            ticks[0] = 31
        monkeypatch.setattr(db, "commit", delayed_commit)
        out = repair.repair_taiwan_historical_input_job_step(db, job.id, clock=lambda: NOW)
        assert calls == [] and out["attempts"] == initial
        assert out["dispatch"]["charged_operations"] == out["dispatch"]["steps"] == 0
        assert out["dispatch"]["not_dispatched"]["status"] == "budget_deferred"
        assert out["next_action"] == "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB"
        assert out["next_retry_at"] is None and not out.get("operation_retry_at")
        assert out["dispatch"]["deadline_reached"]
        db.refresh(job)
        assert json.loads(job.result_json)["attempts"] == initial

        # A fresh slice can consume the original dates immediately on the same
        # Job. Only its actual acquisition increments the date claim.
        ticks[0] = 0
        monkeypatch.setattr(db, "commit", commit)
        repair.jobs.complete_job(db, job.id, result=out)
        continued = repair.continue_existing_historical_input_repair(
            db, stock_id="2330", now=NOW, basis=BASIS, repair_scope="mid_swing", operation_budget=2)
        assert continued["submitted"] and continued["job_id"] == job.id
        resumed = repair.repair_taiwan_historical_input_job_step(db, job.id, clock=lambda: NOW)
        assert calls == [("daily_backfill", ["2026-08-20"])] and resumed["status"] == "repaired"
        assert resumed["attempts"][key]["date_attempts"]["2026-08-20"]["count"] == 1 + int(existing_attempt)
        assert db.query(JobRun).count() == 1


def budget_timeout_state():
    receipt = {"status": "error", "months": [{"status": "error", "raw_result_id": None,
        "http_status_code": None, "parsed_count": 0, "inserted_count": 0,
        "error_message": "HTTPSConnectionPool: Read timed out. (read timeout=0.001)"}]}
    attempt = {"count": 1, "status": "attempted", "receipt": receipt,
        "dates": ["2026-08-20"], "retry_at": (NOW + timedelta(hours=6)).isoformat()}
    attempt["date_attempts"] = {"2026-08-20": deepcopy(attempt)}
    return {"attempts": {"2026-08:daily_backfill": attempt},
            "remaining": {"dates": {"2026-08-20": ["daily_backfill"]}}, "next_action": "WAIT_RETRY"}


def test_explicit_budget_timeout_recovery_preserves_receipt_count_and_same_job(sessions, monkeypatch):
    prepare_fixture(monkeypatch, ["2026-08-20"], [])
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW)
        job = db.get(JobRun, admitted["job_id"])
        original = budget_timeout_state()
        job.status, job.result_json = "success", json.dumps(original)
        db.commit()
        result = repair.recover_budget_starved_history_step(db, job_id=job.id,
            step_key="2026-08:daily_backfill", now=NOW)
        state = json.loads(job.result_json)
        attempt = state["attempts"]["2026-08:daily_backfill"]
        assert result["status"] == "recovered" and result["attempt_count_retained"] == 1
        assert attempt["receipt"] == original["attempts"]["2026-08:daily_backfill"]["receipt"]
        assert attempt["date_attempts"]["2026-08-20"]["count"] == 1
        assert state["budget_recoveries"][0]["previous_claims"] == original["attempts"]["2026-08:daily_backfill"]["date_attempts"]
        assert repair._next_step(state["remaining"], state, NOW)[1] == "daily_backfill"
        assert db.query(JobRun).count() == 1
        again = repair.recover_budget_starved_history_step(db, job_id=job.id,
            step_key="2026-08:daily_backfill", now=NOW)
        assert again["status"] == "unchanged" and len(json.loads(job.result_json)["budget_recoveries"]) == 1


@pytest.mark.parametrize("case", ["uncertain", "raw_received", "normal_timeout", "denied"])
def test_budget_recovery_rejects_unproven_or_denied_receipt(sessions, monkeypatch, case):
    prepare_fixture(monkeypatch, ["2026-08-20"], [])
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW)
        state = budget_timeout_state()
        attempt = state["attempts"]["2026-08:daily_backfill"]
        if case == "uncertain": attempt["status"] = "attempting"
        if case == "raw_received": attempt["receipt"]["months"][0]["raw_result_id"] = 123
        if case == "normal_timeout": attempt["receipt"]["months"][0]["error_message"] = "read timeout=8"
        if case == "denied": state["owner_denied"] = True
        job = db.get(JobRun, admitted["job_id"])
        job.status, job.result_json = "success", json.dumps(state)
        db.commit()
        before = job.result_json
        with pytest.raises(ValueError, match="HISTORY_BUDGET_RECOVERY_NOT_PROVEN"):
            repair.recover_budget_starved_history_step(db, job_id=job.id, step_key="2026-08:daily_backfill", now=NOW)
        db.rollback()
        assert db.get(JobRun, job.id).result_json == before


def test_same_scope_active_owner_reuses_pending_receipt_without_rebuilding(sessions, monkeypatch):
    reads = prepare_fixture(monkeypatch, ["2026-08-20"], [])
    with sessions() as db:
        admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, repair_scope="mid_swing")
        reads.reset_mock()
        budget = {"remaining_calls": 2, "batch_steps": 2, "deadline": float("inf")}
        out = repair.prepare_taiwan_mid_swing_history(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, budget=budget, persist=lambda: None)
        reads.assert_not_called()
        assert out["status"] == "active" and out["job_id"] == admitted["job_id"]
        assert out["pending"] and not out["canonical_read_observed"] and budget["remaining_calls"] == 2


def test_scheduler_reserves_one_complete_stock_without_split_rounds(harness, monkeypatch):
    from app.jobs import scheduler
    harness.symbols = ["2330", "2317"]
    harness.score.return_value = {"decision_usable": False, "missing": ["DAILY_HISTORY_GAP"],
                                  "qualified_directions": []}
    harness.now = harness.now.replace(hour=18, minute=0)
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_external_calls", 2)
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_history_external_calls", 64)
    visits = []
    def prepare(db, *, stock_id, budget, **kwargs):
        reserved = min(budget["remaining_calls"], budget["batch_steps"])
        visits.append((stock_id, budget["batch_steps"], reserved))
        budget["remaining_calls"] -= reserved
        return {"status": "continued", "pending": True, "submitted": reserved > 0,
                "reserved_operations": reserved}
    harness.repair.side_effect = prepare
    for _ in range(4):
        visits.clear()
        tick = harness.run()
        assert {row[1] for row in visits} == {64}
        assert sum(row[2] for row in visits) == tick["performance"]["external_steps_submitted"] == 64
        assert sum(row[2] > 0 for row in visits) == 1
        harness.now += timedelta(minutes=10)


def test_receipt_reparse_does_not_clear_later_fetch_failure(tmp_path, monkeypatch):
    fake_clock(monkeypatch, FETCHED)
    target = tmp_path / "events.json"
    raw = receipt("<table><tr><td>" + NOTICE + "</td></tr><tr><td>" + NOTICE.replace("2330", "2317") + "</td></tr></table>")
    fetch = Mock(side_effect=lambda **kw: adapter.parse_taiwan_instrument_event_receipt(
        instrument=kw["instrument"], start_date=kw["start_date"], end_date=kw["end_date"], receipt=raw, request_count=1))
    monkeypatch.setattr(adapter, "fetch_taiwan_instrument_events", fetch)
    args = dict(start_date=FETCHED.date() - timedelta(days=10), end_date=FETCHED.date(), cache_path=target)
    events.refresh_taiwan_instrument_event_history(instrument=INSTRUMENT, **args)
    failed_at = FETCHED + timedelta(minutes=2)
    events._write_refresh(updates={}, errors={"twse_instrument_history": "TimeoutError"}, attempted_at=failed_at, path=target)
    fake_clock(monkeypatch, FETCHED + timedelta(minutes=5))
    events.refresh_taiwan_instrument_event_history(instrument=INSTRUMENT.model_copy(update={"symbol": "2317"}), **args)
    owner = events.read_taiwan_corporate_event_cache(path=target)["providers"]["twse_instrument_history"]
    assert fetch.call_count == 1 and owner["last_error"] == "TimeoutError"
    assert owner["last_attempt_at"] == failed_at.isoformat() and owner["fetched_at"] == FETCHED.isoformat()
    assert {item["stock_id"] for item in owner["entries"]} == {"2330", "2317"}


def test_contended_receipt_owner_has_bounded_wait_and_does_not_fetch(tmp_path, monkeypatch):
    held, release = Event(), Event()
    def hold():
        with events._INSTRUMENT_REFRESH_LOCK:
            held.set()
            assert release.wait(5)
    thread = Thread(target=hold)
    thread.start()
    fetch = Mock(side_effect=AssertionError("busy owner must not fetch"))
    monkeypatch.setattr(adapter, "fetch_taiwan_instrument_events", fetch)
    try:
        assert held.wait(3)
        target = tmp_path / "events.json"
        out = events.refresh_taiwan_instrument_event_history(instrument=INSTRUMENT,
            start_date=FETCHED.date(), end_date=FETCHED.date(), timeout_seconds=0.01, cache_path=target)
        assert out["reason"] == "INSTRUMENT_EVENT_OWNER_BUSY" and out["request_count"] == 0
        fetch.assert_not_called()
        assert not target.exists()
    finally:
        release.set()
        thread.join(5)


@pytest.mark.parametrize("failures,winerror", [(2, 5), (4, 32), (7, 33), (1, None)])
def test_checkpoint_replace_retries_only_transient_windows_errors(tmp_path, monkeypatch, failures, winerror):
    from app.jobs import scheduler
    target = tmp_path / "checkpoint.json"
    target.write_text('{"version": 1}', encoding="utf-8")
    replace = Path.replace
    attempts = []
    def guarded(path, destination):
        attempts.append(path)
        if len(attempts) <= failures:
            error = PermissionError("fixture checkpoint lock")
            if winerror is not None:
                error.winerror = winerror
            raise error
        return replace(path, destination)
    monkeypatch.setattr(Path, "replace", guarded)
    pause = Mock()
    monkeypatch.setattr(scheduler, "sleep", pause)
    if failures in (2, 4):
        scheduler._write_taiwan_swing_checkpoint(target, {"version": 2})
        assert json.loads(target.read_text(encoding="utf-8")) == {"version": 2}
        assert len(attempts) == failures + 1 and pause.call_count == failures
        assert not target.with_suffix(".tmp").exists()
    else:
        with pytest.raises(PermissionError):
            scheduler._write_taiwan_swing_checkpoint(target, {"version": 2})
        assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1}
        assert len(attempts) == (7 if winerror else 1)
        assert pause.call_count == (6 if winerror else 0)
