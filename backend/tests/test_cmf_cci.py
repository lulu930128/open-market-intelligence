"""R2 A independent vectors and canonical owner integration."""
from dataclasses import replace
from decimal import Decimal
import json
import math
from unittest.mock import patch

import pytest

from app.research.technical.series import chaikin_money_flow, commodity_channel_index
from app.market.technical_evidence import calculate_canonical_indicator_points, indicator_method_catalog
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.tw_technical_service import TaiwanTechnicalService
from test_tw_technical_service import _series


def test_cmf_hand_calculated_vector_and_zero_range():
    # Multipliers 1/2,-1/2,0,1; weighted sums -5,-10; volumes 60,50.
    assert chaikin_money_flow([12,13,10,14],[8,9,10,10],[11,10,10,14],[10,20,30,0],3)==[None,None,-0.0833,-0.2]
    assert chaikin_money_flow([10]*3,[10]*3,[10]*3,[1,2,3],3)==[None,None,0.0]
    assert chaikin_money_flow([10]*3,[10]*3,[10]*3,[0,0,0],3)==[None,None,None]


def test_cci_hand_calculated_sma_mean_absolute_deviation():
    # TP=10,12,14 => mean12, MAD4/3, CCI=100; next TP=10 => -100.
    assert commodity_channel_index([11,13,15,11],[9,11,13,9],[10,12,14,10],3)==[None,None,100.0,-100.0]
    assert commodity_channel_index([10]*4,[10]*4,[10]*4,3)==[None,None,0.0,0.0]


@pytest.mark.parametrize('period',[1,7,14,20,21,30,49,50,1000])
@pytest.mark.parametrize('price',[1,123.45,500.25,1e-308,1e308])
def test_cci_constant_windows_are_exact_zero_without_epsilon(period,price):
    assert commodity_channel_index([price]*period,[price]*period,[price]*period,period)[-1]==0


def test_cci_retains_representable_small_price_changes():
    prices=[100.0,100.0,math.nextafter(100.0,math.inf)]
    assert commodity_channel_index(prices,prices,prices,3)[-1]==100


@pytest.mark.parametrize('bad',[None,float('nan'),float('inf'),True,-1])
def test_invalid_or_missing_inputs_break_only_affected_windows(bad):
    volume=[10,bad,10,10,10]
    assert chaikin_money_flow([12]*5,[8]*5,[11]*5,volume,3)==[None,None,None,None,0.5]
    assert commodity_channel_index([12]*5,[8]*5,[10,bad,10,10,10],3)==[None,None,None,None,0.0]


def test_invalid_ohlc_and_extreme_finite_inputs_never_emit_nan():
    assert chaikin_money_flow([9],[10],[11],[10],1)==[None]
    assert commodity_channel_index([10],[9],[11],1)==[None]
    for values in [chaikin_money_flow([1e308]*3,[1e307]*3,[9e307]*3,[1e308]*3,3),
                   commodity_channel_index([1e308]*3,[1e307]*3,[9e307]*3,3)]:
        json.dumps(values,allow_nan=False)
        assert values[-1] is not None


def test_tw_selected_methods_use_shared_math_once_without_unrequested_methods():
    params=replace(get_technical_analysis_parameters(persisted_settings={}),cmf_period=3,cci_period=3)
    points=[{'time':f'2026-01-0{i+1}','open':10,'high':12,'low':8,'close':11,'volume':10} for i in range(4)]
    with patch('app.market.technical_evidence._macd_sma_seed',side_effect=AssertionError('unrequested MACD')):
        actual=calculate_canonical_indicator_points(points,parameters=params,interval='1d',method_ids=frozenset({'cmf','cci'}))
    assert actual[-1]['cmf']=={'cmf3':0.5}
    assert actual[-1]['cci']=={'cci3':0.0}
    assert 'rsi' not in actual[-1]
    assert actual[-1]['parameter_contract']['cmf_period']==3
    assert indicator_method_catalog(params)['cmf']['warmup_bars']==3


def test_tw_volume_missing_does_not_erase_price_method_and_basis_stays_qualified():
    bars=_series(count=30)
    changed=list(bars.bars)
    changed[-1]=changed[-1].model_copy(update={'volume':None})
    bars=bars.model_copy(update={'bars':tuple(changed)})
    result=TaiwanTechnicalService().calculate(bars,method_ids=frozenset({'cmf','cci'}))
    assert result.points[-1]['cmf']['cmf20'] is None
    assert result.points[-1]['cci']['cci20'] is not None
    assert not result.availability.methods['cmf'].research_usable
    assert result.availability.methods['cci'].research_usable
    unresolved=bars.model_copy(update={'analysis_basis':{'status':'partial','price_basis':'raw_unadjusted'}})
    result=TaiwanTechnicalService().calculate(unresolved,method_ids=frozenset({'cci'}))
    assert not result.availability.methods['cci'].research_usable
    assert 'TW_ANALYSIS_PRICE_BASIS_UNRESOLVED' in result.availability.methods['cci'].reason_codes


def test_decimal_golden_vectors_and_price_scale_invariance():
    # Independent Decimal implementation, including sign changes and zero volume.
    rows = [(Decimal(30+i), Decimal(20+i), Decimal(21+i+(i % 8)), Decimal((i % 7)*123)) for i in range(31)]
    period = 7
    expected_cmf, expected_cci = [None]*6, [None]*6
    for end in range(period, len(rows)+1):
        window = rows[end-period:end]
        flow = sum((((c-l)-(h-c))/(h-l))*v for h,l,c,v in window)
        expected_cmf.append(round(float(flow/sum(row[3] for row in window)),4))
        typical = [(h+l+c)/3 for h,l,c,_ in window]
        mean = sum(typical)/period
        mad = sum(abs(value-mean) for value in typical)/period
        expected_cci.append(round(float((typical[-1]-mean)/(Decimal('0.015')*mad)),4))
    columns = [[row[i] for row in rows] for i in range(4)]
    assert chaikin_money_flow(*columns,period)==expected_cmf
    assert commodity_channel_index(*columns[:3],period)==expected_cci
    adjusted = [[value*Decimal('0.25') for value in column] for column in columns[:3]]
    assert chaikin_money_flow(*adjusted,columns[3],period)==expected_cmf
    assert commodity_channel_index(*adjusted,period)==expected_cci


def test_shared_market_profile_gaps_volume_and_corporate_action_quality():
    from app.research.technical import US_DAILY_PROFILE, US_INDEX_DAILY_PROFILE, build_technical_indicators
    from test_shared_technical_engine import _bars
    bars = _bars(220)
    def calculate(profile=US_DAILY_PROFILE, coverage='complete'):
        return build_technical_indicators(market='US',symbol='NVDA',bars=bars,profile=profile,
            freshness_status='current',resolved_facts_usable=True,corporate_action_coverage=coverage)
    complete=calculate()
    assert complete['current']['cmf']['cmf20']==0
    assert complete['method_quality']['cci']['research_usable']
    assert complete['current']['cci']==complete['series'][-1]['cci']
    unknown=calculate(coverage='unknown')
    assert unknown['current']['cci']==complete['current']['cci']
    assert not unknown['method_quality']['cci']['research_usable']
    index=calculate(US_INDEX_DAILY_PROFILE,'not_applicable')
    assert index['method_quality']['cmf']['numeric_status']=='not_applicable'
    assert index['current']['cmf']['cmf20'] is None
    assert index['method_quality']['cci']['research_usable']
    bars[-2]['volume']=None
    missing=calculate()
    assert missing['current']['cmf']['cmf20'] is None
    assert missing['method_quality']['cci']['research_usable']
    bars[-2]['close']=None
    gap=calculate()
    assert gap['current']['cci']['cci20'] is None
    assert not gap['method_quality']['cci']['research_usable']

    from app.ai.decision_envelope_v4 import _brief_capability_summary
    summary=_brief_capability_summary('technical.indicators',missing)
    assert summary['method_quality']==missing['method_quality']


def test_tw_partial_volume_is_not_cmf_and_zero_volume_has_explicit_reason():
    from test_tw_technical_service import _series_with_current_partial
    partial=TaiwanTechnicalService().calculate(_series_with_current_partial(),method_ids=frozenset({'cmf','cci'}))
    assert partial.current_partial.point['cmf'] is None
    assert partial.current_partial.point['cci']['cci20'] is not None
    assert not partial.current_partial.decision_usable
    bars=_series(count=30)
    bars=bars.model_copy(update={'bars':tuple(bar.model_copy(update={
        'volume':bar.volume.model_copy(update={'value':Decimal(0)})}) for bar in bars.bars)})
    zero=TaiwanTechnicalService().calculate(bars,method_ids=frozenset({'cmf','cci'}))
    assert 'TW_CMF_ZERO_TOTAL_VOLUME' in zero.availability.methods['cmf'].reason_codes
    assert zero.availability.methods['cci'].research_usable


def test_shared_engine_trailing_invalid_bar_keeps_old_fact_but_blocks_current_research():
    from app.research.technical import US_DAILY_PROFILE, build_technical_indicators
    from test_shared_technical_engine import _bars
    bars=_bars(220)
    bars[-1]['close']=None
    result=build_technical_indicators(market='US',symbol='NVDA',bars=bars,profile=US_DAILY_PROFILE,
        freshness_status='current',resolved_facts_usable=True,corporate_action_coverage='complete')
    assert result['as_of']==bars[-2]['time']
    for name in ('cmf','cci'):
        quality=result['method_quality'][name]
        assert not quality['research_usable']
        assert 'LATEST_INPUT_BAR_INVALID' in quality['reason_codes']
        assert result['current'][name]==result['series'][-1][name]


def test_settings_old_client_preserves_new_periods_without_production_writes():
    from app.settings.schemas import TechnicalAnalysisSettingsWrite
    from app.settings.service import get_technical_analysis_settings, update_technical_analysis_settings
    from test_technical_parameters import settings_db_session
    with settings_db_session() as db:
        data=get_technical_analysis_settings(db=db).model_dump()
        data={key:data[key] for key in ('windows','periods','thresholds')}
        data['periods'].update(cmf=17,cci=23)
        update_technical_analysis_settings(db,TechnicalAnalysisSettingsWrite(**data))
        data['periods'].pop('cmf'); data['periods'].pop('cci')
        actual=update_technical_analysis_settings(db,TechnicalAnalysisSettingsWrite(**data))
        assert (actual.periods.cmf,actual.periods.cci)==(17,23)


def test_new_methods_snapshot_series_detail_share_full_calculation_identity():
    from test_technical_on_demand import build
    scope={'intervals':['1d'],'indicators':['cmf','cci'],'include_partial':False,'view':'series','page_size':13}
    first,reader=build(scope)
    rows=list(first['read_page']['items'])
    cursor=first['read_page']['next_cursor']
    while cursor:
        next_page,_=build({'cursor':cursor})
        assert next_page['read_page']['revision']==first['read_page']['revision']
        rows.extend(next_page['read_page']['items'])
        cursor=next_page['read_page']['next_cursor']
    assert len(rows)==90
    assert len({row['point']['time'] for row in rows})==90
    for key in ('cmf','cci'):
        assert rows[-1]['point'][key]==first['timeframes']['daily']['completed'][key]
    assert reader.call_count==1
    assert reader.call_args.kwargs['interval']=='1d'
    detail,_=build({**scope,'view':'detail','expected_read_revision':first['read_page']['revision']})
    assert detail['technical_revision']==first['technical_revision']
