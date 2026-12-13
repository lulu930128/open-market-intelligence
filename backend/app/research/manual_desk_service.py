"""MCP local staging via CandidateService; explicit effects via Native only.

No SDK import, local order store, account discovery, login, or submit primitive.
"""
from .candidate_control import ControlRejected, ControlUnavailable, command, request_control, require_draft_revisions
from .candidate_service import CandidateService
import json


class ManualDeskService:
    def __init__(self, db=None, *, control=request_control):
        self.db, self.control = db, control

    def status(self, market=None):
        from app.jobs.position_management import management_status
        request = {"operation": "status"}
        if market is not None:
            request["market"] = market
        return {**self.control(request), "research_position_management": management_status()}

    def draft(self, value):
        return CandidateService(self.db, control=self.control).create(value, owner_id="MCP", manual_stage=True)

    def staged(self, identity=None, *, after="", limit=100, market=None):
        value = CandidateService(self.db, control=self.control).staged(identity, after=after, limit=limit, market=market)
        records = [value] if identity is not None else value
        by_market = {}
        for record in records:
            submission = record["manual_stage"].get("submission") or {}
            intent = submission.get("native_intent_id")
            if intent:
                by_market.setdefault(record["raw"].get("market", "TW"), []).append((intent, record))
        for market, entries in by_market.items():
            for start in range(0, len(entries), 100):
                batch = entries[start:start + 100]
                try:
                    resolved = command(self.control, ["desk-stage-executions", "--market", market,
                        "--intents", json.dumps([key for key, _ in batch])], market=market)
                except ControlUnavailable:
                    resolved = None
                for intent, record in batch:
                    stage = record["manual_stage"]
                    order = resolved.get(intent) if isinstance(resolved, dict) else None
                    expected = (stage["submission"].get("native") or {}).get("execution_id")
                    matched = isinstance(order, dict) and order.get("intent_id") == intent and bool(
                        order.get("execution_id")) and expected in {None, order["execution_id"]}
                    record["native_readback"] = {"status": "OBSERVED" if matched else "UNKNOWN",
                        "execution": order if matched else None}
                    if matched:
                        state = {"ACCEPTED": "SUBMITTED", "PARTIALLY_FILLED": "SUBMITTED", "FILLED": "SUBMITTED",
                            "PENDING": "SUBMISSION_PENDING", "REJECTED": "SUBMISSION_REJECTED",
                            "CANCELLED": "SUBMISSION_CANCELLED"}.get(order.get("state"), "SUBMISSION_UNKNOWN")
                        # A claim can be visible while the original call is
                        # still in the SDK. It carries no broker ack.
                        if state == "SUBMISSION_PENDING" and stage["state"] == "SUBMISSION_UNKNOWN" and (
                                order.get("submit_stage") in {None, "CLAIMED"} and not order.get("broker_order_id")):
                            state = "SUBMISSION_UNKNOWN"
                        if state == stage["state"]:
                            continue
                        record["manual_stage"] = {**stage, "recorded_state": stage["state"], "state": state}
                        if record["state"] == "ACTIVE":
                            record["lifecycle"] = state
        return value

    def send_staged(self, identity, *, expected_revision, expected_digest):
        return CandidateService(self.db, control=self.control).send_staged(identity,
            expected_revision=expected_revision, expected_digest=expected_digest)

    def readback(self, market=None):
        # A dedicated read operation reuses SDK normalization without query()'s
        # reconciliation writes / strategy wake. No retry or lifecycle effects.
        return self.control({"operation": "readback", **({"market": market} if market else {})})

    def fills(self, market=None):
        value = self.readback(market)
        return {**({"market": value["market"]} if "market" in value else {}),
            **{key: value[key] for key in ("contract", "trade_date", "session_generation", "queried_at",
            "received_at", "quality", "sources", "fills", "fill_history_complete", "unparsed_reports")}}

    def inventory(self, market=None):
        value = self.readback(market)
        return {**({"market": value["market"]} if "market" in value else {}),
            **({"holding_monitor": value["holding_monitor"]} if "holding_monitor" in value else {}),
            **{key: value[key] for key in ("contract", "trade_date", "session_generation", "queried_at",
            "received_at", "quality", "inventory")}}

    def confirm(self, identity, *, expected_revision, expected_digest, market=None):
        return command(self.control, ["confirm", identity, "--expected-revision", str(expected_revision),
                                      "--expected-digest", expected_digest], market=market)

    def cancel(self, identity, *, trade_date, broker_order_id, market=None):
        return command(self.control, ["cancel", "--execution-id", identity, "--account-id", "SELECTED",
            "--trade-date", trade_date, "--broker-order-id", broker_order_id], market=market)

    def order(self, identity, *, market=None):
        return command(self.control, ["desk-order", *(["--market", market] if market else []), "--execution-id", identity])

    def cancel_order(self, identity, *, market):
        return command(self.control, ["desk-cancel", "--market", market, "--execution-id", identity])

    def protection_draft(self, identity, *, market, rules, request_id, expected_revision):
        require_draft_revisions(self.control, market)
        return command(self.control, ["desk-protection-draft", "--market", market, "--execution-id", identity,
            "--rules-json", json.dumps(rules, allow_nan=False), "--request-id", request_id,
            "--expected-revision", str(expected_revision)])

    def protection(self, identity, *, market, rules, request_id, expected_revision):
        receipt = command(self.control, ["desk-protection", "--market", market, "--execution-id", identity,
            "--rules-json", json.dumps(rules, allow_nan=False), "--request-id", request_id,
            "--expected-revision", str(expected_revision)])
        from .exit_plan_service import deliver_order_protection_market
        order = receipt.get("command") or {}
        return deliver_order_protection_market(self.db, receipt,
            {**order, "market": market, "protection": rules}, control=self.control)
