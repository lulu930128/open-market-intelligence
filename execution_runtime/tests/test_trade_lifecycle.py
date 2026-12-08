"""Isolated production Journal/reducer/sender. No broker login."""

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import ACCOUNT, NOW, Frame, FakeSession
from .test_exit_plan import DatedBroker
from .test_priority_stop import market


class Lifecycle(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite"
        self.now = NOW
        self.qty = 0
        self.broker = DatedBroker()
        self.open()
        self.addCleanup(lambda: self.r.close())

    def open(self):
        self.day = self.now.date().isoformat()
        self.broker.day = self.day
        self.sdk = FakeSession(self.broker)

        def inventory(mode):
            row = dict(
                Symbol="2330",
                NETQTY0=self.qty,
                NETQTY9=0,
                QUNIT=1000,
                SALEQTY0=self.qty,
                AORDQTY0=self.qty,
                SALEQTY9=self.qty,
                AORDQTY9=self.qty,
            )
            return Frame([row], row)

        self.sdk.Account.InventorySum = inventory
        self.sdk.Account.OrderReport = lambda: Frame(
            self.broker.order_rows, ["OrderNo", "TradeDate", "StockID", "Qty", "Side"]
        )
        self.r = ExecutionRuntime(
            self.path,
            account_id=ACCOUNT,
            trade_date=self.day,
            session_factory=lambda: replace(
                self.sdk.binding(),
                trade_date=self.day,
                current_day=lambda: self.day,
                cash_inventory_required=True,
            ),
            clock=lambda: self.now,
            strategy_effects=False,
        )
        self.r.start()
        # Drive the same pump synchronously for deterministic interleavings.
        self.r._strategy_stop.set()
        self.r._strategy_wake.set()
        self.r._strategy_worker.join()

    def create(self, **changes):
        spec = dict(
            plan_id="p",
            account_ref=self.r.trade_status()["account_ref"],
            symbol="2330",
            venue="TWSE",
            position_type="cash",
            lot="Odd",
            quantity=600,
            valid_from=self.day,
            entry_limit="90",
            stop_loss="80",
            targets=[dict(limit_price="110", quantity=600)],
        )
        return self.r.trade_change("p", "create", dict(spec, **changes))

    def change(self, action, **extra):
        p = self.r.trade_status("p")
        return self.r.trade_change(
            "p",
            action,
            dict(
                request_id=action + str(p["revision"]),
                expected_revision=p["revision"],
                expected_digest=p["digest"],
                **extra,
            ),
        )

    def publish(self, legal=True):
        self.r.trade_market(
            "p", dict(market(self.now, symbol="2330"), targets={"90": legal, "91": True, "110": True})
        )

    def pump(self):
        if self.r._protection_pending.is_set():
            self.r._coordinate_strategies(priority_stop=True)
            self.r._protection_pending.clear()
        self.r._coordinate_strategies()
        return self.r.trade_status("p")

    def fill(self, oid, size, balance):
        self.qty = balance
        self.sdk.event(
            self.broker.fill(
                oid, size, "deal" + str(len(self.broker.deal_rows)), price=self.broker.orders[oid]["price"]
            )
        )
        self.r.query()

    def test_consent_term_pause_resume_and_claim_identity(self):
        p = self.create()
        self.assertEqual(p["plan"]["valid_until"], "2026-11-04")
        self.publish()
        self.assertFalse(self.pump()["orders"])
        self.change("arm")
        self.assertEqual(self.pump()["entry_reserved"], 600)
        self.change("pause")
        self.pump()
        self.assertEqual(self.broker.cancels, ["O0001"])
        self.change("resume")
        result = self.pump()
        self.assertEqual(len(result["orders"]), 2)
        self.assertEqual(result["requests"][-1]["action"], "resume")
        self.assertTrue(self.r.verify())

    def test_external_flat_rebuy_and_late_fill(self):
        self.create()
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 200, 200)
        p = self.pump()
        self.assertEqual(p["orders"][-1]["price"], "110")
        self.qty = 0
        self.r.query()
        self.sdk.cancel_fill = 0
        self.pump()
        self.assertEqual(set(self.broker.cancels), {"O0001", "O0002"})
        self.qty = 200
        self.r.query()
        self.assertEqual(self.pump()["managed_quantity"], 0)
        self.assertEqual(self.r.trade_status()["positions"][0]["state"], "WAITING_PLAN")
        self.assertEqual(self.r.trade_status("p")["entry_filled"], 200)

    def test_preopen_outside_then_next_day_and_restart(self):
        self.now = self.now.replace(hour=0, minute=30)
        self.create(lot="Common", quantity=2000, targets=[])
        self.change("arm")
        self.publish(False)
        self.assertFalse(self.pump()["orders"])
        self.r.close()
        self.now += timedelta(days=1)
        self.open()
        self.publish()
        self.assertEqual(self.pump()["orders"][0]["quantity"], 2000)
        self.assertEqual(len(self.pump()["orders"]), 1)

    def test_held_no_synthetic_entry_and_independent_switch(self):
        self.qty = 600
        self.r.query()
        pos = self.r.trade_status()["positions"][0]
        self.create(position_id=pos["position_id"], entry_limit=None)
        self.change("arm")
        self.publish()
        self.assertEqual(self.pump()["orders"][0]["purpose"], "TP:0")
        self.change("delete")
        self.assertTrue(self.pump()["protection_enabled"])
        self.change("disable-protection")
        self.assertFalse(self.pump()["protection_enabled"])
        self.assertEqual(self.broker.cancels, ["O0001"])
        self.assertEqual(self.r.trade_status("p")["entry_filled"], 0)

    def tick(self, price, odd=True):
        from .test_native_prices import tick

        self.r.native_prices = True
        self.r._trade_watch = True
        base = getattr(self, "volume", 100)
        self.volume = base + 2
        for total in (base, base + 1):
            self.r._native_price(
                tick(symbol="2330", datetime=self.now, close=price, total_volume=total, odd_lot=odd),
                self.r.session.generation,
            )

    def test_exact_entry_precedes_inventory_and_stop_only(self):
        self.create(targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 100, 0)
        self.assertEqual(self.pump()["entry_filled"], 100)
        self.qty = 100
        self.r.query()
        self.tick("89")
        value = self.pump()
        self.assertEqual(value["managed_quantity"], 100)
        self.assertTrue(value["stop_monitoring_ready"])
        self.assertTrue(value["protection_ready"])
        self.assertFalse(self.broker.cancels)

    def test_flat_cancel_racing_nonzero_deal_is_protected_once(self):
        self.create()
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 200, 200)
        self.pump()
        self.qty = 0
        self.r.query()
        original = self.sdk.cancel_order

        def race(oid):
            self.sdk.cancel_fill = 100 if oid == "O0001" else 0
            return original(oid)

        self.sdk.Order.cancel_order = race
        self.pump()
        self.qty = 100
        self.r.query()
        self.r.query()
        value = self.pump()
        self.assertEqual((value["entry_filled"], value["managed_quantity"]), (300, 100))
        self.assertEqual(
            [(o["purpose"], o["quantity"]) for o in value["orders"]],
            [("ENTRY", 600), ("TP:0", 200), ("TP:0", 100)],
        )
        self.assertTrue(self.r.verify())

    def test_stop_waits_for_tp_terminal_and_never_reenters(self):
        self.create()
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 200, 200)
        self.pump()
        self.sdk.cancel_ack_only = True
        self.tick("79")
        self.assertTrue(self.pump()["stop_triggered"])
        self.assertEqual(set(self.broker.cancels), {"O0001", "O0002"})
        self.assertEqual(len(self.broker.attempts), 2)
        for oid in ("O0001", "O0002"):
            self.broker.order_rows.append(self.broker.row(oid, "D", "100005"))
        self.r.query()
        self.r._protection_pending.clear()
        last = self.pump()["orders"][-1]
        self.assertEqual((last["purpose"], last["price"], last["quantity"]), ("STOP", "70", 200))

    def test_revision_waits_for_cancel_terminal_then_uses_residual(self):
        self.create(targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 200, 200)
        self.sdk.cancel_ack_only = True
        spec = self.r.trade_status("p")["plan"]
        self.change("revise", plan=dict(spec, entry_limit="91", quantity=500), reason="resize")
        self.publish()
        self.pump()
        self.assertEqual(self.broker.cancels, ["O0001"])
        self.assertEqual(len(self.pump()["orders"]), 1)
        self.broker.order_rows.append(self.broker.row("O0001", "D", "100005"))
        self.r.query()
        last = self.pump()["orders"][-1]
        self.assertEqual((last["quantity"], last["price"]), (300, "91"))

    def test_paused_revision_and_expiry(self):
        self.create(targets=[])
        self.change("arm")
        self.change("pause")
        spec = self.r.trade_status("p")["plan"]
        self.change(
            "revise", plan=dict(spec, entry_limit="91", quantity=100, valid_until=self.day), reason="shorter"
        )
        self.publish()
        self.assertFalse(self.pump()["orders"])
        self.change("resume")
        self.assertEqual(self.pump()["orders"][0]["price"], "91")
        self.r.close()
        self.now += timedelta(days=1)
        self.open()
        self.publish()
        self.assertEqual(len(self.pump()["orders"]), 1)
        with self.assertRaisesRegex(ValueError, "ENTRY_ENDED"):
            self.change("pause")
            self.change("resume")

    def test_definite_rejection_releases_only_for_new_opportunity(self):
        self.create()
        self.change("arm")
        self.publish()
        self.sdk.submit_mode = "reject"
        self.pump()
        self.assertEqual(self.pump()["entry_reserved"], 0)
        self.assertEqual(len(self.broker.attempts), 1)
        self.sdk.submit_mode = "accept"
        self.change("revise", plan=dict(self.r.trade_status("p")["plan"], entry_limit="91"), reason="correct")
        self.publish()
        self.assertEqual(self.pump()["orders"][-1]["price"], "91")

    def test_unknown_survives_restart_and_revision(self):
        self.create()
        self.change("arm")
        self.publish()
        self.sdk.submit_mode = "error_after"
        self.pump()
        self.r.close()
        self.open()
        self.change("revise", plan=dict(self.r.trade_status("p")["plan"], entry_limit="91"), reason="price")
        self.publish()
        self.assertEqual(self.pump()["entry_reserved"], 600)
        self.assertEqual(len(self.broker.attempts), 1)

    def test_credit_subtotal_short_entry_tp_and_upper_limit_cover(self):
        from .test_inventory_snapshot import BoundQuery

        owner = BoundQuery()

        def summary(obj, mode):
            row = dict(
                Symbol="2330",
                NETQTY0=0,
                NETQTY9=0,
                NETQTY4=self.qty,
                QUNIT=1000,
                SALEQTY4=self.qty,
                AORDQTY4=self.qty,
                SALEQTY0=0,
                AORDQTY0=0,
            )
            obj._p = [{"Code": "MS0000", "Detail": [row]}]
            return Frame([row], row)

        def subtotal(obj, mode):
            item = dict(STOCK="2330", OTYPE="4", QUNIT="1000", RQTY=str(self.qty), PRICE="90")
            obj._px = [{"Code": "MS0000", "Detail1": [item], "Detail2": [], "Detail3": []}]
            return Frame([item], item)

        self.sdk.Account.InventorySum = summary.__get__(owner)
        self.sdk.Account.Inventory = subtotal.__get__(owner)
        self.r.query()
        self.create(
            position_type="short_selling",
            lot="Common",
            quantity=1000,
            stop_loss="105",
            targets=[dict(limit_price="80", quantity=1000)],
        )
        self.change("arm")
        self.r.trade_market("p", market(self.now, symbol="2330", targets=("90", "80")))
        self.pump()
        self.fill("O0001", 1, 1000)
        self.pump()
        self.tick("106", False)
        value = self.pump()
        self.assertEqual(
            [(o["action"], o["condition"], o["lot"], o["price"]) for o in value["orders"]],
            [
                (a, "SHORT_SELLING", "Common", price)
                for a, price in (("Sell", "90"), ("Buy", "80"), ("Buy", "120"))
            ],
        )

    def test_shared_loss_preserves_bounds_and_never_allocates_disputed_shares(self):
        self.qty = 1000
        self.r.query()
        pos = self.r.trade_status()["positions"][0]
        self.create(position_id=pos["position_id"], entry_limit=None, quantity=900, targets=[])
        self.change("arm")
        spec = dict(self.r.trade_status("p")["plan"], plan_id="b", quantity=100)
        p = self.r.trade_change("b", "create", spec)
        self.r.trade_change(
            "b", "arm", dict(request_id="arm-b", expected_revision=1, expected_digest=p["digest"])
        )
        self.qty = 970
        self.r.query()
        self.r.query()
        pos = self.r.trade_status()["positions"][0]
        self.assertEqual(pos["allocations"], {"plan/p": 870, "plan/b": 70})
        self.assertEqual(pos["allocation_upper"], {"plan/p": 900, "plan/b": 100})
        self.assertEqual((pos["disputed_quantity"], pos["unmanaged_quantity"]), (30, 0))
        self.publish()
        self.r.trade_market("b", self.r.trade_status("p")["market_evidence"])
        self.tick("89")
        self.assertTrue(self.r.trade_status("b")["stop_monitoring_ready"])
        self.tick("79")
        self.pump()
        self.assertEqual(sorted(o["qty"] for o in self.broker.attempts), [70, 870])
        self.assertEqual(self.r.trade_status()["positions"][0]["open_order_reserved_quantity"], 940)
        self.qty = 1000
        self.r.query()
        self.assertEqual(self.r.trade_status()["positions"][0]["unmanaged_quantity"], 30)
        self.qty = 0
        self.r.query()
        self.assertEqual(self.r.trade_status()["positions"][0]["state"], "CLOSED")

    def test_offline_last_verified_and_partial_omission_do_not_end_entry(self):
        self.create(targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 500, 500)
        self.qty = 300
        self.r.query()
        self.sdk.Account.InventorySum = lambda mode: Frame([], ["Symbol", "NETQTY0", "NETQTY9"])
        self.r.query()
        self.pump()
        self.assertFalse(self.broker.cancels)
        self.r.session.disconnected.set()
        result = self.r.trade_status()
        self.assertTrue(result["account_ref"])
        pos = result["positions"][0]
        self.assertEqual(pos["last_verified_quantity"], 300)
        self.assertIsNone(pos["broker_reported_quantity"])
        self.assertIsNone(pos["executable_quantity"])

    def test_explicit_refresh_does_not_subtract_the_same_sale_twice(self):
        self.create(quantity=100, targets=[dict(limit_price="110", quantity=100)])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 100, 100)
        self.pump()
        self.fill("O0002", 20, 80)
        self.broker.order_rows.append(self.broker.row("O0002", "D", "100005"))
        self.r.query()
        self.r.refresh_inventory()
        self.assertEqual(self.r.trade_status()["positions"][0]["executable_quantity"], 80)

    def test_disabled_lineage_does_not_compete_with_held_consent(self):
        from execution_runtime.application import ExecutionApplication
        from .test_strategy import activate

        def inventory(mode):
            row = dict(Symbol="TEST", NETQTY0=self.qty, NETQTY9=0, SALEQTY9=self.qty, AORDQTY9=self.qty)
            return Frame([row], row)

        self.sdk.Account.InventorySum = inventory
        activate(ExecutionApplication(self.r))
        self.fill("O0001", 100, 100)
        pos = next(x for x in self.r.trade_status()["positions"] if x["symbol"] == "TEST")
        self.create(symbol="TEST", quantity=100, targets=[], position_id=pos["position_id"], entry_limit=None)
        self.change("arm")
        pos = next(x for x in self.r.trade_status()["positions"] if x["symbol"] == "TEST")
        self.assertEqual((pos["managed_quantity"], pos["reconciliation_status"]), (100, "OBSERVED"))
        self.assertEqual(self.r.strategy_status("strategy-1")["entry_filled"], 100)

    def test_partial_rollover_requires_positive_terminal_proof(self):
        self.create(targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 200, 200)
        self.broker.order_rows.append(self.broker.row("O0001", "D", "133000"))
        self.r.query()
        self.r.close()
        self.now += timedelta(days=1)
        self.open()
        self.publish()
        self.assertEqual([o["quantity"] for o in self.pump()["orders"]], [600, 400])
        self.assertTrue(self.r.verify())

    def test_cancel_then_archive_keeps_tp_only_and_original_receipt(self):
        self.create(stop_loss=None, until_cancelled=True)
        self.change("arm")
        self.publish()
        self.assertIsNone(self.pump()["plan"]["valid_until"])
        self.fill("O0001", 120, 120)
        self.pump()
        self.change("cancel")
        self.pump()
        self.change("delete")
        value = self.pump()
        self.assertTrue(value["archived"])
        self.assertFalse(value["stop_monitoring_ready"])
        self.assertEqual(value["tp_working_quantity"], 120)
        self.assertTrue(value["protection_ready"])
        self.assertEqual(self.broker.cancels, ["O0001"])
        self.assertEqual([o["purpose"] for o in value["orders"]], ["ENTRY", "TP:0"])
        self.assertTrue(self.r.verify())

    def test_odd_stop_waits_through_closed_window_and_remains_unfilled(self):
        self.create(quantity=100, targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 100, 100)
        self.tick("75")
        self.now = self.now.replace(hour=7)  # 15:00 Taipei, all order windows closed
        self.assertTrue(self.pump()["stop_triggered"])
        self.assertEqual(len(self.broker.attempts), 1)
        self.r.close()
        self.now += timedelta(days=1, hours=-5)
        self.open()
        self.publish()
        self.pump()
        value = self.pump()
        self.assertEqual(len(self.broker.attempts), 2)
        child = value["orders"][-1]
        self.assertEqual((child["purpose"], child["price"], child["lot"]), ("STOP", "70", "Odd"))
        self.assertEqual((child["filled_shares"], value["managed_quantity"]), (0, 100))
        self.assertNotEqual(child["state"], "FILLED")
        self.assertTrue(self.r.verify())

    def test_unknown_cancel_on_reprice_does_not_replace_order(self):
        self.create(targets=[])
        self.change("arm")
        self.publish()
        old = self.pump()["orders"][0]

        def timeout(oid):
            self.broker.cancels.append(oid)
            raise TimeoutError("cancel response lost")

        self.sdk.Order.cancel_order = timeout
        self.change("revise", plan=dict(self.r.trade_status("p")["plan"], entry_limit="91"), reason="reprice")
        self.publish()
        self.pump()
        value = self.pump()
        self.assertEqual(self.broker.cancels, ["O0001"])
        self.assertEqual([o["execution_id"] for o in value["orders"]], [old["execution_id"]])
        self.assertEqual(value["entry_reserved"], 600)
        self.assertEqual(len(self.broker.attempts), 1)

    def test_no_rules_does_not_claim_protection(self):
        self.create(targets=[], stop_loss=None)
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 100, 100)
        pos = self.r.trade_status()["positions"][0]
        self.assertEqual(pos["managed_quantity"], 100)
        self.assertFalse(pos["protection_enabled"])

    def test_adjacent_second_rechecks_at_source_time_preserving_stop_before_rebound(self):
        from .test_native_prices import tick

        self.create(targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 100, 100)
        self.tick("90")
        self.now = self.now.replace(microsecond=760402)
        original = self.now
        for volume, price in ((102, "79"), (103, "95")):
            self.r._native_price(
                tick(symbol="2330", datetime="20261029100001", total_volume=volume, close=price),
                self.r.session.generation,
            )
        self.assertFalse(self.r.trade_status("p")["stop_triggered"])
        self.assertAlmostEqual(self.r._next_protection_wake(), 0.239598)
        self.now += timedelta(microseconds=239598)
        self.r._release_due_ticks()
        trigger = self.r.trade_status("p")["trigger"]
        self.assertEqual((trigger["price"], trigger["received_at"]), ("79", original.isoformat()))
        self.assertEqual(self.pump()["orders"][-1]["price"], "70")
