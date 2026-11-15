"""Real local persistence receipt exported for the offline MCP browser fixture."""
import json
import os
from pathlib import Path

from app.research.candidate_service import CandidateService
from app.research.conditional_candidate import ManualStageOrder
from execution_runtime.tests.fake_sdk import NOW
from test_mcp_manual_desk import desk


def test_backend_receipt_codec_and_three_local_intents(desk):
    body = {"client_intent_id": "ux-receipt-A", "symbol": "1802", "market": "TW", "settlement_mode": "MUT",
            "action": "Buy", "condition": "CASH", "lot": "Common", "quantity_shares": 1000, "price": "80.00",
            "protection": {"enabled": True, "stop_loss": 75, "take_profit": "90.00", "exit_limit_price": 74.5,
                           "direction": 1, "targets": [{"price": 90, "fraction": 1, "limit_price": "89.00"}]}}
    receipts = []
    for suffix in "ABC":
        request = {**body, "client_intent_id": f"ux-receipt-{suffix}"}
        with desk.factory() as db:
            receipt = CandidateService(db, clock=lambda: NOW).create(request, owner_id="MCP", manual_stage=True)
        assert receipt["raw"] == ManualStageOrder.model_validate(request).canonical()
        assert "market" not in receipt["raw"] and "settlement_mode" not in receipt["raw"]
        assert receipt["raw"]["protection"]["stop_loss"] == "75"
        assert receipt["raw"]["protection"]["targets"][0]["fraction"] == "1"
        receipts.append({"request": request, "receipt": receipt})
    assert len({item["receipt"]["id"] for item in receipts}) == 3
    assert len(desk.client.get("/desk/staged").body) == 3
    assert desk.calls == [] and desk.sdk.broker.attempts == []
    ui_request = {**body, "client_intent_id": "ux-ui", "protection": {"enabled": False, "stop_loss": None,
        "take_profit": None, "exit_limit_price": "80", "direction": 1, "targets": [], "stop_limit_price": None,
        "protection_mode": "LOCAL_SYNTHETIC"}}
    ui_request.pop("settlement_mode")
    with desk.factory() as db:
        ui_receipt = CandidateService(db, clock=lambda: NOW).create(ui_request, owner_id="MCP", manual_stage=True)
    receipts.append({"request": ui_request, "receipt": ui_receipt})
    for condition, action in (("MARGIN", "Sell"), ("SHORT_SELLING", "Buy")):
        credit_request = {key: value for key, value in body.items() if key not in {"protection", "settlement_mode"}}
        credit_request.update(condition=condition, action=action, client_intent_id=f"ux-credit-{condition}")
        with desk.factory() as db:
            credit_receipt = CandidateService(db, clock=lambda: NOW).create(credit_request, owner_id="MCP", manual_stage=True)
        receipts.append({"request": credit_request, "receipt": credit_receipt})
    output = os.environ.get("OMI_UX_RECEIPT_FIXTURE")
    if output:
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(receipts, ensure_ascii=False, indent=2), encoding="utf-8")
