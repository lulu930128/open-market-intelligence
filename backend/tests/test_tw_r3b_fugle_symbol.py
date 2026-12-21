"""Exercise the real Fugle HTTP reader and canonical ETF demand offline."""
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from threading import Lock

import pytest

from app.market.providers import fugle_http as http
from app.market_data.contracts import InstrumentKey
from app.market.tw_intraday_platform import build_taiwan_intraday_requirement
from app.market.tw_intraday_capabilities import FUGLE_HTTP_INTRADAY_DESCRIPTOR
from app.market.public_quote_platform import build_taiwan_public_quote_requirement
from app.market.tw_realtime_capabilities import FUGLE_HTTP_QUOTE_DESCRIPTOR
from app.market_data.provider_catalog import plan_data_acquisition_v2
from app.market_data.policies import RealtimePolicy
from app.market.trading_calendar import TAIWAN_TZ

NOW = datetime(2026,10,28,13,25,tzinfo=TAIWAN_TZ)


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(http.settings,'fugle_api_key','offline-fixture')
    monkeypatch.setattr(http,'_windows',http.defaultdict(http._RateWindow))
    monkeypatch.setattr(http,'_transport',Lock())
    class Calls(list):
        bar_count = 265
    calls=Calls()
    def get(url, **kwargs):
        calls.append((url,kwargs))
        symbol=url.rsplit('/',1)[-1]
        body={'symbol':symbol,'type':'ETF' if symbol.startswith('00') else 'EQUITY',
              'exchange':'TWSE','market':'TSE','date':NOW.date().isoformat(),
              'lastTrade':{'price':100,'size':2,'time':int(NOW.timestamp()*1e6)},
              'total':{'tradeVolume':265,'tradeValue':26500000,'time':int(NOW.timestamp()*1e6)},
              'timeframe':'1','data':[{'date':(NOW.replace(hour=9,minute=0)+timedelta(minutes=i)).isoformat(),
                  'open':100,'high':101,'low':99,'close':100,'volume':1} for i in range(calls.bar_count)]}
        return SimpleNamespace(status_code=200,text=json.dumps(body))
    monkeypatch.setattr(http,'get',get)
    return calls


@pytest.mark.parametrize('symbol',['00981A','2330','00679B'])
@pytest.mark.parametrize('kind',['quote','candles'])
def test_default_reader_accepts_canonical_stock_and_etf_routes(transport,symbol,kind):
    instrument=InstrumentKey(market='TW',symbol=symbol,venue='TWSE',instrument_type='etf' if symbol.startswith('00') else 'stock')
    request=(build_taiwan_intraday_requirement(instrument=instrument,interval='1m',range_value='1d',
        policy=RealtimePolicy.PREFER_LIVE,requested_at=NOW,acquiring=True) if kind=='candles' else
        build_taiwan_public_quote_requirement(instrument=instrument,policy=RealtimePolicy.PREFER_LIVE,requested_at=NOW))
    descriptor=FUGLE_HTTP_INTRADAY_DESCRIPTOR if kind=='candles' else FUGLE_HTTP_QUOTE_DESCRIPTOR
    route=plan_data_acquisition_v2(request,(descriptor,)).routes[0]
    assert route.fetch_allowed and not route.subscription_allowed and route.max_external_calls==1
    # Do not replace adapter.reader: this covers the previously bypassed guard.
    result=http.FugleHttpAdapter(clock=lambda:NOW).acquire_route(request,route)
    assert result.summary.status.value=='completed'
    assert result.summary.external_calls==1
    assert len(result.observations)==(265 if kind=='candles' else 1)
    assert len(transport)==1 and transport[0][0].endswith(f'/{kind}/{symbol}')
    assert transport[0][1]['allow_redirects'] is False


@pytest.mark.parametrize('symbol',['','123','12345678','ABCD','00981a','00981AA','00981A/quote','00981A?x=1',
    '../2330','2330#fragment',' 2330','2330 ','2330\n','2330\x00','２３３０','台積電','00981A%2fquote'])
def test_invalid_http_path_segments_never_reach_transport(transport,symbol):
    with pytest.raises(ValueError,match='unsupported Fugle HTTP target'):
        http.read_fugle_http('candles',symbol,1)
    assert transport==[]


# This fixture creates only an in-memory DB and captures dispatch; it does not
# replace acquisition, canonical persistence, resolver, or the final reread.
from test_tw_r3_demand_failure import env


def test_etf_demand_rebuilds_cached_141_bars_to_ready_265(env, transport, monkeypatch):
    from test_tw_bar_service import use_regular_trading_session
    use_regular_trading_session(monkeypatch, NOW)
    from app.db.models import StockMaster, JobRun, MarketIntradayBar, MarketIntradayBarLineage
    from app.jobs import taiwan_intraday_demand as demand
    from app.market.intraday_transaction import TaiwanIntradayBarTransaction
    from app.ai.refresh_status import read_refresh_status
    env.clock[0] = NOW
    instrument = InstrumentKey(market='TW', symbol='00981A', venue='TWSE', instrument_type='etf')
    requirement = build_taiwan_intraday_requirement(instrument=instrument, interval='1m', range_value='1d',
        policy=RealtimePolicy.PREFER_LIVE, requested_at=NOW, acquiring=True)
    route = plan_data_acquisition_v2(requirement, (FUGLE_HTTP_INTRADAY_DESCRIPTOR,)).routes[0]
    transport.bar_count = 141
    acquired = http.FugleHttpAdapter(clock=lambda: NOW).acquire_route(requirement, route)
    with env.factory() as db:
        db.add(StockMaster(stock_id='00981A', stock_name='ETF fixture', market='TWSE', instrument_type='etf', is_active=True))
        db.commit()
        persisted = TaiwanIntradayBarTransaction(db).persist_bar_acquisition(requirement, acquired)
        assert persisted.committed and persisted.observations_written == 141
        job, _ = demand.enqueue_consumer_demand(db, stock_id='00981A', requested_at=NOW,
            consumer='ai', max_external_calls=1, timeout_seconds=12)
        job_id = job.id
        before = demand._reread(db, demand.consumer_request(job), NOW)
        assert before['current_session_bar_count'] == 141 and before['reread_ready'] is False
    transport.clear()
    transport.bar_count = 265
    demand.run_consumer_demand(job_id)
    with env.factory() as db:
        job = db.get(JobRun, job_id)
        result = json.loads(job.result_json)
        assert len(transport) == 1 and transport[0][0].endswith('/candles/00981A')
        assert result['external_call_count'] == result['external_call_budget_used'] == 1
        assert result['bars_written_count'] == 124
        assert db.query(MarketIntradayBar).count() == db.query(MarketIntradayBarLineage).count() == 265
        assert result['current_session_bar_count'] == 265 and result['reread_ready'] is True
        assert result['snapshot_revision'] != before['snapshot_revision']
        assert result['snapshot_revision'] == demand._reread(db, demand.consumer_request(job), NOW)['snapshot_revision']
        public = read_refresh_status(db=db, job_id=job_id)
        assert public['status'] == 'completed' and public['error'] is None
        assert public['materialization']['reread_ready'] is True


def test_future_last_trade_preserves_only_corroborated_opening(env):
    from app.db.models import StockMaster
    from app.market.public_quote_repository import TaiwanPublicQuoteRepository
    from app.market.public_quote_transaction import TaiwanPublicQuoteTransaction
    from app.market.tw_bar_aggregation import _opening_no_trade_proof
    from test_tw_bar_aggregation import _bar

    symbol = "00631L"
    instrument = InstrumentKey(market="TW", symbol=symbol, venue="TWSE", instrument_type="etf")
    request = build_taiwan_public_quote_requirement(instrument=instrument, policy=RealtimePolicy.REQUIRE_LIVE, requested_at=NOW)
    route = plan_data_acquisition_v2(request, (FUGLE_HTTP_QUOTE_DESCRIPTOR,)).routes[0]
    opened = NOW.replace(hour=9, minute=2, second=0, microsecond=126673)
    future = int(NOW.timestamp() * 1e6) + 309214
    data = dict(symbol=symbol, type="EQUITY", exchange="TWSE", market="TSE", date=NOW.date().isoformat(),
                openTime=int(opened.timestamp()*1e6), openPrice=102, lastTrade=dict(time=future, price=104, size=1),
                total=dict(time=future, tradeVolume=524716, tradeValue=13106842200))
    def acquire():
        adapter = http.FugleHttpAdapter(clock=lambda: NOW, reader=lambda *_:
            http.FugleHttpPayload(json.dumps(data), status_code=200, external_calls=1))
        return adapter.acquire_route(request, route)

    result = acquire()
    assert "FUGLE_LAST_TRADE_CLOCK_AFTER_RECEIPT" in result.summary.limitations
    bar = _bar(2, trade_date=NOW.date()).model_copy(update={"instrument": instrument})
    bar = bar.model_copy(update={"lineage": bar.lineage.model_copy(update={"raw_receipt_id": "raw_fetch_result:999"})})
    with env.factory() as db:
        db.add(StockMaster(stock_id=symbol, market="TWSE", instrument_type="etf"))
        db.commit()
        persisted = TaiwanPublicQuoteTransaction(db).persist_quote_acquisition(request, result)
        assert persisted.observations_written == 1
        quotes = TaiwanPublicQuoteRepository(db).load_opening_quote_evidence(
            instrument, trade_date=NOW.date(), requested_at=NOW)
        assert len(quotes) == 1
        quote = quotes[0]
        assert quote.first_trade_at == opened and quote.trade_state.value == "unknown"
        assert quote.last_trade_price is quote.cumulative_quantity is quote.cumulative_turnover_value is None
        def proof(bars):
            return _opening_no_trade_proof(bars, quotes, instrument=instrument, trade_date=NOW.date(), as_of=NOW)
        assert proof([bar])[0] == opened.replace(microsecond=0)
        assert proof([bar])[1] == (quote.lineage.raw_receipt_id, "raw_fetch_result:999")
        assert proof([]) is None
        assert proof([bar.model_copy(update={"open_price": 103})]) is None
        assert proof([_bar(0, trade_date=NOW.date()), bar]) is None
        for changes in ({"instrument": instrument.model_copy(update={"symbol": "0050"})}, {"volume": None},
                        {"interval": "5m"}, {"finalization": "provisional"},
                        {"lineage": bar.lineage.model_copy(update={"received_at": NOW + timedelta(days=1)})}):
            assert proof([bar.model_copy(update=changes)]) is None
    for invalid in ({"isTrial": True}, {"openTime": future}, {"openPrice": None}, {"market": "OTC"}):
        original = data.copy()
        data.update(invalid)
        assert not acquire().observations
        data.clear()
        data.update(original)


def test_occupied_fugle_transport_waits_within_caller_deadline(transport, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, finish = Event(), Event()
    calls = []
    def get(url, **options):
        calls.append(url)
        if len(calls) == 1:
            entered.set()
            assert finish.wait(3)
        return SimpleNamespace(status_code=200, text="{}")
    monkeypatch.setattr(http, "get", get)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(http.read_fugle_http, "quote", "2330", 2)
        assert entered.wait(1)
        expired = http.read_fugle_http("candles", "3105", 0.1)
        assert expired.external_calls == 0 and expired.error == "FUGLE_PREVIOUS_TRANSPORT_IN_FLIGHT"
        second = pool.submit(http.read_fugle_http, "candles", "3105", 2)
        finish.set()
        assert first.result().status_code == second.result().status_code == 200
    assert len(calls) == 2


def test_quote_waits_once_without_holding_transport_or_adding_calls(transport, monkeypatch):
    clock = [100.]
    window = http._windows["intraday"]
    window.limit = 1
    window.calls.append(44.)
    monkeypatch.setattr(http, "monotonic", lambda: clock[0])
    def wait(delay):
        assert delay == 4 and not http._transport.locked() and not http._lock.locked()
        clock[0] += delay
    monkeypatch.setattr(http, "sleep", wait)
    denied = http.read_fugle_http("quote", "2101", 3)
    assert denied.admission_reason == "FUGLE_LOCAL_ROLLING_WINDOW" and not transport
    assert http.read_fugle_http("quote", "2101", 5).external_calls == 1
    assert len(transport) == 1 and transport[0][1]["timeout_seconds"] == 1


def test_quote_wait_rechecks_other_call_and_distinguishes_http_429(transport, monkeypatch):
    clock = [100.]
    monkeypatch.setattr(http, "monotonic", lambda: clock[0])
    window = http._windows["intraday"]
    monkeypatch.setattr(http, "get", lambda *a, **kw: SimpleNamespace(
        status_code=429, headers={"Retry-After": "3"}))
    upstream = http.read_fugle_http("quote", "2101", 5)
    assert upstream.status_code == 429 and upstream.retry_after_seconds == 3
    def wait(delay):
        clock[0] += delay
        window.cooldown_until = clock[0] + 1
    monkeypatch.setattr(http, "sleep", wait)
    denied = http.read_fugle_http("quote", "8096", 5)
    assert denied.admission_reason == "FUGLE_PROVIDER_COOLDOWN"
    assert denied.external_calls == 0 and denied.retry_after_seconds == 1


def test_dated_no_data_is_not_a_transport_failure(transport, monkeypatch):
    from datetime import date
    monkeypatch.setattr(http, "get", lambda *args, **kwargs: SimpleNamespace(status_code=404, headers={}))
    day = date(2026, 11, 13)
    reply = http.read_fugle_http("historical_candles", "00662", 5, from_date=day, to_date=day)
    assert reply.status_code == 404 and reply.error == "FUGLE_HISTORY_NO_DATA"
    assert reply.external_calls == 1


def test_verified_intraday_rate_window_does_not_block_historical_calls(transport, monkeypatch):
    from datetime import date
    paths = []
    def request(url, **kwargs):
        paths.append(url)
        return SimpleNamespace(status_code=200, text="{}", headers={
            "X-RateLimit-Limit": "60", "X-RateLimit-Remaining": "0", "Retry-After": "19.5"})
    monkeypatch.setattr(http, "get", request)
    assert http.read_fugle_http("candles", "2303", 5).external_calls == 1
    limited = http.read_fugle_http("quote", "3105", 5)
    assert limited.external_calls == 0 and 0 < limited.retry_after_seconds <= 20
    assert http.read_fugle_http("historical_index_candles", "IX0001", 5,
        from_date=date(2026, 12, 2), to_date=date(2026, 12, 2)).status_code == 200
    assert len(paths) == 2
