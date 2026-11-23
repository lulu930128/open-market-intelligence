"""KGI session cache, 4011 identity, and bounded statement read contracts."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession, Frame, command
from .fake_us_sdk import DualFactory
from .test_connection_lifecycle import eventually
from .test_connection_windows import Clock


class BrokerSessionRepairTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sdk = FakeSession()
        self.runtime = ExecutionRuntime(Path(temp.name) / "journal.sqlite", account_id=ACCOUNT,
            trade_date=DAY, session_factory=lambda: replace(self.sdk.binding(), native_session=True),
            clock=lambda: NOW, native_prices=True, strategy_effects=False)
        self.runtime.start()
        self.addCleanup(self.runtime.close)

    def test_same_order_sequence_and_distinct_market_execution_numbers(self):
        order = command(quantity=150)
        oid = self.runtime._submit_engine(order)["broker_order_id"]
        for amount, market_no in ((40, "000123"), (110, "000124")):
            event = self.sdk.broker.fill(oid, amount, "00329501")
            self.sdk.broker.deal_rows[-1]["MarketNo"] = market_no
            self.sdk.event(event)
        for _ in range(2):
            self.runtime.query()
            state = self.runtime.status(order.execution_id)
            self.assertEqual((state["state"], state["filled_shares"]), ("FILLED", 150))
            self.assertEqual([f["fill_id"] for f in state["fills"]], ["market:000123", "market:000124"])
            read = self.runtime.readback()
            self.assertEqual(sorted(f["quantity_shares"] for f in read["fills"]), [40, 110])
            self.assertFalse(read["fill_history_complete"])
        self.assertTrue(self.runtime.verify())

    def test_future_price_evidence_does_not_trigger(self):
        self.runtime._native_price(dict(datetime=NOW + timedelta(seconds=2), symbol="TEST",
            volume=1, total_volume=22, simtrade=0, suspend=0, delay_time=0, odd_lot=False),
            self.runtime.session.generation)
        price = self.runtime.price_source_status()
        self.assertFalse(price["native_qualified"])
        self.assertEqual(price["last_rejected_time"]["age_seconds"], -2)
        self.assertEqual(price["last_rejected_time"]["received_at"], NOW.isoformat())

    def test_native_odd_symbol_maps_to_strategy_and_rejects_mismatched_lot(self):
        raw = dict(datetime=NOW, symbol="3711.Odd", close=450, volume=1, total_volume=10, simtrade=0,
            suspend=0, odd_lot=True, delay_time=0)
        for total in (10, 11):
            self.runtime._native_price({**raw, "total_volume": total}, self.runtime.session.generation)
        self.assertTrue(self.runtime.price_source_status("3711", True)["native_qualified"])
        self.runtime._native_price({**raw, "odd_lot": False}, self.runtime.session.generation)
        self.assertFalse(self.runtime.price_source_status("3711", False)["native_qualified"])
        self.assertEqual(self.runtime.price_source_status()["rejections"]["PRICE_LOT_SYMBOL_MISMATCH"], 1)

    def test_dated_statement_requires_exact_date_and_has_no_order_link(self):
        fields = {"TradeDate", "Symbol", "BS", "QTY", "PRICE"}
        row = dict(TradeDate=DAY.replace("-", ""), Symbol="TEST", BS="B", QTY="40", PRICE="50")
        calls = []
        self.sdk.Account.BalanceStatement = lambda *a: (calls.append(a) or Frame([row], fields))
        view = self.runtime.session.statement(DAY)
        self.assertEqual(calls, [("D", DAY.replace("-", ""), DAY.replace("-", ""))])
        self.assertEqual(view["rows"][0]["quantity"], 40)
        self.assertIsNone(view["broker_order_link"])
        row["TradeDate"] = "20000101"
        with self.assertRaisesRegex(ValueError, "STATEMENT_SCOPE_MISMATCH"):
            self.runtime.session.statement(DAY)
        self.assertFalse(self.sdk.broker.attempts or self.sdk.broker.cancels)


class MarketHeartbeatTests(unittest.TestCase):
    def test_bound_markets_receive_only_their_own_scheduled_reads(self):
        clock = Clock(DAY + "T09:00:00+08:00")
        with TemporaryDirectory() as folder:
            runtime = ExecutionRuntime(Path(folder) / "tw.sqlite", account_id=ACCOUNT, trade_date=DAY,
                session_factory=DualFactory(), clock=clock, monotonic=lambda: clock.elapsed, strategy_effects=False)
            runtime.start_managed(heartbeat=60)
            try:
                eventually(lambda: runtime.connection_status()["ready"])
                with patch.object(runtime, "query", wraps=runtime.query) as tw, patch.object(
                        runtime.us_runtime, "query", wraps=runtime.us_runtime.query) as us:
                    clock.set(DAY + "T09:02:00+08:00", elapsed=120)
                    eventually(lambda: tw.call_count and runtime.connection_status()["ready"])
                    self.assertEqual(us.call_count, 0)
                    clock.set(DAY + "T23:00:00+08:00", elapsed=50000)
                    eventually(lambda: us.call_count and runtime.connection_status()["ready"])
                    self.assertEqual(tw.call_count, 1)
            finally:
                runtime.close()
