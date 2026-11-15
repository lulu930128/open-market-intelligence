"""Capacity counterfactual: captured live quality plus the additive method contract.

This is source evidence, not a claim of R2 runtime/Host adoption or live values.
"""
from copy import deepcopy

from app.market.technical_evidence import indicator_method_catalog
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.technical_read_contract import json_bytes
from app.market.tw_workspace_research import project_technical_snapshot
from test_technical_mcp_live_budget import capture, fit
from test_technical_mcp_r1 import expand


def expanded_candidate():
    envelope=deepcopy(capture()['response'])
    original=envelope['evidence']['data']['technical.indicators']
    technical=expand(original,original['shared_evidence'])
    technical.pop('projection_version')
    catalog=indicator_method_catalog(get_technical_analysis_parameters(persisted_settings={}))
    def update(node):
        if isinstance(node,list):
            for row in node:
                update(row)
        if not isinstance(node,dict):
            return
        if 'rsi_period' in node:
            node.update(cmf_period=20,cci_period=20)
        methods=node.get('methods')
        if isinstance(methods,dict) and 'mfi' in methods:
            for name in ('cmf','cci'):
                if 'numeric_status' in methods['mfi']:
                    methods[name]=deepcopy(methods['mfi'])
                elif 'warmup_bars' in methods['mfi']:
                    methods[name]=deepcopy(catalog[name])
        warmup=node.get('warmup')
        if isinstance(warmup,dict) and 'mfi' in warmup:
            for name in ('cmf','cci'):
                warmup[name]={**deepcopy(warmup['mfi']),'required_bars':20}
        for key in ('completed','current_partial'):
            point=node.get(key)
            if isinstance(point,dict) and 'rsi' in point:
                point.update(cmf={'cmf20':-0.1234},cci={'cci20':-123.4567})
        for row in node.values():
            update(row)
    update(technical)
    envelope['evidence']['data']['technical.indicators']=project_technical_snapshot(technical)
    return envelope,technical


def test_additive_methods_keep_captured_three_period_quality_inside_original_cap():
    candidate,unprojected=expanded_candidate()
    projected=candidate['evidence']['data']['technical.indicators']
    restored=expand(projected,projected['shared_evidence'])
    for key in ('timeframes','methods','input_quality','warnings','read_scope'):
        assert restored[key]==unprojected[key]
    result=fit(candidate,65536)
    assert result['ok'],result.get('error')
    assert len(json_bytes(result))<=65536
