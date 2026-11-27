"""Capacity replay: captured R1 quality plus explicitly synthetic R2 values.

This verifies transport capacity only, never the live qualification of a method.
"""
from copy import deepcopy

from app.market.technical_evidence import indicator_method_catalog
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.technical_read_contract import json_bytes
from app.market.tw_technical_service import TaiwanTechnicalService
from app.market.tw_workspace_research import project_technical_snapshot
from test_cmf_cci_budget import expanded_candidate
from test_technical_mcp_live_budget import fit
from test_technical_mcp_r1 import expand
from test_tw_technical_service import _series


def expanded_r2bc_candidate():
    parameters = get_technical_analysis_parameters(persisted_settings={})
    catalog = indicator_method_catalog(parameters)
    envelope, technical = expanded_candidate()
    names = ('keltner', 'supertrend', 'williams_r', 'squeeze')
    sample = TaiwanTechnicalService().calculate(_series(count=90), parameters=parameters,
        method_ids=frozenset(names)).points[-1]

    def update(node):
        if isinstance(node, list):
            for row in node:
                update(row)
        if not isinstance(node, dict):
            return
        if 'rsi_period' in node:
            for key in ('keltner_period', 'keltner_atr_period', 'keltner_multiplier',
                        'supertrend_atr_period', 'supertrend_multiplier', 'williams_r_period',
                        'squeeze_kc_multiplier', 'squeeze_momentum_period'):
                node[key] = getattr(parameters, key)
        methods = node.get('methods')
        if isinstance(methods, dict) and 'mfi' in methods:
            for name in names:
                if 'numeric_status' in methods['mfi']:
                    methods[name] = deepcopy(methods['mfi' if name == 'williams_r' else 'ema_macd'])
                elif 'warmup_bars' in methods['mfi']:
                    methods[name] = deepcopy(catalog[name])
        warmup = node.get('warmup')
        if isinstance(warmup, dict) and 'mfi' in warmup:
            for name in names:
                warmup[name] = {**deepcopy(warmup['mfi']), 'required_bars': catalog[name]['warmup_bars']}
        for key in ('completed', 'current_partial'):
            point = node.get(key)
            if isinstance(point, dict) and 'rsi' in point:
                point.update({name: deepcopy(sample[name]) for name in names})
        for row in list(node.values()):
            update(row)

    update(technical)
    envelope['evidence']['data']['technical.indicators'] = project_technical_snapshot(technical)
    return envelope, technical


def test_explicit_all_methods_captured_quality_remains_lossless_with_typed_budget_error():
    candidate, original = expanded_r2bc_candidate()
    projected = candidate['evidence']['data']['technical.indicators']
    restored = expand(projected, projected['shared_evidence'])
    for key in ('timeframes', 'methods', 'input_quality', 'warnings', 'read_scope'):
        assert restored[key] == original[key]
    # A snapshot may summarize audit details; an explicit field selection
    # requires the full selected quality and its referenced evidence.
    fields = ["timeframes", "methods", "input_quality", "warnings", "read_scope", "shared_evidence"]
    result = fit(candidate, 65536, fields=fields)
    assert not result['ok']
    assert result['error']['code'] == 'RESPONSE_BUDGET_TOO_SMALL'
    assert result['error']['minimum_required_bytes'] > 65536
    assert fit(candidate, 131072, fields=fields)['ok']
    assert fit(candidate, 65536)['ok']


def test_existing_implicit_three_period_capture_still_fits_64k():
    candidate, _ = expanded_candidate()
    result = fit(candidate, 65536)
    assert result['ok'], result.get('error')
    assert len(json_bytes(result)) <= 65536
