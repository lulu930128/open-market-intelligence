"""Both production cancel routes and staging, isolated DB + existing Fake SDK."""
import pytest

from execution_runtime.tests.fake_sdk import DAY
from test_mcp_manual_desk import desk, confirm, draft_body, journal_rows, native_review


@pytest.mark.parametrize("route", ["cancel-order", "cancel"])
def test_both_cancel_routes_preserve_pre_effect_evidence_then_one_explicit_call(desk, route):
    receipt = confirm(desk.client, native_review(desk)).body
    execution = receipt["execution"]
    url = f'/desk/executions/{execution["execution_id"]}/{route}'
    body = {"market": "TW"} if route == "cancel-order" else {
        "trade_date": DAY, "broker_order_id": execution["broker_order_id"]}
    desk.sdk.cache_missing = True
    result = desk.client.post(url, body)
    assert result.status_code == 200
    outcome = result.body["execution"] if route == "cancel-order" else result.body
    assert outcome["state"] == "ACCEPTED"
    assert outcome["cancel_stage"] == "NOT_SENT"
    assert outcome["cancel_error"] == "ORDER_NOT_IN_SDK_SESSION"
    assert desk.sdk.broker.cancels == []
    desk.sdk.cache_missing = False
    desk.sdk.cancel_ack_only = True
    for _ in range(2):
        result = desk.client.post(url, body)
        assert result.status_code == 200
        outcome = result.body["execution"] if route == "cancel-order" else result.body
        assert outcome["cancel_stage"] == "ACK_ONLY"
        assert outcome["state"] == "CANCEL_PENDING"
    assert desk.sdk.broker.cancels == [execution["broker_order_id"]]
    assert desk.runtime.verify()


@pytest.mark.parametrize("mode,lifecycle,state", [
    ("reject", "SUBMISSION_REJECTED", "REJECTED"),
    ("pending", "SUBMISSION_UNKNOWN", "UNKNOWN"),
    ("error_after", "SUBMISSION_UNKNOWN", "UNKNOWN"),
    ("accept", "SUBMITTED", "ACCEPTED"),
])
def test_stage_claim_and_broker_outcome_remain_distinct_no_resend(desk, mode, lifecycle, state):
    stage = desk.client.post("/desk/draft", draft_body()).body
    assert stage["lifecycle"] == "STAGED"
    assert stage["manual_stage"]["submission"] is None
    assert desk.sdk.broker.attempts == []
    desk.sdk.submit_mode = mode
    response = confirm(desk.client, stage)
    assert response.status_code == 200, response.body
    assert response.body["lifecycle"] == lifecycle
    assert response.body["manual_stage"]["submission"]["receipt"]["execution"]["state"] == state
    confirm(desk.client, stage)
    assert len(desk.sdk.broker.attempts) == 1
    desk.runtime._strategy_idle.wait(2)
    before = journal_rows(desk.runtime)
    assert desk.client.get("/desk/order-reports").status_code == 200
    assert journal_rows(desk.runtime) == before, "GET must not reconcile or write"
