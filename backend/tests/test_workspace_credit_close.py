"""Actual backend/Native command chain with Fake SDK, never a live account.

UNKNOWN credit inventory is not zero or a new admission gate. A simulated
broker rejection exercises the existing receipt contract, not KGI eligibility.
"""
import pytest
from test_mcp_manual_desk import desk, draft_body, confirm


@pytest.mark.parametrize("condition,action", [("MARGIN", "Buy"), ("MARGIN", "Sell"),
                                             ("SHORT_SELLING", "Sell"), ("SHORT_SELLING", "Buy")])
def test_four_sides_backend_to_native_sdk_without_fake_strategy(desk, condition, action):
    body = draft_body(condition=condition, action=action, lot="Common", quantity_shares=2000)
    response = desk.client.post("/desk/draft", body)
    assert response.status_code == 201, response.body
    assert desk.sdk.broker.attempts == [] and desk.calls == []
    sent = confirm(desk.client, response.body)
    assert sent.status_code == 200 and sent.body["lifecycle"] == "SUBMITTED", sent.body
    receipt = sent.body["manual_stage"]["submission"]["receipt"]
    command = receipt["draft"]["command"]
    assert command["condition"] == condition and command["action"] == action and command["strategy_id"] is None
    args = desk.sdk.broker.attempts[0]
    assert (args["order_cond"], args["action"], args["qty"], args["odd_lot"]) == (condition, action, 2, "Common")
    execution = receipt["execution"]
    desk.sdk.broker.fill(execution["broker_order_id"], 1, "isolated-partial")
    desk.runtime.query()
    current = desk.runtime.desk_order("TW", execution["execution_id"])
    assert current["execution"]["state"] == "PARTIALLY_FILLED"
    assert current["execution"]["filled_shares"] == 1000 and current["protection"] is None
    confirm(desk.client, response.body)
    assert len(desk.sdk.broker.attempts) == 1


@pytest.mark.parametrize("condition,action", [("MARGIN", "Sell"), ("SHORT_SELLING", "Buy")])
@pytest.mark.parametrize("available_shares", [0, 1000])
def test_simulated_no_position_or_excess_rejection_is_not_a_fill(desk, condition, action, available_shares):
    requested = 2000
    assert requested > available_shares  # Explicit Fake broker policy; not an inventory inference.
    desk.sdk.submit_mode = "reject"
    response = desk.client.post("/desk/draft", draft_body(condition=condition, action=action, lot="Common", quantity_shares=requested))
    assert response.status_code == 201
    sent = confirm(desk.client, response.body)
    assert sent.status_code == 200 and sent.body["lifecycle"] == "SUBMISSION_REJECTED", sent.body
    assert desk.sdk.broker.deal_rows == []
    assert confirm(desk.client, response.body).body == sent.body
    assert len(desk.sdk.broker.attempts) == 1


@pytest.mark.parametrize("condition,action", [("MARGIN", "Sell"), ("SHORT_SELLING", "Buy")])
def test_credit_close_disabled_protection_does_not_create_reverse_strategy(desk, condition, action):
    body = draft_body(condition=condition, action=action, lot="Common", quantity_shares=1000,
                      protection={"enabled": False, "exit_limit_price": "50", "direction": 1 if action == "Buy" else -1})
    stage = desk.client.post("/desk/draft", body)
    assert stage.status_code == 201, stage.body
    sent = confirm(desk.client, stage.body)
    assert sent.status_code == 200 and sent.body["lifecycle"] == "SUBMITTED", sent.body
    execution = sent.body["manual_stage"]["submission"]["receipt"]["execution"]
    assert desk.runtime.desk_order("TW", execution["execution_id"])["protection"] is None
    assert execution["strategy_id"] is None


@pytest.mark.parametrize("changes", [
    {"condition": "MARGIN", "action": "Sell", "lot": "Odd"},
    {"condition": "SHORT_SELLING", "action": "Buy", "lot": "Common", "quantity_shares": 1001},
    {"condition": "CASH_SELLING", "action": "Buy", "lot": "Common", "quantity_shares": 1000},
    {"condition": "MARGIN", "action": "Sell", "lot": "Common", "quantity_shares": 1000,
     "protection": {"enabled": True, "exit_limit_price": "50", "direction": -1}},
])
def test_invalid_credit_inputs_rejected_before_native(desk, changes):
    response = desk.client.post("/desk/draft", draft_body(**changes))
    assert response.status_code in {400, 422}, response.body
    assert not desk.calls and not desk.sdk.broker.attempts
