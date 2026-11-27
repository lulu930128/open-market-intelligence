"""Single-variable replay of the actual 2330 default three-period envelope."""
from copy import deepcopy
import json
from pathlib import Path

from app.ai.capability_contract import normalize_selection
from app.ai.decision_envelope_v4 import _fit_budget
from app.market.technical_read_contract import json_bytes
from app.market.tw_workspace_research import project_technical_snapshot
from test_technical_mcp_r1 import expand


def capture():
    return json.loads((Path(__file__).parent/'fixtures/technical_mcp_r1/live_default_20261112.json').read_text(encoding='utf8'))


def fit(envelope, budget, *, fields=None):
    selection=normalize_selection(selection={'include':['technical.indicators'],'max_response_bytes':budget,
        'fields': {'technical.indicators': fields} if fields else {}},
        output='evidence_only',realtime_policy='cache_only',payload_level='summary',
        scope_type='stock',target_market='TW',question_intent='technical')
    return _fit_budget(deepcopy(envelope),selection=selection)


def reproject(envelope):
    result=deepcopy(envelope)
    technical=result['evidence']['data']['technical.indicators']
    restored=expand(technical,technical['shared_evidence'])
    restored.pop('projection_version')
    result['evidence']['data']['technical.indicators']=project_technical_snapshot(restored)
    return result


def test_actual_default_envelope_preserves_identity_quality_and_fits_64k():
    original=capture()['response']
    before=fit(original,65536)
    assert before['ok'] and before['evidence']['data']['technical.indicators']['projection_level']=='snapshot_summary'
    candidate=reproject(original)
    old=original['evidence']['data']['technical.indicators']
    new=candidate['evidence']['data']['technical.indicators']
    assert expand(old,old['shared_evidence']) == expand(new,new['shared_evidence'])
    after=fit(candidate,65536)
    assert after['ok'],after.get('error')
    assert len(json_bytes(after))<=65536
    assert set(after['evidence']['data']['technical.indicators']['timeframes'])=={'daily','weekly','monthly'}


def test_actual_envelope_still_rejects_budget_below_indivisible_core():
    result=fit(reproject(capture()['response']),4096)
    assert not result['ok']
    assert result['error']['code']=='RESPONSE_BUDGET_TOO_SMALL'
    assert result['error']['minimum_required_bytes']>4096


def test_default_three_period_snapshot_budget_keeps_completed_values_and_revision():
    candidate = reproject(capture()["response"])
    result = fit(candidate, 32768)
    assert result["ok"], result.get("error")
    assert len(json_bytes(result)) <= 32768
    summary = result["evidence"]["data"]["technical.indicators"]
    original = candidate["evidence"]["data"]["technical.indicators"]
    assert summary["read_scope"]["revision"] == original["read_scope"]["revision"]
    for name, frame in summary["timeframes"].items():
        expected = expand(original["timeframes"][name]["completed"], original["shared_evidence"])
        restored = {"parameter_contract": summary["parameter_contract"], **frame["completed"]}
        assert restored == expected
        assert frame["input_quality"]["research_usable"] == original["timeframes"][name]["input_quality"]["research_usable"]
