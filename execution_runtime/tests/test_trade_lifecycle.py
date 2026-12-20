"""Isolated production Journal/reducer/sender. No broker login."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import pytest

from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import ACCOUNT, NOW, Frame, FakeSession
from .test_exit_plan import DatedBroker
from .test_priority_stop import market


class Lifecycle(unittest.TestCase):
    symbol = "2330"
    pid = "p"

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
        if getattr(self, "native", False):
            self.subscriptions = []
            self.sdk.Quote = NS(
                set_cb_all=lambda cb: setattr(self, "quote_callback", cb),
                subscribe_all=lambda symbol, odd_lot: self.subscriptions.append((symbol, odd_lot)),
            )

        def inventory(mode):
            if self.qty is None:
                return None
            row = dict(
                Symbol=self.symbol,
                NETQTY0=self.qty,
                NETQTY9=0,
                QUNIT=1000,
                SALEQTY0=self.qty,
                AORDQTY0=self.qty,
                SALEQTY9=self.qty,
                AORDQTY9=self.qty,
            )
            if getattr(self, "cost", None) is not None:
                row["AVG_PRICE0"] = self.cost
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
            native_prices=getattr(self, "native", False),
        )
        self.r.start()
        # Drive the same pump synchronously for deterministic interleavings.
        self.r._strategy_stop.set()
        self.r._strategy_wake.set()
        self.r._strategy_worker.join()

    def test_repeated_observation_survives_restart_without_authorizing_sales(self):
        def cash():
            return next(p for p in self.r.trade_status()["positions"]
                        if p["symbol"] == self.symbol and p["position_type"] == "cash")

        self.qty = 2000
        self.r.refresh_inventory()
        first = cash()["last_verified_at"]
        self.now += timedelta(hours=4)
        self.r.refresh_inventory()
        close = cash()["last_verified_at"]
        self.assertNotEqual(first, close)
        self.r.close()
        self.now += timedelta(days=1)
        self.qty = None
        self.open()
        self.r.refresh_inventory()
        cached = cash()
        self.assertEqual((cached["last_verified_quantity"], cached["last_verified_at"]), (2000, close))
        self.assertIsNone(cached["broker_reported_quantity"])
        self.assertIsNone(cached["executable_quantity"])
        self.assertIsNone(cached["managed_quantity"])

    def test_last_verified_cost_is_display_only_and_bound_to_one_confirmation(self):
        def position():
            return next(p for p in self.r.trade_status()["positions"]
                        if p["symbol"] == self.symbol and p["position_type"] == "cash")

        self.qty, self.cost = 2000, "21.25"
        self.r.refresh_inventory()
        first = position()
        self.assertRegex(first["cost_activity_id"], "^[0-9a-f]{64}$")
        self.assertEqual(first["last_verified_average_cost"], self.cost)
        self.now += timedelta(minutes=7)
        self.cost = "21.50"
        self.r.refresh_inventory()
        repeat = position()
        self.assertEqual(first["cost_activity_id"], repeat["cost_activity_id"])
        self.assertNotEqual(first["last_verified_snapshot_id"], repeat["last_verified_snapshot_id"])
        self.assertNotEqual(first["last_verified_at"], repeat["last_verified_at"])
        self.r.close()
        self.qty, self.cost = None, None
        self.now += timedelta(days=1)
        self.open()
        self.r.refresh_inventory()
        cached = position()
        self.assertEqual(cached["cost_activity_id"], repeat["cost_activity_id"])
        self.assertEqual(cached["last_verified_source"], "broker_observation")
        self.assertEqual(cached["last_verified_average_cost"], "21.50")
        self.assertEqual(cached["last_verified_cost_basis"], "AVG_PRICE0")
        self.assertEqual(cached["last_verified_cost_at"], repeat["last_verified_at"])
        self.assertEqual(cached["last_verified_snapshot_id"], repeat["last_verified_snapshot_id"])
        for field in ("broker_reported_quantity", "average_cost", "cost_basis", "executable_quantity"):
            self.assertIsNone(cached[field])
        # Missing cost on a new confirmed balance, even an equal one, invalidates the old cost.
        self.qty = 2000
        self.r.refresh_inventory()
        self.assertIsNone(position()["last_verified_average_cost"])
        self.cost = "23.15"
        self.r.refresh_inventory()
        self.assertEqual(position()["last_verified_average_cost"], self.cost)
        self.qty = 0
        self.r.refresh_inventory()
        self.assertIsNone(position()["last_verified_cost_at"])
        self.assertIsNone(position()["cost_activity_id"])
        self.qty, self.cost = 2000, None
        self.r.refresh_inventory()
        self.assertIsNone(position()["last_verified_average_cost"])
        self.assertIsNone(position()["last_verified_cost_basis"])
        self.assertNotEqual(first["cost_activity_id"], position()["cost_activity_id"])

    def test_display_fill_cost_only_after_exact_opening(self):
        self.r.query()
        self.create()
        self.change("arm")
        self.publish()
        self.pump()
        self.now += timedelta(seconds=3)
        self.qty = 600
        self.broker.fill("O0001", 600, price="89", stamp="100001")
        self.broker.deal_rows[-1]["MarketNo"] = "mktA"
        self.r.query()

        def cash():
            return next(p for p in self.r.trade_status()["positions"]
                        if p["symbol"] == self.symbol and p["position_type"] == "cash")

        first = cash()
        self.assertIsNone(first["last_verified_average_cost"])
        self.assertEqual(first["display_fill_cost"]["average_cost"], "89")
        self.assertEqual(first["display_fill_cost"]["fill_count"], 1)
        with patch("execution_runtime.display_cost._project", side_effect=RuntimeError):
            self.assertIsNone(cash()["display_fill_cost"])
        self.qty = 599
        self.r.refresh_inventory()
        self.assertIsNone(cash()["display_fill_cost"])
        self.assertNotEqual(first["cost_activity_id"], cash()["cost_activity_id"])
        self.qty = 600
        self.r.refresh_inventory()
        self.assertIsNone(cash()["display_fill_cost"])
        self.assertNotEqual(first["cost_activity_id"], cash()["cost_activity_id"])

    def create(self, **changes):
        spec = dict(
            plan_id=self.pid,
            account_ref=self.r.trade_status()["account_ref"],
            symbol=self.symbol,
            venue="TWSE",
            position_type="cash",
            lot="Odd",
            quantity=600,
            valid_from=self.day,
            entry_limit="90",
            stop_loss="80",
            targets=[dict(limit_price="110", quantity=600)],
        )
        return self.r.trade_change(self.pid, "create", dict(spec, **changes))

    def change(self, action, **extra):
        p = self.r.trade_status(self.pid)
        return self.r.trade_change(
            self.pid,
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
        return self.r.trade_status(self.pid)

    def fill(self, oid, size, balance):
        self.qty = balance
        self.sdk.event(
            self.broker.fill(
                oid, size, "deal" + str(len(self.broker.deal_rows)), price=self.broker.orders[oid]["price"]
            )
        )
        self.r.query()

    def test_draft_only_replay_and_arm_race(self):
        from unittest.mock import patch

        p = self.create()
        request = dict(request_id="edit", expected_revision=1, expected_digest=p["digest"],
                       plan=dict(p["plan"], entry_limit="89"), reason="draft")
        with patch.object(self.r, "_wake_strategies") as wake:
            with self.assertRaisesRegex(ValueError, "STALE_TRADE_REVISION"):
                self.r.trade_change("p", "revise-draft", dict(request, expected_digest="0" * 64))
            updated = self.r.trade_change("p", "revise-draft", request)
            self.assertEqual((updated["state"], updated["revision"], updated["orders"]), ("DRAFT", 2, []))
            self.assertEqual(updated["requests"][0]["action"], "revise")
            self.assertEqual(self.r.trade_change("p", "revise-draft", request)["revision"], 2)
            with self.assertRaisesRegex(ValueError, "STALE_TRADE_REVISION"):
                self.r.trade_change("p", "revise-draft", dict(request, request_id="stale"))
            with self.assertRaisesRegex(ValueError, "STALE_TRADE_REVISION"):
                self.r.trade_change("p", "arm", {k: v for k, v in dict(request, request_id="old-arm").items()
                                                if k not in ("reason", "plan")})
            wake.assert_not_called()
        for action in ("arm", "pause", "cancel", "delete"):
            current = self.change(action)
            # Even guessing the winning revision and digest cannot bypass the state gate.
            with self.assertRaisesRegex(ValueError, "UNAUTHORIZED_DRAFT_REQUIRED"):
                self.r.trade_change("p", "revise-draft", dict(request, request_id="race",
                    expected_revision=current["revision"], expected_digest=current["digest"]))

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

    def tick(self, price, odd=False):
        from .test_native_prices import tick

        self.r.native_prices = True
        base = getattr(self, "volume", 100)
        self.volume = base + 2
        for total in (base, base + 1):
            self.r._native_price(
                tick(symbol=self.symbol, datetime=self.now, close=price, total_volume=total, odd_lot=odd),
                self.r.session.generation,
            )

    def test_2345_common_breach_sells_only_odd_shares(self):
        from .test_native_prices import tick

        self.r.close()
        self.symbol, self.pid = "2345", "2345-left-20261210-1216"
        self.now = NOW.replace(month=12, day=10)
        self.open()
        self.create(quantity=23, entry_limit="1720", stop_loss="1655",
                    targets=[dict(limit_price="1870", quantity=11), dict(limit_price="1980", quantity=12)])
        armed = self.change("arm")

        def publish():
            self.r.trade_market(self.pid, market(self.now, symbol=self.symbol, market_order_allowed=False,
                limits={"lower": "1520", "upper": "1850"},
                targets={"1720": True, "1870": False, "1980": False}))

        publish()
        self.pump()
        self.fill("O0001", 23, 23)
        self.native = True
        self.fresh_day(hour=1, minute=3)
        publish()
        self.r._watch_strategy_prices()
        self.assertEqual(self.subscriptions[0], ("2345", False))
        self.now = self.now.replace(hour=1, minute=3, second=57, microsecond=0)
        observed = self.now
        self.now += timedelta(microseconds=4808708)

        def feed(total, price="1595", **kw):
            data = dict(symbol=self.symbol, datetime=(observed + timedelta(hours=8)).strftime("%Y%m%d%H%M%S"),
                        close=price, total_volume=total,
                        odd_lot=False, delay_time=4.984)
            self.quote_callback(tick(**(data | kw)))

        # Synthetic baseline only. The mixed stream cannot distinguish an
        # initial depth snapshot from a new print using close/volume alone.
        with patch.object(self.r, "_transaction", wraps=self.r._transaction) as writes:
            feed(9440)
            feed(9440)
            feed(9441, simtrade=1)
            feed(9441, suspend=1)
            feed(9441, volume=0)
            feed(9441, delay_time=-1)
            feed(9441, datetime=observed - timedelta(seconds=1))
            feed(9441, datetime=observed - timedelta(days=1))
            for volume in (1, 2):
                feed(volume, symbol="2330")
            writes.assert_not_called()
        waiting = self.r.trade_status(self.pid)
        self.assertFalse(waiting["stop_triggered"])
        self.assertFalse(waiting["stop_monitoring_ready"])
        feed(9441)
        self.assertNotIn((self.symbol, True), self.r._prices)
        breach = self.r.trade_status(self.pid)["trigger"]
        self.assertEqual((breach["quote_lot"], breach["execution_lot"]), ("Common", "Odd"))
        self.assertEqual((breach["total_volume"], breach["age_seconds"]), (9441, 4.808708))
        feed(9442, "1700")
        for sec, price, volume in ((17, "1585", 9443), (59, "1590", 9444)):
            observed = observed.replace(minute=4, second=sec)
            self.now = observed + timedelta(seconds=1)
            feed(volume, price, delay_time=1)
        result = self.pump()
        self.assertTrue(result["stop_triggered"])
        self.assertEqual(result["trigger"]["price"], "1595")
        self.assertEqual((result["revision"], result["digest"]), (armed["revision"], armed["digest"]))
        expected = dict(action="Sell", symbol="2345", qty=23, price=1520, time_in_force="ROD",
                        order_cond="CASH", odd_lot="Odd", name="omiexecution")
        self.assertEqual(self.broker.attempts, [expected])
        self.assertEqual(result["trigger"], breach)
        self.r.close()
        self.open()
        self.r.query()
        self.pump()
        self.assertEqual(self.broker.attempts, [expected])
        self.assertTrue(self.r.verify())

    def test_odd_only_never_triggers_and_existing_external_sale_keeps_capacity(self):
        self.create(quantity=23, targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 23, 23)
        self.tick("79", odd=True)
        self.r._evaluate_latest_prices()
        view = self.pump()
        self.assertFalse(view["stop_monitoring_ready"])
        self.assertFalse(view["stop_triggered"])
        self.assertEqual(len(self.broker.attempts), 1)
        self.broker.add(dict(symbol=self.symbol, action="Sell", qty=23, price=95, odd_lot="Odd",
                             order_cond="CASH", time_in_force="ROD"), channel="WEB")
        self.r.query()
        self.tick("79")
        self.assertTrue(self.pump()["stop_triggered"])
        self.assertEqual(len(self.broker.attempts), 1)
        self.assertEqual(self.broker.cancels, [])

    def test_manual_exit_explains_managed_shares_without_releasing_them(self):
        from .fake_sdk import command

        self.create(quantity=23, targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 23, 23)
        for lot, qty, unit, reason in (
            ("Common", 23000, 1000, "REQUEST_EXCEEDS_POSITION"),
            ("Odd", 23, 1, "POSITION_ALLOCATION_RESTRICTS_MANUAL_EXIT"),
        ):
            c = command(symbol=self.symbol, action="Sell", quantity=qty, lot=lot, shares_per_unit=unit,
                        intent_id="sell-" + lot, request_id="request-" + lot)
            self.assertEqual(self.r._submit_engine(c)["submit_stage"], "NOT_SENT")
            order = self.r.desk_order("TW", c.execution_id)["execution"]
            self.assertEqual(order["submit_error"], "CASH_EXIT_CAPACITY_CHANGED_NOT_SENT")
            block = order["submit_capacity_block"]
            self.assertEqual((block["reason"], block["requested_shares"]), (reason, qty))
            self.assertEqual((block["unmanaged_shares"], block["allocations"]), (0, {"plan/p": 23}))
        self.assertEqual(self.r.trade_status("p")["managed_quantity"], 23)
        self.assertEqual(len(self.broker.attempts), 1)
        self.assertTrue(self.r.verify())

    def test_common_cached_stop_and_inventory_loss_before_create_order(self):
        self.create(quantity=23, targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 23, 23)
        self.change("disable-protection")
        self.tick("79")
        self.change("enable-protection")
        self.r._evaluate_latest_prices()
        self.assertTrue(self.r.trade_status("p")["stop_triggered"])
        # Last snapshot still permits the claim. The actual pre-send refresh
        # sees zero and must not call create_order or erase the durable trigger.
        self.qty = 0
        result = self.pump()
        self.assertEqual(result["orders"][-1]["submit_stage"], "NOT_SENT")
        self.assertEqual(len(self.broker.attempts), 1)
        self.assertTrue(self.r.verify())

    def test_common_filter_tracks_committed_revision_and_partial_fill(self):
        self.create(targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        with patch.object(self.r, "_transaction", wraps=self.r._transaction) as writes:
            self.tick("79")
            writes.assert_not_called()
        self.now += timedelta(seconds=6)  # the pre-fill sample is stale at reconciliation
        self.fill("O0001", 23, 23)
        plan = self.r.trade_status("p")["plan"]
        self.change("revise", plan=dict(plan, stop_loss="85"), reason="new stop")
        self.publish()
        with patch.object(self.r, "_transaction", wraps=self.r._transaction) as writes:
            self.tick("86")
            writes.assert_not_called()
        self.tick("85")
        self.assertEqual(self.r.trade_status("p")["trigger"]["stop_loss"], "85")

    def test_subscription_prioritizes_exposure_and_drops_empty_cancelled_plan(self):
        self.r.close()
        self.native = True
        self.open()
        self.create(targets=[])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 23, 23)
        self.pid, self.symbol = "empty", "2345"
        self.create(targets=[])
        self.change("arm")
        self.r._watch_strategy_prices()
        self.assertEqual(self.subscriptions[0], ("2330", False))
        self.assertIn(("2345", False), self.subscriptions)
        self.change("cancel")
        self.r._watch_strategy_prices()
        self.assertNotIn(("2345", False), self.r.session._price_priorities)
        self.assertIn(("2330", False), self.r.session._price_priorities)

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

    def test_reconnect_stop_evidence_and_accepted_breach_survives_db_wait(self):
        from .test_native_prices import tick

        self.symbol = "2345"
        self.create(quantity=23, targets=[])
        self.change("arm")
        self.r.trade_market("p", market(self.now, ("90",), symbol=self.symbol))
        self.pump()
        self.fill("O0001", 23, 23)
        inventory = self.sdk.Account.InventorySum

        def unsellable(mode):
            original = inventory(mode)
            row = {**original.rows[0], "SALEQTY9": 0, "AORDQTY9": 0}
            return Frame([row], row)

        self.sdk.Account.InventorySum = unsellable
        self.r.query()
        self.r.native_prices = True
        generation = self.r.session.generation

        def feed(sequence, *, price="89", odd=False, observed=None, **flags):
            self.r._native_price(tick(symbol=self.symbol, odd_lot=odd, total_volume=sequence,
                                      datetime=observed or self.now, close=price, **flags), generation)

        def event(kind):
            self.r.session._tw_quote_status_event(NS(event_code=kind), generation)

        feed(100)
        feed(101)
        ready = self.r.trade_status("p")
        self.assertTrue(ready["stop_monitoring_ready"])
        self.assertEqual(ready["stop_monitoring_evidence"]["quote_lot"], "Common")
        self.assertEqual(ready["stop_monitoring_evidence"]["execution_lot"], "Odd")
        self.assertEqual(ready["stop_monitoring_evidence"]["exit_capacity"]["lot_limit_shares"], 0)
        self.assertIn("EXIT_CAPACITY_UNAVAILABLE", ready["reasons"])
        feed(102, simtrade=1, suspend=1)
        self.assertTrue(self.r._market_with_flags(ready["market_evidence"], self.symbol)["source"]
                        ["native_session_flags"]["suspend"])
        event("DISCONNECTED")
        event("RECONNECTED")
        self.now += timedelta(seconds=1)
        feed(103, observed=self.now - timedelta(seconds=1), simtrade=1, suspend=1)
        self.assertEqual(self.r._market_with_flags(ready["market_evidence"], self.symbol)["source"]
                         ["native_session_flags"], "UNAVAILABLE_USE_LIMIT")
        for volume in (200, 201):
            feed(volume, odd=True)
        self.assertFalse(self.r.trade_status("p")["stop_monitoring_ready"])
        self.now += timedelta(seconds=1)
        feed(104, simtrade=1, suspend=1)
        self.assertIn("INSTRUMENT_SUSPENDED", self.r._market_with_flags(ready["market_evidence"], self.symbol)["reasons"])
        feed(105)
        self.assertTrue(self.r.trade_status("p")["stop_monitoring_ready"])
        retained = self.r._prices.pop((self.symbol, False))
        evidence = self.r.trade_status("p")["stop_monitoring_evidence"]
        self.assertIsNotNone(evidence["last_qualified_trade"])
        self.assertFalse(evidence["qualified_within_5s"])
        self.r._prices[(self.symbol, False)] = retained

        self.now += timedelta(seconds=1)
        with patch.object(self.r, "_trade_stop_levels", {}):
            feed(106, price="79")
        self.now += timedelta(seconds=6)
        self.r._evaluate_latest_prices()
        self.assertFalse(self.r.trade_status("p")["stop_triggered"])
        transaction = self.r._transaction

        @contextmanager
        def wait_for_db():
            self.now += timedelta(seconds=6)
            event("DISCONNECTED")
            with transaction() as con:
                yield con

        with patch.object(self.r, "_transaction", side_effect=wait_for_db):
            feed(107, price="79", observed=self.now - timedelta(seconds=6), delay_time=60)
        view = self.r.trade_status("p")
        self.assertTrue(view["stop_triggered"])
        trigger = view["trigger"]
        self.assertFalse(view["stop_monitoring_evidence"]["qualified_within_5s"])
        event("RECONNECTED")
        self.now += timedelta(seconds=1)
        feed(108, price="79")
        self.r._evaluate_latest_prices()
        self.assertEqual(self.r.trade_status("p")["trigger"], trigger)
        with self.r._journal.connection(readonly=True) as con:
            stops = [event for _, event in self.r._trade_records(con) if event["action"] == "stop"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(len(self.broker.attempts), 1)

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

    def test_structural_protection_waits_for_full_tp1_and_survives_restart(self):
        self.create(after_tp1_stop="95", targets=[dict(limit_price="110", quantity=200)])
        self.change("arm")
        self.publish()
        self.pump()
        self.fill("O0001", 600, 600)
        self.pump()
        self.fill("O0002", 100, 500)
        self.assertEqual(self.pump()["effective_stop_loss"], "80")
        self.tick("94")
        self.assertFalse(self.pump()["stop_triggered"])
        self.fill("O0002", 100, 400)
        self.assertEqual(self.pump()["effective_stop_loss"], "95")
        self.r.close()
        self.open()
        self.publish()
        self.assertEqual(self.pump()["effective_stop_loss"], "95")
        self.tick("93")
        self.assertEqual(self.pump()["trigger"]["stop_loss"], "95")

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

    def start_rod(self, **changes):
        self.r.close()
        self.symbol, self.pid = "6239", "6239-left-20261209-1218"
        self.now = NOW.replace(year=2026, month=12, day=9, hour=3, minute=30)
        self.broker = DatedBroker()
        add = self.broker.add
        self.broker.add = lambda args: add(args, order_id="V03J8" if not self.broker.orders else None)
        self.open()
        spec = dict(quantity=350, targets=[], entry_limit="196", valid_until="2026-12-17")
        draft = self.create(**(spec | changes))
        self.change("revise", plan=dict(draft["plan"], valid_until=changes.get("valid_until", "2026-12-18")),
                    reason="term")
        self.change("arm")
        self.rod_market()
        self.pump()
        if self.broker.order_rows:
            self.broker.order_rows[0]["ReportTime"] = "113000"
        self.r.query()

    def rod_market(self, legal=True):
        self.r.trade_market(self.pid, dict(market(self.now, symbol=self.symbol),
                                             limits={"lower": "180", "upper": "220"},
                                             targets={"196": legal, "210": True}))

    def fresh_day(self, hour=1, minute=19):
        self.r.close()
        self.now = self.now.replace(hour=hour, minute=minute) + timedelta(days=1)
        self.broker = DatedBroker()
        self.open()
        batch = self.r.session.query()
        self.assertEqual([(s.status, s.row_count) for s in batch.sources], [("AVAILABLE", 0)] * 3)
        self.assertFalse(batch.fill_history_complete)
        self.r.query()

    def test_rod_v03j8_new_session_no_terminal_and_restart(self):
        self.start_rod()
        plan = self.r.trade_status(self.pid)
        self.assertEqual((plan["revision"], plan["state"]), (3, "ARMED"))
        self.assertEqual(plan["orders"][0]["state"], "ACCEPTED")
        self.fresh_day()
        from unittest.mock import patch
        from execution_runtime.contracts import Command
        from execution_runtime.protection import rod_expired
        from .fake_us_sdk import us_command

        self.assertFalse(rod_expired(us_command(), self.day))
        with patch.object(Command, "time_in_force", "UNKNOWN"):
            self.assertEqual(self.r.trade_status(self.pid)["entry_reserved"], 350)
        self.rod_market(False)
        waiting = self.pump()
        self.assertEqual((waiting["entry_reserved"], waiting["entry_remaining"]), (0, 350))
        self.assertEqual(waiting["entry_state"], "WAITING_VALID_PRICE")
        self.assertFalse(waiting["has_outstanding_orders"])
        with self.r._journal.connection(readonly=True) as con:
            before = con.execute("SELECT max(seq) FROM journal").fetchone()[0]
            self.r.session.disconnected.set()
            offline = self.r.trade_status(self.pid)
            self.assertTrue(offline["orders"][0]["rod_expired"])
            self.assertEqual((offline["entry_reserved"], offline["entry_remaining"]), (0, 350))
            self.assertEqual(con.execute("SELECT max(seq) FROM journal").fetchone()[0], before)
            self.r.session.disconnected.clear()
        self.rod_market()
        self.assertEqual(self.r.trade_status(self.pid)["entry_state"], "WAITING_ENTRY")
        self.pump()
        self.r.close()
        self.open()
        self.r.query()
        self.rod_market()
        result = self.pump()
        old, today = result["orders"]
        self.assertEqual((old["broker_order_id"], old["state"]), ("V03J8", "ACCEPTED"))
        self.assertTrue(old["reconcile_required"] and old["rod_expired"])
        self.assertFalse(old["prior_day_terminal_proven"] or old["terminal_proven"])
        self.assertEqual(old["rod_as_of"], "2026-12-10")
        self.assertNotIn("ORDER_RECONCILIATION_REQUIRED", result["reasons"])
        self.assertEqual((today["quantity"], today["price"], today["lot"]), (350, "196", "Odd"))
        self.assertEqual([a["time_in_force"] for a in self.broker.attempts], ["ROD"])
        for k in ("plan", "revision", "digest", "requests", "state"):
            self.assertEqual(result[k], plan[k])
        self.assertTrue(self.r.verify())

    def test_rod_partial_and_tp_keep_fills_across_empty_cache(self):
        self.start_rod(targets=[dict(limit_price="210", quantity=350)])
        self.fill("V03J8", 100, 100)
        tp = self.pump()["tp_orders"][0]
        self.fill(tp["broker_order_id"], 30, 70)
        self.fresh_day()
        self.rod_market()
        p = self.pump()
        self.assertEqual(p["entry_filled"], 100)
        self.assertEqual([o["quantity"] for o in p["tp_orders"]], [100, 70])
        self.assertEqual([o["purpose"] for o in p["orders"]], ["ENTRY", "TP:0", "TP:0"])

    def test_rod_partial_renews_only_250(self):
        self.start_rod()
        self.fill("V03J8", 100, 100)
        self.fresh_day()
        self.rod_market()
        self.assertEqual([o["quantity"] for o in self.pump()["orders"]], [350, 250])
        self.assertEqual(self.pump()["entry_filled"], 100)

    def test_rod_late_dated_market_fill_cancels_excess_before_replacement(self):
        self.start_rod()
        yesterday = self.broker
        self.fresh_day()
        add = self.broker.add
        self.broker.add = lambda args: add(args, order_id="V03J8" if not self.broker.orders else None)
        self.rod_market()
        self.assertEqual(self.pump()["entry_reserved"], 350)
        self.sdk.cancel_ack_only = True
        yesterday.fill("V03J8", 100, price="196")
        deal = dict(yesterday.deal_rows[0], MarketNo="late-100")
        # The dated report includes yesterday. The SDK trade cache contains
        # only today's order, with the very same broker number.
        self.sdk.Order.ExecReport = lambda: Frame([deal, deal], deal)
        self.qty = 100
        self.r.query()
        p = self.pump()
        self.assertEqual(self.broker.cancels, ["V03J8"])
        self.assertEqual(len(self.broker.attempts), 1)
        self.assertEqual([(o["trade_date"], o["broker_order_id"], o["cancel_stage"]) for o in p["orders"]],
                         [("2026-12-09", "V03J8", None), ("2026-12-10", "V03J8", "ACK_ONLY")])
        self.assertEqual(p["orders"][0]["fills"][0]["fill_id"], "market:late-100")
        self.assertEqual(p["orders"][1]["filled_shares"], 0)
        self.broker.order_rows.append(self.broker.row("V03J8", "D", "100005"))
        self.r.query()
        self.pump()
        self.r.query()
        self.assertEqual(self.pump()["entry_filled"], 100)
        self.assertEqual([a["qty"] for a in self.broker.attempts], [350, 250])
        self.assertTrue(self.r.verify())

    def test_rod_applied_echo_waits_for_matching_market_fill(self):
        self.start_rod()
        yesterday = self.broker
        self.r.session._binding = replace(self.r.session._binding, native_session=True)
        self.sdk.event(yesterday.fill("V03J8", 100, price="196"))
        self.fresh_day()
        self.rod_market()
        p = self.pump()
        self.assertFalse(self.broker.attempts)
        self.assertIn("ROD_FILL_ECHO_UNRESOLVED", p["reasons"])
        self.assertEqual(p["entry_state"], "RECONCILING")
        self.broker.deal_rows.append(dict(yesterday.deal_rows[0], MarketNo="covered"))
        self.qty = 100
        self.r.query()
        self.assertEqual(self.pump()["orders"][-1]["quantity"], 250)

    def test_rod_late_deal_before_sender_invalidates_only_unsent_claim(self):
        from .fake_sdk import ACCOUNT
        from execution_runtime.kgi import report_observation

        self.start_rod()
        self.broker.fill("V03J8", 100, price="196")
        deal = report_observation(dict(self.broker.deal_rows[0], MarketNo="late"), ACCOUNT, deal=True)
        self.fresh_day()
        self.rod_market()
        original = self.r.session.submit

        def race(command, **kwargs):
            self.r.session.submit = original
            self.r._ingest(deal)
            return original(command, **kwargs)

        self.r.session.submit = race
        self.assertEqual(self.pump()["orders"][-1]["submit_stage"], "NOT_SENT")
        self.assertFalse(self.broker.attempts)
        self.qty = 100
        self.r.query()
        self.assertEqual(self.pump()["entry_filled"], 100)
        self.assertEqual([a["qty"] for a in self.broker.attempts], [250])

    def test_rod_external_flat_does_not_reopen(self):
        self.start_rod()
        self.fill("V03J8", 100, 100)
        self.qty = 0
        self.r.query()
        self.fresh_day()
        self.rod_market()
        self.assertEqual(self.pump()["entry_state"], "BROKER_POSITION_CLOSED")
        self.assertFalse(self.broker.attempts)

    def test_rod_quarantined_deal_is_scoped_and_can_be_repaired(self):
        self.start_rod()
        self.broker.fill("V03J8", 100, price="196")
        row = dict(self.broker.deal_rows.pop(), MarketNo="bad id")
        self.sdk.Order.ExecReport = lambda: Frame([row], row)
        self.r.query()
        self.fresh_day()
        self.rod_market()
        self.assertIn("ROD_DEAL_REPORT_QUARANTINED", self.pump()["reasons"])
        self.assertFalse(self.broker.attempts)
        self.broker.deal_rows.extend([dict(row, MarketNo="fixed"), dict(row, OrderNo="OTHER")])
        self.qty = 100
        self.r.query()
        self.assertEqual(self.pump()["orders"][-1]["quantity"], 250)

    def test_rod_same_day_empty_cache_then_civil_date_advances_before_rebind(self):
        self.start_rod()
        self.r.close()
        self.broker = DatedBroker()
        self.open()
        self.r.query()
        self.rod_market()
        self.assertEqual(self.pump()["entry_reserved"], 350)
        self.assertFalse(self.broker.attempts)
        self.r.session._binding = replace(self.r.session._binding, current_day=lambda: "2026-12-10")
        order = self.pump()["orders"][0]
        self.assertTrue(order["rod_expired"])
        self.assertEqual(order["rod_as_of"], "2026-12-10")
        self.assertFalse(self.broker.attempts)

    def test_rod_pause_cancel_delete_and_expiry_do_not_reopen(self):
        for action in ("pause", "cancel", "delete", "expiry"):
            with self.subTest(action=action):
                self.path = self.path.with_name(action + ".sqlite")
                self.start_rod(**({"valid_until": "2026-12-09"} if action == "expiry" else {}))
                if action != "expiry":
                    self.change(action)
                self.fresh_day()
                self.rod_market()
                self.assertEqual(self.pump()["entry_reserved"], 0)
                self.assertFalse(self.broker.attempts)

    def test_rod_not_started_or_filled_does_not_open(self):
        self.start_rod(valid_from="2026-12-10")
        self.assertFalse(self.broker.attempts)
        self.fresh_day()
        self.rod_market()
        self.pump()
        self.fill("O0001", 350, 350)
        self.fresh_day()
        self.rod_market()
        self.assertEqual(self.pump()["entry_state"], "FILLED")
        self.assertFalse(self.broker.attempts)

    def test_rod_stop_carries_only_protection(self):
        self.start_rod(stop_loss="190")
        self.fill("V03J8", 100, 100)
        self.tick("189")
        self.assertTrue(self.r.trade_status(self.pid)["stop_triggered"])
        self.fresh_day()
        self.rod_market()
        self.assertTrue(self.pump()["stop_triggered"])
        self.assertEqual([(a["action"], a["qty"], a["price"]) for a in self.broker.attempts],
                         [("Sell", 100, 180)])

    def test_rod_cumulative_gap_survives_empty_cache_until_dated_deal(self):
        self.start_rod()
        yesterday = self.broker
        yesterday.fill("V03J8", 100, price="196")
        self.sdk.Order.ExecReport = lambda: Frame([], ["OrderNo", "TradeDate", "DealQty", "CNT"])
        self.r.query()  # positive get_trades cumulative, missing exact fill
        self.fresh_day()
        self.rod_market()
        self.assertIn("ROD_CUMULATIVE_EXCEEDS_FILLS", self.pump()["reasons"])
        self.assertFalse(self.broker.attempts)
        self.broker.deal_rows.append(dict(yesterday.deal_rows[0], MarketNo="resolved"))
        self.qty = 100
        self.r.query()
        self.assertEqual(self.pump()["orders"][-1]["quantity"], 250)

    def test_rod_credit_common_renews_in_lots(self):
        self.start_rod(position_type="short_selling", lot="Common", quantity=2000, stop_loss=None)
        self.fresh_day()
        self.rod_market()
        self.pump()
        self.assertEqual([(a["action"], a["order_cond"], a["odd_lot"], a["qty"], a["time_in_force"])
                          for a in self.broker.attempts], [("Sell", "SHORT_SELLING", "Common", 2, "ROD")])

    def test_partial_rollover_with_terminal_proof(self):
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
                tick(symbol="2330", odd_lot=False, datetime="20261029100001", total_volume=volume, close=price),
                self.r.session.generation,
            )
        self.assertFalse(self.r.trade_status("p")["stop_triggered"])
        self.assertAlmostEqual(self.r._next_protection_wake(), 0.239598)
        self.now += timedelta(microseconds=239598)
        self.r._release_due_ticks()
        trigger = self.r.trade_status("p")["trigger"]
        self.assertEqual((trigger["price"], trigger["received_at"]), ("79", original.isoformat()))
        self.assertEqual(self.pump()["orders"][-1]["price"], "70")


@pytest.mark.parametrize("seconds", [5.027, 15, 30, 60, 125])
@pytest.mark.parametrize("delay", ["source", "sdk", "both"])
@pytest.mark.parametrize("lot,shares,units", [("Common", 2000, 2), ("Odd", 23, 23)])
def test_delayed_tw_stop(lot, shares, units, seconds, delay):
    from .test_native_prices import tick

    d = Lifecycle()
    d.native = True
    d.setUp()
    try:
        d.qty = shares
        d.r.query()
        pos = d.r.trade_status()["positions"][0]
        d.create(position_id=pos["position_id"], entry_limit=None, lot=lot, quantity=shares, targets=[])
        d.change("arm")
        d.publish()
        d.r._watch_strategy_prices()
        source = d.now - timedelta(seconds=seconds if delay != "sdk" else 0)
        sdk = seconds if delay != "source" else 0

        def feed(total, price, **changes):
            d.quote_callback(tick(**(dict(symbol=d.symbol, odd_lot=False, close=price,
                datetime=source, total_volume=total, delay_time=sdk) | changes)))

        feed(100, "79")  # initial mixed-stream snapshot
        feed(100, "79")
        feed(101, "79", volume=0)
        feed(101, "79", trading_session="PRE")
        feed(101, "79", datetime=source.replace(hour=0))
        feed(101, "79", datetime=d.now + timedelta(minutes=2))
        feed(101, "79", simtrade=1)
        feed(101, "79", suspend=1)
        feed(101, "79", datetime=source - timedelta(days=1))
        feed(101, "79", datetime=source - timedelta(seconds=1))
        feed(101, "89")
        assert d.r.price_source_status()["rejections"]["PRICE_OUT_OF_ORDER"] == 1
        before = d.pump()
        assert not before["stop_triggered"] and not d.broker.attempts
        d.now += timedelta(seconds=125)
        idle = d.r.trade_status("p")
        assert idle["stop_monitoring_ready"] and not idle["stop_monitoring_evidence"]["qualified_within_5s"]
        source += timedelta(seconds=125)
        feed(102, "80")
        assert d.r._protection_pending.is_set()
        feed(102, "80")
        feed(103, "89")
        view = d.pump()
        assert view["trigger"]["price"] == "80"
        assert view["trigger"]["total_volume"] == 102
        assert view["trigger"]["age_seconds"] == (seconds if delay != "sdk" else 0)
        assert float(view["trigger"]["delay_time"]) == sdk
        assert before["stop_monitoring_ready"]
        assert not before["stop_monitoring_evidence"]["qualified_within_5s"]
        assert not d.r.price_source_status(d.symbol, False)["native_qualified"]
        d.r.query()
        assert d.r.trade_status("p")["orders"][-1]["state"] == "ACCEPTED"
        d.pump()
        assert d.broker.attempts == [dict(action="Sell", symbol=d.symbol, qty=units,
            price=70, time_in_force="ROD", order_cond="CASH", odd_lot=lot, name="omiexecution")]
        with d.r._journal.connection(readonly=True) as con:
            assert sum(e["action"] == "stop" for _, e in d.r._trade_records(con)) == 1
            assert con.execute("SELECT count(*) FROM journal WHERE kind='PROTECTION_COORDINATION_STARTED'").fetchone()[0] == 1
        assert d.r.verify()
    finally:
        d.doCleanups()
