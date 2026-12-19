"""Positive opening evidence never manufactures OHLC or exempts an ETF clock."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from app.market.tw_bar_aggregation import continuous_session_coverage
from app.market_data.contracts import QuoteObservation, Quantity, QuantityUnit, TradeObservationState
from test_tw_bar_aggregation import _bar, INSTRUMENT, TAIPEI

DAY=date(2026,9,1)
NOW=datetime(2026,9,1,9,5,tzinfo=TAIPEI)


def test_close_index_only_skips_absent_members_and_rechecks_raw_bytes(monkeypatch):
    from hashlib import sha256
    from types import SimpleNamespace
    from unittest.mock import Mock
    from collections import OrderedDict
    from app.market import intraday_repository as repo
    monkeypatch.setattr(repo, "_closing_members", OrderedDict())
    loads = Mock(wraps=repo.json.loads)
    monkeypatch.setattr(repo.json, "loads", loads)
    body = repo.json.dumps(dict(market="TWSE", trade_date=DAY.isoformat(),
                                component_stock_rows=[{"code": "2330"}, {"code": "2330"}]))
    raw = SimpleNamespace(raw_text=body, content_hash=sha256(body.encode()).hexdigest(), error_message=None)
    def read(symbol):
        return repo._closing_payload(raw, SimpleNamespace(venue="TWSE", symbol=symbol), DAY.isoformat())
    assert len(read("2330")["component_stock_rows"]) == 2
    assert read("1102") is None and loads.call_count == 1
    assert len(read("2330")["component_stock_rows"]) == 2 and loads.call_count == 2
    raw.error_message = "must revalidate"
    assert read("1102") is not None and loads.call_count == 3
    raw.error_message = None
    raw.raw_text += " "
    with pytest.raises(ValueError, match="hash mismatch"):
        read("1102")


def quote(symbol='00981A', minute=2, *, volume=0, state=TradeObservationState.INDICATIVE_OBSERVED):
    instrument=INSTRUMENT.model_copy(update={'symbol':symbol})
    event=NOW.replace(minute=minute)
    lineage=_bar(0).lineage.model_copy(update={'provider':'twse_mis','source':'twse_mis_quote_depth',
        'event_at':event,'received_at':event+timedelta(seconds=1),'fetched_at':event+timedelta(seconds=1),
        'raw_receipt_id':'raw_fetch_result:42','observation_id':'taiwan_stock_quote_snapshot:42'})
    return QuoteObservation(instrument=instrument,lineage=lineage,trade_date=DAY,trade_state=state,
        cumulative_scope="regular_board_lot", cumulative_quantity=Quantity(value=Decimal(volume),unit=QuantityUnit.SHARE))


def coverage(evidence, *, symbol='00981A', minutes=(2,4)):
    instrument=INSTRUMENT.model_copy(update={'symbol':symbol})
    bars=tuple(_bar(m).model_copy(update={'instrument':instrument}) for m in minutes)
    return continuous_session_coverage(bars,trade_date=DAY,trading_policy_version='fixture',as_of=NOW,
        instrument=instrument,opening_quote_evidence=tuple(evidence)),bars


@pytest.mark.parametrize('symbol',['00981A','00631L','2330'])
def test_proven_zero_cumulative_prefix_and_actual_interior_hole(symbol):
    rows,bars=coverage([quote(symbol)],symbol=symbol)
    assert [r.status.value for r in rows]==['verified_no_trade','verified_no_trade','observed_trade','missing_evidence','observed_trade']
    assert len(bars)==2 and bars[0].close_price==Decimal('102.5')
    assert rows[0].evidence_refs and rows[0].verified_by


@pytest.mark.parametrize('case',['no_evidence','wrong_symbol','wrong_date','positive_volume_enum',
    'unknown_volume','unknown_scope','odd_lot','future_receipt','missing_lineage','earlier_actual','partial_minute'])
def test_unknown_and_contradictory_prefix_remains_missing(case):
    q=quote();minutes=(2,4)
    if case=='wrong_symbol':q=quote('00631L')
    if case=='wrong_date':q=q.model_copy(update={'trade_date':date(2026,8,31)})
    if case=='positive_volume_enum':q=quote(volume=1000,state=TradeObservationState.AWAITING_FIRST_TRADE)
    if case in {'unknown_scope','odd_lot'}:q=q.model_copy(update={'cumulative_scope':None if case=='unknown_scope' else 'odd_lot'})
    if case=='unknown_volume':q=q.model_copy(update={'cumulative_quantity':None})
    if case=='future_receipt':q=q.model_copy(update={'lineage':q.lineage.model_copy(update={'fetched_at':NOW+timedelta(seconds=1)})})
    if case=='missing_lineage':q=q.model_copy(update={'lineage':q.lineage.model_copy(update={'raw_receipt_id':None})})
    if case=='earlier_actual':minutes=(0,2,4)
    if case=='partial_minute':q=q.model_copy(update={'lineage':q.lineage.model_copy(update={'event_at':NOW.replace(minute=1,second=56)})})
    rows,_=coverage([] if case=='no_evidence' else [q],minutes=minutes)
    assert rows[1].status.value=='missing_evidence'
    if case not in {'earlier_actual','partial_minute'}:
        assert rows[0].status.value=='missing_evidence'


def test_first_actual_quote_with_matching_cumulative_quantity_proves_prefix():
    q=quote(volume=1000,state=TradeObservationState.TRADE_OBSERVED)
    q=q.model_copy(update={'last_trade_price':Decimal(100),
        'last_trade_quantity':Quantity(value=Decimal(1000),unit=QuantityUnit.SHARE)})
    rows,_=coverage([q])
    assert [r.status.value for r in rows[:2]]==['verified_no_trade']*2
    q=q.model_copy(update={'cumulative_quantity':Quantity(value=Decimal(2000),unit=QuantityUnit.SHARE)})
    rows,_=coverage([q])
    assert rows[0].status.value=='missing_evidence'


def seed_quote(db, symbol, *, minute=2, volume=0, receipt_offset=1, raw_hash='fixture', provider='twse_mis'):
    from app.db.models import SourceRegistry, RawFetchResult, TaiwanStockQuoteSnapshot
    event=NOW.replace(minute=minute)
    received=(event+timedelta(seconds=receipt_offset)).astimezone(timezone.utc)
    source=db.query(SourceRegistry).filter_by(source_name='twse_mis_quote_depth').first()
    if source is None:
        source=SourceRegistry(source_name='twse_mis_quote_depth',source_type='api',category='market_data')
        db.add(source);db.flush()
    raw=RawFetchResult(source_id=source.id,fetched_at=received,content_hash=raw_hash,
        parser_version='twse.mis.getStockInfo.v1',raw_text='{"msgArray":[]}')
    db.add(raw);db.flush()
    row=TaiwanStockQuoteSnapshot(source_id=source.id,raw_result_id=raw.id,provider=provider,
        market='TWSE',stock_id=symbol,source=source.source_name,trade_date=DAY,
        quote_time=event,received_at=received,session_phase='opening_auction_delayed',
        market_session='continuous',observation_state='indicative',trade_state='indicative_observed',
        raw_contract_version=raw.parser_version,total_volume_lots=volume)
    db.add(row);db.commit()
    return row


@pytest.mark.parametrize('symbol',['00981A','00631L','2330'])
def test_canonical_repository_service_and_bootstrap_share_opening_proof(monkeypatch,symbol):
    from app.db.models import MarketIntradayBar,StockMaster
    from app.market.tw_bar_service import TaiwanBarService
    from app.market import tw_intraday_platform as platform
    from app.market.tw_intraday_capabilities import KGI_INTRADAY_PROVIDER,KGI_INTRADAY_SOURCE,KGI_INTRADAY_PARSER_VERSION
    from test_tw_bar_service import _db,_seed_session
    db,engine=_db()
    try:
        _seed_session(db,trade_date=DAY,provider=KGI_INTRADAY_PROVIDER,source_name=KGI_INTRADAY_SOURCE,
            parser_version=KGI_INTRADAY_PARSER_VERSION,authority='broker',start_minute=2,minutes=3)
        kind='stock' if symbol=='2330' else 'etf'
        for row in db.query(MarketIntradayBar):
            row.stock_id=row.symbol=symbol;row.instrument_type=kind
        master=db.query(StockMaster).filter_by(stock_id='2330').one();master.stock_id=symbol;master.instrument_type=kind
        db.commit()
        seed_quote(db,symbol)
        now=NOW+timedelta(seconds=30)
        result=TaiwanBarService(db).read_current_session_bars(instrument_id=symbol,interval='1m',requested_at=now,
            bypass_snapshot_cache=True)
        assert len(result.bars)==3
        assert result.current_session_coverage.missing_bucket_count==0
        assert result.current_session_coverage.observed_bucket_count==5
        assert result.bucket_coverage[0].status.value=='verified_no_trade'
        captured=[]
        monkeypatch.setattr(platform.MarketDataGateway,'resolve_bars',lambda self,requirement,**kwargs:captured.append(requirement))
        platform.refresh_taiwan_intraday_bars(db,stock_id=symbol,requested_at=now,target_trade_date=DAY)
        assert captured[0].request.coverage.minimum_bar_count==3
    finally:
        db.close();engine.dispose()


@pytest.mark.parametrize('case',['future_receipt','missing_lineage','positive_volume_enum','earlier_positive'])
def test_persisted_opening_evidence_cannot_excuse_unknown(case):
    from app.market.public_quote_repository import TaiwanPublicQuoteRepository
    from test_tw_bar_service import _db
    db,engine=_db()
    try:
        seed_quote(db,'2330',receipt_offset=300 if case=='future_receipt' else 1,
            raw_hash=None if case=='missing_lineage' else 'fixture',volume=1 if case=='positive_volume_enum' else 0)
        if case=='earlier_positive':seed_quote(db,'2330',minute=0,volume=1)
        proof=TaiwanPublicQuoteRepository(db).load_opening_quote_evidence(INSTRUMENT,trade_date=DAY,requested_at=NOW)
        rows,_=coverage(proof,symbol='2330')
        assert rows[0].status.value=='missing_evidence'
    finally:
        db.close();engine.dispose()


def test_invalid_first_positive_cannot_hide_later_valid_positive():
    from app.market.public_quote_repository import TaiwanPublicQuoteRepository
    from test_tw_bar_service import _db
    db,engine=_db()
    try:
        seed_quote(db,'2330',minute=0,volume=1,raw_hash=None)
        seed_quote(db,'2330',minute=1,volume=2)
        seed_quote(db,'2330',minute=2,volume=0)
        proof=TaiwanPublicQuoteRepository(db).load_opening_quote_evidence(INSTRUMENT,trade_date=DAY,requested_at=NOW)
        rows,_=coverage(proof,symbol='2330')
        assert all(row.status.value=='missing_evidence' for row in rows[:2])
    finally:
        db.close();engine.dispose()


def test_opening_receipt_invalidates_same_minute_snapshot():
    from app.market.tw_bar_service import TaiwanBarService
    from test_tw_bar_service import _db,_seed_session
    from app.market.tw_intraday_capabilities import KGI_INTRADAY_PROVIDER,KGI_INTRADAY_SOURCE,KGI_INTRADAY_PARSER_VERSION
    db,engine=_db()
    try:
        _seed_session(db,trade_date=DAY,provider=KGI_INTRADAY_PROVIDER,source_name=KGI_INTRADAY_SOURCE,
            parser_version=KGI_INTRADAY_PARSER_VERSION,authority='broker',start_minute=2,minutes=3)
        service=TaiwanBarService(db)
        before=service.read_current_session_bars(instrument_id='2330',requested_at=NOW+timedelta(seconds=10))
        assert before.current_session_coverage.missing_bucket_count==2
        seed_quote(db,'2330')
        after=service.read_current_session_bars(instrument_id='2330',requested_at=NOW+timedelta(seconds=11))
        assert after.current_session_coverage.missing_bucket_count==0
        assert after.current_session_coverage.snapshot_revision!=before.current_session_coverage.snapshot_revision
        assert after.current_session_coverage.snapshot_bar_count==len(after.bars)==3
    finally:
        db.close();engine.dispose()


def test_demand_finishes_original_target_while_new_tail_stays_missing(monkeypatch):
    from test_tw_bar_service import use_regular_trading_session
    use_regular_trading_session(monkeypatch, NOW)
    from app.jobs.taiwan_intraday_demand import _reread
    from test_tw_bar_service import _db,_seed_session
    from app.market.tw_intraday_capabilities import KGI_INTRADAY_PROVIDER,KGI_INTRADAY_SOURCE,KGI_INTRADAY_PARSER_VERSION
    db,engine=_db()
    try:
        _seed_session(db,trade_date=DAY,provider=KGI_INTRADAY_PROVIDER,source_name=KGI_INTRADAY_SOURCE,
            parser_version=KGI_INTRADAY_PARSER_VERSION,authority='broker',start_minute=0,minutes=5)
        request={'stock_id':'2330','trade_date':DAY.isoformat(),'desired_coverage_end_at':NOW.isoformat()}
        result=_reread(db,request,NOW+timedelta(minutes=1,seconds=10))
        assert result['reread_ready'] is True
        assert result['snapshot_phase']!='ready'
        assert result['current_session_bar_count']==5
        assert result['target_covered_bucket_count']==5
        assert result['latest_tail_missing_bucket_count']==1
    finally:
        db.close();engine.dispose()


def test_demand_full_target_requires_known_market_semantics(monkeypatch):
    from app.jobs.taiwan_intraday_demand import _reread
    from test_tw_bar_service import _db,_seed_session
    from app.market.tw_intraday_capabilities import KGI_INTRADAY_PROVIDER,KGI_INTRADAY_SOURCE,KGI_INTRADAY_PARSER_VERSION
    db,engine=_db()
    try:
        _seed_session(db,trade_date=DAY,provider=KGI_INTRADAY_PROVIDER,source_name=KGI_INTRADAY_SOURCE,
            parser_version=KGI_INTRADAY_PARSER_VERSION,authority='broker',start_minute=0,minutes=5)
        monkeypatch.setattr('app.market.tw_bar_service.get_taiwan_disposition_status',
            lambda *a,**k:dict(cache_status='missing',is_active=False))
        request={'stock_id':'2330','trade_date':DAY.isoformat(),'desired_coverage_end_at':NOW.isoformat()}
        result=_reread(db,request,NOW+timedelta(seconds=10))
        assert result['target_covered_bucket_count']==5
        assert result['reread_ready'] is False
    finally:db.close();engine.dispose()


def seed_fugle_quote(db, payload, received):
    from app.db.models import SourceRegistry,RawFetchResult,TaiwanStockQuoteSnapshot
    import json
    from hashlib import sha256
    source=db.query(SourceRegistry).filter_by(source_name='fugle_intraday_quote').first()
    if source is None:
        source=SourceRegistry(source_name='fugle_intraday_quote',source_type='api',category='market_data')
        db.add(source);db.flush()
    raw_text=json.dumps(payload,ensure_ascii=False,separators=(',',':'))
    raw=RawFetchResult(source_id=source.id,raw_text=raw_text,content_hash=sha256(raw_text.encode()).hexdigest(),
        parser_version='fugle.http.quote.v1',fetched_at=received)
    db.add(raw);db.flush()
    event=datetime.fromtimestamp(payload['lastTrade']['time']/1000000,timezone.utc).astimezone(NOW.tzinfo)
    row=TaiwanStockQuoteSnapshot(source_id=source.id,raw_result_id=raw.id,provider='fugle_marketdata',
        market='TWSE',stock_id=payload['symbol'],source=source.source_name,trade_date=event.date(),quote_time=event,
        received_at=received.astimezone(timezone.utc),session_phase='intraday',market_session='continuous',observation_state='available',trade_state='trade_observed',
        raw_contract_version=raw.parser_version,last_price=payload['lastTrade']['price'],
        open_price=payload.get('openPrice'),
        last_trade_volume_lots=payload['lastTrade']['size'],total_volume_lots=payload['total']['tradeVolume'])
    db.add(row);db.commit()
    return row


def test_decoded_price_only_does_not_hide_positive_or_opening_role():
    from app.market.public_quote_repository import TaiwanPublicQuoteRepository
    from test_tw_bar_service import _db
    db,engine=_db()
    try:
        at=NOW.replace(minute=0)
        payload=dict(symbol='2330',date=DAY.isoformat(),type='EQUITY',exchange='TWSE',market='TSE',
            lastTrade=dict(time=int(at.timestamp()*1000000),price=100,size=1),
            total=dict(time=0,tradeVolume=1,tradeValue=100000))
        row=seed_fugle_quote(db,payload,at+timedelta(seconds=1))
        repo=TaiwanPublicQuoteRepository(db)
        assert repo._decode_row(INSTRUMENT,row).observation.cumulative_quantity is None
        seed_quote(db,'2330',minute=1,volume=2)
        seed_quote(db,'2330',minute=2,volume=0)
        proof=repo.load_opening_quote_evidence(INSTRUMENT,trade_date=DAY,requested_at=NOW)
        rows,_=coverage(proof,symbol='2330')
        assert all(row.status.value=='missing_evidence' for row in rows[:2])
    finally:db.close();engine.dispose()


@pytest.mark.parametrize('case',['actual','historical_cutoff','wrong_scope','future_open','earlier_positive'])
@pytest.mark.parametrize('symbol,filename,opened,volume',[
    ('00981A','tw_fugle_opening_r4.json','2026-10-29T09:02:00.861081+08:00',32739000),
    ('00631L','tw_fugle_opening_00631l_r4.json','2026-10-29T09:02:00.331186+08:00',None)])
def test_real_persisted_fugle_open_time_proves_only_qualified_prefix(case,symbol,filename,opened,volume):
    from pathlib import Path
    import json
    from app.market.public_quote_repository import TaiwanPublicQuoteRepository
    from test_tw_bar_service import _db
    receipt=json.loads((Path(__file__).parent/'fixtures'/filename).read_text(encoding='utf-8'))
    payload=json.loads(receipt['raw_text'])
    received=datetime.fromisoformat(receipt['fetched_at']).replace(tzinfo=timezone.utc)
    if case=='wrong_scope':payload['market']='ODDLOT'
    if case=='future_open':payload['openTime']=int((received+timedelta(seconds=1)).timestamp()*1000000)
    db,engine=_db()
    try:
        seed_fugle_quote(db,payload,received)
        instrument=INSTRUMENT.model_copy(update={'symbol':symbol})
        at=received-timedelta(seconds=1) if case=='historical_cutoff' else received+timedelta(seconds=1)
        proof=TaiwanPublicQuoteRepository(db).load_opening_quote_evidence(instrument,trade_date=date(2026,10,29),requested_at=at)
        bars=tuple(_bar(m).model_copy(update={'instrument':instrument,
            'start_at':_bar(m).start_at.replace(month=10,day=29),'end_at':_bar(m).end_at.replace(month=10,day=29)})
            for m in ((0,2,4) if case=='earlier_positive' else (2,4)))
        rows=continuous_session_coverage(bars,trade_date=date(2026,10,29),trading_policy_version='fixture',
            as_of=at,instrument=instrument,opening_quote_evidence=proof)
        assert rows[1].status.value==('verified_no_trade' if case=='actual' else 'missing_evidence')
        if case=='actual':
            assert proof[0].first_trade_at.isoformat()==opened
            assert proof[0].cumulative_quantity.value==(volume or payload['total']['tradeVolume']*1000)
    finally:db.close();engine.dispose()


def cumulative(minute, total=1000, **changes):
    event = NOW.replace(minute=minute, second=0)
    q = quote("2330", minute, volume=total, state=TradeObservationState.TRADE_OBSERVED)
    return q.model_copy(update={"cumulative_scope": "regular_board_lot", "cumulative_event_at": event,
        "lineage": q.lineage.model_copy(update={"raw_receipt_id": f"raw_fetch_result:{minute}",
            "received_at": event, "fetched_at": event}), **changes})


@pytest.mark.parametrize("case", ["unchanged", "increase", "reset", "disconnect", "wrong_scope",
                                 "duplicate_receipt", "conflicting_trade", "limit_price_only"])
def test_elapsed_interior_and_tail_require_independent_cumulative_evidence(case):
    first, second = cumulative(2), cumulative(3)
    minutes = (0,)
    if case == "increase":
        second = cumulative(3, 2000)
    elif case == "reset":
        second = cumulative(3, 100)
    elif case == "disconnect":
        second = cumulative(5)
    elif case == "wrong_scope":
        second = cumulative(3, cumulative_scope=None)
    elif case == "duplicate_receipt":
        second = second.model_copy(update={"lineage": second.lineage.model_copy(
            update={"raw_receipt_id": first.lineage.raw_receipt_id})})
    elif case == "conflicting_trade":
        minutes = (0, 2)
    elif case == "limit_price_only":
        first = first.model_copy(update={"cumulative_event_at": None})
    rows, actual = coverage([first, second], symbol="2330", minutes=minutes)
    assert rows[2].status.value == ("verified_no_trade" if case == "unchanged" else
                                    "observed_trade" if case == "conflicting_trade" else "missing_evidence")
    assert len(actual) == len(minutes)
    assert rows[-1].status.value == "missing_evidence"


def test_verified_empty_prefix_requires_no_bar_acquisition(monkeypatch):
    from test_tw_bar_service import use_regular_trading_session
    use_regular_trading_session(monkeypatch, NOW)
    monkeypatch.setattr("app.market.tw_intraday_acquisition.TaiwanIntradayAcquisitionExecutor.acquire_bar_observations",
                        lambda *a, **kw: pytest.fail("verified prefix must not access a provider"))
    from app.db.models import StockMaster
    from app.market.tw_intraday_platform import refresh_taiwan_intraday_bars
    from test_tw_bar_service import _db
    db, engine = _db()
    try:
        seed_quote(db, "2330")
        cutoff = NOW.replace(minute=2, second=0)
        result = refresh_taiwan_intraday_bars(db, stock_id="2330", target_trade_date=DAY,
            desired_coverage_end_at=cutoff, requested_at=NOW)
        assert not result.resolved.bars and "TW_VERIFIED_NO_TRADE_COVERAGE" in result.limitations
        assert result.requirement.bounds.max_external_calls == 0
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("fault", [None, "no_exchange", "wrong_scope", "missing_positive", "bad_ohlc", "adjusted"])
def test_dated_minutes_need_independent_board_lot_close(fault):
    import json
    from types import SimpleNamespace
    from app.market.intraday_repository import _reconciled_session_gaps
    start = NOW.replace(minute=0)
    close = NOW.replace(hour=13, minute=30)
    raw = {"symbol": "2330", "type": "EQUITY", "exchange": "TWSE", "market": "TSE", "timeframe": "1",
           "data": [{"date": at.isoformat(), "open": 530, "high": 530, "low": 530, "close": 530, "volume": 1}
                    for at in (start, close)]}
    url = ("https://api.fugle.tw/marketdata/v1.0/stock/historical/candles/2330?"
           "timeframe=1&from=2026-09-01&to=2026-09-01&fields=open,high,low,close,volume&sort=asc")
    if fault == "wrong_scope":
        url += "&type=oddlot"
    if fault == "bad_ohlc":
        raw["data"][-1]["high"] = 520
    if fault == "adjusted":
        raw["adjusted"] = True
    receipts = (SimpleNamespace(id=4, url=url, raw_text=json.dumps(raw)),)
    bar = _bar(0).model_copy(update={**{k: Decimal(530) for k in ("open_price","high_price","low_price","close_price")},
        "volume": Quantity(value=1000,unit=QuantityUnit.SHARE)})
    def verify(at, price, lots):
        assert (at, price, lots) == (close, 530, 2)
        return None if fault == "no_exchange" else 7
    gaps = _reconciled_session_gaps(INSTRUMENT, start, close, receipts,
        [] if fault == "missing_positive" else [bar], closing_total_proof=verify)
    if fault:
        assert not gaps
    else:
        assert gaps[start + timedelta(minutes=1)] == ("raw_fetch_result:4", "raw_fetch_result:7")
        assert start not in gaps and close not in gaps and len(gaps) == 264


@pytest.mark.parametrize("fault", [None, "volume", "symbol", "scope", "missing_print", "no_close", "day",
    "confirmed_close", "confirmed_mismatch", "before_confirmation", "two_closes", "exchange_total", "wrong_exchange_total",
    "partial_print", "partial_without_close_receipt", "partial_price_conflict", "partial_missing_positive",
    "partial_excess_volume", "partial_zero_volume", "partial_close_conflict",
    "closed_total", "closed_missing_positive", "closed_single_vendor", "closed_mismatch"])
def test_independent_close_streams_conserve_volume_without_creating_a_bar(fault):
    import json
    from types import SimpleNamespace
    from app.market.intraday_repository import _reconciled_session_gaps
    start = NOW.replace(minute=0)
    close = NOW.replace(hour=13, minute=30)
    times = (start, start + timedelta(minutes=2), close)
    left = [{"date": at.isoformat(), "open": 530, "high": 530, "low": 530, "close": 530, "volume": 1}
            for at in times]
    right = [{"交易日": "20260901", "交易時間": at.strftime("%H%M%S"), "開盤價": "530",
              "最高價": "530", "最低價": "530", "收盤價": "530", "成交量": "1"} for at in times]
    day = {"股票代號": "2330", "交易日": "20260901", "總成交量": "3", "分K": right}
    fugle = {"symbol":"2330","type":"EQUITY","exchange":"TWSE","market":"TSE","date":"2026-09-01","timeframe":"1","data":left}
    path = "https://api.fugle.tw/marketdata/v1.0/stock/intraday/candles/2330"
    if fault == "volume":
        day["總成交量"] = "4"
    elif fault == "symbol":
        day["股票代號"] = "3711"
    elif fault == "scope":
        path += "?type=oddlot"
    elif fault == "missing_print":
        right.pop(1)
    elif fault in {"no_close", "exchange_total", "wrong_exchange_total"} or (fault or "").startswith("closed_"):
        right.pop()
        left.pop()
        day["總成交量"] = "2"
    elif fault == "day":
        fugle["date"] = "2026-08-31"
    confirmation = close + timedelta(minutes=3)
    if fault in {"confirmed_close", "confirmed_mismatch", "before_confirmation", "two_closes"}:
        if fault == "two_closes":
            right.append(dict(right[-1]))
        right[-1]["交易時間"] = "133300"
        if fault == "confirmed_mismatch":
            right[-1]["收盤價"] = "531"
    partial = (fault or "").startswith("partial_")
    if partial:
        left[1]["volume"] = 2
        day["總成交量"] = "4"
        if fault == "partial_price_conflict":
            right[1]["開盤價"] = "529"
        if fault == "partial_excess_volume":
            right[1]["成交量"] = "3"
        if fault == "partial_zero_volume":
            right[1]["成交量"] = "0"
        if fault == "partial_close_conflict":
            right[-1]["成交量"] = "2"
    receipts = (SimpleNamespace(id=1,url=path,raw_text=json.dumps(fugle)),
                SimpleNamespace(id=2,url="https://shop.nstock.tw/api/v2/minute-stock-data/data?stock_id=2330",
                                fetched_at=close if fault == "before_confirmation" else confirmation,
                                raw_text=json.dumps({"data":[day]})))
    bar = _bar(0).model_copy(update={**{k:Decimal(530) for k in ("open_price","high_price","low_price","close_price")},
        "volume": Quantity(value=1000,unit=QuantityUnit.SHARE)})
    proof = None
    if fault in {"exchange_total", "wrong_exchange_total"}:
        def proof(last, price, lots):
            assert last == times[1] and price == Decimal(530) and lots == 2
            return 3 if fault == "exchange_total" else None
    stored = [bar]
    if partial:
        if fault != "partial_missing_positive":
            stored.append(bar.model_copy(update={"start_at": times[1], "end_at": times[1] + timedelta(minutes=1),
                                                 "volume": Quantity(value=2000, unit=QuantityUnit.SHARE)}))
        def proof(last, price, lots):
            assert (last, price, lots) == (close, 530, 4)
            return None if fault == "partial_without_close_receipt" else 3
    corroborate = None
    if (fault or "").startswith("closed_"):
        if fault != "closed_missing_positive":
            stored.append(bar.model_copy(update={"start_at": times[1], "end_at": times[1] + timedelta(minutes=1)}))
        if fault == "closed_single_vendor":
            receipts = receipts[:1]
        def corroborate(last, price, lots):
            assert (last, price, lots) == (times[1], 530, 2)
            return None if fault == "closed_mismatch" else 3
    gaps = _reconciled_session_gaps(INSTRUMENT, start, close, receipts, stored, closing_total_proof=proof,
        corroborating_total=corroborate)
    if fault and fault not in {"confirmed_close", "exchange_total", "partial_print", "closed_total"}:
        assert not gaps
    else:
        assert start + timedelta(minutes=1) in gaps and close not in gaps
        assert times[1] not in gaps  # Raw trading minute is still missing from storage.
        if fault in {"exchange_total", "partial_print", "closed_total"}:
            assert gaps[start + timedelta(minutes=1)] == ("raw_fetch_result:1", "raw_fetch_result:2", "raw_fetch_result:3")
        rows = continuous_session_coverage((bar,), trade_date=DAY, trading_policy_version="fixture",
            instrument=INSTRUMENT, as_of=close, reconciled_empty_minutes=gaps)
        assert [r.status.value for r in rows[:3]] == ["observed_trade","verified_no_trade","missing_evidence"]


@pytest.mark.parametrize("case", ["proven", "open", "unproven", "no_secondary", "broker"])
def test_chart_only_conflict_requires_independent_regular_lot_evidence(case, monkeypatch):
    from app.market.intraday_repository import TaiwanIntradayBarRepository
    from app.market.tw_bar_service import _session_requirement
    repository = TaiwanIntradayBarRepository(None)
    request = _session_requirement(instrument=INSTRUMENT, trade_date=DAY,
        requested_at=NOW.replace(hour=14), current_session=case == "open")
    chart = ("yahoo_finance_chart", "yahoo_finance_chart")
    bars = {chart: [_bar(0), _bar(1), _bar(2)],
            ("fugle_marketdata", "fugle_intraday_candles"): [_bar(0)]}
    if case != "no_secondary":
        bars[("nstock", "nstock_minute_stock_data")] = [_bar(0)]
    if case == "broker":
        bars[("kgi_superpy", "kgi_superpy_minute_kbars")] = [_bar(1)]
    stamp = _bar(1).start_at
    monkeypatch.setattr(repository, "reconciled_empty_minutes",
        lambda *a: {} if case == "unproven" else {stamp: ("raw_fetch_result:1", "raw_fetch_result:2")})
    found = repository._disputed_chart_buckets(request, bars)
    assert found == ({stamp} if case == "proven" else set())
    assert [b.start_at for b in bars[chart]] == [
        _bar(i).start_at for i in ((0, 2) if case == "proven" else (0, 1, 2))]


@pytest.mark.parametrize("fault", [None, "mismatch", "absent", "provisional", "late",
                                    "cache", "batch", "failed", "receipt", "old_version",
                                    "partial", "partial_conflict", "partial_provisional", "partial_malformed",
                                    "partial_suffix", "partial_wrong_suffix"])
def test_legacy_direct_close_can_corroborate_volume_only_with_original_v2_receipt(fault):
    from app.market.intraday_repository import _closing_total_verdict
    close = NOW.replace(hour=13, minute=30)
    confirmed = close + timedelta(minutes=3)
    fetched = confirmed + timedelta(hours=2)
    version = "tw.market_breadth.stock_state.v2"
    day = close.date().isoformat()
    state = dict(trade_date=day, price=25.2, has_actual_trade=True, price_as_of=close.isoformat(),
                 cumulative_volume_lots=9, lineage=None)
    row = dict(code=INSTRUMENT.symbol, market=INSTRUMENT.venue, trade_date=day, market_session="closing_auction",
               has_actual_trade=True, price_semantics="actual_trade", price_source="z", cumulative_volume_lots=9,
               current_price=25.2, snapshot_as_of=close.isoformat(), price_as_of=close.isoformat(),
               actual_trade_reason_code="ACTUAL_TRADE_PRICE_AVAILABLE", price_lineage=None,
               state_contract_version=version)
    payload = dict(version="tw.market.breadth.v2", scope="full_market_registered_stock_universe",
                   source="twse_mis_live_breadth_partial", state_contract_version=version, trade_date=day,
                   market=INSTRUMENT.venue, observation_received_at=fetched.isoformat(), is_provisional=False,
                   snapshot_as_of=confirmed.isoformat(), failed_batch_count=0, skipped_batch_count=0,
                   batch_failures=[], attempted_batch_count=10, price_states={INSTRUMENT.symbol:state})
    if fault == "mismatch": state["cumulative_volume_lots"] += 1
    if fault == "absent": payload.pop("price_states")
    if fault == "provisional": payload["is_provisional"] = True
    if fault == "late": payload["observation_received_at"] = (fetched + timedelta(seconds=1)).isoformat()
    if fault == "cache": row["price_source"] = "session_cache"
    if fault == "batch": payload["acquisition_diagnostics"] = {"batches":[]}
    if fault == "failed": payload["failed_batch_count"] = 1
    if fault == "receipt": row["observation_received_at"] = fetched.isoformat()
    if fault == "old_version": payload["version"] = "tw.market.breadth.v1"
    if fault and fault.startswith("partial"):
        payload.update(failed_batch_count=1, skipped_batch_count=1,
                       batch_failures=[{"attempted": True}, {"attempted": False}])
        if fault.endswith("suffix"):
            payload["skipped_batch_count"] = 3
            payload["batch_failures"][1].update(reason="budget_exhausted",
                batch_ordinal=11 if fault == "partial_suffix" else 10)
        if fault == "partial_conflict":
            row["current_price"] = state["price"] = 25.1
        if fault == "partial_provisional":
            payload["is_provisional"] = True
        if fault == "partial_malformed":
            payload["batch_failures"][1].clear()
    expected = "verified" if fault is None else "check_earlier" if fault in ("partial", "partial_suffix") else "reject"
    assert _closing_total_verdict(payload, row, INSTRUMENT, close, confirmed, fetched,
                                  close, Decimal("25.2"), Decimal(9)) == expected


@pytest.mark.parametrize("fault", ["none", "flat_z", "wrong_total", "wrong_last", "stale_cache", "early_receipt",
                                   "wrong_venue", "other_symbol", "bad_batch", "fallback", "other_scope", "future_print"])
def test_exchange_final_total_needs_same_regular_scope_and_confirmed_direct_trade(fault):
    from app.market.intraday_repository import _closing_total_verdict
    close = NOW.replace(hour=13, minute=30)
    confirmed = close + timedelta(minutes=3)
    last = close - timedelta(minutes=6)
    received = confirmed - timedelta(seconds=1) if fault == "early_receipt" else confirmed
    row = dict(code="2073" if fault == "other_symbol" else INSTRUMENT.symbol,
               market="TPEX" if fault == "wrong_venue" else INSTRUMENT.venue, trade_date=close.date().isoformat(),
               market_session="closing_auction", has_actual_trade=True, price_semantics="actual_trade",
               price_source="session_cache" if fault == "stale_cache" else "z" if fault == "flat_z" else "trade.z",
               cumulative_volume_lots=10 if fault == "wrong_total" else 9, current_price=25.2,
               snapshot_as_of=close.isoformat(), price_as_of=(last + timedelta(seconds=65 if fault == "wrong_last" else 55)).isoformat(),
               observation_received_at=received.isoformat())
    if fault == "future_print":
        last = close
        row["price_as_of"] = (close + timedelta(seconds=59)).isoformat()
    batch = dict(phase="scan", receipt_at=received.isoformat(), response_status_code=429 if fault == "bad_batch" else 200,
                 message_digest_sha256="1" * 64, response_digest_sha256="2" * 64)
    payload = dict(scope="odd_lot" if fault == "other_scope" else "full_market_registered_stock_universe",
                   acquisition_fallback=fault == "fallback", acquisition_diagnostics={"batches": [batch]})
    expected = "verified" if fault in {"none", "flat_z"} else "reject"
    assert _closing_total_verdict(payload, row, INSTRUMENT, close, confirmed, confirmed + timedelta(seconds=1),
                                  last, Decimal("25.2"), Decimal(9)) == expected


@pytest.mark.parametrize("fault", [None, "missing_tick", "wrong_total", "wrong_symbol", "wrong_day",
                                  "late_raw", "future_bar", "changed_hash", "reset", "unhealthy"])
def test_sparse_prefix_requires_two_matching_reports_and_every_positive_bar(fault):
    import json
    from hashlib import sha256
    from types import SimpleNamespace
    from app.market.intraday_repository import _verified_intraday_prefix
    from app.market.providers.twse_mis import STOCK_INFO_URL
    from app.market.providers.tw_intraday_bars import NSTOCK_MINUTE_URL

    start = NOW.replace(minute=0)
    end = NOW.replace(minute=5)
    receipt = start.replace(minute=4)
    def raw(identity, url, body):
        text = json.dumps(body)
        return SimpleNamespace(id=identity, raw_text=text, content_hash=sha256(text.encode()).hexdigest(),
                               url=url, error_message=None, status_code=200, fetched_at=receipt)
    bars, points = [], []
    for minute in (0, 3):
        b = _bar(minute)
        b = b.model_copy(update={"lineage": b.lineage.model_copy(update={"raw_receipt_id": "raw_fetch_result:2",
                     "fetched_at": end + timedelta(seconds=1) if fault=="future_bar" else receipt}),
                     "volume": Quantity(value=Decimal(1000), unit=QuantityUnit.SHARE)})
        bars.append(b)
        points.append(dict(交易日=DAY.strftime("%Y%m%d"), 交易時間=b.start_at.strftime("%H%M%S"), 成交量=1,
                           開盤價=str(b.open_price), 最高價=str(b.high_price), 最低價=str(b.low_price), 收盤價=str(b.close_price)))
    last = bars[-1].start_at + timedelta(seconds=21)
    row = dict(market="TWSE", code=INSTRUMENT.symbol, trade_date=DAY.isoformat(), market_session="regular",
               has_actual_trade=True, price_source="z", price_semantics="actual_trade", cumulative_volume_lots=2,
               current_price=str(bars[-1].close_price), previous_close=100, price_as_of=last.isoformat(),
               observation_received_at=receipt.isoformat(), snapshot_as_of=last.isoformat())
    batch = dict(phase="scan", receipt_at=receipt.isoformat(), response_status_code=429 if fault=="unhealthy" else 200,
                 response_digest_sha256="a"*64, message_digest_sha256="b"*64)
    if fault in {"wrong_total", "reset"}:
        row["cumulative_volume_lots"] = 3 if fault=="wrong_total" else 0
    exchange = raw(1, STOCK_INFO_URL, dict(scope="full_market_registered_stock_universe", market="TWSE",
        trade_date=DAY.isoformat(), component_stock_rows=[row], acquisition_diagnostics={"batches":[batch]}))
    vendor = raw(2, f"{NSTOCK_MINUTE_URL}?stock_id={INSTRUMENT.symbol}", {"data":[dict(
        股票代號="0050" if fault=="wrong_symbol" else INSTRUMENT.symbol, 參考價=100, 分K=points,
        交易日="20260902" if fault=="wrong_day" else DAY.strftime("%Y%m%d"))]})
    if fault=="late_raw":
        vendor.fetched_at = end + timedelta(seconds=1)
    if fault=="changed_hash":
        exchange.content_hash = "0"*64
    if fault=="missing_tick":
        bars.pop(0)
    proofs = _verified_intraday_prefix(INSTRUMENT, start, end, bars, exchange, vendor)
    expected = {start+timedelta(minutes=i): ("raw_fetch_result:1","raw_fetch_result:2") for i in (1,2)}
    assert proofs == ({} if fault else expected)


@pytest.mark.parametrize("later_volume,reference,expected", [(4, 100, True), (2, 100, False),
                                                           (1, 100, False), (None, 100, False), (4, 99, False)])
@pytest.mark.parametrize("selected_vendor", [True, False])
def test_prefix_locates_contemporaneous_exchange_receipt_after_later_trade(monkeypatch, later_volume, reference,
                                                                        expected, selected_vendor):
    from types import SimpleNamespace
    from app.market import intraday_repository as repo
    from app.market.tw_intraday_capabilities import NSTOCK_INTRADAY_SOURCE
    from app.market import tw_current_market_repository as current

    received = NOW.replace(minute=4)
    later = NOW.replace(hour=13, minute=30)
    vendor = SimpleNamespace(content_hash="v", fetched_at=received, id=2)
    exchange = SimpleNamespace(content_hash="e")
    source = _bar(0)
    source = source.model_copy(update={"lineage": source.lineage.model_copy(update={
        "source": NSTOCK_INTRADAY_SOURCE if selected_vendor else "fugle_intraday_candles",
        "raw_receipt_id": "raw_fetch_result:2" if selected_vendor else "raw_fetch_result:3",
        "content_hash": vendor.content_hash, "fetched_at": received})})
    receipt = dict(source="twse_mis_live_breadth", raw_receipt_id="raw_fetch_result:1", content_hash="e")
    old = dict(lineage=receipt, price_as_of=received-timedelta(minutes=1), previous_close=100, cumulative_volume_lots=2)
    new = dict(old, price_as_of=later, previous_close=reference, cumulative_volume_lots=later_volume)
    calls = []
    def locate(_db, *, requested_at, **kwargs):
        calls.append(requested_at)
        return {INSTRUMENT.symbol: old if requested_at == received else new}
    monkeypatch.setattr(current, "read_breadth_price_states", locate)
    proof = {NOW.replace(minute=2): ("raw_fetch_result:1", "raw_fetch_result:2")}
    monkeypatch.setattr(repo, "_verified_intraday_prefix",
                        lambda *args: proof if args[-2:] == (exchange, vendor) else {})
    db = SimpleNamespace(get=lambda model, key: {1: exchange, 2: vendor}[key])
    reader = repo.TaiwanIntradayBarRepository(db)
    def report(instrument, start, end, at, *, provider, source, received_since):
        assert not selected_vendor and instrument == INSTRUMENT and at == later
        assert source == NSTOCK_INTRADAY_SOURCE and received_since == start
        return vendor
    monkeypatch.setattr(reader, "_minute_report", report)
    result = reader._reconciled_intraday_prefix(
        INSTRUMENT, NOW.replace(minute=0), later, later, (source,))
    assert calls == [later, received]
    assert result == (proof if expected else {})
