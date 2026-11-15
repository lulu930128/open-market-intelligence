"""R1: identical calculation inputs and lossless bounded transport metadata."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from app.market import technical_evidence as evidence
from app.market.technical_read_contract import digest, json_bytes
from app.market.tw_workspace_research import project_technical_snapshot
from test_ai_implemented_feature_contracts import response_for, public
from test_tw_capability_read_execution import db, dependencies  # noqa: F401


def captured():
    return json.loads((Path(__file__).parent / 'fixtures/technical_mcp_r1/quality_v5_captured.json').read_text(encoding='utf8'))


def expand(value, shared):
    if isinstance(value, list):
        return [expand(item, shared) for item in value]
    if not isinstance(value, dict):
        return value
    if 'shared_ref' in value:
        original = shared[value['shared_ref']]
        assert digest(original) == value['shared_ref']
        resolved = expand(original, shared)
        assert all(resolved[key] == expand(item, shared) for key, item in value.items() if key != 'shared_ref')
        return resolved
    return {key: expand(item, shared) for key, item in value.items() if key != 'shared_evidence'}


def test_captured_v5_default_snapshot_fits_original_budget_losslessly():
    value = captured()
    before = deepcopy(value)
    response = response_for(['technical.indicators'], budget=65536)
    response['result']['data']['compact']['technical_indicators'] = value
    result = public(response)
    assert result['ok'], result.get('error')
    assert len(json_bytes(result)) <= 65536
    technical = result['evidence']['data']['technical.indicators']
    restored = expand(technical, technical['shared_evidence'])
    for name, period in value['timeframes'].items():
        assert restored['timeframes'][name]['completed'] == period['completed']
        assert restored['timeframes'][name]['input_quality']['availability'] == period['input_quality']['availability']
        assert restored['timeframes'][name]['decision_usable'] == period['decision_usable']
    assert restored['warnings'] == value['warnings']
    assert restored['read_scope'] == value['read_scope']
    assert value == before
    assert project_technical_snapshot(project_technical_snapshot(value)) == project_technical_snapshot(value)


def test_dedicated_route_exposes_canonical_scope_without_defaults_overriding_cursor():
    from fastapi import FastAPI
    from app.routers.tw_market_dashboard import router
    from app.market.technical_read_contract import technical_read_parameter_schema
    app = FastAPI()
    app.include_router(router)
    parameters = {p['name']: p['schema'] for p in app.openapi()['paths']['/stocks/{stock_id}/research']['get']['parameters']}
    assert set(technical_read_parameter_schema()['properties']) - {'intervals'} <= parameters.keys()
    assert 'default' not in parameters['include_partial']


@pytest.mark.parametrize('basis', ['raw', 'analysis'])
@pytest.mark.parametrize('methods', [['rsi','ema_macd','atr_dmi_adx'], ['cmf','cci']])
def test_http_and_ask_same_input_parity_through_real_read_owners(db, dependencies, basis, methods):
    import asyncio
    from urllib.parse import urlencode
    from fastapi import FastAPI
    from app.ai import ask as ask_module
    from app.ai.market_context import taiwan_stock
    from app.ai.schemas import AiAskRequest
    from app.db.models import StockMaster
    from app.db.session import get_db
    from app.routers.tw_market_dashboard import router
    from app.market.technical_parameters import get_technical_analysis_parameters
    from test_tw_workspace_gates import request
    from test_tw_technical_service import _series

    StockMaster.__table__.create(db.get_bind())
    db.add(StockMaster(stock_id='2330', stock_name='Fixture', market='TWSE', instrument_type='stock'))
    db.commit()
    dependencies.stock_service.get_stock.return_value = SimpleNamespace(stock_id='2330', stock_name='Fixture', market='TWSE', instrument_type='stock')
    scope = {'intervals':['1d'], 'indicators':methods, 'include_partial':False,
             'price_view':basis, 'calculation_limit':1800, 'calculation_from':'2026-06-01T00:00:00+08:00',
             'calculation_to':'2026-08-30T00:00:00+08:00', 'analysis_anchor':'2026-08-29', 'view':'snapshot'}
    fixture = _series(count=90)
    reader = Mock(return_value=fixture)
    fixed = datetime(2026,9,1,tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    dependencies.build_tw_stock_technical_evidence.side_effect = evidence.build_tw_stock_technical_evidence
    def read_context(*args, **kwargs):
        return taiwan_stock.read_stock_context(db, '2330', dependencies=dependencies, market_data_params=kwargs['market_data_params'])
    query = {k: ','.join(v) if isinstance(v,list) else str(v).lower() if isinstance(v,bool) else v
             for k,v in scope.items() if k!='intervals'}
    with (patch.object(evidence,'datetime',Clock),
          patch.object(evidence,'TaiwanBarService',return_value=SimpleNamespace(read_bars=reader)),
          patch.object(evidence,'get_technical_analysis_parameters',return_value=get_technical_analysis_parameters(persisted_settings={})),
          patch.object(evidence,'_benchmark_points',side_effect=AssertionError('benchmark unrequested')),
          patch.object(evidence,'build_tw_sector_benchmark',side_effect=AssertionError('sector unrequested')),
          patch('app.market.tw_market_dashboard.build_stock_technical_report',side_effect=AssertionError('full report unrequested')),
          patch('app.market.tw_corporate_events.get_taiwan_stock_event_history',return_value={}),
          patch.object(ask_module.tools,'read_stock_context',side_effect=read_context)):
        status, raw = asyncio.run(request(app, '/stocks/2330/research?projection=technical&'+urlencode(query)))
        assert status == 200, raw
        direct = json.loads(raw)['technical']
        payload = AiAskRequest(contract_version='omi.decision.v4', question='Technical fixture', target={'type':'tw_stock','id':'2330'},
            selection={'include':['technical.indicators'],'parameters':{'technical.indicators':scope}},
            output='evidence_only', payload_level='summary', realtime_policy='cache_only',
            refresh_policy={'mode':'off','before_answer':False}, allow_llm=False,allow_write=False,allow_external_fetch=False)
        answer = json.loads(json_bytes(ask_module.ask(db,payload)))
    assert answer['ok'],answer.get('error')
    assert len(json_bytes(answer)) <= 65536
    ask = answer['evidence']['data']['technical.indicators']
    for field in ['read_scope','parameter_contract','technical_revision','bar_series_revision','methods']:
        assert ask[field] == direct[field]
    for item in (direct,ask):
        assert set(item['timeframes']) == {'daily'}
    assert expand(direct,direct['shared_evidence'])['timeframes'] == expand(ask,ask['shared_evidence'])['timeframes']
    assert reader.call_count == 2  # One canonical read per independent request.
    for call in reader.call_args_list:
        assert call.kwargs['interval']=='1d'
        assert call.kwargs['limit']==1800  # Display intent never shortens the seed.
        assert call.kwargs['price_view']==basis
    dependencies.build_stock_technical_report.assert_not_called()
    dependencies.acquire_taiwan_quote_evidence.assert_not_called()


@pytest.mark.parametrize('query', ['projection=full&price_view=raw', 'projection=technical&calculation_to=bad',
                                  'projection=technical&calculation_from=2026-01-01T00:00:00',
                                  'projection=technical&sections=unknown'])
def test_scope_errors_rejected_before_read(query):
    import asyncio
    from fastapi import FastAPI
    from app.db.session import get_db
    from app.routers.tw_market_dashboard import router
    from test_tw_workspace_gates import request
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[get_db]=lambda: object()
    with patch('app.routers.tw_market_dashboard.build_tw_stock_research',side_effect=AssertionError('unexpected read')):
        status,_=asyncio.run(request(app,'/stocks/2330/research?'+query))
    assert status==422


def test_quality_references_preserve_independent_periods_and_page_records():
    value=captured()
    value['timeframes']['weekly']['input_quality']['availability']['methods']['rsi']['numeric_status']='unavailable'
    value['timeframes']['weekly']['input_quality']['availability']['methods']['rsi']['reason_codes']=['ONLY_WEEKLY']
    value['read_page']={'items':[{'path':'/zero','value':0},{'path':'/negative','value':-3},{'path':'/unknown','value':None}]}
    result=project_technical_snapshot(value)
    restored=expand(result,result['shared_evidence'])
    assert result['read_page']==value['read_page']
    for name in value['timeframes']:
        assert restored['timeframes'][name]['input_quality']['availability']==value['timeframes'][name]['input_quality']['availability']
    assert result['shared_evidence_version']=='tw.technical.shared.v1'


def test_legacy_full_keeps_three_periods_and_unprojected_quality():
    from test_technical_on_demand import build
    result,reader=build({'intervals':['1d','1w','1mo'],'include_partial':False})
    assert [call.kwargs['interval'] for call in reader.call_args_list]==['1d','1w','1mo']
    assert set(result['timeframes'])=={'daily','weekly','monthly'}
    response=response_for(['technical.indicators'],budget=350000)
    legacy=captured()
    legacy.pop('read_scope');legacy.pop('detail_read')
    response['result']['data']['compact']['technical_indicators']=legacy
    value=public(response)['evidence']['data']['technical.indicators']
    assert 'shared_evidence_version' not in value
    assert value['input_quality']['availability']==legacy['input_quality']['availability']


def test_revision_pinned_partial_cursor_is_not_overridden_by_dedicated_defaults():
    from app.market.tw_market_dashboard import build_tw_stock_research
    from test_technical_on_demand import build
    from app.market.technical_read_contract import resolve_scope
    value,_=build({'intervals':['1d'],'indicators':['rsi'],'view':'series','page_size':2,'include_partial':True})
    db=MagicMock()
    db.query.return_value.filter.return_value.first.return_value=SimpleNamespace(market='TWSE')
    def owner(**kwargs):
        scope,_,_=resolve_scope(kwargs['technical_scope'],instrument_id='2330',now=datetime.now(timezone.utc))
        assert scope.include_partial is True
        return {'indicators':value}
    with (patch.object(evidence,'build_tw_stock_technical_evidence',side_effect=owner),
          patch('app.market.tw_corporate_events.get_taiwan_stock_event_history',return_value={})):
        build_tw_stock_research(db,stock_id='2330',projection='technical',technical_scope={'cursor':value['read_page']['next_cursor']})


@pytest.mark.parametrize('target_type', ['us_stock','tw_index','crypto_asset'])
def test_scoped_unsupported_market_is_rejected_before_read(target_type):
    from app.ai.schemas import AiAskRequest
    from app.ai import ask as ask_module
    request=AiAskRequest(question='Technical scope',contract_version='omi.decision.v4',target={'type':target_type,'id':'NVDA' if target_type=='us_stock' else 'TAIEX' if target_type=='tw_index' else 'BTC'},
        selection={'include':['technical.indicators'],'parameters':{'technical.indicators':{'intervals':['1d']}}},
        allow_external_fetch=False,allow_llm=False,allow_write=False,realtime_policy='cache_only')
    with (patch.object(ask_module.tools,'read_stock_context',side_effect=AssertionError('unsupported read')),
          pytest.raises(ValueError,match='Technical read scopes are currently supported only for TW stock')):
        ask_module.ask(MagicMock(),request)
