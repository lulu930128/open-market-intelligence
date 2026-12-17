"""Offline scheduler acceptance: tmp checkpoints, injected IO, isolated Journal."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.jobs import scheduler, taiwan_price_map_snapshot_scheduler as producer, tw_technical_input_readiness as readiness
from app.jobs import taiwan_historical_input_repair as history_repair
from app.market import tw_swing_prefilter as prefilter, tw_universe
from app.market.trading_calendar import TAIWAN_TZ
from app.research import stock_nomination as nomination, mid_swing, trade_journal
from app.research import observation_screening as observation
from test_research_trade_journal import engine
from test_mid_swing import install_nomination, period
from test_tw_swing_screening import CUTOFF, REQUESTED_AT, _evidence
from test_tw_price_map_screening import sessions, seed, payload, NOW, BASIS


ORIGINAL_DISCOVER = nomination.discover_trade_proposals


@pytest.fixture
def harness(tmp_path_factory, monkeypatch):
    # Keep space for previous-settings/<date>-<64-char revision>.json on Windows.
    tmp_path = tmp_path_factory.mktemp("s")
    # This suite exercises the existing general rotation on its reserved slot.
    from app.jobs import tw_fixed_research
    monkeypatch.setattr(tw_fixed_research, "dispatch_day", lambda **kwargs: {})
    state = SimpleNamespace(now=REQUESTED_AT.astimezone(TAIWAN_TZ), versions="v1", symbols=["2330"],
                            requests=[], publications=[], pending=[])
    monkeypatch.setattr(observation, "read_settings", lambda db=None: observation.TaiwanObservationSettings())
    from app.jobs import tw_program_nomination
    monkeypatch.setattr(tw_program_nomination, "enqueue_analysis", Mock(return_value={"id": 73}))
    state.score = Mock(return_value={"decision_usable": True, "qualified_directions": ["long"], "missing": [],
                                   "signed_score": 75, "minimum_score": 50})
    monkeypatch.setattr(observation, "evaluate_observation", state.score)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state.now.astimezone(tz) if tz else state.now.replace(tzinfo=None)
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(scheduler, "PROJECT_ROOT", tmp_path)
    from sqlalchemy import create_engine
    from app.db.models import AppSetting, JobRun, TaiwanTechnicalInputRevision
    job_engine = create_engine("sqlite:///" + (tmp_path / "rotation.sqlite").as_posix())
    for table in (AppSetting.__table__, JobRun.__table__, TaiwanTechnicalInputRevision.__table__):
        table.create(job_engine)
    monkeypatch.setattr(scheduler, "SessionLocal", Mock(side_effect=lambda: Session(job_engine)))
    for field, value in dict(taiwan_swing_research_batch_size=50, taiwan_swing_research_interval_minutes=5,
            taiwan_mid_swing_closed_day_continuation=True,
            taiwan_swing_research_time_budget_seconds=60,
            taiwan_mid_swing_research_horizon_sessions=20, taiwan_mid_swing_research_risk_budget_twd=Decimal("12000"),
            taiwan_mid_swing_research_lot_size=1000, taiwan_mid_swing_research_atr_multiple=Decimal("1"),
            taiwan_mid_swing_research_max_notional_twd=None, taiwan_mid_swing_research_entry_validity_sessions=5).items():
        monkeypatch.setattr(scheduler.settings, field, value)
    monkeypatch.setattr(tw_universe, "list_taiwan_stock_universe",
                        lambda *a, **kw: [SimpleNamespace(stock_id=s) for s in state.symbols])
    monkeypatch.setattr(scheduler, "_taiwan_swing_source_versions",
                        lambda basis, symbols, **kw: {s: state.versions for s in symbols})
    monkeypatch.setattr(scheduler, "_read_taiwan_swing_released", lambda ids, *a: (set(ids), {}))
    monkeypatch.setattr(readiness, "repair_taiwan_middle_gaps", Mock(return_value={"status": "not_needed"}))
    state.repair = Mock(return_value={"status": "ready", "pending": False})
    monkeypatch.setattr(history_repair, "prepare_taiwan_mid_swing_history", state.repair)
    def cheap(db, *, request, **kw):
        state.requests.append(request)
        rows = [SimpleNamespace(stock_id=s, market="TWSE", reason_codes=(), status="eligible", daily_usable=True,
                 allowed_directions=("long", "short"), reference_close=100, turnover_twd=10_000_000, receipt_cutoff_verified=True)
                for s in request.stock_ids]
        return SimpleNamespace(checkpoint=SimpleNamespace(rows=rows, model_dump=lambda **kw: {}),
                               top_stock_ids=request.stock_ids[:request.top_n])
    monkeypatch.setattr(prefilter, "build_tw_swing_discovery_snapshot", cheap)
    def publish(**kw):
        state.publications.append(kw)
        return {"published": 3, "failed": 0, "pending_timeframes": list(state.pending)}
    monkeypatch.setattr(producer, "produce_taiwan_price_map_snapshots", publish)
    def discover(db, request):
        state.requests.append(request)
        return {"status": "partial", "created": 0, "deduplicated": 0, "data_blocked": 1,
            "candidates": [{"proposal": None, "reason_codes": ["WEEKLY_SNAPSHOT_MISSING"]}],
            "coverage": {"quality_status": "complete"}, "strategy_profile": "mid_swing",
            "research_only": True, "execution_ready": False,
            "mid_swing_coverage": {"considered": 1, "complete": False, "data_unknown": 1, "qualified": 0}}
    state.discover = Mock(side_effect=discover)
    monkeypatch.setattr(nomination, "discover_trade_proposals", state.discover)
    def save_observation(db, *, stock_id, basis, cutoff, assessment, directions):
        request = prefilter.SwingDiscoveryRequest(stock_ids=(stock_id,), as_of_trade_date=basis,
            requested_at=cutoff, **scheduler._taiwan_mid_swing_request_inputs())
        return nomination.discover_trade_proposals(db, request)
    monkeypatch.setattr(observation, "save_observation", save_observation)
    state.path = lambda: tmp_path / "data/tw_swing_discovery_checkpoint/mid_swing" / f"{state.now.date()}.json"
    state.read = lambda: json.loads(state.path().read_text(encoding="utf-8"))
    state.run = lambda: scheduler.run_taiwan_mid_swing_research(now=state.now)
    yield state
    job_engine.dispose()


def test_restart_fence_completes_current_stock_then_resumes_saved_batch(harness):
    from app.jobs import service as jobs

    harness.symbols = ["2317", "2330", "2454"]
    leases = []
    def finish_current(*args, **kwargs):
        leases.append(jobs.request_job_pause())
        return {"decision_usable": True, "qualified_directions": [], "missing": []}
    harness.score.side_effect = finish_current
    try:
        tick = harness.run()
        assert tick["reason"] == "JOB_ADMISSION_CLOSED"
        assert not tick["continue_accepted_work"]
        partial = harness.read()["deferred"]
        assert len(leases) == 1
        assert sum(bool(value.get("research_evaluated")) for value in partial.values()) == 1
        assert harness.run()["status"] == "DEFER"
        assert harness.read()["deferred"] == partial
    finally:
        if leases:
            jobs.resume_jobs(leases[0])
    harness.score.side_effect = None
    harness.score.return_value = {"decision_usable": True, "qualified_directions": [], "missing": []}
    # A fresh owner observes the persisted next-check time at the next ordinary tick.
    harness.now += timedelta(minutes=scheduler.settings.taiwan_swing_research_interval_minutes)
    harness.run()
    complete = harness.read()["deferred"]
    assert len(complete) == 3
    assert all(value.get("detail_outcome") == "valid_no_setup" and value["research_attempts"] == 1
               for value in complete.values())


@pytest.fixture
def repaired_handoff(harness):
    from app.jobs import service as jobs

    harness.score.return_value = {"decision_usable": True, "qualified_directions": [], "missing": []}
    harness.run()
    state = harness.read()
    symbol = harness.symbols[0]
    def complete(db, token):
        proof = {"requirement_identity": "daily-scope", "dependency_fingerprint": token}
        jobs.complete_job(db, job_id, result={
            "status": "repaired", "next_action": "WAIT_ORIGINAL_PRICE_MAP_PRODUCER",
            "basis": str(CUTOFF), "repair_scope": "screening_daily", **proof,
            "input_receipt": {"basis": str(CUTOFF), **proof},
            "remaining": {"decision_usable": True, "dates": {}, "blocked": [], **proof},
        })
    with scheduler.SessionLocal() as db:
        job = jobs.create_job(db, job_type=history_repair.JOB_TYPE, target=symbol + ":daily:scope",
            request={"basis": str(CUTOFF), "stock_id": symbol, "repair_scope": "screening_daily",
                     "requirement_identity": "daily-scope"})
        job_id = job.id
        complete(db, "qualified-1")
    state["deferred"][symbol].update(research_attempts=9, repair={"job_id": job_id})
    scheduler._write_taiwan_swing_checkpoint(harness.path(), state)
    def publish(token):
        with scheduler.SessionLocal() as db:
            complete(db, token)
    return SimpleNamespace(job_id=job_id, publish=publish, symbol=symbol)


def test_rotation_consumes_typed_handoff_once_per_input_not_attempt_count(harness, repaired_handoff):
    symbol, job_id = repaired_handoff.symbol, repaired_handoff.job_id
    def tick():
        harness.now += timedelta(minutes=5)
        harness.run()
        return harness.read()["deferred"][symbol]
    first = tick()
    assert first["research_attempts"] == 10
    handoff = first["repair_handoff"]
    assert {k: handoff[k] for k in ("status", "job_id", "repair_scope", "job_basis", "requirement_identity",
                                    "dependency_fingerprint")} == {
        "status": "completed", "job_id": job_id, "repair_scope": "screening_daily", "job_basis": str(CUTOFF),
        "requirement_identity": "daily-scope", "dependency_fingerprint": "qualified-1"}
    assert handoff["receipt_token"] and handoff["evaluated_at"]
    assert tick()["research_attempts"] == 10
    repaired_handoff.publish("qualified-2")
    last = tick()
    assert last["research_attempts"] == 11
    assert last["repair_handoff"]["receipt_token"] != handoff["receipt_token"]


@pytest.mark.parametrize("outcome", ["timeout", "active"])
def test_pending_handoff_honours_existing_retry_then_completes(harness, repaired_handoff, outcome):
    symbol = repaired_handoff.symbol
    harness.now += timedelta(minutes=5)
    due = harness.now + timedelta(minutes=5 if outcome == "timeout" else 15)
    if outcome == "timeout":
        harness.score.side_effect = TimeoutError("fixture read timed out")
    else:
        harness.score.return_value = {"decision_usable": False, "missing": ["DAILY_HISTORY_GAP"]}
        harness.repair.return_value = {"status": "active", "pending": True, "canonical_read_observed": False,
            "next_retry_at": due.isoformat(), "job_id": repaired_handoff.job_id}
    def run():
        return scheduler.run_taiwan_mid_swing_research(now=harness.now, scheduled=True)
    def item():
        return harness.read()["deferred"][symbol]
    first = run()
    prior = item()["repair_handoff"]
    assert prior["status"] == "pending" and item()["next_check_at"] == due.isoformat()
    assert not first["continue_accepted_work"]
    calls = harness.score.call_count
    # A separate accepted pass may already be armed (or recovered at startup).
    # It may inspect the Job receipt but must not re-admit this stock early.
    state = harness.read()
    state["last_result"]["continue_accepted_work"] = True
    # Pending checkpoints from before this correction have no dispatch marker.
    state["deferred"][symbol]["repair_handoff"].pop("dispatched", None)
    scheduler._write_taiwan_swing_checkpoint(harness.path(), state)
    harness.now += timedelta(seconds=1)
    assert run()["reason"] == "NO_DUE_RESEARCH_ITEMS"
    assert harness.score.call_count == calls and item()["next_check_at"] == due.isoformat()
    assert item()["repair_handoff"]["receipt_token"] == prior["receipt_token"]
    harness.now = due
    harness.score.side_effect = None
    harness.score.return_value = {"decision_usable": True, "qualified_directions": [], "missing": []}
    run()
    assert harness.score.call_count == calls + 1 and item()["repair_handoff"]["status"] == "completed"


def test_changed_typed_handoff_can_advance_before_old_provider_retry(harness, repaired_handoff):
    symbol = repaired_handoff.symbol
    harness.now += timedelta(minutes=5)
    due = harness.now + timedelta(hours=2)
    harness.score.return_value = {"decision_usable": False, "missing": ["DAILY_HISTORY_GAP"]}
    harness.repair.return_value = {"status": "active", "pending": True, "canonical_read_observed": False,
        "next_retry_at": due.isoformat(), "job_id": repaired_handoff.job_id}
    harness.run()
    before = harness.read()["deferred"][symbol]
    assert before["next_check_at"] == due.isoformat()
    repaired_handoff.publish("successor")
    harness.score.return_value = {"decision_usable": True, "qualified_directions": [], "missing": []}
    harness.now += timedelta(minutes=5)
    harness.run()
    after = harness.read()["deferred"][symbol]
    assert after["repair_handoff"]["receipt_token"] != before["repair_handoff"]["receipt_token"]
    assert after["repair_handoff"]["status"] == "completed" and after["next_check_at"] is None


def test_startup_registers_only_current_research_owner(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    for name in Settings.model_fields:
        if name.startswith("enable_"):
            monkeypatch.setattr(scheduler.settings, name, False)
    monkeypatch.setattr(scheduler.settings, "enable_taiwan_mid_swing_research_scheduler", True)
    monkeypatch.setattr(scheduler, "require_intraday_publisher_admission", lambda: None)
    monkeypatch.setattr(scheduler, "us_intraday_materializer_jobs_requested", lambda: False)
    # Isolate unrelated registration owners. Never start executors or jobs.
    for name in vars(scheduler).copy():
        if name.startswith(("_add_", "add_")) and name not in {
                "_add_taiwan_swing_research_job", "_add_taiwan_mid_swing_research_job"}:
            monkeypatch.setattr(scheduler, name, Mock(return_value=False))
    monkeypatch.setattr(BackgroundScheduler, "start", lambda self: None)
    jobs = scheduler.start_scheduler()
    # Resource subscriptions follow their own per-asset mode on a running
    # scheduler even when the general TW refresh switch is off.
    assert {j.id for j in jobs.get_jobs()} == {"resource_subscriptions", "taiwan_mid_swing_research"}
    resources = jobs.get_job("resource_subscriptions")
    assert resources.func is scheduler.refresh_scheduled_resource_data
    assert resources.coalesce and resources.max_instances == 1
    job = jobs.get_job("taiwan_mid_swing_research")
    assert job.func is scheduler.run_taiwan_mid_swing_research and job.max_instances == 1 and job.coalesce
    assert job.kwargs == {"scheduled": True}
    assert not hasattr(scheduler, "_add_taiwan_swing_research_job")
    monkeypatch.setattr(scheduler.settings, "enable_taiwan_mid_swing_research_scheduler", False)
    assert not scheduler._add_taiwan_mid_swing_research_job(jobs)
    assert scheduler.start_scheduler() is None  # retired Daily flag cannot keep it alive


def test_quality_recovery_gets_shared_budget_before_detail_work(harness, monkeypatch):
    from app.jobs import tw_program_nomination as program
    policy = observation.TaiwanObservationSettings(automatic_analysis=True, screening={"quality": {}})
    monkeypatch.setattr(observation, "read_settings", lambda *a, **kw: policy)
    order = []
    recovery = Mock(side_effect=lambda *a, **kw: order.append("recovery") or {"after_id": 77, "job_ids": [], "inspected": 10})
    monkeypatch.setattr(program, "resume_ready_analyses", recovery)
    prior_score = harness.score.return_value
    harness.score.side_effect = lambda *a, **kw: order.append("score") or prior_score
    harness.run()
    assert order[0] == "recovery" and "score" in order
    assert recovery.call_count == 1 and recovery.call_args.kwargs["limit"] == scheduler.settings.taiwan_swing_research_batch_size
    assert harness.read()["program_analysis_recovery_cursor"] == 77


def test_slow_recovery_shares_tick_and_resumes_from_last_inspected(harness, monkeypatch):
    import time
    from app.jobs import tw_program_nomination as program
    policy = observation.TaiwanObservationSettings(automatic_analysis=True, screening={"quality": {}})
    monkeypatch.setattr(observation, "read_settings", lambda *a, **kw: policy)
    harness.symbols = ["2330", "2303", "3711"]
    clock, old, current = [0.0], [], []
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler, "perf_counter", lambda: clock[0])

    def recovery(db, *, limit, after_id, should_yield, **_):
        inspected = 0
        while inspected < limit and not should_yield(inspected):
            inspected += 1
            old.append(after_id + inspected)
            clock[0] += 12
        return {"after_id": after_id + inspected, "job_ids": [], "inspected": inspected, "yielded": inspected < limit}

    def score(db, *, stock_id, **_):
        current.append(stock_id)
        clock[0] += 5
        return harness.score.return_value

    monkeypatch.setattr(program, "resume_ready_analyses", recovery)
    harness.score.side_effect = score
    first = harness.run()
    assert current and old and first["performance"]["stages"]["program_recovery"]["elapsed_seconds"] >= 12
    cursor = harness.read()["program_analysis_recovery_cursor"]
    assert cursor == old[-1]
    harness.now += timedelta(minutes=5)
    harness.run()
    assert old[-1] > cursor and old == list(range(1, old[-1] + 1))


def test_backlogged_details_reserve_time_after_recovery_turn(harness, monkeypatch):
    import time
    from app.jobs import tw_program_nomination as program
    policy = observation.TaiwanObservationSettings(automatic_analysis=True, screening={"quality": {}})
    monkeypatch.setattr(observation, "read_settings", lambda *a, **kw: policy)
    harness.symbols = ["2330", "2303", "3711", "1309", "0050"]
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    state = harness.read()
    for item in state["deferred"].values():
        item.update(source_change_pending=True, next_check_at=None)
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    harness.now += timedelta(minutes=5)
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 3)
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_time_budget_seconds", 60)
    clock, calls = [0.0], []
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler, "perf_counter", lambda: clock[0])
    def recovery(db, *, limit, after_id, should_yield, **_):
        inspected = 0
        while inspected < limit and not should_yield(inspected):
            calls.append("recovery")
            clock[0] += 12
            inspected += 1
        return {"after_id": after_id + inspected, "job_ids": [], "inspected": inspected, "yielded": inspected < limit}
    def score(db, **_):
        calls.append("score")
        clock[0] += 16
        return harness.score.return_value
    monkeypatch.setattr(program, "resume_ready_analyses", recovery)
    harness.score.side_effect = score
    harness.run()
    assert calls == ["recovery", "score", "score", "score"]


def test_single_recovery_overrun_leaves_next_tick_to_current_obligation(harness, monkeypatch):
    import time
    from app.jobs import tw_program_nomination as program
    policy = observation.TaiwanObservationSettings(automatic_analysis=True, screening={"quality": {}})
    monkeypatch.setattr(observation, "read_settings", lambda *a, **kw: policy)
    clock, order = [0.0], []
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler, "perf_counter", lambda: clock[0])
    def recovery(db, *, after_id, **kwargs):
        clock[0] += 65
        order.append(("old", after_id))
        return {"after_id": after_id + 1, "job_ids": [], "inspected": 1, "yielded": True}
    monkeypatch.setattr(program, "resume_ready_analyses", recovery)
    harness.score.side_effect = lambda *a, **kw: order.append(("current", kw["stock_id"])) or harness.score.return_value
    harness.run()
    assert order == [("old", 0)]
    harness.now += timedelta(minutes=5)
    harness.run()
    assert order[1:] == [("current", "2330"), ("old", 1)]


def test_scheduled_pass_can_drain_accepted_universe_before_next_poll(harness, monkeypatch):
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.symbols = ["2330", "2303", "3711"]
    harness.score.return_value = {"decision_usable": True, "qualified_directions": [], "missing": []}
    results = [scheduler.run_taiwan_mid_swing_research(now=harness.now, scheduled=True) for _ in harness.symbols]
    assert [item["continue_accepted_work"] for item in results] == [True, True, False]
    assert results[-1]["progress"]["valid_no_setup_current"] == 3
    assert harness.score.call_count == 3
    assert scheduler.run_taiwan_mid_swing_research(now=harness.now, scheduled=True)["reason"] == "NEXT_SCHEDULER_WINDOW"


def test_original_cron_rearms_after_execution_and_returns_to_calendar(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    from threading import Event
    from datetime import timezone
    ran = []
    done = Event()
    def run(*, scheduled):
        ran.append(scheduled)
        if len(ran) == 2:
            done.set()
        return {"continue_accepted_work": len(ran) == 1}
    monkeypatch.setattr(scheduler, "run_taiwan_mid_swing_research", run)
    cron = BackgroundScheduler(timezone="Asia/Taipei")
    assert scheduler._add_taiwan_mid_swing_research_job(cron)
    cron.start(paused=True)
    try:
        cron.modify_job("taiwan_mid_swing_research", next_run_time=datetime.now(timezone.utc))
        cron.resume()
        assert done.wait(8) and ran == [True, True]
        assert len(cron.get_jobs()) == 1
        assert cron.get_job("taiwan_mid_swing_research").next_run_time > datetime.now(timezone.utc)
    finally:
        cron.shutdown()


def test_typed_config_and_request_horizon_40(harness, monkeypatch):
    for name in Settings.model_fields:
        if "mid_swing" in name or name == "enable_taiwan_swing_research_scheduler":
            monkeypatch.delenv(name.upper(), raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.enable_taiwan_mid_swing_research_scheduler
    assert defaults.taiwan_mid_swing_closed_day_continuation
    assert "enable_taiwan_swing_research_scheduler" not in Settings.model_fields
    assert defaults.taiwan_mid_swing_research_horizon_sessions == 20
    monkeypatch.setenv("TAIWAN_MID_SWING_RESEARCH_HORIZON_SESSIONS", "40")
    monkeypatch.setenv("TAIWAN_MID_SWING_RESEARCH_LOT_SIZE", "1")
    configured = Settings(_env_file=None)
    assert configured.taiwan_mid_swing_research_horizon_sessions == 40
    assert configured.taiwan_mid_swing_research_lot_size == 1
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_research_horizon_sessions", 40)
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_research_risk_budget_twd", Decimal("3456"))
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_research_lot_size", 1)
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_research_atr_multiple", Decimal("1.5"))
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_research_entry_validity_sessions", 7)
    harness.run()
    for request in harness.requests:
        assert request.strategy_profile == "mid_swing" and request.horizon_sessions == 40
        assert request.risk.risk_budget_twd == 3456 and request.risk.lot_size == 1
        assert request.risk.atr_multiple == Decimal("1.5") and request.entry_validity_sessions == 7
        assert request.detail_request(("2330",)).horizon_sessions == 10
    for field, value in {"horizon_sessions": 15, "risk_budget_twd": "NaN", "lot_size": 500,
                         "atr_multiple": 0, "entry_validity_sessions": 21, "max_notional_twd": 0}.items():
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{"taiwan_mid_swing_research_" + field: value})


def test_observation_stage_never_waits_for_price_maps(harness):
    result = harness.run()
    assert result["data_blocked"] == 1 and result["created"] == 0
    assert result["quality_status"] != "complete" and result["execution_ready"] is False
    assert result["strategy_profile"] == "mid_swing" and result["research_only"]
    assert result["sample_only"] and not result["progress"]["research_work_complete"]
    assert result["progress"]["eligible_detail_remaining"] == 1
    assert result["progress"]["data_blocked"] == 1
    assert harness.publications == []
    harness.score.assert_called_once()
    assert harness.read()["deferred"]["2330"]["research_attempts"] == 1
    harness.repair.assert_not_called()  # Current completed daily observations need no weekly repair.
    readiness.repair_taiwan_middle_gaps.assert_not_called()


def test_mid_history_continuation_does_not_spend_research_attempts(harness):
    usable = harness.score.return_value
    harness.score.side_effect = lambda *a, **kw: ({**usable, "decision_usable": False}
        if harness.repair.return_value.get("pending") else usable)
    harness.repair.return_value = {"status": "continued", "pending": True, "job_id": 17}
    for _ in range(4):
        harness.run()
        row = harness.read()["deferred"]["2330"]
        assert row["reason"] == "MID_SWING_HISTORY_REPAIR_PENDING"
        assert row["research_attempts"] == 0 and row["repair"]["job_id"] == 17
        assert row["operation_pending"]
        harness.now += timedelta(minutes=5)
    assert not harness.publications
    harness.discover.assert_not_called()
    harness.repair.return_value = {"status": "ready", "pending": False}
    harness.run()
    assert harness.discover.call_count == 1
    assert harness.read()["deferred"]["2330"]["research_attempts"] == 1


def test_mid_history_cooldown_is_not_polled_each_tick(harness):
    harness.score.return_value = {"decision_usable": False, "qualified_directions": [], "missing": ["DAILY_HISTORY_GAP"]}
    retry = (harness.now + timedelta(hours=6)).isoformat()
    harness.repair.return_value = {"status": "cooldown_or_exhausted", "pending": True,
                                   "job_id": 17, "next_retry_at": retry}
    harness.run()
    assert harness.read()["deferred"]["2330"]["next_check_at"] == retry
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.repair.call_count == 1
    assert not harness.publications


def test_policy_upgrade_probes_entire_frozen_universe_and_retries_unread_headers(harness):
    symbols = [str(1000 + n) for n in range(177)]
    pending = {"reason": "MID_SWING_HISTORY_REPAIR_PENDING", "operation_pending": True,
               "next_check_at": (harness.now + timedelta(hours=1)).isoformat()}
    state = {"universe_stock_ids": symbols, "readiness_policy": "next", "version_sweep_policy": "prior",
             "version_probe_cursor": 53, "cursor": len(symbols), "deferred": {
                 s: {"reason": "DATA_BLOCKED", "research_evaluated": True, "research_attempts": 4,
                     "prefilter_passed": True, "input_revision": "old"} for s in symbols}}
    state["deferred"][symbols[0]].update(pending)
    reader = Mock(side_effect=TimeoutError("headers unavailable"))
    def probe():
        scheduler._probe_taiwan_swing_versions(state, CUTOFF, harness.now, source_versions=reader)
        return state["last_version_probe"]
    assert probe()["error"].startswith("TimeoutError") and state["version_probe_cursor"] == 53
    assert state["version_sweep_policy"] == "prior"
    reader.side_effect = lambda basis, selected: {s: "new" if s == symbols[-1] else "old" for s in selected}
    report = probe()
    assert report["examined"] == 177 and set(report["stock_ids"]) == set(symbols[1:])
    assert report["changed"] == [symbols[-1]] and state["version_sweep_policy"] == "next"
    tail = state["deferred"][symbols[-1]]
    assert tail["research_attempts"] == 4 and scheduler._taiwan_accepted_detail_ready(tail, harness.now)
    assert not scheduler._taiwan_accepted_detail_ready(state["deferred"][symbols[0]], harness.now)
    assert not probe()["policy_sweep"] and state["last_version_probe"]["examined"] == 50


def test_old_policy_checkpoint_rechecks_without_resetting_cursor_or_attempts(harness):
    harness.run()
    state = harness.read()
    state.pop("readiness_policy")
    state["version_probe_cursor"] = 900
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    harness.versions = "history-policy-v2"
    harness.now += timedelta(minutes=5)
    harness.repair.return_value = {"status": "active", "pending": True, "job_id": 17}
    harness.score.return_value = {"decision_usable": False, "qualified_directions": [], "missing": ["DAILY_HISTORY_GAP"]}
    harness.run()
    after = harness.read()
    assert after["cursor"] == state["cursor"]
    assert after["deferred"]["2330"]["research_attempts"] == 1
    assert after["last_version_probe"]["changed"] == ["2330"]
    assert after["readiness_policy"] == history_repair.MID_SWING_READINESS_POLICY


@pytest.mark.parametrize("change,expected_attempts", [("hint", 1), ("inputs", 2), ("directions", 2)])
def test_policy_sweep_checks_actual_evidence_during_the_detail_turn(harness, monkeypatch, change, expected_attempts):
    def score(*args, **kwargs):
        return {"decision_usable": True, "missing": [], "dependency_fingerprint": fingerprint,
                "qualified_directions": list(directions)}
    fingerprint, directions = "original", []
    harness.score.side_effect = score
    harness.run()
    prior = harness.read()["deferred"]["2330"]
    assert prior["detail_outcome"] == "valid_no_setup"
    if change == "inputs":
        fingerprint = "corrected"
    if change == "directions":
        directions = ["long"]
    state = harness.read()
    state.pop("version_sweep_policy")
    scheduler._write_taiwan_swing_checkpoint(harness.path(), state)
    expensive = Mock(side_effect=AssertionError("full-universe header sweep performed an individual research read"))
    monkeypatch.setattr(observation, "_evaluate_screening", expensive)
    harness.versions = "next-header"
    harness.now += timedelta(minutes=5)
    harness.run()
    current = harness.read()
    item = current["deferred"]["2330"]
    expensive.assert_not_called()
    assert current["last_version_probe"]["changed"] == ["2330"]
    assert harness.score.call_count == 2 and item["research_attempts"] == expected_attempts
    assert not item["source_change_pending"] and item["input_revision"] == "next-header"
    if change == "hint":
        assert item["evaluated_at"] == prior["evaluated_at"]
        assert item["version_recheck_reason"] == "EQUIVALENT_RESEARCH_INPUTS"
        assert current["last_result"]["performance"]["stage_counts"]["equivalent_results"] == 1
    else:
        assert item["evaluated_at"] != prior["evaluated_at"]


@pytest.mark.parametrize("status", ["owner_denied", "cooldown_or_exhausted", "not_repairable"])
def test_mid_terminal_repair_still_requires_research_evidence(harness, status):
    harness.repair.return_value = {"status": status, "pending": False}
    harness.run()
    row = harness.read()["deferred"]["2330"]
    assert row["reason"] == "DATA_BLOCKED" and not row["operation_pending"]
    assert row["reason_codes"] == ["WEEKLY_SNAPSHOT_MISSING"]


def test_daily_checkpoint_is_never_read_or_mutated_and_mid_resumes(harness, monkeypatch):
    daily = harness.path().parents[1] / f"{harness.now.date()}.json"
    daily.parent.mkdir(parents=True)
    original = '{"version":"tw.swing.rotation.v1","cursor":999}'
    daily.write_text(original, encoding="utf-8")
    harness.symbols = [str(1000 + i) for i in range(120)]
    monkeypatch.setattr(scheduler, "_read_taiwan_swing_released", lambda *a: (set(), {}))
    assert harness.run()["status"] == "WAIT_DATA"
    assert harness.read()["cursor"] == 50
    harness.now += timedelta(minutes=5)
    assert harness.run()["status"] == "WAIT_DATA"
    after = harness.read()
    assert after["cursor"] == 75
    assert len(after["last_batch"]["due_stock_ids"]) == len(after["last_batch"]["new_stock_ids"]) == 25
    assert daily.read_text(encoding="utf-8") == original
    assert not harness.requests and not harness.publications
    assert harness.run()["reason"] == "NEXT_SCHEDULER_WINDOW"


def test_one_slot_alternates_waiting_and_unvisited_symbols(harness, monkeypatch):
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.symbols = ["2330", "3028", "2303"]
    monkeypatch.setattr(scheduler, "_read_taiwan_swing_released", lambda *a: (set(), {}))
    for cursor in (1, 1, 2, 2, 3):
        harness.run()
        assert harness.read()["cursor"] == cursor
        harness.now += timedelta(minutes=5)


@pytest.mark.parametrize("change", ["profile", "basis", "risk", "horizon"])
def test_incompatible_checkpoint_blocks_without_overwrite(harness, monkeypatch, change):
    harness.run()
    state = harness.read()
    if change == "profile":
        state["version"] = "tw.swing.rotation.v1"
    elif change == "basis":
        state["basis_trade_date"] = "2026-10-26"
    elif change == "risk":
        monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_research_risk_budget_twd", Decimal("1"))
    else:
        monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_research_horizon_sessions", 40)
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    before = harness.path().read_bytes()
    harness.now += timedelta(minutes=5)
    assert harness.run()["reason"] == "CHECKPOINT_CONTRACT_MISMATCH"
    assert harness.path().read_bytes() == before


def test_rollover_starts_new_basis_and_preserves_old_work_for_rotation(harness, monkeypatch):
    harness.symbols = [str(1000 + i) for i in range(60)]
    monkeypatch.setattr(scheduler, "_read_taiwan_swing_released", lambda *a: (set(), {}))
    harness.run()
    old_path = harness.path()
    harness.now += timedelta(days=1)
    harness.run()
    old = json.loads(old_path.read_text())
    assert old["status"] != "ROLLED_OVER" and old["basis_trade_date"] != harness.read()["basis_trade_date"]
    assert old["next_action"] == "CONTINUE_ORIGINAL_BASIS_IN_ROTATION"
    assert harness.read()["universe_stock_ids"][0] == "1050"
    assert not harness.requests and not harness.publications


@pytest.mark.parametrize("pending", [["weekly"], ["daily", "monthly"]])
def test_missing_price_maps_do_not_restart_observation_scoring(harness, pending):
    harness.pending = pending
    for _ in range(3):
        harness.run()
        saved = harness.read()["deferred"]["2330"]
        assert saved["research_attempts"] == 1 and saved["research_evaluated"]
        harness.now += timedelta(minutes=5)
    assert harness.discover.call_count == 1 and not harness.publications


def test_each_changed_revision_rechecks_without_a_daily_attempt_cutoff(harness):
    harness.run()
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 1
    harness.versions = "weekly-v2"
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 2
    harness.versions = "monthly-v3"
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 3
    assert harness.read()["deferred"]["2330"]["version_recheck_reason"] == "SOURCE_VERSION_REEVALUATED"
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 3  # Unchanged substantive results remain stable.


def test_time_budget_after_scoring_saves_completed_work_before_yield(harness, monkeypatch):
    import time
    elapsed = [0]
    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])
    def slow(*args, **kw):
        elapsed[0] = 61
        return harness.score.return_value
    harness.score.side_effect = slow
    harness.run()
    harness.discover.assert_called_once()
    assert harness.read()["deferred"]["2330"]["research_evaluated"]
    assert harness.read()["deferred"]["2330"]["research_attempts"] == 1


def test_snapshot_migration_is_not_an_observation_dependency(harness, monkeypatch):
    publication = Mock(side_effect=AssertionError("Observation must not publish Price Maps"))
    monkeypatch.setattr(producer, "produce_taiwan_price_map_snapshots", publication)
    harness.run()
    publication.assert_not_called()
    harness.discover.assert_called_once()


def test_observation_cutoff_is_after_scoring_in_same_session(harness, monkeypatch):
    started = harness.now
    def scored(*args, **kw):
        harness.now += timedelta(seconds=3)
        return harness.score.return_value
    harness.score.side_effect = scored
    harness.run()
    request = harness.discover.call_args.args[1]
    assert request.requested_at == harness.now > started
    assert request.as_of_trade_date == harness.now.date()
    assert harness.read()["last_batch"]["cutoff"] == harness.now.isoformat()


def test_transient_discovery_error_remains_recoverable_after_two_attempts(harness):
    harness.discover.side_effect = TimeoutError("fixture timeout")
    harness.run()
    assert harness.read()["deferred"]["2330"]["retryable"]
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.read()["deferred"]["2330"]["research_attempts"] == 2
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 3
    assert harness.read()["status"] != "completed"


def test_crash_after_claim_keeps_profile_cursor_and_resumes(harness, monkeypatch):
    writer = scheduler._write_taiwan_swing_checkpoint
    def crash(path, state):
        writer(path, state)
        raise RuntimeError("after claim")
    monkeypatch.setattr(scheduler, "_write_taiwan_swing_checkpoint", crash)
    with pytest.raises(RuntimeError, match="after claim"):
        harness.run()
    assert harness.read()["cursor"] == 1 and harness.read()["deferred"]["2330"]["operation_pending"]
    monkeypatch.setattr(scheduler, "_write_taiwan_swing_checkpoint", writer)
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.read()["cursor"] == 1 and harness.discover.call_count == 1


@pytest.mark.parametrize("polled", [False, True], ids=["next-window", "waiting-source"])
def test_rotation_returns_to_current_accepted_work_after_waiting_historical_turn(harness, monkeypatch, polled):
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.symbols = ["2330", "2303", "3711"]
    harness.score.return_value = {"decision_usable": True, "qualified_directions": [], "missing": []}
    def run():
        return scheduler.run_taiwan_mid_swing_research(now=harness.now, scheduled=True)
    assert run()["continue_accepted_work"]
    current = harness.path()
    from app.market.trading_calendar import previous_taiwan_trading_day
    prior = previous_taiwan_trading_day(CUTOFF, include_value=False)
    old = harness.read()
    old.update(basis_trade_date=str(prior), status="partial")
    old["last_result"]["continue_accepted_work"] = False
    if polled:
        old["last_tick_at"] = (harness.now - timedelta(minutes=6)).isoformat()
        old["cursor"] = len(old["universe_stock_ids"])
        item = old["deferred"]["2330"]
        item.update(reason="MID_SWING_HISTORY_REPAIR_PENDING", operation_pending=True,
                    next_check_at=(harness.now + timedelta(minutes=20)).isoformat())
    historical = current.with_name(f"{prior}.json")
    scheduler._write_taiwan_swing_checkpoint(historical, old)
    cursor = current.with_name("basis-rotation.json")
    rotation = json.loads(cursor.read_bytes())
    rotation["next_historical"] = True
    scheduler._write_taiwan_swing_checkpoint(cursor, rotation)
    harness.now += timedelta(minutes=1)
    waiting = run()
    expected_reason = "NO_DUE_RESEARCH_ITEMS" if polled else "NEXT_SCHEDULER_WINDOW"
    assert waiting["basis_trade_date"] == str(prior) and waiting["reason"] == expected_reason
    assert waiting["continue_accepted_work"] and waiting["resume_accepted_path"] == current.name
    assert run()["progress"]["valid_no_setup_current"] == 2
    assert not run()["continue_accepted_work"]
    assert harness.score.call_count == 3
    saved = json.loads(historical.read_bytes())
    assert saved["last_tick_at"] == (harness.now.isoformat() if polled else old["last_tick_at"])


def test_returned_historical_work_preserves_the_next_historical_turn(harness, monkeypatch):
    from app.market.trading_calendar import previous_taiwan_trading_day
    harness.symbols = ["2330", "2303", "3711", "2327"]
    harness.score.return_value = {"decision_usable": True, "qualified_directions": [], "missing": []}
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    def run():
        return scheduler.run_taiwan_mid_swing_research(now=harness.now, scheduled=True)
    first = run()
    assert first["continue_accepted_work"]
    current = harness.path()
    recent = previous_taiwan_trading_day(CUTOFF, include_value=False)
    oldest = previous_taiwan_trading_day(recent, include_value=False)
    for day in (oldest, recent):
        historical = harness.read()
        historical.update(basis_trade_date=str(day), status="partial")
        scheduler._write_taiwan_swing_checkpoint(current.with_name(f"{day}.json"), historical)
    state = harness.read()
    state["last_result"]["continue_accepted_work"] = False
    scheduler._write_taiwan_swing_checkpoint(current, state)
    rotation_path = current.with_name("basis-rotation.json")
    scheduler._write_taiwan_swing_checkpoint(rotation_path, {"next_historical": True})
    harness.now += timedelta(minutes=1)
    a = run()
    assert a["basis_trade_date"] == str(oldest) and a["continue_accepted_work"]
    c = run()
    assert c["reason"] == "NEXT_SCHEDULER_WINDOW" and c["resume_accepted_path"] == f"{oldest}.json"
    resumed = run()
    assert resumed["basis_trade_date"] == str(oldest) and resumed["continue_accepted_work"]
    b = run()
    assert b["basis_trade_date"] == str(recent) and b["progress"]["valid_no_setup_current"] == 2


def test_0800_after_scoring_rolls_over_old_basis(harness, monkeypatch):
    def late(*args, **kw):
        harness.now = harness.now.replace(hour=8) + timedelta(days=1)
        return harness.score.return_value
    harness.score.side_effect = late
    original_path = harness.path()
    harness.run()
    harness.discover.assert_not_called()
    state = json.loads(original_path.read_text())
    assert state["deferred"]["2330"]["reason"] == "BASIS_ROLLED_OVER"


def test_mid_swing_overnight_keeps_previous_checkpoint(harness):
    harness.repair.return_value = {"status": "active", "pending": True, "job_id": 17}
    harness.run()
    previous_basis = harness.now.date().isoformat()
    old_checkpoint = harness.path()
    harness.now = (harness.now + timedelta(days=1)).replace(hour=0, minute=5)
    after_midnight = harness.run()
    assert after_midnight["basis_trade_date"] == previous_basis
    assert json.loads(old_checkpoint.read_text())["last_tick_at"] == harness.now.isoformat()
    assert not harness.path().exists(), "overnight must not create the next trading day's checkpoint"
    harness.now = harness.now.replace(hour=7, minute=30)
    assert harness.run()["basis_trade_date"] == previous_basis
    harness.now += timedelta(minutes=1)
    assert harness.run()["reason"] == "OUTSIDE_RESEARCH_WINDOW"


def test_mid_swing_friday_to_saturday_overnight_basis(harness):
    harness.now = datetime(2026, 11, 13, 18, tzinfo=TAIWAN_TZ)
    harness.repair.return_value = {"status": "active", "pending": True, "job_id": 17}
    harness.run()
    friday_checkpoint = harness.path()
    harness.now = datetime(2026, 11, 14, 7, 30, tzinfo=TAIWAN_TZ)
    assert harness.run()["basis_trade_date"] == "2026-11-13"
    assert friday_checkpoint.exists()
    assert not harness.path().exists()


def test_mid_swing_legacy_cron_ends_at_0730_when_continuation_disabled(monkeypatch):
    fake_scheduler = Mock()
    monkeypatch.setattr(scheduler.settings, "enable_taiwan_mid_swing_research_scheduler", True)
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_closed_day_continuation", False)
    for interval in (5, 10):
        monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_interval_minutes", interval)
        assert scheduler._add_taiwan_mid_swing_research_job(fake_scheduler)
        trigger = fake_scheduler.add_job.call_args.kwargs["trigger"]
        def next_at(day, hour, minute):
            moment = datetime(2026, 11, day, hour, minute, tzinfo=TAIWAN_TZ)
            return trigger.get_next_fire_time(None, moment - timedelta(seconds=1))
        assert next_at(13, 15, 45) == datetime(2026, 11, 13, 15, 45, tzinfo=TAIWAN_TZ)
        first_overnight_minute = 0 if interval == 5 else 5
        assert next_at(14, 0, first_overnight_minute) == datetime(
            2026, 11, 14, 0, first_overnight_minute, tzinfo=TAIWAN_TZ)
        assert next_at(14, 7, 30) == datetime(2026, 11, 14, 7, 30, tzinfo=TAIWAN_TZ)
        assert trigger.get_next_fire_time(None, datetime(2026, 11, 14, 7, 31, tzinfo=TAIWAN_TZ)) == datetime(
            2026, 11, 16, 15, 45, tzinfo=TAIWAN_TZ)


@pytest.mark.parametrize("moment,basis", [
    (datetime(2026, 11, 14, 15, 40, tzinfo=TAIWAN_TZ), "2026-11-13"),
    (datetime(2026, 11, 15, 10, tzinfo=TAIWAN_TZ), "2026-11-13"),
    (datetime(2026, 11, 16, 7, 30, tzinfo=TAIWAN_TZ), "2026-11-13"),
    (datetime(2026, 1, 1, 12, tzinfo=TAIWAN_TZ), "2025-12-31"),
])
def test_closed_day_uses_completed_session_and_real_cutoff(harness, moment, basis):
    harness.score.return_value = {"decision_usable": False, "qualified_directions": [], "missing": ["DAILY_HISTORY_GAP"]}
    harness.now = moment
    harness.repair.return_value = {"status": "active", "pending": True, "job_id": 17}
    result = harness.run()
    assert result["basis_trade_date"] == basis
    assert harness.requests and all(str(r.as_of_trade_date) == basis for r in harness.requests)
    assert all(r.requested_at == moment for r in harness.requests)
    path = harness.path().with_name(f"{basis}.json")
    state = json.loads(path.read_text())
    assert state["last_tick_at"] == moment.isoformat()
    assert state["deferred"]["2330"]["repair"]["job_id"] == 17
    assert not harness.path().exists(), "a closure must not create its own trading-session checkpoint"


def test_weekend_reuses_friday_checkpoint_without_research_replay(harness):
    harness.now = datetime(2026, 11, 13, 18, tzinfo=TAIWAN_TZ)
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    friday_path = harness.path()
    for day in (14, 15):
        harness.now = datetime(2026, 11, day, 12, tzinfo=TAIWAN_TZ)
        assert harness.run()["basis_trade_date"] == "2026-11-13"
        saved = json.loads(friday_path.read_text())
        assert saved["last_tick_at"] == harness.now.isoformat()
        assert saved["deferred"]["2330"]["research_attempts"] == 1
        assert not harness.path().exists()
    assert harness.discover.call_count == 1
    assert harness.run()["reason"] == "NEXT_SCHEDULER_WINDOW"


@pytest.mark.parametrize("missing_year", [2025, 2026])
def test_closed_day_requires_current_and_basis_calendar(harness, monkeypatch, missing_year):
    from app.market import trading_calendar
    monkeypatch.setattr(trading_calendar, "has_taiwan_calendar_year", lambda year: year != missing_year)
    harness.now = datetime(2026, 1, 1, 12, tzinfo=TAIWAN_TZ)
    assert harness.run()["reason"] == "NO_VERIFIED_TRADING_SESSION"
    harness.score.assert_not_called()
    harness.repair.assert_not_called()
    scheduler.SessionLocal.assert_not_called()


@pytest.mark.parametrize("hour,minute", [(7, 35), (10, 0), (15, 30)])
def test_continuation_does_not_admit_trading_day_daytime(harness, hour, minute):
    harness.now = datetime(2026, 11, 16, hour, minute, tzinfo=TAIWAN_TZ)
    assert harness.run()["status"] in {"DEFER", "WAIT_RELEASE"}
    harness.score.assert_not_called()
    harness.repair.assert_not_called()
    scheduler.SessionLocal.assert_not_called()


@pytest.mark.parametrize("interval", [5, 10])
def test_closed_day_cron_includes_weekends_and_weekday_holidays(monkeypatch, interval):
    fake = Mock()
    monkeypatch.setattr(scheduler.settings, "enable_taiwan_mid_swing_research_scheduler", True)
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_closed_day_continuation", True)
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_interval_minutes", interval)
    scheduler._add_taiwan_mid_swing_research_job(fake)
    trigger = fake.add_job.call_args.kwargs["trigger"]
    for moment in (datetime(2026, 11, 14, 15, 45, tzinfo=TAIWAN_TZ),
                   datetime(2026, 11, 15, 10, 5, tzinfo=TAIWAN_TZ),
                   datetime(2026, 1, 1, 12, 5, tzinfo=TAIWAN_TZ)):
        assert trigger.get_next_fire_time(None, moment - timedelta(seconds=1)) == moment
        assert trigger.get_next_fire_time(moment, moment + timedelta(microseconds=1)) == moment + timedelta(minutes=interval)
    assert fake.add_job.call_args.kwargs["max_instances"] == 1

def valid_result(symbol, *, no_setup=False):
    return {"status": "ready", "created": 0, "deduplicated": 0, "data_blocked": 0,
        "candidates": [{"proposal": None, "reason_codes": ["NO_SETUP"]}],
        "coverage": {"quality_status": "complete"}, "mid_swing_coverage": {
            "considered": 2, "complete": True, "stock_considered": 1, "stock_valid_completed": 1,
            "stock_outcomes": {symbol: "valid_no_setup" if no_setup else "valid_completed"}}}


@pytest.mark.parametrize("old_receipt", [None, {"pending": True, "status": "budget_deferred"},
                                         {"pending": True, "status": "queued", "job_id": 123}])
def test_unread_direction_precedes_a_stable_result_recheck_but_does_not_discard_it(harness, monkeypatch, old_receipt):
    harness.symbols = ["2330", "3028"]
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    state = harness.read()
    state["deferred"]["3028"]["reason"] = (
        "ProgrammingError:(psycopg.errors.UndefinedFunction) operator does not exist: text = integer\n"
        "LINE 5: ...earch_proposal_list_revision.fields, $7::VARCHAR) = $8::INTE...")
    if old_receipt:
        state["deferred"]["3028"]["repair"] = old_receipt
    state["deferred"]["2330"].update(source_change_pending=True, next_check_at=None)
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.now += timedelta(minutes=5)
    assert harness.run()["selected"] == ["3028"]
    harness.now += timedelta(minutes=5)
    assert harness.run()["selected"] == ["2330"]


@pytest.mark.parametrize("prior_evaluated", [True, False])
def test_pg_direction_read_failure_reopens_only_its_own_symbol_and_preserves_receipts(harness, prior_evaluated):
    from hashlib import sha256
    harness.symbols = ["2330", "3028", "0050"]
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    state = harness.read()
    failure = ("ProgrammingError:(psycopg.errors.UndefinedFunction) operator does not exist: text = integer\n"
               "LINE 5: ...earch_proposal_list_revision.fields, $7::VARCHAR) = $8::INTE...")
    item = state["deferred"]["3028"]
    item.update(reason=failure, detail_outcome="data_blocked", research_evaluated=prior_evaluated,
                retryable=False, detail_pending=False, source_change_pending=False, next_check_at=None,
                observation_refs=[{"creation_id": "untouched", "revision_id": "frozen"}], program_analysis_jobs=[123])
    state["deferred"]["0050"]["reason"] = failure.replace("proposal_list_revision", "unrelated")
    if not prior_evaluated:
        state["completed_symbols"].remove("3028")
    original = json.dumps(state).encode()
    harness.path().write_bytes(original)
    harness.now += timedelta(minutes=5)
    harness.discover.reset_mock()
    result = harness.run()
    assert result["selected"] == ["3028"]
    assert harness.discover.call_count == 1
    after = harness.read()
    ledger, = after["direction_read_recovery"]
    assert ledger["symbols"] == ["3028"] and ledger["previous_completed_count"] == int(prior_evaluated)
    assert (harness.path().parent / ledger["original"]).read_bytes() == original
    assert ledger["sha256"] == sha256(original).hexdigest()
    assert after["deferred"]["3028"]["detail_outcome"] == "valid_no_setup"
    assert after["deferred"]["3028"]["observation_refs"] == item["observation_refs"]
    assert after["deferred"]["3028"]["program_analysis_jobs"] == [123]
    assert after["deferred"]["3028"]["research_attempts"] == item["research_attempts"] + 1
    assert after["completed_symbols"].count("3028") == 1
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 1 and len(harness.read()["direction_read_recovery"]) == 1


def test_pg_aborted_read_is_retried_without_input_change_and_not_completed(harness):
    from sqlalchemy.exc import ProgrammingError
    harness.discover.side_effect = ProgrammingError("SELECT ...", {}, ValueError("broken type"))
    harness.run()
    state = harness.read()
    item = state["deferred"]["2330"]
    assert not item["research_evaluated"] and "2330" not in state["completed_symbols"]
    assert item["retryable"] and item["detail_outcome"] == "technical_failure"
    assert state["progress"]["data_blocked"] == state["progress"]["valid_completed"] == 0
    harness.now += timedelta(minutes=5)
    harness.discover.side_effect = lambda db, request: valid_result("2330")
    harness.run()
    assert harness.read()["deferred"]["2330"]["detail_outcome"] == "valid_completed"


def test_multiple_pending_neighbours_do_not_cap_or_starve_ready_stocks(harness, monkeypatch):
    usable = harness.score.return_value
    harness.score.side_effect = lambda *a, **kw: ({**usable, "decision_usable": False} if kw["stock_id"] == "1309" else usable)
    harness.symbols = [str(1309 + i) for i in range(8)]
    harness.repair.side_effect = lambda db, **kw: ({"status": "active", "pending": True, "job_id": 17}
        if kw["stock_id"] == "1309" else {"status": "ready", "pending": False})
    publish = producer.produce_taiwan_price_map_snapshots
    def snapshots(**kwargs):
        return {"pending_timeframes": ["weekly"]} if kwargs["stock_ids"] == ("1310",) else publish(**kwargs)
    monkeypatch.setattr(producer, "produce_taiwan_price_map_snapshots", snapshots)
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    result = harness.run()
    assert [call.args[1].stock_ids[0] for call in harness.discover.call_args_list] == harness.symbols[1:]
    assert result["progress"]["unique_detail_attempted"] == result["progress"]["valid_completed"] == 7
    assert result["progress"]["valid_no_setup"] == 7 and result["progress"]["data_blocked"] == 0
    saved = harness.read()
    assert saved["deferred"]["1309"]["repair"]["job_id"] == 17
    assert saved["deferred"]["1310"]["research_attempts"] == 1
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 7  # stable ready results aren't recomputed


@pytest.mark.parametrize("busy", [False, True])
def test_evaluated_sample_only_is_not_stranded_after_eod_requalification(harness, busy):
    harness.discover.side_effect = lambda db, request: valid_result("2330")
    harness.run()
    state = harness.read()
    item = state["deferred"]["2330"]
    assert item["research_evaluated"]
    item.update(reason="RESEARCH_SAMPLE_ONLY", quality_status="partial",
                operation_pending=False, detail_pending=False, source_change_pending=False,
                retryable=False, next_check_at=None)
    if busy:
        item["reason"] = f"PermissionError:[WinError 5] denied: '{harness.path().stem}.tmp' -> '{harness.path().name}'"
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.read()["progress"]["eligible_detail_remaining"] == 0
    assert harness.discover.call_count == 2
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.discover.call_count == 2


def test_deadline_tail_and_legacy_sample_only_resume_across_days(harness, monkeypatch):
    import time
    harness.symbols = [str(1309 + i) for i in range(6)]
    elapsed = [0]
    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])
    def detail(db, request):
        elapsed[0] += 31
        return valid_result(request.stock_ids[0], no_setup=True)
    harness.discover.side_effect = detail
    harness.run()
    state = harness.read()
    assert harness.discover.call_count == 2
    assert all(state["deferred"][s]["detail_pending"] for s in harness.symbols[2:])
    # Exact legacy SAMPLE_ONLY shape: preserve cheap cursor and Job identity.
    for s in harness.symbols[2:]:
        state["deferred"][s].update(reason="RESEARCH_SAMPLE_ONLY", repair={"job_id": 18})
        state["deferred"][s].pop("detail_pending")
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    harness.now += timedelta(minutes=5)
    elapsed[0] = 0
    harness.run()
    assert [c.args[1].stock_ids[0] for c in harness.discover.call_args_list] == harness.symbols[:4]
    old_path = harness.path()
    harness.now += timedelta(days=1)
    elapsed[0] = 0
    harness.run()
    after = harness.read()
    assert after["universe_stock_ids"][:2] == harness.symbols[4:]
    assert all(after["deferred"][s]["prior_basis"]["repair"]["job_id"] == 18 for s in harness.symbols[4:])
    assert all(after["deferred"][s]["prior_basis"]["research_attempts"] == 0 for s in harness.symbols[4:])
    assert [c.args[1].stock_ids[0] for c in harness.discover.call_args_list][-2:] == harness.symbols[4:]
    assert all(c.args[1].as_of_trade_date == harness.now.date() for c in harness.discover.call_args_list[-2:])
    assert json.loads(old_path.read_text())["deferred"][harness.symbols[0]]["detail_outcome"] == "valid_no_setup"


def test_claim_crash_retains_multiple_unfinished_stocks(harness, monkeypatch):
    harness.symbols = [str(1309 + i) for i in range(5)]
    writer = scheduler._write_taiwan_swing_checkpoint
    def crash(path, state):
        writer(path, state)
        raise RuntimeError("after multi-stock claim")
    monkeypatch.setattr(scheduler, "_write_taiwan_swing_checkpoint", crash)
    with pytest.raises(RuntimeError):
        harness.run()
    saved = harness.read()
    assert len(saved["deferred"]) == 5 and all(item["research_attempts"] == 0 for item in saved["deferred"].values())
    monkeypatch.setattr(scheduler, "_write_taiwan_swing_checkpoint", writer)
    harness.now += timedelta(minutes=5)
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0])
    harness.run()
    assert {c.args[1].stock_ids[0] for c in harness.discover.call_args_list} == set(harness.symbols)


def test_session_and_release_skips_and_lock_release(harness, monkeypatch):
    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_closed_day_continuation", False)
    original = harness.now
    for now, expected in [(original.replace(hour=14), "WAIT_RELEASE"),
            (original.replace(hour=15, minute=30), "DEFER"),
            (datetime(2026, 10, 31, 18, tzinfo=TAIWAN_TZ), "NO_SESSION")]:
        assert scheduler.run_taiwan_mid_swing_research(now=now)["status"] == expected
    with scheduler._taiwan_swing_research_lock:
        assert harness.run()["reason"] == "RESEARCH_IN_FLIGHT"
        assert scheduler.run_taiwan_mid_swing_research(now=original)["reason"] == "RESEARCH_IN_FLIGHT"
    assert not harness.publications
    monkeypatch.setattr(tw_universe, "list_taiwan_stock_universe", Mock(side_effect=RuntimeError("fixture")))
    with pytest.raises(RuntimeError, match="fixture"):
        harness.run()
    assert not scheduler._taiwan_swing_research_lock.locked()


@pytest.mark.parametrize("weekly_available", [False, True])
def test_scheduler_real_nomination_weekly_gate_and_research_only(harness, engine, monkeypatch, weekly_available):
    # Real nomination + F01 + Journal math/persistence; all acquisition is injected.
    monkeypatch.setattr(nomination, "discover_trade_proposals", ORIGINAL_DISCOVER)
    item = _evidence("2330")
    install_nomination(monkeypatch, {"2330": item})
    monkeypatch.setattr(mid_swing, "read_period_maps", lambda *a: {"2330": {"weekly": period(item)}} if weekly_available else {})
    monkeypatch.setattr(scheduler, "SessionLocal", lambda: Session(engine))
    # This seam intentionally has only Journal tables. The newly explicit
    # independent revision read belongs to Foundation, not this math fixture.
    from app.market import price_map_snapshot_repository
    monkeypatch.setattr(price_map_snapshot_repository, "read_input_revisions", lambda db, ids: {symbol: 1 for symbol in ids})
    def detailed(db, *, request, **kw):
        return SimpleNamespace(status="ready", snapshot_id="fixture", feature_revision="fixture",
            coverage=SimpleNamespace(quality_complete=True, sample_only=True,
                                     model_dump=lambda **kw: {"quality_status": "complete"}),
            checkpoint=SimpleNamespace(model_dump=lambda **kw: {}), limitations=(),
            detail_batches=[SimpleNamespace(request=request.detail_request(request.stock_ids))])
    monkeypatch.setattr(nomination, "build_tw_swing_discovery_snapshot", detailed)
    result = harness.run()
    with Session(engine) as db:
        rows = db.execute(select(trade_journal.proposal_versions)).mappings().all()
    assert len(rows) == (1 if weekly_available else 0)
    assert result["created"] == len(rows) and result["execution_ready"] is False and result["research_only"]
    if not weekly_available:
        assert "WEEKLY_SNAPSHOT_MISSING" in harness.read()["deferred"]["2330"]["reason_codes"]
        assert result["quality_status"] != "complete"
    else:
        ref = harness.read()["last_batch"]["proposal_refs"][0]
        with Session(engine) as db:
            version = trade_journal.list_versions(db, creation_id=ref["creation_id"], as_of=REQUESTED_AT)[0]
        assert version.mid_swing.holding_sessions == 20 and version.strategy.version == mid_swing.STRATEGY_VERSION


def test_producer_continues_required_frames_and_never_admits_extra_repair(sessions, monkeypatch):
    with sessions() as db:
        seed(db)
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    for name in ("read_pending_historical_repair_stocks", "admit_taiwan_historical_input_repair",
                 "continue_existing_historical_input_repair"):
        monkeypatch.setattr(producer, name, Mock(side_effect=AssertionError("extra repair forbidden")))
    def build(**kw):
        return {**payload(stock_id=kw["stock_id"]), "structure_timeframe": kw["timeframe"]}
    args = dict(session_factory=sessions, builder=build, clock=lambda: NOW, stock_ids=("2330",),
                timeframes=("daily", "weekly", "monthly"), batch_size=1, allow_historical_repair=False)
    first = producer.produce_taiwan_price_map_snapshots(**args)
    assert first["pending_timeframes"] == ["monthly", "weekly"]
    second = producer.produce_taiwan_price_map_snapshots(**args)
    assert second["pending_timeframes"] == ["monthly"]
    third = producer.produce_taiwan_price_map_snapshots(**args)
    assert third["pending_timeframes"] == []
    assert all(r["attempted"] == 1 and r["repair_submitted"] == 0 for r in (first, second, third))
    assert producer.produce_taiwan_price_map_snapshots(**args)["skipped_reason_counts"] == {"current_published": 3}


def test_required_publication_reuses_current_daily_and_replaces_stale_periods(sessions, monkeypatch):
    from app.db.models import TaiwanPriceMapSnapshot
    from app.market.price_map_snapshot_repository import snapshot_matches, read_input_revisions
    from app.market.technical_parameters import get_technical_analysis_parameters
    with sessions() as db:
        seed(db, count=2)
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    builds = []
    def build(**kw):
        builds.append((kw["stock_id"], kw["timeframe"]))
        return {**payload(stock_id=kw["stock_id"]), "structure_timeframe": kw["timeframe"]}
    args = dict(session_factory=sessions, builder=build, clock=lambda: NOW,
                stock_ids=("2330", "2331"), timeframes=("daily", "weekly"),
                batch_size=4, allow_historical_repair=False)
    assert producer.produce_taiwan_price_map_snapshots(**args)["published"] == 4
    with sessions() as db:
        current = db.get(TaiwanPriceMapSnapshot, ("2331", "daily"))
        retained = (current.claim_token, current.payload_json, current.published_at)
        for symbol, timeframe in (("2330", "daily"), ("2330", "weekly"), ("2331", "weekly")):
            row = db.get(TaiwanPriceMapSnapshot, (symbol, timeframe))
            row.input_revision -= 1
            row.corporate_revision = "old-corp"
            row.basis_date = BASIS - timedelta(days=1)
            if timeframe == "daily":
                row.status = "partial"
                row.payload_json = json.dumps(dict(payload(stock_id=symbol), status="pending", structure_input_usable=False))
        db.commit()
    builds.clear()
    report = producer.produce_taiwan_price_map_snapshots(**args)
    assert set(builds) == {("2330", "daily"), ("2330", "weekly"), ("2331", "weekly")}
    assert report["published"] == 3 and report["pending_timeframes"] == []
    assert report["skipped_reason_counts"] == {"current_published": 1}
    with sessions() as db:
        current = db.get(TaiwanPriceMapSnapshot, ("2331", "daily"))
        assert (current.claim_token, current.payload_json, current.published_at) == retained
        revisions = read_input_revisions(db, ["2330", "2331"])
        for symbol in revisions:
            for timeframe in ("daily", "weekly"):
                row = db.get(TaiwanPriceMapSnapshot, (symbol, timeframe))
                assert row.status == "ready" and snapshot_matches(row,
                    input_revision=revisions[symbol], parameter_revision=get_technical_analysis_parameters().revision,
                    corporate_revision="corp", basis_date=BASIS)


def test_producer_active_lease_backoff_and_weekly_revision_token(sessions, monkeypatch):
    from app.db.models import TaiwanPriceMapSnapshot
    from app.market import price_map_snapshot_repository as repository
    from app.market.price_map_snapshot_transaction import claim_price_map_snapshot, fail_price_map_snapshot
    from app.market.technical_parameters import get_technical_analysis_parameters
    parameters = get_technical_analysis_parameters()
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    monkeypatch.setattr(repository, "read_price_map_external_revision", lambda: "corp")
    monkeypatch.setattr(scheduler, "SessionLocal", sessions)
    with sessions() as db:
        seed(db)
        token = claim_price_map_snapshot(db, stock_id="2330", timeframe="weekly", parameters=parameters,
            corporate_revision="corp", basis_date=BASIS, now=NOW)
        db.commit()
    daily_token = scheduler._taiwan_swing_source_versions(BASIS, ("2330",))
    mid_token = scheduler._taiwan_swing_source_versions(BASIS, ("2330",), timeframes=("daily", "weekly", "monthly"))
    args = dict(session_factory=sessions, builder=Mock(side_effect=AssertionError("not due")), clock=lambda: NOW,
                stock_ids=("2330",), timeframes=("weekly",), allow_historical_repair=False)
    active = producer.produce_taiwan_price_map_snapshots(**args)
    assert active["pending_timeframes"] == ["weekly"] and active["skipped_reason_counts"] == {"active_lease": 1}
    with sessions() as db:
        fail_price_map_snapshot(db, stock_id="2330", timeframe="weekly", token=token, now=NOW, error_code="fixture")
        db.commit()
    failed = producer.produce_taiwan_price_map_snapshots(**args)
    assert failed["pending_timeframes"] == ["weekly"] and failed["skipped_reason_counts"] == {"retry_not_due": 1}
    assert scheduler._taiwan_swing_source_versions(BASIS, ("2330",)) == daily_token
    assert scheduler._taiwan_swing_source_versions(BASIS, ("2330",), timeframes=("daily", "weekly", "monthly")) != mid_token


def test_no_detail_is_not_complete_mid_swing_coverage(monkeypatch):
    monkeypatch.setattr(nomination, "utc_now", lambda: REQUESTED_AT)
    monkeypatch.setattr(nomination, "build_tw_swing_discovery_snapshot", lambda *a, **kw: SimpleNamespace(
        status="ready", snapshot_id="empty", feature_revision="empty", limitations=(), detail_batches=[],
        checkpoint=SimpleNamespace(model_dump=lambda **kw: {}),
        coverage=SimpleNamespace(quality_complete=True, sample_only=True, model_dump=lambda **kw: {})))
    request = prefilter.SwingDiscoveryRequest(as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT,
        strategy_profile="mid_swing", horizon_sessions=20, risk={"risk_budget_twd": "12000"})
    result = nomination.discover_trade_proposals(MagicMock(), request)
    assert result["status"] == "partial" and result["mid_swing_coverage"]["complete"] is False
    assert result["mid_swing_coverage"]["considered"] == 0 and result["created"] == 0


def test_liquidity_exclusion_never_prepares_history_or_scores(harness, monkeypatch):
    original = prefilter.build_tw_swing_discovery_snapshot
    def excluded(db, **kwargs):
        result = original(db, **kwargs)
        for row in result.checkpoint.rows:
            row.status, row.turnover_twd = "excluded", 100_000
            row.reason_codes = (prefilter.SwingReason.LIQUIDITY_BELOW_MINIMUM,)
        return result
    monkeypatch.setattr(prefilter, "build_tw_swing_discovery_snapshot", excluded)
    result = harness.run()
    harness.repair.assert_not_called()
    harness.score.assert_not_called()
    harness.discover.assert_not_called()
    assert result["progress"]["prefilter_excluded"] == 1
    assert result["progress"]["detail_not_attempted"] == 0
    assert not harness.publications


@pytest.mark.parametrize("usable", [True, False])
def test_score_failure_never_publishes_maps_or_saves_observation(harness, usable):
    harness.score.return_value = {"decision_usable": usable, "qualified_directions": [],
        "signed_score": 25 if usable else None, "minimum_score": 50,
        "missing": [] if usable else ["WEEKLY_TECHNICAL_NOT_USABLE"]}
    result = harness.run()
    harness.discover.assert_not_called()
    assert not harness.publications and result["created"] == 0
    saved = harness.read()["deferred"]["2330"]
    assert saved["detail_outcome"] == ("valid_no_setup" if usable else "data_blocked")
    assert result["data_blocked"] == int(not usable)
    assert saved["research_attempts"] == 1


def test_changed_weights_reassess_only_qualified_liquidity(harness, monkeypatch):
    harness.score.return_value = {"decision_usable": True, "qualified_directions": [],
        "signed_score": 25, "minimum_score": 50, "missing": []}
    harness.run()
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.score.call_count == 1
    monkeypatch.setattr(observation, "read_settings", lambda db=None: observation.TaiwanObservationSettings(screening={"minimum_turnover_twd": 20}))
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.score.call_count == 2
    assert harness.read()["deferred"]["2330"]["research_attempts"] == 1


def test_known_old_checkpoint_is_retired_without_resuming_its_claims(harness):
    harness.run()
    old = harness.read()
    old["version"] = "tw.mid_swing.rotation.v1"
    old["deferred"]["2330"]["research_attempts"] = 2
    harness.path().write_text(json.dumps(old), encoding="utf-8")
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.read()["version"] == "tw.observation.rotation.v1"
    assert harness.read()["deferred"]["2330"]["research_attempts"] == 1
    retired = list((harness.path().parent / "retired").glob("*.json"))
    assert len(retired) == 1 and json.loads(retired[0].read_text())["deferred"]["2330"]["research_attempts"] == 2


def test_qualified_batch_is_queued_once_without_timer_side_throttling(harness):
    from app.jobs import tw_program_nomination as program
    harness.symbols = ["2330", "2317", "2303"]
    def saved(db, request):
        symbol = request.stock_ids[0]
        result = valid_result(symbol)
        result["candidates"] = [{"proposal": {"proposal": {"creation_id": symbol, "revision_id": "v1"}}, "reason_codes": []}]
        return result
    harness.discover.side_effect = saved
    harness.run()
    assert [call.args[1] for call in program.enqueue_analysis.call_args_list] == harness.symbols
    assert not harness.read()["deferred"]["2303"]["program_analysis_pending"]
    harness.now += timedelta(minutes=5)
    harness.versions = "new-input-same-frozen-observations"
    harness.run()
    assert [call.args[1] for call in program.enqueue_analysis.call_args_list] == harness.symbols
    assert not any(item["program_analysis_pending"] for item in harness.read()["deferred"].values())


def test_mixed_family_no_match_reopens_prior_terminal_general_checkpoint(harness, monkeypatch):
    from app.jobs import taiwan_historical_input_repair as repair
    screening = {"reversal":{"status":"data_blocked","reasons":["TW_ANALYSIS_PRICE_BASIS_UNRESOLVED"]},
        "trend":{"status":"data_blocked","reasons":["TW_TECHNICAL_SEED_VOLUME_MISSING"]},
        "range":{"status":"data_blocked","reasons":["DAILY_BASIS_MISMATCH"]},
        "volume":{"status":"no_match","reasons":["VOLUME_NO_MATCH"]}}
    harness.score.return_value.update(families=screening,qualified_directions=[],signals=[])
    harness.run()
    row=harness.read()["deferred"]["2330"]
    assert row["detail_outcome"]=="data_blocked" and row["quality_status"]=="partial"
    assert "TW_ANALYSIS_PRICE_BASIS_UNRESOLVED" in row["reason_codes"]
    assert repair.historical_repair_candidate({"missing": row["reason_codes"]})


def test_checkpoint_bytes_reject_nonfinite_and_keep_prior_state(tmp_path):
    path = tmp_path / "swing.json"
    original = {"caution": "NaN 與 Infinity 是文字", "items": [True, None, 1, 0.125]}
    scheduler._write_taiwan_swing_checkpoint(path, original)
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            scheduler._write_taiwan_swing_checkpoint(path, {"bad": [value]})
        assert json.loads(path.read_text(encoding="utf8")) == original


def test_checkpoint_reuses_only_unchanged_rows_and_remains_a_full_atomic_file(tmp_path):
    path = tmp_path / "page.json"
    saved = {"day_states": [{"receipt": '台股 "NaN" 及 Infinity'}, {"v": 3.25}]}
    state = {"before": 1, "deferred": {"1309": saved, "2330": {"stage": 1}, "0050": {}}, "after": []}
    unchanged = dict.fromkeys(["1309", "0050"])
    scheduler._write_taiwan_swing_checkpoint(path, state, unchanged=unchanged)
    cached = unchanged["1309"]
    assert cached and path.read_bytes() == scheduler._checkpoint_json(state)
    state["deferred"]["2330"]["stage"] = 2
    state["after"].append("admitted")
    scheduler._write_taiwan_swing_checkpoint(path, state, unchanged=unchanged)
    assert unchanged["1309"] is cached and "2330" not in unchanged
    prior = path.read_bytes()
    assert json.loads(prior) == state
    state["deferred"]["2330"]["stage"] = float("nan")
    with pytest.raises(ValueError):
        scheduler._write_taiwan_swing_checkpoint(path, state, unchanged=unchanged)
    assert path.read_bytes() == prior and not path.with_suffix(".tmp").exists()
    state["deferred"]["2330"]["stage"] = 3
    saved["program_analysis_jobs"] = [71]
    scheduler._write_taiwan_swing_checkpoint(path, state)
    assert json.loads(path.read_bytes()) == state


def test_interrupted_append_rotates_with_failed_reads_and_still_revalidates(harness, monkeypatch):
    harness.symbols = ["2330", "3028", "1309", "0050"]
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    state = harness.read()
    state["direction_read_recovery"] = [{"symbols": ["2330", "3028"]}]
    state.update(recheck_cursor=0, detail_cursor=0, completed_symbols=[])
    for symbol, item in state["deferred"].items():
        item.update(research_evaluated=False, detail_pending=True, reason="DETAIL_PENDING",
                    next_check_at=None, operation_pending=False)
        if symbol in {"1309", "0050"}:
            item.update(reason="RESEARCH_JOURNAL_WRITE_BUSY", retryable=True,
                        observation_assessment={**harness.score.return_value, "stock_id": symbol,
                            "settings_revision": state["observation_settings_revision"],
                            "basis_date": state["basis_trade_date"]})
    state["deferred"]["0050"]["next_check_at"] = (harness.now + timedelta(hours=1)).isoformat()
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 2)
    verify = Mock(return_value=None)
    monkeypatch.setattr(observation, "reusable_observation_assessment", verify)
    harness.score.reset_mock()
    harness.now += timedelta(minutes=5)
    assert harness.run()["selected"] == ["2330", "1309"]
    assert verify.call_count == 1 and verify.call_args.kwargs["stock_id"] == "1309"
    assert {call.kwargs["stock_id"] for call in harness.score.call_args_list} == {"2330", "1309"}
    harness.now += timedelta(minutes=5)
    assert harness.run()["selected"] == ["3028"]


def test_first_detail_does_not_wait_for_entire_version_sweep(harness, monkeypatch):
    harness.symbols = ["2330", "3028", "1309", "0050"]
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    state = harness.read()
    state.update(recheck_cursor=0, detail_cursor=0, completed_symbols=["2330", "3028"])
    for symbol in ("2330", "3028"):
        state["deferred"][symbol].update(source_change_pending=True, next_check_at=None)
    for symbol in ("1309", "0050"):
        state["deferred"][symbol].update(research_evaluated=False, detail_pending=True,
            research_attempts=0, reason="DETAIL_PENDING", next_check_at=None, operation_pending=False,
            prefilter_passed=True)
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.now += timedelta(minutes=5)
    assert harness.run()["selected"] == ["1309"]
    assert harness.read()["deferred"]["1309"]["research_evaluated"]
    harness.now += timedelta(minutes=5)
    assert harness.run()["selected"][0] in {"2330", "3028"}


def test_priority_turns_keep_handoff_unique_and_rotate_through_real_starts():
    turns = scheduler._taiwan_detail_turns(
        ["2330", "3028"], ["2330", "1101", "1102"], ["1101", "0050", "3008"], after="handoff")
    assert list(turns) == ["1101", "0050", "2330", "1102", "3008", "3028"]
    assert turns["2330"] == (2, "handoff")
    assert turns["1101"] == (0, "repair")


@pytest.mark.parametrize("size", [1, 4])
def test_due_repair_cannot_consume_every_slice_before_a_failed_read(harness, monkeypatch, size):
    import time

    harness.symbols = ["2330", "3028", "1309", "0050"]
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    checkpoint = harness.read()
    checkpoint["direction_read_recovery"] = [{"symbols": ["1309", "0050"]}]
    checkpoint.update(recheck_cursor=0, detail_cursor=0, completed_symbols=["2330", "3028"])
    for symbol in ("1309", "0050"):
        checkpoint["deferred"][symbol].update(research_evaluated=False, detail_pending=True,
            reason="DETAIL_PENDING", next_check_at=None, operation_pending=False)
    harness.path().write_text(json.dumps(checkpoint), encoding="utf-8")
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", size)
    monkeypatch.setattr(history_repair, "read_due_mid_swing_history_repairs",
                        lambda *a, **kw: {"stock_ids": ["2330", "3028"][:size], "after_stock": "3028"})
    elapsed = [0]
    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])

    def slow_repair(*args, **kwargs):
        elapsed[0] += 61
        return {"status": "ready", "pending": False}

    harness.repair.side_effect = slow_repair
    harness.score.reset_mock()
    harness.now += timedelta(minutes=5)
    assert harness.run()["selected"][0] == "2330"
    assert harness.read()["last_detail_turn"] == "repair"
    assert [c.kwargs["stock_id"] for c in harness.score.call_args_list] == ["2330"]
    harness.now += timedelta(minutes=5)
    assert harness.run()["selected"][0] == "1309"
    assert harness.score.call_args_list[1].kwargs["stock_id"] == "1309"
    assert harness.read()["deferred"]["1309"]["research_evaluated"]
    assert harness.read()["direction_read_recovery"] == checkpoint["direction_read_recovery"]
