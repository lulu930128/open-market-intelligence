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
def harness(tmp_path, monkeypatch):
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
    monkeypatch.setattr(scheduler, "SessionLocal", MagicMock())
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
    return state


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
    assert [j.id for j in jobs.get_jobs()] == ["taiwan_mid_swing_research"]
    job = jobs.get_jobs()[0]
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
    assert recovery.call_count == 1 and recovery.call_args.kwargs["limit"] == 10
    assert harness.read()["program_analysis_recovery_cursor"] == 77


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
    assert not result["sample_only"]  # The entire one-stock scope was evaluated, with a visible blocker.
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


@pytest.mark.parametrize("status", ["owner_denied", "cooldown_or_exhausted", "not_repairable"])
def test_mid_terminal_repair_still_requires_research_evidence(harness, status):
    harness.repair.return_value = {"status": status, "pending": False}
    harness.run()
    row = harness.read()["deferred"]["2330"]
    assert row["reason"] == "DATA_BLOCKED" and not row["operation_pending"]
    assert row["reason_codes"] == ["WEEKLY_SNAPSHOT_MISSING"]


def test_daily_checkpoint_is_never_read_or_mutated_and_mid_resumes(harness, tmp_path, monkeypatch):
    daily = tmp_path / "data/tw_swing_discovery_checkpoint" / f"{harness.now.date()}.json"
    daily.parent.mkdir(parents=True)
    original = '{"version":"tw.swing.rotation.v1","cursor":999}'
    daily.write_text(original, encoding="utf-8")
    harness.symbols = [str(1000 + i) for i in range(120)]
    monkeypatch.setattr(scheduler, "_read_taiwan_swing_released", lambda *a: (set(), {}))
    assert harness.run()["status"] == "WAIT_DATA"
    assert harness.read()["cursor"] == 50
    harness.now += timedelta(minutes=5)
    assert harness.run()["status"] == "WAIT_DATA"
    assert harness.read()["cursor"] == 90  # ten rechecks + forty fresh
    assert daily.read_text(encoding="utf-8") == original
    assert not harness.requests and not harness.publications
    assert harness.run()["reason"] == "NEXT_SCHEDULER_WINDOW"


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
