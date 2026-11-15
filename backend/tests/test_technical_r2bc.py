"""Independent R2 B/C vectors, quality boundaries and revision-pinned reads."""
from dataclasses import replace
from decimal import Decimal
import json
from unittest.mock import patch

import pytest

from app.market.technical_evidence import calculate_canonical_indicator_points, indicator_method_catalog
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.technical_read_contract import TechnicalReadScope, technical_read_parameter_schema
from app.market.tw_technical_service import TaiwanTechnicalService
from app.research.technical import US_DAILY_PROFILE, build_technical_indicators
from app.research.technical.series import keltner_channel, squeeze_momentum, supertrend, williams_percent_r, wilder_atr
from test_shared_technical_engine import _bars
from test_tw_technical_service import _series
from test_technical_on_demand import build
from test_tw_capability_read_execution import db, dependencies  # noqa: F401 -- isolated fixture

METHODS = ('keltner', 'supertrend', 'williams_r', 'squeeze')


@pytest.mark.parametrize('basis', ['raw', 'analysis'])
def test_new_methods_http_ask_parity_at_actual_transport_and_read_owners(db, dependencies, basis):
    from test_technical_mcp_r1 import test_http_and_ask_same_input_parity_through_real_read_owners
    test_http_and_ask_same_input_parity_through_real_read_owners(db, dependencies, basis, list(METHODS))


def test_keltner_independent_decimal_ema_and_wilder_atr():
    prices = [Decimal(x) for x in ('10', '11', '12', '20', '8', '9', '10')]
    highs, lows = [x + 1 for x in prices], [x - 1 for x in prices]
    actual = keltner_channel(highs, lows, prices, period=3, atr_period=2, multiplier=2)
    tr = [h-l if i == 0 else max(h-l, abs(h-prices[i-1]), abs(l-prices[i-1]))
          for i, (h, l) in enumerate(zip(highs, lows))]
    atr = (tr[0] + tr[1]) / 2
    ema = None
    for i in range(2, len(prices)):
        atr = (atr + tr[i]) / 2
        ema = sum(prices[:3]) / 3 if ema is None else (ema + prices[i]) / 2
        assert actual[i] == {key: round(float(value), 4) for key, value in
                             dict(middle=ema, atr=atr, upper=ema+2*atr, lower=ema-2*atr).items()}
    assert actual[0] == dict(middle=None, atr=None, upper=None, lower=None)


def test_supertrend_hand_vector_uses_previous_direction_and_current_bands():
    # First down band falls 9 -> 8 while close reaches lower band 7. Comparing
    # previous line 9 to current upper 8 would incorrectly flip it to up.
    actual = supertrend([10, 9, 8, 12, 13, 6], [8, 7, 6, 10, 11, 4], [9, 8, 7, 11, 12, 5],
                        atr_period=2, multiplier=0.5)
    assert [x['direction'] for x in actual] == [None, -1, -1, 1, 1, -1]
    assert [x['value'] for x in actual] == [None, 9, 8, 9.25, 10.625, 7.6875]
    assert [x['atr'] for x in actual] == [None, 2, 2, 3.5, 2.75, 5.375]


def test_williams_zero_range_null_and_unsmoothed_rsv_relation():
    high, low, close = [12, 14, 13, 15], [8, 9, 7, 10], [9, 14, 7, 12]
    actual = williams_percent_r(high, low, close, 3)
    assert actual == [None, None, -100, -37.5]
    for index in range(2, 4):
        h, l = max(high[index-2:index+1]), min(low[index-2:index+1])
        assert actual[index] == round(100 * (close[index]-l) / (h-l) - 100, 4)
    assert williams_percent_r([10]*3, [10]*3, [10]*3, 3)[-1] is None
    assert williams_percent_r([12]*3, [8]*3, [12]*3, 3)[-1] == 0


def test_squeeze_states_release_and_independent_linear_momentum():
    # Linear closes => centered rolling deviations exactly 1 => regression
    # endpoint 1. First momentum needs 2*N-1 bars, change needs one more.
    close = list(range(10, 18))
    actual = squeeze_momentum([x+1 for x in close], [x-1 for x in close], close,
                              bb_period=3, kc_period=3, kc_atr_period=2, momentum_period=3)
    assert [x['momentum'] for x in actual] == [None]*4 + [1.0]*4
    assert actual[4]['momentum_change'] is None
    assert actual[5]['momentum_change'] == 0
    equal = squeeze_momentum([10]*6, [10]*6, [10]*6, bb_period=2, kc_period=2,
                             kc_atr_period=2, momentum_period=2)
    assert equal[-1]['state'] == 'neutral'
    assert equal[-1]['direction'] == 'neutral'
    assert equal[-1]['released'] is False
    close = [10]*8 + [30]
    released = squeeze_momentum([x+1 for x in close], [x-1 for x in close], close,
        bb_period=3, kc_period=3, kc_atr_period=3, kc_multiplier=0.5, momentum_period=3)
    assert released[-2]['state'] == 'on'
    assert released[-2]['direction'] == 'neutral'
    assert released[-1]['state'] == 'off' and released[-1]['released'] is True
    assert released[-1]['direction'] == 'positive'


@pytest.mark.parametrize('bad', [None, float('nan'), float('inf'), True, -1])
def test_invalid_input_resets_recursive_methods_and_cannot_emit_nonfinite(bad):
    h, l, c = [12]*9, [8]*9, [10]*9
    c[3] = bad
    assert wilder_atr(h, l, c, 3)[3:7] == [None, None, None, 4]
    assert supertrend(h, l, c, atr_period=3)[6]['direction'] == -1
    assert keltner_channel(h, l, c, period=3, atr_period=3)[5]['upper'] is None
    assert williams_percent_r(h, l, c, 3)[3:7] == [None, None, None, -50]
    for result in (keltner_channel(h,l,c), supertrend(h,l,c), squeeze_momentum(h,l,c)):
        json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('method', METHODS)
def test_causality_prefix_replay_and_price_scale(method):
    bars = _bars(100)
    params = get_technical_analysis_parameters(persisted_settings={})
    selected = frozenset({method})
    whole = calculate_canonical_indicator_points(bars, parameters=params, method_ids=selected)
    prefix = calculate_canonical_indicator_points(bars[:70], parameters=params, method_ids=selected)
    assert whole[:70] == prefix
    scaled = [{**bar, **{k: bar[k]*0.5 for k in ('open','high','low','close')}} for bar in bars]
    changed = calculate_canonical_indicator_points(scaled, parameters=params, method_ids=selected)
    if method == 'williams_r':
        assert changed[-1][method] == whole[-1][method]
    elif method == 'supertrend':
        assert changed[-1][method]['direction'] == whole[-1][method]['direction']
        assert changed[-1][method]['value'] == pytest.approx(whole[-1][method]['value']/2, abs=0.0001)
    elif method == 'keltner':
        assert changed[-1][method]['upper'] == pytest.approx(whole[-1][method]['upper']/2, abs=0.0001)
    else:
        assert changed[-1][method]['state'] == whole[-1][method]['state']


def test_selected_scope_skips_unrequested_formulas_and_keeps_typed_quality():
    with patch('app.market.technical_evidence._macd_sma_seed', side_effect=AssertionError('MACD')):
        result = TaiwanTechnicalService().calculate(_series(count=90), method_ids=frozenset(METHODS))
    assert set(result.availability.methods) == set(METHODS)
    assert all(x.research_usable for x in result.availability.methods.values())
    assert result.points[-1]['squeeze']['direction'] == 'positive'
    assert 'rsi' not in result.points[-1]
    schema = technical_read_parameter_schema()
    assert set(METHODS) <= set(schema['properties']['indicators']['items']['enum'])
    assert TechnicalReadScope(indicators=METHODS).indicators == METHODS


def test_tw_unresolved_basis_and_historical_gap_do_not_gain_usability():
    bars = _series(count=90)
    unresolved = bars.model_copy(update={'analysis_basis': {'status': 'partial', 'price_basis': 'raw_unadjusted'}})
    result = TaiwanTechnicalService().calculate(unresolved, method_ids=frozenset(METHODS))
    assert all(not value.research_usable for value in result.availability.methods.values())
    gap = bars.model_copy(update={'bars': bars.bars[:4] + bars.bars[5:], 'bar_states': bars.bar_states[:4] + bars.bar_states[5:]})
    result = TaiwanTechnicalService().calculate(gap, method_ids=frozenset(METHODS))
    for name in ('keltner', 'supertrend', 'squeeze'):
        assert 'TW_TECHNICAL_SEED_GAP' in result.availability.methods[name].reason_codes
        assert not result.availability.methods[name].research_usable
    assert result.availability.methods['williams_r'].research_usable


def test_us_tw_shared_math_and_us_seed_quality_after_rewarmup():
    bars = _bars(220)
    def calculate():
        return build_technical_indicators(market='US', symbol='NVDA', bars=bars, profile=US_DAILY_PROFILE,
            freshness_status='current', resolved_facts_usable=True, corporate_action_coverage='complete')
    us = calculate()
    tw = calculate_canonical_indicator_points(bars, parameters=get_technical_analysis_parameters(persisted_settings={}),
        method_ids=frozenset(METHODS))
    for method in METHODS:
        assert us['current'][method] == tw[-1][method]
        assert us['current'][method] == us['series'][-1][method]
        assert us['method_quality'][method]['research_usable']
    bars[2]['close'] = None
    gap = calculate()
    for method in ('keltner','supertrend','squeeze'):
        assert gap['method_quality'][method]['numeric_status'] == 'available'
        assert not gap['method_quality'][method]['research_usable']
    assert gap['method_quality']['williams_r']['research_usable']
    bars[-1]['close'] = None
    assert all(not x['research_usable'] for x in calculate()['method_quality'].values())


def test_all_new_methods_pagination_and_snapshot_keep_exact_full_seed():
    scope = dict(intervals=['1d'], indicators=list(METHODS), include_partial=False, view='series', page_size=11)
    first, reader = build(scope)
    rows = list(first['read_page']['items'])
    cursor = first['read_page']['next_cursor']
    while cursor:
        page, _ = build({'cursor': cursor})
        assert page['read_page']['revision'] == first['read_page']['revision']
        rows.extend(page['read_page']['items'])
        cursor = page['read_page']['next_cursor']
    assert len(rows) == len({row['point']['time'] for row in rows}) == 90
    direct, _ = build({**scope, 'page_size': 100}, budget=1048576)
    assert rows == direct['read_page']['items']
    assert reader.call_count == 1
    for method in METHODS:
        assert rows[-1]['point'][method] == first['timeframes']['daily']['completed'][method]


def test_old_settings_client_and_partial_nested_settings_preserve_new_values():
    from app.settings.schemas import TechnicalAnalysisSettingsWrite
    from app.settings.service import get_technical_analysis_settings, update_technical_analysis_settings
    from test_technical_parameters import settings_db_session
    with settings_db_session() as db:
        data = get_technical_analysis_settings(db).model_dump(include={'windows','periods','thresholds'})
        data['periods']['keltner'].update(period=17, atr_period=7, multiplier=1.25)
        data['periods']['supertrend'].update(atr_period=6, multiplier=2.5)
        data['periods']['squeeze'].update(kc_multiplier=1.1, momentum_period=9)
        data['periods']['williams_r'] = 8
        saved = update_technical_analysis_settings(db, TechnicalAnalysisSettingsWrite(**data))
        for name in ('keltner', 'supertrend', 'squeeze', 'williams_r'):
            data['periods'].pop(name)
        old = update_technical_analysis_settings(db, TechnicalAnalysisSettingsWrite(**data))
        assert old.periods == saved.periods
        data['periods']['keltner'] = {'period': 19}
        partial = update_technical_analysis_settings(db, TechnicalAnalysisSettingsWrite(**data))
        assert partial.periods.keltner.model_dump() == dict(period=19, atr_period=7, multiplier=1.25)


def test_invalid_parameters_and_schema_keep_unknowns():
    for payload in ({'keltner_multiplier': float('inf')}, {'supertrend_multiplier': 0}, {'williams_r_period': 1001}):
        with pytest.raises(ValueError):
            get_technical_analysis_parameters(persisted_settings=payload)
    from app.market.schemas import DailyIndicatorPointRead
    point = DailyIndicatorPointRead(time='2026-11-12', ma={}, volume_ma={}, squeeze=dict(state='neutral', released=False, momentum=0))
    assert point.model_dump()['squeeze']['released'] is False
    assert point.model_dump()['squeeze']['momentum_change'] is None


def test_extreme_finite_prices_never_raise_or_emit_nan_inf():
    for closes in ([1e308]*50, [1e307, 1e308]*25):
        results = [keltner_channel(closes, closes, closes), supertrend(closes, closes, closes),
                   squeeze_momentum(closes, closes, closes), williams_percent_r(closes, closes, closes)]
        for result in results:
            json.dumps(result, allow_nan=False)
    assert keltner_channel([1e308]*50, [1e308]*50, [1e308]*50)[-1]['middle'] == 1e308


def test_snapshot_ask_budget_preserves_new_methods_and_lossless_quality():
    from app.market.technical_read_contract import json_bytes
    from test_ai_implemented_feature_contracts import response_for, public
    from test_technical_mcp_r1 import expand
    for scope in (dict(intervals=['1d'], indicators=list(METHODS), include_partial=False),
                  dict(include_partial=False)):
        value, _ = build(scope, budget=1048576)
        envelope = response_for(['technical.indicators'], budget=65536)
        envelope['result']['data']['compact']['technical_indicators'] = value
        result = public(envelope)
        assert result['ok'], result.get('error')
        assert len(json_bytes(result)) <= 65536
        technical = result['evidence']['data']['technical.indicators']
        restored = expand(technical, technical.get('shared_evidence', {}))
        if 'indicators' not in scope:
            assert not set(METHODS) & set(restored['methods'])
            assert 'keltner_period' not in restored['parameter_contract']
        for method in scope.get('indicators', ['cmf', 'cci']):
            assert restored['timeframes']['daily']['completed'][method] == value['timeframes']['daily']['completed'][method]
