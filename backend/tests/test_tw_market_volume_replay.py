from datetime import date, datetime, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.ai import agentic_execution, ask_tool_stage, capability_contract as contract, refresh_status
from app.ai.schemas import AiAskRequest, AiRefreshStatusRead
from app.db.models import Base
from app.jobs import backfill_tasks, service
from app.market import taiwan_market_state


TARGET = {"type": "market", "market": "TW", "id": "TW"}
CAPABILITY = "market.volume_state"
DAY = "2026-11-09"
CHECKED = "2026-12-02T05:29:00+00:00"
PAIR = {"trade_date": DAY, "comparison_minute": "13:29", "component_raw_result_ids": {"TWSE": 101, "TPEX": 202}}


def plan_for(pairs, **volume_fields):
    canonical = {"target": TARGET, "ok": True, "request_status": "completed", "evidence": {}}
    selection = {"version": "test", "required": [CAPABILITY], "optional": []}
    volume = {"baseline_diagnostics": {"replay_checked_at": CHECKED, "replay_candidates": pairs}, **volume_fields}
    manifest = contract.build_manifest(canonical=canonical, selection=selection, projected_data={CAPABILITY: volume},
                                       now=datetime(2026, 12, 2, 7, tzinfo=timezone.utc))
    return contract.build_fill_plan(canonical=canonical, selection=selection, manifest=manifest, scope_type="market"), selection


def test_receipt_bound_fill_and_no_evidence_defer():
    plan, selection = plan_for([PAIR])
    action, = plan["actions"]
    assert action["operation"] == "market.index_summary_refresh" and action["requires_external_fetch"] is False
    args = action["invoke"]["arguments"]
    kwargs = dict(continuation=args["continuation"], selection=selection, target=TARGET, scope_type="market")
    assert contract.selected_fill_capabilities(**kwargs, market_data_params=args["market_data_params"]) == (CAPABILITY,)
    with pytest.raises(ValueError):
        contract.selected_fill_capabilities(**kwargs, market_data_params={"volume_baseline_replay": {"candidates": []}})
    assert not plan_for([])[0]["actions"]
    closed = plan_for([], next_fill="refresh_current_market_trade_value", trade_date="2026-12-02")[0]
    item, = closed["actions"]
    assert item["reason"] == "refresh_current_market_trade_value" and item["requires_external_fetch"]


@pytest.mark.parametrize("policy,allowed,expected", [("cache_only", True, False), ("prefer_live", False, False),
                                                      ("prefer_live", True, True)])
def test_read_side_effect_policy(policy, allowed, expected):
    execute = Mock(return_value=([], []))
    payload = AiAskRequest(question="市場量能", contract_version="omi.decision.v4", allow_external_fetch=allowed)
    ask_tool_stage.execute_tool_stages(
        scope_type="market", payload=payload, resolution=None, policy={"can_external_fetch": allowed,
        "can_market_cache_refresh": allowed}, query_plan={"selected_capabilities": [CAPABILITY], "realtime_policy": policy},
        freshness_result={}, progress=object(), progress_callback=None, resolution_target=lambda _: TARGET,
        require_scope_id=Mock(), require_group_id=Mock(), refresh_before_answer_enabled=lambda _: True,
        run_us_stock_tool_session=Mock(), run_tw_stock_tool_session=Mock(), run_tw_watchlist_tool_session=Mock(),
        execute_registered_fill=execute,
    )
    assert bool(execute.call_count) is expected
    if expected:
        assert execute.call_args.kwargs["tw_volume_replay_selected"]


def test_native_replay_dated_receipts_idempotent_readback(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        second = {**PAIR, "trade_date": "2026-11-10", "component_raw_result_ids": {"TWSE": 303, "TPEX": 404}}
        reader = Mock(return_value={"baseline_diagnostics": {"replay_candidates": [PAIR, second]}})
        monkeypatch.setattr(taiwan_market_state, "read_taiwan_market_volume_state", reader)
        submitted = Mock()
        monkeypatch.setattr(service, "_submit_requested_task", submitted)
        replay = {"checked_at": CHECKED, "candidates": [PAIR, second]}
        def admit(context):
            return backfill_tasks.admit_taiwan_volume_replay(db, replay=context, external_budget=0)["jobs"]
        assert not admit({**replay, "candidates": [{**PAIR, "component_raw_result_ids": {"TWSE": 101, "TPEX": 999}}]})
        assert reader.call_args.kwargs["requested_at"].isoformat() == CHECKED
        job, = admit(replay)
        assert submitted.call_count == 1
        assert submitted.call_args.args[0] is backfill_tasks.run_market_index_summary_refresh_job
        assert submitted.call_args.args[2] == (date.fromisoformat(DAY), replay)
        service.complete_job(db, job["job_id"], result={"verified_keys": 2, "comparison_checked_at": CHECKED,
                                                        "comparison_minute": "13:29"})
        duplicate, = admit(replay)
        assert duplicate["deduplicated"] and duplicate["job_id"] == job["job_id"]
        subset, = admit({**replay, "candidates": [second]})
        assert subset["deduplicated"] and subset["job_id"] == job["job_id"]
        assert submitted.call_count == 1
        public = refresh_status.read_refresh_status(db=db, job_id=job["job_id"])
        AiRefreshStatusRead.model_validate(public)
        assert public["requested_capabilities"] == [CAPABILITY] and public["evidence_rebuild_required"]
        assert public["resume"]["arguments"]["realtime_policy"] == "cache_only"
        assert public["resume"]["arguments"]["market_data_params"]["volume_replay_readback"] == {
            "checked_at": CHECKED, "comparison_minute": "13:29"}
        reader.return_value = {"baseline_diagnostics": {"replay_candidates": []}}
        assert not admit(replay) and submitted.call_count == 1
    engine.dispose()


def test_original_undated_refresh_status_preserves_empty_market_minute_receipt():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        job = service.create_job(db, job_type="market.index_summary_refresh", target="all", request={"scope": "tw_market_indices"})
        service.complete_job(db, job.id, result={"index_count": 2, "minute_state_rows": 0})
        result = AiRefreshStatusRead.model_validate(refresh_status.read_refresh_status(db=db, job_id=job.id))
        assert result.result_summary == {"index_count": 2, "minute_state_rows": 0}
        assert result.evidence_rebuild_required and result.status == "completed"
    engine.dispose()


def test_worker_checks_all_dates_at_the_original_cutoff(monkeypatch):
    second = {**PAIR, "trade_date": "2026-11-10"}
    replay = {"checked_at": CHECKED, "candidates": [PAIR, second]}
    reads = Mock(side_effect=[
        {"baseline_diagnostics": {"replay_candidates": [PAIR, second]}},
        {"baseline_diagnostics": {"replay_candidates": [second]}},
        {"baseline_diagnostics": {"sessions": [{"trade_date": DAY, "usable": True}, {"trade_date": second["trade_date"], "usable": False}]}},
    ])
    monkeypatch.setattr(taiwan_market_state, "read_taiwan_market_volume_state", reads)
    reconcile = Mock()
    monkeypatch.setattr(backfill_tasks, "reconcile_taiwan_market_minutes", reconcile)
    result = backfill_tasks._replay_volume_window(Mock(), 42, replay, Mock())
    assert result["requested_dates"] == [DAY, second["trade_date"]] and result["remaining_dates"] == [second["trade_date"]]
    assert result["status"] == "partial" and result["qualified_date_count"] == 1 and result["external_call_count"] == 0
    assert [call.kwargs["trade_date"].isoformat() for call in reconcile.call_args_list] == result["requested_dates"]
    assert all(call.kwargs["requested_at"].isoformat() == CHECKED for call in reads.call_args_list)
    assert all(call.kwargs["replay_visible_at"] >= call.kwargs["requested_at"] for call in reads.call_args_list)


def test_freeform_tool_plan_has_no_replay_authority(monkeypatch):
    enqueue = Mock(side_effect=AssertionError("unselected command"))
    monkeypatch.setattr(backfill_tasks, "admit_taiwan_volume_replay", enqueue)
    runs, _ = agentic_execution.execute_tool_plan(
        db=None, plan={"tool_plan": [{"tool": "market.index_summary_refresh", "args": {}}]},
        budget={"max_calls": 1, "max_external_fetches": 0, "max_total_seconds": 4}, can_external_fetch=True,
    )
    assert runs[0]["status"] == "blocked" and not enqueue.called


def test_history_receipt_plan_acquisition_budget_and_original_job(monkeypatch):
    history = {"trade_dates": [DAY, "2026-11-10"], "comparison_trade_date": "2026-12-02",
               "comparison_minute": "13:29", "checked_at": CHECKED, "required_external_calls": 2}
    data = {"baseline_diagnostics": {"replay_candidates": [], "historical_acquisition": history}}
    plan, selection = plan_for([], **data)
    action, = plan["actions"]
    assert action["reason"] == "historical_volume_provider_acquisition" and action["requires_external_fetch"]
    args = action["invoke"]["arguments"]
    assert args["market_data_params"]["volume_history_acquisition"] == history and args["tool_budget"]["max_external_fetches"] == 2
    assert contract.selected_fill_capabilities(continuation=args["continuation"], target=TARGET, scope_type="market",
        selection=selection, market_data_params=args["market_data_params"]) == (CAPABILITY,)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        reader = Mock(return_value=data)
        monkeypatch.setattr(taiwan_market_state, "read_taiwan_market_volume_state", reader)
        submitted = Mock()
        monkeypatch.setattr(service, "_submit_requested_task", submitted)
        call = dict(db=db, replay=None, history=history)
        low = backfill_tasks.admit_taiwan_volume_replay(**call, external_budget=1)
        assert low["admission_reason"] == "EXTERNAL_FETCH_BUDGET_EXHAUSTED" and not submitted.called
        admitted = backfill_tasks.admit_taiwan_volume_replay(**call, external_budget=2)
        assert admitted["reserved_external_fetches"] == 2 and submitted.call_count == 1
        assert submitted.call_args.args[2] == (date.fromisoformat(DAY), {"historical_acquisition": history})
        repeated = backfill_tasks.admit_taiwan_volume_replay(**call, external_budget=2)
        assert repeated["jobs"][0]["deduplicated"] and repeated["reserved_external_fetches"] == 0
        assert reader.call_args.kwargs["requested_comparison_minute"] == "13:29"
        service.complete_job(db, admitted["jobs"][0]["job_id"], result={"status": "partial", "historical_acquisition": True,
            "comparison_checked_at": CHECKED, "comparison_minute": "13:29", "remaining_dates": [DAY], "external_call_count": 2})
        status = AiRefreshStatusRead.model_validate(refresh_status.read_refresh_status(db=db, job_id=admitted["jobs"][0]["job_id"]))
        assert status.status == "partial" and status.result_summary["remaining_dates"] == [DAY]
        assert "volume_history_readback" in status.resume["arguments"]["market_data_params"]
        assert "volume_replay_readback" not in status.resume["arguments"]["market_data_params"]
    engine.dispose()


def test_one_fill_preserves_stale_current_replay_and_historical_obligations(monkeypatch):
    history = {"trade_dates": ["2026-11-10"], "comparison_trade_date": "2026-12-02",
               "comparison_minute": PAIR["comparison_minute"], "checked_at": CHECKED, "required_external_calls": 2}
    data = {"trade_date": history["comparison_trade_date"], "next_fill": "refresh_current_market_trade_value",
            "baseline_diagnostics": {"replay_checked_at": CHECKED, "replay_candidates": [PAIR],
                                     "historical_acquisition": history}}
    manifest = contract.build_manifest(canonical={"target": TARGET, "ok": True, "evidence": {}},
        selection={"required": [CAPABILITY], "optional": []}, projected_data={CAPABILITY: data})
    assert manifest["capabilities"][0]["historical_fill_required"] is True
    plan, selection = plan_for([], **data)
    action, = plan["actions"]
    args = action["invoke"]["arguments"]
    params = args["market_data_params"]
    assert params["volume_history_acquisition"] == history
    assert params["volume_current_trade_date"] == data["trade_date"]
    assert params["volume_baseline_replay"]["candidates"] == [PAIR]
    assert action["requires_external_fetch"] and args["tool_budget"]["max_external_fetches"] == 4
    assert contract.selected_fill_capabilities(continuation=args["continuation"], selection=selection,
        scope_type="market", target=TARGET, market_data_params=params) == (CAPABILITY,)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        monkeypatch.setattr(taiwan_market_state, "read_taiwan_market_volume_state", Mock(return_value=data))
        submitted = Mock()
        monkeypatch.setattr(service, "_submit_requested_task", submitted)
        result = backfill_tasks.admit_taiwan_volume_replay(db, replay=params["volume_baseline_replay"],
            history=history, current_day=data["trade_date"], external_budget=4)
        assert len({job["job_id"] for job in result["jobs"]}) == submitted.call_count == 3
        assert result["reserved_external_fetches"] in (3, 4)  # post-close summary or intraday venue pair
    engine.dispose()


def test_native_history_worker_binds_original_minute_and_audits_later_receipts(monkeypatch):
    from app.market import tw_index_volume_history
    second = "2026-11-10"
    historical = {"trade_dates": [DAY, second], "comparison_trade_date": "2026-12-02", "comparison_minute": "13:29",
                  "checked_at": CHECKED, "required_external_calls": 1}
    reader = Mock(side_effect=[
        {"baseline_diagnostics": {"historical_acquisition": historical}},
        {"baseline_diagnostics": {"sessions": [{"trade_date": DAY, "usable": True}, {"trade_date": second, "usable": False}]}},
    ])
    fetch = Mock(return_value={"external_call_count": 1, "raw_result_ids": [123],
                              "date_limitations": {second: {"TWSE": "incomplete_history_prefix"}}})
    monkeypatch.setattr(tw_index_volume_history, "refresh_taiwan_index_volume_history", fetch)
    monkeypatch.setattr(taiwan_market_state, "read_taiwan_market_volume_state", reader)
    result = []
    monkeypatch.setattr(backfill_tasks, "run_tracked_job", lambda job_id, task: result.append(task(Mock(), Mock())))
    backfill_tasks.run_market_index_summary_refresh_job(5, date.fromisoformat(DAY), {"historical_acquisition": historical})
    assert fetch.call_args.kwargs["trade_dates"] == [date.fromisoformat(DAY), date.fromisoformat(second)]
    assert fetch.call_args.kwargs["comparison_minute"] == "13:29"
    assert all(call.kwargs["requested_comparison_minute"] == "13:29" and call.kwargs["requested_at"].isoformat() == CHECKED
               and call.kwargs["historical_visible_at"] == call.kwargs["replay_visible_at"] for call in reader.call_args_list)
    assert result[0]["status"] == "partial" and result[0]["remaining_dates"] == [second]
    assert result[0]["raw_result_ids"] == [123] and result[0]["external_call_count"] == 1


def test_history_job_restores_original_receipt_budget_after_committed_venue(monkeypatch):
    from app.jobs import cooperative, resumption
    from app.market import tw_index_volume_history
    from threading import Event
    history = {"trade_dates": [DAY], "comparison_trade_date": "2026-12-02", "comparison_minute": "13:29",
               "checked_at": CHECKED, "required_external_calls": 2}
    args = (date.fromisoformat(DAY), {"historical_acquisition": history})
    task = backfill_tasks.run_market_index_summary_refresh_job
    token = cooperative.JobStopToken(requested=Event(), task_identity=(task.__module__, task.__name__), task_args=args, job_id=9)
    first = {"baseline_diagnostics": {"historical_acquisition": history}}
    second = {"baseline_diagnostics": {"historical_acquisition": {**history, "required_external_calls": 1}}}
    after = {"baseline_diagnostics": {"sessions": [{"trade_date": DAY, "usable": True}]}}
    monkeypatch.setattr(taiwan_market_state, "read_taiwan_market_volume_state", Mock(side_effect=[first, second, after]))
    venues = iter(["TWSE", "TPEX"])
    def fetch(db, *, trade_dates, comparison_minute, after_venue):
        after_venue(next(venues), 1)
        return {"external_call_count": 1}
    monkeypatch.setattr(tw_index_volume_history, "refresh_taiwan_index_volume_history", fetch)
    complete = []
    db = Mock()
    db.in_transaction.return_value = False
    monkeypatch.setattr(backfill_tasks, "run_tracked_job", lambda job_id, worker: complete.append(worker(db, Mock())))
    saved_token = cooperative.current_job_stop.set(token)
    try:
        token.requested.set()
        with pytest.raises(cooperative.JobPaused) as pause:
            task(9, *args)
        descriptor = {**resumption.describe(task, args, "default"), "previous_result": None, "previous_status": "running",
                      "checkpoint": pause.value.checkpoint}
        assert resumption.validate(descriptor) == (task, args)
        assert descriptor["checkpoint"]["venue"] == "TWSE" and not complete
        token.requested.clear()
        token.resume_checkpoint = descriptor["checkpoint"]
        task(9, *args)
        assert complete[0]["external_call_count"] == 2 and complete[0]["status"] == "completed"
    finally:
        cooperative.current_job_stop.reset(saved_token)


@pytest.mark.parametrize("failure", ["rate_limit", "404", "prefix"])
def test_retryable_provider_failure_resumes_same_job_and_restores_both_venues(monkeypatch, tmp_path, failure):
    import json
    from app.jobs import cooperative, resumption
    from app.db.models import RawFetchResult
    from app.market.providers import fugle_http
    from app.market import tw_index_volume_history
    from app.market.indices import TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS
    from datetime import timedelta
    from app.market.trading_calendar import TAIWAN_TZ
    from test_tw_index_volume_history import response
    from threading import Event
    original = datetime(2026,12,2,5,30,tzinfo=timezone.utc)
    clock = [datetime(2026,12,2,10,tzinfo=timezone.utc)]
    class ControlledClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)
    monkeypatch.setattr(tw_index_volume_history, "datetime", ControlledClock)
    monkeypatch.setattr(backfill_tasks, "datetime", ControlledClock)
    history = {"trade_dates": [DAY], "comparison_trade_date": "2026-12-02", "comparison_minute": "13:30",
               "checked_at": original.isoformat(), "required_external_calls": 2}
    args = (date.fromisoformat(DAY), {"historical_acquisition": history})
    task = backfill_tasks.run_market_index_summary_refresh_job
    engine = create_engine(f"sqlite:///{(tmp_path / 'jobs.db').as_posix()}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(service, "SessionLocal", sessions)
    monkeypatch.setattr(service, "_paused_tasks", {})
    scheduler = Mock()
    monkeypatch.setattr(service, "_runtime_scheduler", scheduler)
    with sessions() as db:
        job = service.create_job(db, job_type="market.index_summary_refresh", target="tw_volume_history:fixture",
                                 request={"scope": "tw_market_indices", "trade_date": DAY})
        job_id = job.id
    token = cooperative.JobStopToken(requested=Event(), task_identity=(task.__module__, task.__name__), task_args=args, job_id=job_id)
    scopes = {venue: ["venue_regular_market", "vendor_cumulative_trade_value", False] for venue in ("TWSE","TPEX")}
    identities = {venue: taiwan_market_state._volume_comparison_identity({
        "market": venue, "scope": scope[0], "trade_value_semantics": scope[1], "provider": "fugle_marketdata",
        "source": "fugle_http_index_quote", "trade_value_unit": "TWD", "currency": "TWD", "official_flag": False,
        "trade_value_is_estimate": False,
    }) for venue, scope in scopes.items()}
    def read_original_window(db, *, requested_at, requested_comparison_minute, historical_visible_at, replay_visible_at):
        assert requested_at == original and requested_comparison_minute == "13:30"
        return taiwan_market_state._read_volume_baselines(db, selected_minute=requested_at.astimezone(TAIWAN_TZ),
            generated_at=requested_at, current_value=123, component_scope=scopes, comparison_identity=identities,
            raw_scopes={venue: scope[0] for venue,scope in scopes.items()}, lookback_days=20, check_receipts=True,
            completed_bucket=True, historical_visible_at=historical_visible_at, replay_visible_at=replay_visible_at)
    monkeypatch.setattr(taiwan_market_state, "read_taiwan_market_volume_state", read_original_window)
    wire_calls = []
    def transport(kind, symbol, timeout_seconds, *, from_date, to_date):
        wire_calls.append(symbol)
        if failure == "rate_limit" and len(wire_calls) <= 2:
            return fugle_http.FugleHttpPayload("rate limited", 429, "FUGLE_RATE_LIMITED", 1, 60)
        payload = response(symbol, [date.fromisoformat(DAY)])
        if symbol == "IX0043" and len(wire_calls) == 2:
            if failure == "404":
                return fugle_http.FugleHttpPayload("Not found", 404, "FUGLE_HTTP_FAILED", 1, 420)
            if failure == "prefix":
                del payload["data"][48]
        return fugle_http.FugleHttpPayload(json.dumps(payload), 200, None, 1)
    monkeypatch.setattr(fugle_http, "read_fugle_http", transport)
    context = cooperative.current_job_stop.set(token)
    try:
        with pytest.raises(cooperative.JobPaused) as pause:
            task(job_id, *args)
        service._persist_job_pause(job_id, task, args, "default", pause.value.checkpoint, reason=pause.value.reason)
        retry_time = datetime.fromisoformat(pause.value.checkpoint["next_retry_at"])
        if failure != "rate_limit":
            delay = 420 if failure == "404" else TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS
            assert retry_time == clock[0] + timedelta(seconds=delay)
        assert scheduler.add_job.call_args.kwargs["run_date"] == retry_time
        service._paused_tasks.clear()
        with sessions() as db:
            descriptor = service.read_paused_job_obligations(db)[job_id]
            pending = refresh_status.read_refresh_status(db=db, job_id=job_id)
            assert pending["status"] == "queued" and pending["result_summary"]["external_call_count"] == 2
        assert resumption.validate(descriptor) == (task, args)
        assert service._paused_retry_due(descriptor) == retry_time.timestamp()
        assert token.job_id == descriptor["checkpoint"]["job_id"] and len(wire_calls) == 2
        token.resume_checkpoint = service._restore_paused_job(job_id, task, args, "default")
        clock[0] = retry_time + timedelta(seconds=1)
        task(job_id, *args)
        with sessions() as db:
            terminal = refresh_status.read_refresh_status(db=db, job_id=job_id)
            result = terminal["result_summary"]
            expected_codes = [429,429,200,200] if failure == "rate_limit" else [200,404 if failure == "404" else 200,200]
            assert len(wire_calls) == len(expected_codes) and terminal["status"] == "completed" and result["remaining_dates"] == []
            assert result["attempt_external_call_count"] == len(expected_codes)-2 and result["external_call_count"] == len(expected_codes)
            receipts = [db.get(RawFetchResult, row_id) for row_id in result["raw_result_ids"]]
            assert [raw.status_code for raw in receipts] == expected_codes
    finally:
        cooperative.current_job_stop.reset(context)
        engine.dispose()
