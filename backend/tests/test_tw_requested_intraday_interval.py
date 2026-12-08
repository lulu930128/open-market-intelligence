from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.ai import capability_contract, refresh_status
from app.ai.market_context import taiwan_index, taiwan_market
from app.ai.market_context.taiwan_bar_projection import project_taiwan_bar_series
from app.ai.market_context.taiwan_stock import _compact_intraday_bars
from app.db.models import MarketIntradayBar, StockMaster, RawFetchResult
from app.market import tw_current_market_operations as index_operations
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_bar_materialization_transaction import TaiwanBarMaterializationTransaction
from app.market.tw_bar_materializer import materialize_index_minute_candidates
from app.market.tw_bar_service import TaiwanBarService, read_taiwan_index_intraday_bars
from app.market.tw_bar_contracts import TaiwanBarSessionScope
from app.market.tw_intraday_capabilities import FUGLE_INTRADAY_PROVIDER, FUGLE_INTRADAY_SOURCE, FUGLE_INTRADAY_PARSER_VERSION
from test_tw_index_bar_materialization import _db, _event
from test_tw_bar_service import _db as stock_db, _seed_session

DAY = date(2026, 9, 1)
NOW = datetime(2026, 9, 1, 9, 45, tzinfo=TAIWAN_TZ)


@pytest.fixture(autouse=True)
def no_private_disposition_cache(monkeypatch):
    monkeypatch.setattr("app.market.tw_bar_service.get_taiwan_disposition_status", lambda *a, **k: {"is_active": False})


def seed_index(db, index_id, *, omitted=(), provisional=False, conflict=False):
    base, scale = (45000, 1) if index_id == "TAIEX" else (300, 0.01)
    for minute in range(45):
        if minute in omitted:
            continue
        _event(db, provider="twse_mis", source_name="twse_mis_index_snapshot", index_id=index_id,
               event_at=datetime(2026, 9, 1, 9, minute, 20, tzinfo=TAIWAN_TZ), close=base + scale * minute)
        if conflict and minute == 31:
            _event(db, provider="fugle_marketdata", source_name="fugle_http_index_quote", index_id=index_id,
                   event_at=datetime(2026, 9, 1, 9, minute, 20, tzinfo=TAIWAN_TZ), close=base + scale * minute + scale)
            if index_id == "TPEX":
                raw = db.query(RawFetchResult).order_by(RawFetchResult.id.desc()).first()
                raw.raw_text = '{"data":{"symbol":"IX0043"}}'
    db.commit()
    batch = materialize_index_minute_candidates(db, index_id=index_id, trade_date=DAY,
        as_of=NOW - timedelta(seconds=30) if provisional else NOW)
    TaiwanBarMaterializationTransaction(db).persist_materialized_bars(batch.candidates)


@pytest.mark.parametrize("index_id", ["TAIEX", "TPEX"])
@pytest.mark.parametrize("interval,minutes", [("1m", 1), ("5m", 5), ("15m", 15)])
def test_index_exact_requested_interval_ohlc_and_read_purity(index_id, interval, minutes):
    db, engine = _db()
    try:
        seed_index(db, index_id)
        with patch.object(db, "commit", side_effect=AssertionError("read must not commit")), \
             patch.object(db, "add", side_effect=AssertionError("read must not add")), \
             patch.object(index_operations, "refresh_taiwan_current_index_operation", side_effect=AssertionError("read must not fetch")):
            series = read_taiwan_index_intraday_bars(db, index_id=index_id, interval=interval, requested_at=NOW)
            projection = project_taiwan_bar_series(series, session_scope="current_session")
        assert projection["requested_interval"] == projection["effective_interval"] == interval
        assert projection["source_interval"] == "1m"
        points = projection["points"]
        assert len(points) == 45 // minutes, (series.limitations, series.session_resolution)
        assert all(point["time"].minute % minutes == 0 for point in points)
        bar = next(point for point in points if point["time"].minute == 30)
        base, scale = (45000, 1) if index_id == "TAIEX" else (300, 0.01)
        assert (bar["open"], bar["high"], bar["low"], bar["close"]) == pytest.approx(
            (base + 30*scale, base+(29+minutes)*scale, base+30*scale, base+(29+minutes)*scale))
        assert bar["bar_close_time"] - bar["time"] == timedelta(minutes=minutes)
        assert bar["volume"] is None and bar["trade_value"] is None
        assert bar["is_partial"] is False and bar["finalized"] is True
        if interval != "1m":
            assert bar["source"] == "tw.bar.aggregate"
    finally:
        db.close(); engine.dispose()


@pytest.mark.parametrize("index_id", ["TAIEX", "TPEX"])
@pytest.mark.parametrize("omitted,provisional", [((32,), False), ((), True)])
def test_index_missing_or_unfinished_bucket_is_partial(index_id, omitted, provisional):
    db, engine = _db()
    try:
        seed_index(db, index_id, omitted=omitted, provisional=provisional, conflict=True)
        series = read_taiwan_index_intraday_bars(db, index_id=index_id, interval="5m", requested_at=NOW)
        result = project_taiwan_bar_series(series, session_scope="current_session")
        assert result["requested_interval"] == result["effective_interval"] == "5m"
        assert any(point["is_partial"] for point in result["points"])
        assert any(not state.technical_eligible for state in series.bar_states)
        assert any(manifest.conflict_bucket_count > 0 for manifest in series.session_resolution), (series.limitations, series.session_resolution)
        assert all(point["close"] < 99999 for point in result["points"])
    finally:
        db.close(); engine.dispose()


def test_index_no_source_preserves_requested_shape_and_historical_exact_date():
    db, engine = _db()
    try:
        seed_index(db, "TAIEX")
        missing = read_taiwan_index_intraday_bars(db, index_id="TPEX", interval="15m", requested_at=NOW)
        assert missing.requested_interval == "15m" and not missing.bars
        assert not missing.history.requested_coverage_satisfied
        # A later read must not substitute the new presentation session.
        history = read_taiwan_index_intraday_bars(db, index_id="TAIEX", interval="5m", trade_date=DAY,
            requested_at=NOW + timedelta(days=1))
        assert history.bars and {bar.start_at.date() for bar in history.bars} == {DAY}
        assert history.requested_interval == "5m"
    finally:
        db.close(); engine.dispose()


@pytest.mark.parametrize("symbol", ["2330", "1101"])
def test_stock_five_minute_0930_read_uses_exact_one_minute_ohlc(symbol):
    db, engine = stock_db()
    try:
        _seed_session(db, trade_date=DAY, provider=FUGLE_INTRADAY_PROVIDER, source_name=FUGLE_INTRADAY_SOURCE,
            parser_version=FUGLE_INTRADAY_PARSER_VERSION, authority="vendor", minutes=45)
        if symbol != "2330":
            db.add(StockMaster(stock_id=symbol, stock_name=symbol, market="TWSE", instrument_type="stock"))
            db.query(MarketIntradayBar).update({"stock_id": symbol, "symbol": symbol})
            db.commit()
        bars = TaiwanBarService(db)
        one = bars.read_current_session_bars(instrument_id=symbol, interval="1m", requested_at=NOW)
        five = bars.read_current_session_bars(instrument_id=symbol, interval="5m", requested_at=NOW)
        base = [bar for bar in one.bars if 30 <= bar.start_at.minute < 35]
        bar = next(bar for bar in five.bars if bar.start_at.minute == 30)
        assert (bar.open_price,bar.high_price,bar.low_price,bar.close_price) == (
            base[0].open_price,max(x.high_price for x in base),min(x.low_price for x in base),base[-1].close_price)
        assert bar.start_at == base[0].start_at and bar.end_at == base[-1].end_at
        assert bar.lineage.source == "tw.bar.aggregate"
    finally:
        db.close(); engine.dispose()


def test_index_context_and_market_pack_forward_interval_and_date():
    db, engine = _db()
    try:
        seed_index(db,"TAIEX")
        calls=[]
        def read(**kwargs):
            calls.append(kwargs)
            return read_taiwan_index_intraday_bars(**kwargs)
        deps = taiwan_index.TaiwanIndexDependencies(
            get_latest_market_chip_daily=lambda *a,**k:None, get_market_index_contributions=lambda *a,**k:{},
            read_taiwan_chart=Mock(side_effect=RuntimeError("no daily fixture")), read_taiwan_index_intraday_bars=read,
            calculate_taiwan_technical=lambda s:SimpleNamespace(points=(),algorithm_version="test",status=SimpleNamespace(value="missing"),warnings=()),
            get_market_index_summary=lambda *a,**k:{"indices":[]}, now=lambda:NOW)
        params={"intraday_interval":"5m","trade_date":str(DAY),"payload_level":"full"}
        context=taiwan_index.read_tw_index_context(db,"TAIEX",include_intraday=True,market_data_params=params,dependencies=deps)
        assert context["data"]["intraday"]["requested_interval"]=="5m"
        assert context["data"]["compact"]["intraday_bars"]["effective_interval"]=="5m"
        pack=taiwan_market._market_index_intraday_pack(db=db,dependencies=deps,include_intraday=True,
            market_data_params={**params,"index_ids":["TAIEX"]},missing=[],warnings=[],source_refs=[])
        assert pack["indices"][0]["intraday_bars"]["effective_interval"]=="5m"
        assert all(call["interval"]=="5m" and call["trade_date"]==DAY for call in calls)
    finally:
        db.close(); engine.dispose()


def test_index_fill_registry_binds_original_date_and_interval():
    target={"type":"tw_index","id":"TAIEX","market":"TW"}
    params={"trade_date":str(DAY),"intraday_interval":"5m"}
    spec=capability_contract.capability_resolution_for(scope_type="tw_index",capability_id="intraday.bars",target_market="TW")
    assert spec.operation=="tw.refresh_index_intraday_bars"
    action=capability_contract.fill_action_id(capability_id="intraday.bars",target=target,selection_version="test",market_data_params=params)
    selection={"version":"test","required":["intraday.bars"]}
    continuation={"plan_id":capability_contract.fill_plan_id(target=target,action_ids=[action]),"plan_action_ids":[action],"selected_action_ids":[action]}
    assert capability_contract.selected_fill_capabilities(continuation=continuation,selection=selection,target=target,scope_type="tw_index",market_data_params=params)==("intraday.bars",)
    with pytest.raises(ValueError):
        capability_contract.selected_fill_capabilities(continuation=continuation,selection=selection,target=target,scope_type="tw_index",market_data_params={**params,"intraday_interval":"1m"})


@pytest.mark.parametrize("status", ["queued", "running", "completed", "partial", "failed"])
def test_shared_job_status_never_guesses_request_interval(monkeypatch, status):
    from app.jobs import service as jobs
    job=SimpleNamespace(id=7,job_type="tw.bootstrap_intraday_base_1m")
    demand={"stock_id":"1303","trade_date":str(DAY),"expires_at":"2099-01-01T00:00:00+00:00"}
    monkeypatch.setattr(refresh_status,"consumer_request",lambda _:demand)
    monkeypatch.setattr(jobs,"get_job",lambda *a:job)
    monkeypatch.setattr(jobs,"serialize_job",lambda *a,**k:{"public_status":status,"result":{},"request":{"interval":"1m"}})
    result=refresh_status.read_refresh_status(db=object(),job_id=7)
    assert result["resume"] is None
    if status in {"completed","partial"}:
        assert result["resume_requirements"]["trade_date"]==str(DAY)
        assert result["resume_requirements"]["required_fields"]==["market_data_params.intraday_interval"]
        assert result["evidence_status"] in {"rebuild_required","partial_rebuild_required"}
    else:
        assert not result["evidence_rebuild_required"]
        assert result["operation_status"]==status


@pytest.mark.parametrize("interval", ["1m","5m","15m"])
@pytest.mark.parametrize("status", ["queued","running","success","error"])
def test_deduplicated_stock_action_keeps_each_callers_resume(monkeypatch, interval, status):
    from app.ai import agentic_execution as execution
    from app.jobs import taiwan_intraday_demand as demand
    job=SimpleNamespace(id=17,status=status)
    monkeypatch.setattr(execution,"enqueue_consumer_demand",lambda *a,**k:(job,False))
    monkeypatch.setattr(execution,"_public_job_status",lambda _:status)
    monkeypatch.setattr(demand,"consumer_request",lambda _:{"stock_id":"1802","trade_date":str(DAY)})
    runs,_=execution.execute_tool_plan(db=object(),can_external_fetch=True,
        budget={"max_calls":1,"max_external_fetches":1,"max_total_seconds":30},
        plan={"tool_plan":[{"tool":"tw.refresh_intraday_bars","args":{
            "stock_id":"1802","interval":"1m","requested_interval":interval,"trade_date":str(DAY)}}]})
    assert runs[0]["job"]["job_id"]==17 and runs[0]["job"]["deduplicated"] is True
    resume=runs[0]["job"]["resume"]["arguments"]
    assert resume["target"]["id"]=="1802"
    assert resume["market_data_params"]=={"trade_date":str(DAY),"include_intraday":True,"intraday_interval":interval}
    assert resume["realtime_policy"]=="cache_only" and resume["refresh_if_missing"] is False
    assert runs[0]["operation_status"]==("pending" if status in {"queued","running"} else "succeeded" if status=="success" else "failed")


@pytest.mark.parametrize("condition,expected", [("complete","completed"),("partial","partial"),("missing","failed"),("acquisition_failed","partial")])
def test_index_command_rereads_coverage_before_claiming_success(monkeypatch, condition, expected):
    from app.ai import agentic_execution as execution
    from app.market_data.integration_contracts import AcquisitionStatus
    db,engine=_db()
    try:
        if condition!="missing":
            seed_index(db,"TAIEX",omitted=(32,) if condition=="partial" else ())
        acquisition=SimpleNamespace(acquisition=SimpleNamespace(status=AcquisitionStatus.FAILED if condition=="acquisition_failed" else AcquisitionStatus.COMPLETED),persistence=SimpleNamespace(attempted=False))
        monkeypatch.setattr(index_operations,"refresh_taiwan_current_index_operation",lambda *a,**k:acquisition)
        monkeypatch.setattr(execution.agentic_common,"_now",lambda:NOW)
        result=execution._execute_tool(db,"tw.refresh_index_intraday_bars",{"index_id":"TAIEX","trade_date":str(DAY),"requested_interval":"5m"})
        assert result["status"]==expected
        assert result["requested_interval"]==result["effective_interval"]=="5m"
        assert result["reread_ready"] is (condition=="complete")
        assert execution._operation_status("success",result)==("succeeded" if condition=="complete" else "failed" if condition=="missing" else "partial")
    finally:
        db.close();engine.dispose()


def test_index_historical_or_bad_interval_rejected_before_external_io(monkeypatch):
    acquire=Mock(side_effect=AssertionError("invalid scope must not acquire"))
    monkeypatch.setattr(index_operations,"refresh_taiwan_current_index_operation",acquire)
    for kwargs in ({"trade_date":DAY-timedelta(days=1)}, {"interval":"1d"}, {"interval":"malformed"}):
        with pytest.raises(ValueError):
            index_operations.refresh_taiwan_index_intraday_bars_operation(object(),index_id="TAIEX",requested_at=NOW,**kwargs)
    assert acquire.call_count==0


@pytest.mark.parametrize("historical", [False, True])
def test_index_manifest_fill_invocation_preserves_window_or_declares_unfillable(historical):
    canonical={"ok":True,"request_status":"completed","target":{"type":"tw_index","id":"TAIEX","market":"TW"},"evidence":{},"execution":{}}
    selection={"version":"test","required":["intraday.bars"],"optional":[],"output":"evidence_only"}
    day=DAY-timedelta(days=1) if historical else DAY
    payload={"expected_trade_date":str(day),"requested_interval":"5m","point_count":0,"is_partial":True,"coverage_status":"missing"}
    manifest=capability_contract.build_manifest(canonical=canonical,selection=selection,projected_data={"intraday.bars":payload},now=NOW)
    item=manifest["capabilities"][0]
    assert item["fill_state"]["market_data_params"]["intraday_interval"]=="5m"
    plan=capability_contract.build_fill_plan(canonical=canonical,selection=selection,manifest=manifest,scope_type="tw_index")
    if historical:
        assert not plan["actions"]
        assert any(x["reason"]=="TW_INDEX_INTRADAY_HISTORY_REFRESH_UNAVAILABLE" for x in plan["unfillable_actions"])
    else:
        action=plan["actions"][0]
        assert action["operation"]=="tw.refresh_index_intraday_bars"
        assert action["invoke"]["arguments"]["market_data_params"]["intraday_interval"]=="5m"
        assert action["invoke"]["arguments"]["market_data_params"]["trade_date"]==str(DAY)


@pytest.mark.parametrize("symbol", ["1303","1802","3711"])
def test_non_tier_a_cache_miss_then_exact_date_five_minute_readback(monkeypatch, symbol):
    db,engine=stock_db()
    try:
        db.add(StockMaster(stock_id=symbol,stock_name=symbol,market="TWSE",instrument_type="stock"));db.commit()
        service=TaiwanBarService(db)
        monkeypatch.setattr(TaiwanBarService,"read_current_session_presentation_events",lambda *a,**k:())
        def read(**kwargs):
            kwargs["session_scope"]=TaiwanBarSessionScope(kwargs["session_scope"])
            return service.read_scoped_bars(**{k:v for k,v in kwargs.items() if k!="db"})
        deps=SimpleNamespace(read_taiwan_bars=read)
        params={"trade_date":str(DAY),"intraday_interval":"5m","payload_level":"full"}
        before=_compact_intraday_bars(dependencies=deps,db=db,stock_id=symbol,include_intraday=True,market_data_params=params,calendar_status={"checked_at":NOW})
        assert not before["series"]["5m"]["points"]
        _seed_session(db,trade_date=DAY,provider=FUGLE_INTRADAY_PROVIDER,source_name=FUGLE_INTRADAY_SOURCE,
            parser_version=FUGLE_INTRADAY_PARSER_VERSION,authority="vendor",minutes=45)
        db.query(MarketIntradayBar).update({"stock_id":symbol,"symbol":symbol});db.commit()
        resume=refresh_status.taiwan_intraday_resume(target={"type":"tw_stock","id":symbol},trade_date=str(DAY),requested_interval="5m")
        after=_compact_intraday_bars(dependencies=deps,db=db,stock_id=symbol,include_intraday=True,market_data_params=resume["arguments"]["market_data_params"],calendar_status={"checked_at":NOW})
        assert after["series"]["5m"]["points"]
        assert after["series"]["5m"]["requested_interval"]==after["series"]["5m"]["effective_interval"]=="5m"
        assert after["trade_date"]==str(DAY)
    finally:
        db.close();engine.dispose()


@pytest.mark.parametrize("symbol", ["2330","1101"])
def test_stock_aggregate_preserves_unknown_volume_and_trade_value(symbol):
    db,engine=stock_db()
    try:
        _seed_session(db,trade_date=DAY,provider=FUGLE_INTRADAY_PROVIDER,source_name=FUGLE_INTRADAY_SOURCE,
            parser_version=FUGLE_INTRADAY_PARSER_VERSION,authority="vendor",minutes=45)
        if symbol!="2330":
            db.add(StockMaster(stock_id=symbol,stock_name=symbol,market="TWSE",instrument_type="stock"))
            db.query(MarketIntradayBar).update({"stock_id":symbol,"symbol":symbol})
        row=db.query(MarketIntradayBar).filter_by(stock_id=symbol).order_by(MarketIntradayBar.bar_time).all()[32]
        row.trade_volume=None;row.trade_value=None;db.commit()
        series=TaiwanBarService(db).read_current_session_bars(instrument_id=symbol,interval="5m",requested_at=NOW)
        bar=next(x for x in series.bars if x.start_at.minute==30)
        assert bar.volume is None and bar.turnover_value is None
    finally:
        db.close();engine.dispose()


@pytest.mark.parametrize("selected,external,policy,expected", [
    (False,True,"prefer_live",False),(True,False,"prefer_live",False),
    (True,True,"cache_only",False),(True,True,"prefer_live",True),
])
def test_index_tool_stage_requires_explicit_action_and_fetch_policy(monkeypatch, selected, external, policy, expected):
    from app.ai import ask_tool_stage, agentic_execution
    from app.ai.schemas import AiAskRequest
    execute=Mock(return_value=([],[]))
    monkeypatch.setattr(agentic_execution,"execute_tool_plan",execute)
    monkeypatch.setattr(capability_contract,"selected_fill_capabilities",lambda **k:("intraday.bars",))
    payload=AiAskRequest(question="Read index bars",contract_version="omi.decision.v4",target={"type":"tw_index","id":"TAIEX"},
        allow_external_fetch=external,tool_budget={"max_calls":1,"max_external_fetches":1,"max_total_seconds":30},
        market_data_params={"trade_date":str(DAY),"intraday_interval":"5m"},
        continuation={"selected_action_ids":["test"]} if selected else {})
    ask_tool_stage.execute_tool_stages(scope_type="tw_index",payload=payload,resolution=object(),
        policy={"can_external_fetch":external},query_plan={"selected_capabilities":["intraday.bars"],"realtime_policy":policy},
        freshness_result={"refresh_recommended":True},progress=object(),progress_callback=None,execute_registered_fill=execute,
        resolution_target=lambda _:{"type":"tw_index","id":"TAIEX"},require_scope_id=lambda *a:"TAIEX",require_group_id=lambda _:0,
        refresh_before_answer_enabled=lambda _:True,run_us_stock_tool_session=Mock(),run_tw_stock_tool_session=Mock(),run_tw_watchlist_tool_session=Mock())
    assert bool(execute.call_count) is expected
    if expected:
        args=execute.call_args.kwargs["plan"]["tool_plan"][0]["args"]
        assert args["requested_interval"]=="5m" and args["trade_date"]==str(DAY)


def test_index_background_status_resumes_exact_requested_interval(monkeypatch):
    from app.ai import agentic_execution
    from app.jobs import service as jobs
    job=SimpleNamespace(id=27,job_type=refresh_status.AI_REFRESH_JOB_TYPE)
    request=agentic_execution._background_job_request("tw.refresh_index_intraday_bars",{
        "index_id":"TPEX","trade_date":str(DAY),"requested_interval":"15m","requested_capabilities":["intraday.bars"]})
    monkeypatch.setattr(jobs,"get_job",lambda *a:job)
    monkeypatch.setattr(jobs,"serialize_job",lambda *a,**k:{"request":request,"result":{"tool":"tw.refresh_index_intraday_bars"},"public_status":"partial","target":"TPEX"})
    monkeypatch.setattr(refresh_status,"consumer_request",lambda _:None)
    result=refresh_status.read_refresh_status(db=object(),job_id=27)
    assert result["target"]=={"type":"tw_index","id":"TPEX"}
    assert result["operation_status"]=="partial" and result["evidence_status"]=="partial_rebuild_required"
    assert result["resume"]["arguments"]["market_data_params"]["intraday_interval"]=="15m"
    assert result["resume"]["arguments"]["market_data_params"]["trade_date"]==str(DAY)


def test_index_refresh_forwards_require_live_to_existing_owner(monkeypatch):
    from app.ai import agentic_execution
    from app.market_data.policies import RealtimePolicy
    db,engine=_db()
    try:
        series=read_taiwan_index_intraday_bars(db,index_id="TAIEX",interval="5m",requested_at=NOW)
        command=Mock(return_value=series)
        monkeypatch.setattr(index_operations,"refresh_taiwan_index_intraday_bars_operation",command)
        monkeypatch.setattr(agentic_execution.agentic_common,"_now",lambda:NOW)
        result=agentic_execution._execute_tool(db,"tw.refresh_index_intraday_bars",{
            "index_id":"TAIEX","trade_date":str(DAY),"requested_interval":"5m","policy":"require_live"})
        assert command.call_args.kwargs["policy"] is RealtimePolicy.REQUIRE_LIVE
        assert result["status"]=="failed"
    finally:
        db.close();engine.dispose()
