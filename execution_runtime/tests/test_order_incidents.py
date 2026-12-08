"""KGI-01/02: synthetic effects only, exact identities and durable replay."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from execution_runtime.contracts import BrokerKey
from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession, command


class OrderIncidentTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.sdk = FakeSession()
        self.runtime = ExecutionRuntime(Path(self.temp.name) / "journal.sqlite", account_id=ACCOUNT,
            trade_date=DAY, session_factory=self.sdk.binding, clock=lambda: NOW)
        self.runtime.start()

    def tearDown(self):
        self.runtime.close()
        self.temp.cleanup()

    def accepted(self):
        result = self.runtime._submit_engine(command())
        return command().execution_id, BrokerKey(ACCOUNT, DAY, result["broker_order_id"])

    def test_disconnected_before_create_is_not_sent_and_same_intent_never_resends(self):
        self.runtime.session.disconnected.set()
        result = self.runtime._submit_engine(command())
        self.assertEqual((result["state"], result["submit_stage"], result["broker_attempts_max"]),
                         ("REJECTED", "NOT_SENT", 0))
        self.assertEqual(result["submit_error"], "SESSION_DISCONNECTED")
        self.runtime.session.disconnected.clear()
        self.runtime._submit_engine(command())
        self.assertEqual(self.sdk.broker.attempts, [])
        self.assertTrue(self.runtime.verify())

    def test_no_id_return_is_unknown_until_exact_trade_ack_no_economic_join(self):
        self.sdk.submit_mode = "pending"
        result = self.runtime._submit_engine(command())
        self.assertEqual(result["state"], "UNKNOWN")
        self.assertIsNone(result["broker_order_id"])
        self.assertEqual(len(self.runtime.external_orders()), 1)
        self.runtime._submit_engine(command())
        self.sdk.pending_trade.order.order_id = "O0001"
        self.runtime.query()
        self.assertEqual(self.runtime.status(command().execution_id)["state"], "ACCEPTED")
        self.assertEqual(len(self.sdk.broker.attempts), 1)
        self.assertTrue(self.runtime.verify())

    def test_exact_failed_return_survives_report_failure(self):
        self.sdk.submit_mode = "pending"
        self.runtime._submit_engine(command())
        self.sdk.pending_trade.operations = [NS(task="NewOrder", status="Failed")]
        self.sdk.query_error = True
        self.assertEqual(self.runtime.query()["status"], "UNAVAILABLE")
        self.assertEqual(self.runtime.status(command().execution_id)["state"], "REJECTED")
        self.assertEqual(len(self.sdk.broker.attempts), 1)
        self.assertTrue(self.runtime.verify())

    def test_same_day_0000_rejections_before_and_after_mutable_return(self):
        early = command()
        late = command(request_id="late", intent_id="late")
        self.sdk.submit_mode = "reject"
        create = self.sdk.create_order

        def create_rejected_trade(**args):
            trade = create(**args)
            if len(self.sdk.broker.attempts) == 1:
                trade.order.order_id = "0000"
                trade.order.quantity = 0
            else:
                trade.operations.clear()
            return trade

        with patch.object(self.sdk, "create_order", side_effect=create_rejected_trade):
            self.assertEqual(self.runtime._submit_engine(early)["state"], "REJECTED")
            self.assertEqual(self.runtime._submit_engine(late)["state"], "UNKNOWN")
        trade = self.sdk.invalid[-1]
        trade.order.order_id = "0000"
        trade.order.quantity = 0
        self.assertEqual(self.runtime.query()["status"], "AVAILABLE")
        self.assertEqual(self.runtime.status(late.execution_id)["state"], "UNKNOWN")
        trade.operations.append(NS(task="NewOrder", status="Failed"))
        order = trade.order
        self.sdk.event(NS(task="NewOrder", status="Failed", order_id=order.order_id,
                          seqno="late-cnt", symbol=order.symbol, action=order.action,
                          quantity=order.quantity, price=order.price, odd_lot=order.odd_lot,
                          order_cond=order.order_cond, time_in_force=order.time_in_force, ts="100001"))
        self.assertTrue(self.runtime._strategy_idle.wait(2))
        self.assertIsNone(self.runtime.strategy_error)
        self.assertEqual(self.runtime.status(late.execution_id)["state"], "REJECTED")
        for _ in range(2):
            self.assertEqual(self.runtime.query()["status"], "AVAILABLE")
        for cmd in (early, late):
            result = self.runtime.status(cmd.execution_id)
            self.assertEqual((result["state"], result["broker_order_id"]), ("REJECTED", None))
        self.assertEqual(self.runtime.external_orders(), [])
        self.assertEqual(len(self.sdk.broker.attempts), 2)
        with self.runtime._journal.connection(readonly=True) as con:
            counts = dict(con.execute("SELECT kind,count(*) FROM journal GROUP BY kind"))
        self.assertEqual(counts.get("BROKER_BOUND", 0), 0)
        self.assertEqual(counts["SUBMIT_REJECTED"], 2)
        self.assertTrue(self.runtime.verify())

    def test_late_failed_return_wakes_existing_pump_without_strategy_or_broker_read(self):
        self.sdk.submit_mode = "pending"
        self.runtime._submit_engine(command())
        self.runtime._strategy_idle.wait(2)
        before = self.sdk.query_count
        self.sdk.pending_trade.operations = [NS(task="NewOrder", status="Failed")]
        event = self.sdk.event_for("O0001", status="Failed")
        event.order_id = ""
        self.sdk.event(event)
        self.assertTrue(self.runtime._strategy_idle.wait(2))
        self.assertEqual(self.runtime.status(command().execution_id)["state"], "REJECTED")
        self.assertEqual(self.sdk.query_count, before)
        self.assertTrue(self.runtime.verify())

    def test_pre_effect_cancel_missing_cache_preserves_order_and_allows_explicit_retry(self):
        eid, key = self.accepted()
        self.sdk.cache_missing = True
        for _ in range(2):
            result = self.runtime.cancel(eid, key)
            self.assertEqual((result["state"], result["cancel_stage"]), ("ACCEPTED", "NOT_SENT"))
            self.assertEqual(result["cancel_error"], "ORDER_NOT_IN_SDK_SESSION")
            self.assertEqual(self.sdk.broker.cancels, [])
        self.assertTrue(self.runtime.verify())
        self.sdk.cache_missing = False
        self.sdk.cancel_ack_only = True
        self.runtime.cancel(eid, key)
        self.runtime.cancel(eid, key)
        self.assertEqual(self.sdk.broker.cancels, [key.order_id])
        self.assertEqual(self.runtime.status(eid)["cancel_stage"], "ACK_ONLY")
        self.assertTrue(self.runtime.verify())

    def test_pre_effect_cancel_mismatch_and_query_exception_never_claim(self):
        eid, key = self.accepted()
        for code, effect in (("CANCEL_TARGET_MISMATCH", None), ("CANCEL_PRECHECK_FAILED", TimeoutError("private"))):
            with self.subTest(code=code):
                trade = self.sdk.trade(key.order_id)
                trade.order.price = 51
                with patch.object(self.sdk, "get_trades", return_value={key.order_id: trade}, side_effect=effect):
                    result = self.runtime.cancel(eid, key)
                self.assertEqual(result["cancel_stage"], "NOT_SENT")
                self.assertEqual(result["cancel_error"], code)
                self.assertEqual(self.sdk.broker.cancels, [])
                self.assertTrue(self.runtime.verify())

    def test_post_effect_cancel_timeout_never_repeats(self):
        eid, key = self.accepted()
        calls = []
        def effect(_):
            calls.append(key.order_id)
            raise TimeoutError("private")
        with patch.object(self.sdk, "cancel_order", side_effect=effect):
            result = self.runtime.cancel(eid, key)
            self.runtime.cancel(eid, key)
        self.assertEqual((result["state"], result["cancel_stage"]), ("UNKNOWN", "CLAIMED"))
        self.assertEqual(calls, [key.order_id])
        self.assertTrue(self.runtime.verify())

    def test_post_effect_cancel_none_is_unknown_not_ack(self):
        eid, key = self.accepted()
        with patch.object(self.sdk, "cancel_order", return_value=None) as cancel:
            result = self.runtime.cancel(eid, key)
            self.runtime.cancel(eid, key)
        self.assertEqual((result["state"], result["cancel_stage"]), ("UNKNOWN", "CLAIMED"))
        self.assertEqual(cancel.call_count, 1)
        self.assertTrue(self.runtime.verify())

    def test_id_without_ack_and_failed_read_is_unknown(self):
        self.sdk.query_error = True
        result = self.runtime._submit_engine(command())
        self.assertIsNotNone(result["broker_order_id"])
        self.assertEqual(result["state"], "UNKNOWN")
        self.runtime._submit_engine(command())
        self.assertEqual(len(self.sdk.broker.attempts), 1)

    def test_invalid_return_does_not_poison_following_exact_readbacks(self):
        with patch.object(self.sdk, "create_order", return_value=None) as create:
            result = self.runtime._submit_engine(command())
        self.assertEqual(result["state"], "UNKNOWN")
        self.assertEqual(create.call_count, 1)
        second = command(request_id="second", intent_id="second")
        self.assertEqual(self.runtime._submit_engine(second)["state"], "ACCEPTED")
        self.assertEqual(self.runtime.status(command().execution_id)["state"], "UNKNOWN")
        self.assertTrue(self.runtime.verify())

    def test_unidentified_rejected_report_is_quarantined_not_guessed_as_this_order(self):
        self.sdk.submit_mode = "pending"
        result = self.runtime._submit_engine(command())
        report = self.sdk.broker.row("O0001", "I", "100000")
        report.update(OrderNo="0000", ErrCode="MAT0192", ReportTime="", AfterQty=0)
        self.sdk.broker.order_rows[:] = [report]
        self.sdk.cache_missing = True
        read = self.runtime.query()
        self.assertEqual(read["status"], "PARTIAL")
        self.assertEqual(read["diagnostics"][0]["reason"], "BROKER_ORDER_ID_UNAVAILABLE")
        self.assertEqual(self.runtime.status(command().execution_id)["state"], "UNKNOWN")
        self.assertIsNone(result["broker_order_id"])
        self.assertTrue(self.runtime.verify())

    def test_crossday_cancel_never_claims_or_calls_sdk(self):
        eid, key = self.accepted()
        self.runtime.trade_date = "2026-10-30"
        with self.assertRaisesRegex(ValueError, "CANCEL_SESSION_MISMATCH"):
            self.runtime.cancel(eid, key)
        self.assertIsNone(self.runtime.status(eid)["cancel_stage"])
        self.assertEqual(self.sdk.broker.cancels, [])
        self.assertTrue(self.runtime.verify())

    def test_not_sent_cancel_survives_restart_then_explicit_retry(self):
        eid, key = self.accepted()
        self.sdk.cache_missing = True
        self.runtime.cancel(eid, key)
        self.runtime.close()
        self.sdk.cache_missing = False
        self.runtime = ExecutionRuntime(Path(self.temp.name) / "journal.sqlite", account_id=ACCOUNT,
            trade_date=DAY, session_factory=self.sdk.binding, clock=lambda: NOW)
        self.runtime.start()
        self.assertEqual(self.runtime.status(eid)["cancel_stage"], "NOT_SENT")
        self.assertEqual(self.sdk.broker.cancels, [])
        self.runtime.cancel(eid, key)
        self.assertEqual(self.sdk.broker.cancels, [key.order_id])
        with self.runtime._journal.connection(readonly=True) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM journal WHERE kind='CANCEL_NOT_SENT'").fetchone()[0], 1)
        self.assertTrue(self.runtime.verify())


if __name__ == "__main__":
    unittest.main()
