"""Real Candidate -> CLI -> Native Journal with fake broker and local evidence."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
import json
import pytest

from app.market.trading_calendar import next_taiwan_trading_day
from app.research.position_management import PositionManagementService, make_plan, completed_bar
from app.research.candidate_control import ControlUnavailable
from app.research.manual_desk_service import ManualDeskService
from app.market_data.contracts import Market, BarFinalization
from execution_runtime.strategy import managed_trigger
from execution_runtime.tests.fake_sdk import DAY, NOW
from execution_runtime.tests.test_strategy import idle
from execution_runtime.tests.test_priority_stop import market as protection_market
from execution_runtime.tests.test_carryover_inventory import inventory_session
from execution_runtime.tests.fake_sdk import FakeSession, ACCOUNT
from execution_runtime.runtime import ExecutionRuntime
from test_conditional_candidates import setup, invoke


def management():
    days, day = [], date.fromisoformat(DAY)
    for _ in range(24):
        days.append(day.isoformat())
        day = next_taiwan_trading_day(day)
    return dict(contract="omi.screening-management.v2", creation_id="research-3702", revision_id="revision-3702",
        holding_sessions=20, entry_validity_sessions=5, planned_trade_dates=days,
        holding_clock="actual_fill_inclusive", stop_policy="structural_buffered_price_touch",
        screening_management=dict(version=2, entry_atr=4.5862, close_invalidation_level=None,
            after_first_target="breakeven", trailing_atr=2.5, time_exit_sessions=None))


def bar(day=DAY, **changes):
    return dict(trade_date=day, end_at=day + "T13:30:00+08:00", available_at=day + "T16:00:00+08:00",
        received_at=day + "T16:00:00+08:00", revision="official-r1", source_ref="canonical:fixture",
        price_basis="raw", finalization="final", open="83.1", high="100", low="82", close="95", **changes)


def enter(setup, *, filled=True, policy_changes=None, symbol="TEST"):
    raw = dict(client_intent_id="management-local", symbol=symbol, action="Buy", condition="CASH", lot="Common",
        quantity_shares=1000, price="83.1", protection=dict(stop_loss="76.6", take_profit="110.5",
        exit_limit_price="76.6", enabled=True, research_management=management(), targets=[
            dict(price="95.8", fraction="0.5", limit_price="95.8"), dict(price="110.5", fraction="0.5", limit_price="110.5")]))
    raw["protection"]["research_management"]["screening_management"].update(policy_changes or {})
    policy = raw["protection"]["research_management"]
    raw["research_proposal"] = {key: policy[key] for key in ("creation_id", "revision_id")}
    version = NS(symbol=symbol, market="TW", deleted_at=None, calendar_verified=True,
        workflow_origin="AI_NOMINATION", revision_id=policy["revision_id"],
        mid_swing=NS(entry_validity_sessions=policy["entry_validity_sessions"]),
        planned_trade_dates=tuple(map(date.fromisoformat, policy["planned_trade_dates"])))
    # Supply the independent Research port; keep real revision, calendar and admission checks.
    with patch("app.research.trade_journal.list_versions", return_value=[version]):
        return send_entry(setup, raw, filled)


def send_entry(setup, raw, filled):
    row = invoke(setup, "create", raw, owner_id="MCP", manual_stage=True)
    with setup[0]() as db:
        service = setup[1](db)
        control = service.control
        service.control = lambda v: {**control(v), "session_date_matches": True,
            "research_management_contracts": ["omi.screening-management.v2"]} if v["operation"] == "status" else control(v)
        sent = service.send_staged(row["id"], expected_revision=row["revision"], expected_digest=row["digest"])
    runtime, sdk = setup[2:4]
    receipt = sent["manual_stage"]["submission"]["receipt"]
    if filled:
        sdk.event(sdk.broker.fill(receipt["execution"]["broker_order_id"], 1, "entry-fill", price="83.1"))
        idle(runtime)
    return row["id"], receipt["execution"]["strategy_id"], control


def observe(setup, stage_id, control, data=None):
    with setup[0]() as db:
        return PositionManagementService(db, control=control,
            evidence=lambda *a: (data or bar(), ()), clock=setup[2]._clock).observe(stage_id)


@pytest.mark.parametrize("overlap", [False, True])
def test_real_target_fill_daily_trailing_receipt_and_journal_replay(setup, overlap):
    stage_id, sid, control = enter(setup)
    runtime, sdk = setup[2:4]
    runtime.protection_market(sid, protection_market())
    idle(runtime)
    runtime.native_prices = True
    runtime._watch_strategy_prices()
    for i, price in enumerate(("90", "95.8")):
        runtime._native_price(dict(symbol="TEST", close=price, total_volume=i+1, datetime=NOW,
            delay_time="0.001", volume=1, suspend=False, simtrade=False, odd_lot=False), runtime.session.generation)
        idle(runtime)
    status = runtime.strategy_status(sid)
    child = status["exits"][0]
    assert child["quantity"] == 500
    # A target claim alone never arms breakeven/trailing.
    assert runtime.strategy_management(sid)["first_target_filled_at"] is None
    sdk.event(sdk.broker.fill(child["broker_order_id"], 500, "tp1-filled", stamp="100002", price="95.8"))
    idle(runtime)
    assert runtime.strategy_management(sid)["first_target_filled_at"] is not None, [(x["filled_shares"], x["fills"]) for x in runtime.strategy_status(sid)["exits"]]
    # TP2 is already prehung now. Carryover must have actual terminal evidence;
    # merely advancing a date never releases its still-possible broker quantity.
    runtime._clock = lambda: datetime.fromisoformat(DAY + "T17:00:00+08:00")
    second = runtime.strategy_status(sid)["exits"][1]["broker_order_id"]
    sdk.broker.order_rows.append(sdk.broker.row(second, "D", "133000"))
    runtime.query()
    # Prevent same-day TP rehang while recording the EOD terminal fact.
    idle(runtime)
    runtime._clock = lambda: datetime.fromisoformat(DAY + "T17:00:00+08:00")
    before = (len(sdk.broker.attempts), len(sdk.broker.cancels), sdk.query_count)
    result = observe(setup, stage_id, control)
    assert result["state"] == "APPLIED"
    view = runtime.strategy_management(sid)
    assert Decimal(view["management_state"]["stop_price"]) == Decimal("88.5")  # 100 - 4.5862 * 2.5, tick rounded down
    assert view["entry_price"] == "83.1"
    assert (len(sdk.broker.attempts), len(sdk.broker.cancels), sdk.query_count) == before
    with runtime._journal.connection(readonly=True) as con:
        strategy = runtime._strategies(con)[sid]
    assert managed_trigger(strategy, "88", 1000, DAY + "T17:01:00+08:00") == (None, None)
    assert managed_trigger(strategy, "88", 1000, "2026-10-30T09:01:00+08:00") == ("STOP", 0)
    assert runtime.manage_strategy_daily(sid, view["management_state"])["request_id"] == result["request_id"]
    assert runtime.verify()
    # Reopen the same Journal on the next real trading session. The existing
    # quote/coordinator/InventorySum path, not daily delivery, creates the exit.
    path = runtime.path
    runtime.close()
    tomorrow = FakeSession()
    with ExecutionRuntime(path, account_id=ACCOUNT, trade_date="2026-10-30",
        session_factory=inventory_session(tomorrow, {"total": 500 if overlap else 0, "odd": 500}, day="2026-10-30"),
        clock=lambda: NOW + timedelta(days=1), native_prices=True, strategy_effects=False) as reopened:
        reopened.protection_market(sid, protection_market(NOW + timedelta(days=1)))
        idle(reopened)
        for volume in (1, 2):
            reopened._native_price(dict(symbol="TEST", close="89" if volume == 1 else "88", total_volume=volume, datetime=NOW + timedelta(days=1),
                delay_time="0.001", volume=1, suspend=False, simtrade=False, odd_lot=False), reopened.session.generation)
            idle(reopened)
        if overlap:
            view = reopened.strategy_status(sid)
            assert view["exit_reason"] == "STOP" and view["effective_position"] is None
            assert view["state"] == "RECONCILING"
            assert tomorrow.broker.attempts == tomorrow.broker.cancels == []
            assert reopened.verify()
            return
        assert [(x["action"], x["qty"], x["odd_lot"]) for x in tomorrow.broker.attempts] == [("Sell", 500, "Odd"), ("Sell", 500, "Odd")], {k:v for k,v in reopened.strategy_status(sid).items() if k in {"state", "strategy_error", "price_source_status", "target_position", "cash_inventory", "exits", "exit_reason"}}
        assert tomorrow.broker.cancels == ["O0001"]
        assert reopened.verify()


@pytest.mark.parametrize("applied", [True, False])
def test_delivery_lost_response_or_crash_never_resends(setup, applied):
    stage_id, sid, control = enter(setup)
    runtime = setup[2]
    runtime._clock = lambda: datetime.fromisoformat(DAY + "T17:00:00+08:00")
    writes = []
    def failing(v):
        if v.get("request", {}).get("argv", [None])[0] == "strategy-manage-daily":
            writes.append(v)
            if applied:
                control(v)
            raise ControlUnavailable("LOST_RESPONSE")
        return control(v)
    with pytest.raises(ControlUnavailable, match="MANAGEMENT_DELIVERY_UNKNOWN"):
        observe(setup, stage_id, failing)
    plan = json.loads(writes[0]["request"]["argv"][3])
    result = observe(setup, stage_id, failing)
    assert result["state"] == ("APPLIED" if applied else "UNKNOWN")
    assert result["request_id"] == plan["request_id"]
    if not applied:
        assert observe(setup, stage_id, failing) == result
    assert len(writes) == 1
    assert len(setup[3].broker.attempts) == 1
    assert not setup[3].broker.cancels
    assert runtime.verify()


def test_waiting_fill_bad_identity_future_bar_and_changed_position(setup):
    stage_id, sid, control = enter(setup, filled=False)
    assert observe(setup, stage_id, control)["state"] == "WAITING_POSITION_OR_CONSENT"
    runtime, sdk = setup[2:4]
    status = runtime.strategy_status(sid)
    sdk.event(sdk.broker.fill(status["entry"]["broker_order_id"], 1, "real-fill", price="83.1"))
    idle(runtime)
    view = runtime.strategy_management(sid)
    plan = make_plan(view, bar())
    with pytest.raises(ValueError, match="UNRELEASED_MANAGEMENT_BAR"):
        runtime.manage_strategy_daily(sid, plan)
    runtime._clock = lambda: datetime.fromisoformat(DAY + "T17:00:00+08:00")
    with pytest.raises(ValueError, match="MANAGEMENT_POSITION_CHANGED"):
        runtime.manage_strategy_daily(sid, {**plan, "position_digest": "changed"})
    with pytest.raises(ValueError, match="FIRST_TARGET_FILL_REQUIRED"):
        runtime.manage_strategy_daily(sid, {**plan, "stop_price": "83.1"})
    runtime.manage_strategy_daily(sid, plan)
    with pytest.raises(ValueError):
        runtime.manage_strategy_daily(sid, {**plan, "stop_price": "77"})
    assert runtime.verify()


def test_observation_window_does_not_flatten_and_explicit_close_or_time_does(setup):
    stage_id, sid, control = enter(setup)
    runtime = setup[2]
    view = runtime.strategy_management(sid)
    day = date.fromisoformat(DAY)
    for i in range(23):
        runtime._clock = lambda day=day: datetime.fromisoformat(day.isoformat() + "T17:00:00+08:00")
        plan = make_plan(runtime.strategy_management(sid), bar(day.isoformat()))
        runtime.manage_strategy_daily(sid, plan)
        assert plan["held_sessions"] == i + 1 and plan["exit_reason"] is None
        day = next_taiwan_trading_day(day)
    assert len(setup[3].broker.attempts) == 1
    assert runtime.verify()
    view = runtime.strategy_management(sid)
    policy = view["rules"]["research_management"]["screening_management"]
    policy["close_invalidation_level"] = 96
    assert make_plan(view, bar(day.isoformat()))["exit_reason"] == "STRUCTURE_EXIT"
    policy["close_invalidation_action"] = "warning_only"
    assert make_plan(view, bar(day.isoformat()))["exit_reason"] is None
    policy.update(close_invalidation_level=None, time_exit_sessions=20)
    assert make_plan(view, bar(day.isoformat()))["exit_reason"] == "TIME_EXIT"
    policy.update(time_exit_sessions=None, close_invalidation_level=94)
    view["rules"].update(direction=-1, stop_loss="105")
    assert make_plan(view, bar(day.isoformat()))["exit_reason"] is None
    del policy["close_invalidation_action"]
    assert make_plan(view, bar(day.isoformat()))["exit_reason"] == "STRUCTURE_EXIT"


def test_corrected_bar_is_prospective_no_gap_or_stop_loosening(setup):
    stage_id, sid, control = enter(setup)
    runtime = setup[2]
    runtime._clock = lambda: datetime.fromisoformat(DAY + "T17:00:00+08:00")
    initial = make_plan(runtime.strategy_management(sid), bar())
    runtime.manage_strategy_daily(sid, initial)
    corrected = {**bar(), "revision": "r2", "finalization": "corrected", "close": "94"}
    plan = make_plan(runtime.strategy_management(sid), corrected)
    runtime.manage_strategy_daily(sid, plan)
    assert plan["held_sessions"] == 1 and plan["effective_from"] == "2026-10-30"
    view = runtime.strategy_management(sid)
    runtime._clock = lambda: datetime.fromisoformat("2026-11-02T17:00:00+08:00")
    with pytest.raises(ValueError, match="MANAGEMENT_DAILY_GAP"):
        runtime.manage_strategy_daily(sid, make_plan(view, bar("2026-11-02")))
    with pytest.raises(ValueError, match="FIRST_TARGET_FILL_REQUIRED"):
        runtime.manage_strategy_daily(sid, {**make_plan(view, corrected), "stop_price": "70"})
    assert runtime.verify()


def test_canonical_completed_daily_uses_actual_receipt_and_raw_basis(monkeypatch):
    from app.research import position_management as module
    source = NS(instrument=NS(market=Market.TW, symbol="3702"), interval="1d",
        end_at=datetime.fromisoformat(DAY + "T13:30:00+08:00"), price_basis="raw", finalization=BarFinalization.FINAL,
        open_price=83.1, high_price=100, low_price=82, close_price=95, limitations=(),
        lineage=NS(received_at=datetime.fromisoformat(DAY + "T17:00:00+08:00"), fetched_at=None,
                   event_at=None, content_hash="hash", raw_receipt_id=None, provider="official", source="cache"))
    monkeypatch.setattr(module, "read_taiwan_official_daily", lambda *a, **k: NS(resolved=NS(bars=[source]), limitations=()))
    assert completed_bar(None, "3702", date.fromisoformat(DAY), NOW)[0] is None
    now = datetime.fromisoformat(DAY + "T18:00:00+08:00")
    assert completed_bar(None, "3702", date.fromisoformat(DAY), now)[0]["price_basis"] == "raw"
    source.price_basis = "adjusted"
    assert completed_bar(None, "3702", date.fromisoformat(DAY), now)[0] is None


def test_scheduler_reports_cycle_without_turning_staged_into_entry_consent(setup):
    from app.jobs import position_management as job
    stage = dict(client_intent_id="not-sent", symbol="3702", action="Buy", condition="CASH",
                 lot="Common", quantity_shares=1000, price="83.1")
    invoke(setup, "create", stage, owner_id="MCP", manual_stage=True)
    def no_control(value):
        pytest.fail("A local draft must not make any Native call")
    summary = job.run_cycle(setup[0], lambda db: PositionManagementService(db, control=no_control))
    assert summary["state"] == "OBSERVED" and summary["results"] == []
    calls = []
    result = ManualDeskService(control=lambda value: calls.append(value) or {"broker_session": "CONNECTED"}).status()
    assert result["research_position_management"] == summary
    assert calls == [{"operation": "status"}]
    assert setup[3].broker.attempts == setup[3].broker.cancels == []


def test_latched_close_exit_recovery_bar_advances_once_without_redelivery(setup):
    stage_id, sid, control = enter(setup, policy_changes={"close_invalidation_level": 96})
    runtime = setup[2]
    runtime._clock = lambda: datetime.fromisoformat("2026-10-30T17:00:00+08:00")
    bars = {DAY: bar(), "2026-10-30": {**bar("2026-10-30"), "close": "100"}}
    def cycle():
        with setup[0]() as db:
            return PositionManagementService(db, control=control, clock=runtime._clock,
                evidence=lambda db, symbol, day, now: (bars.get(day.isoformat()), ())).observe(stage_id)
    assert cycle()["trade_date"] == DAY
    assert cycle()["trade_date"] == "2026-10-30"
    prior = runtime.strategy_management(sid)["management_state"]
    assert prior["exit_reason"] == "STRUCTURE_EXIT"
    assert cycle()["state"] == "WAITING_COMPLETED_DAILY"
    assert runtime.strategy_management(sid)["management_state"] == prior
    assert len(setup[3].broker.attempts) == 1 and setup[3].broker.cancels == []
    assert runtime.verify()


def test_scheduler_delivers_next_completed_3702_bar_and_correction_once(setup, monkeypatch):
    from app.jobs import position_management as job

    stage_id, sid, control = enter(setup, symbol="3702")
    factory, _, runtime, sdk, calls, _ = setup
    monkeypatch.setattr(job, "_cursor", "")
    monkeypatch.setattr(job, "_status", {})
    runtime._clock = lambda: datetime.fromisoformat("2026-11-19T17:00:00+08:00")
    prior_day, next_day, later_day = "2026-11-17", "2026-11-18", "2026-11-19"
    bars = {later_day: bar(later_day)}

    def evidence(db, symbol, day, now):
        assert symbol == "3702"
        return bars.get(day.isoformat()), ()

    def cycle():
        summary = job.run_cycle(factory, lambda db: PositionManagementService(
            db, clock=runtime._clock, control=control, evidence=evidence))
        result, = summary["results"]
        assert result["stage_id"] == stage_id
        return result

    def deliveries():
        return sum(call.get("request", {}).get("argv", [None])[0] == "strategy-manage-daily" for call in calls)

    # Advance from the Fake SDK's actual fill session using consecutive TW sessions.
    day = date.fromisoformat(DAY)
    while day.isoformat() <= prior_day:
        bars[day.isoformat()] = bar(day.isoformat())
        result = cycle()
        assert (result["state"], result["trade_date"]) == ("APPLIED", day.isoformat())
        day = next_taiwan_trading_day(day)
    prior = runtime.strategy_management(sid)["management_state"]
    before = deliveries()
    for _ in range(2):
        result = cycle()
        assert (result["state"], result["trade_date"]) == ("WAITING_COMPLETED_DAILY", next_day)
    assert deliveries() == before
    del bars[later_day]
    bars[next_day] = bar(next_day)
    for index in (1, 2):
        if index == 2:
            bars[next_day] = {**bars[next_day], "finalization": "corrected", "revision": "official-r2", "close": "94"}
        result = cycle()
        assert (result["state"], result["trade_date"]) == ("APPLIED", next_day)
        receipt = runtime.strategy_management(sid, result["request_id"])
        plan = runtime.strategy_management(sid)["management_state"]
        assert receipt["state"] == "APPLIED" and receipt["plan"] == plan
        assert plan["bar"] == bars[next_day] and plan["effective_from"] == later_day
        assert plan["prior_trade_date"] == (prior_day if index == 1 else next_day)
        assert plan["held_sessions"] == prior["held_sessions"] + 1
        assert plan["exit_reason"] is None
        assert invoke(setup, "staged", stage_id)["manual_stage"]["management_delivery"]["receipt"] == receipt
        assert cycle()["state"] == "WAITING_COMPLETED_DAILY"
        assert deliveries() == before + index
    assert len(sdk.broker.attempts) == 1 and not sdk.broker.cancels
    assert runtime.verify()


def test_scheduler_records_unexpected_stage_failure_and_continues(setup, monkeypatch, caplog):
    from app.jobs import position_management as job

    monkeypatch.setattr(job, "_cursor", "")
    monkeypatch.setattr(job, "_status", {})
    monkeypatch.setattr(job.CandidateService, "staged", lambda *a, **kw: [{"id": "bad"}, {"id": "next"}])
    def observe(stage_id):
        if stage_id == "bad":
            raise AttributeError("private payload")
        return {"state": "WAITING_COMPLETED_DAILY"}
    summary = job.run_cycle(setup[0], lambda db: NS(observe=observe))
    assert summary["state"] == "UNAVAILABLE"
    assert summary["results"] == [
        {"stage_id": "bad", "state": "UNAVAILABLE", "reason": "AttributeError"},
        {"stage_id": "next", "state": "WAITING_COMPLETED_DAILY"}]
    assert "stage_id=bad" in caplog.text and "(observe)" in caplog.text
    assert "private payload" not in caplog.text + str(summary)


def test_warning_only_observe_preserves_policy_and_plans_no_structure_exit(setup):
    # Exercise the Backend contract independently of Native strategy admission.
    frozen = management()
    frozen["screening_management"].update(close_invalidation_level=96, close_invalidation_action="warning_only")
    rules = {"direction": 1, "stop_loss": "76.6", "research_management": frozen}
    view = dict(contract="omi.position-management.v1", strategy_id="fixture", market="TW", symbol="3702",
        rules=rules, effects_enabled=True, entry_filled=1000, effective_position=1000, entry_trade_date=DAY,
        entry_price="83.1", strategy_revision=1, position_digest="position", management_digest="management")
    def control(value):
        argv = value["request"]["argv"]
        if argv == ["strategy-management", "fixture"]:
            return {"ok": True, "result": view}
        assert argv[:3] == ["strategy-manage-daily", "fixture", "--plan-json"]
        plan = json.loads(argv[3])
        assert float(plan["bar"]["close"]) < frozen["screening_management"]["close_invalidation_level"]
        assert plan["exit_reason"] is None
        return {"ok": True, "result": dict(state="APPLIED", strategy_id="fixture", request_id=plan["request_id"], plan=plan)}

    with setup[0]() as db:
        service = PositionManagementService(db, control=control, evidence=lambda *a: (bar(), ()))
        service.candidates = Mock()
        service.candidates.staged.return_value = dict(revision=1, raw={"symbol": "3702", "protection": rules},
            manual_stage={"submission": {"native_intent_id": "fixture"}})
        result = service.observe("local-stage")
        plan = service.candidates.claim_management_delivery.call_args.args[2]
        assert plan["request_id"] == result["request_id"] and result["state"] == "APPLIED"
        assert frozen["screening_management"]["close_invalidation_action"] == "warning_only"
