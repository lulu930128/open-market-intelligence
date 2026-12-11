"""Real Runtime/Journal/adapter with invented broker; no network or live effects."""
from dataclasses import asdict, replace
from datetime import timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import time
import unittest
from threading import Event, Thread
from unittest.mock import patch

from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.strategy import StrategyRules, SourceSnapshot, source_payload
from execution_runtime.protection import order_terms
from execution_runtime.kgi import callback_observation, report_observation, KgiSessionOwner
from execution_runtime.kgi import labels
from .test_carryover_inventory import inventory_session
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession, Frame, PriceType
from .test_strategy import idle


def market(now=NOW, targets=("95.8", "110.5"), **changes):
    day = now.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    def at(h, m=0):
        return f"{day}T{h:02}:{m:02}:00+08:00"
    return {"contract": "omi.protection-market.v1", "symbol": "TEST", "trade_date": day,
        "evaluated_at": (now - timedelta(hours=2)).isoformat(), "valid_until": at(14, 30),
        "source": {"basis": "FABRICATED_OFFICIAL_FIXTURE"},
        "windows": {"Common": [at(8, 30), at(13, 30)], "Continuous": [at(9), at(13, 25)],
            "Odd": [at(9), at(13, 30)], "Odd_AfterMarket": [at(13, 40), at(14, 30)]},
        "market_order_allowed": True, "limits": {"lower": "70", "upper": "120"},
        "targets": {p: True for p in targets}, "reasons": [], **changes}


class PriorityStopTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "journal.sqlite"
        self.sdk = FakeSession()
        self.now = NOW
        self.runtime = ExecutionRuntime(self.path, account_id=ACCOUNT, trade_date=DAY,
            session_factory=self.sdk.binding, clock=lambda: self.now, strategy_effects=False)
        self.runtime.start()
        self.addCleanup(lambda: self.runtime.close())

    def enter(self, *, targets=True):
        rules = StrategyRules("76.6", "110.5" if targets else None, "76.6", enabled=True,
            targets=({"price": "95.8", "fraction": "0.5", "limit_price": "95.8"},
                     {"price": "110.5", "fraction": "0.5", "limit_price": "110.5"}) if targets else ())
        selection = dict(candidate_id="priority", candidate_revision=1, pending_id="priority",
            pending_revision=1, pending_digest="a" * 64)
        result = self.runtime.desk_submit(dict(symbol="TEST", action="Buy", condition="CASH", lot="Common",
            quantity_shares=1000, price="83.1", protection=asdict(rules)), selection)
        self.sid = result["execution"]["strategy_id"]
        self.sdk.event(self.sdk.broker.fill(result["execution"]["broker_order_id"], 1, "entry", price="83.1"))
        idle(self.runtime)
        self.runtime.protection_market(self.sid, market())
        idle(self.runtime)
        return self.runtime.strategy_status(self.sid)

    def stop(self):
        self.stop_ticks()
        idle(self.runtime)
        return self.runtime.strategy_status(self.sid)

    def stop_ticks(self):
        self.runtime.native_prices = True
        self.runtime._watch_strategy_prices()
        for i, price in enumerate(("80", "76.6")):
            self.runtime._native_price(dict(symbol="TEST", close=price, datetime=self.now,
                delay_time=0, volume=1, total_volume=100+i, simtrade=0, suspend=0, odd_lot=False),
                self.runtime.session.generation)

    def test_one_short_lot_two_half_targets_release_only_a_whole_credit_lot(self):
        rules = StrategyRules("110", "80", "110", enabled=True, direction=-1,
            targets=tuple(dict(price=p, limit_price=p, fraction="0.5") for p in ("90", "80")))
        selection = dict(candidate_id="short", candidate_revision=1, pending_id="short",
                         pending_revision=1, pending_digest="a" * 64)
        order = self.runtime.desk_submit(dict(symbol="TEST", action="Sell", condition="SHORT_SELLING",
            lot="Common", quantity_shares=1000, price="100", protection=asdict(rules)), selection)["execution"]
        self.sdk.event(self.sdk.broker.fill(order["broker_order_id"], 1, "short-entry", price="100"))
        idle(self.runtime)
        self.runtime.protection_market(order["strategy_id"], market(targets=("90", "80")))
        idle(self.runtime)
        self.assertEqual(len(self.sdk.broker.attempts), 2)
        child = self.sdk.broker.attempts[-1]
        self.assertEqual((child["action"], child["order_cond"], child["odd_lot"], child["qty"], child["price"]),
                         ("Buy", "SHORT_SELLING", "Common", 1, 80))
        self.assertTrue(self.runtime.verify())

    def test_prior_rod_protection_claim_replays_at_its_own_date(self):
        from .test_exit_plan import DatedBroker

        self.enter()
        self.assertEqual(len(self.sdk.broker.attempts), 3)
        self.sdk.event(self.sdk.broker.fill("O0002", 40, "tp-partial", price="95.8"))
        self.runtime.query()
        idle(self.runtime)
        self.runtime.close()
        self.now += timedelta(days=1)
        today = self.now.date().isoformat()
        broker = DatedBroker()
        broker.day = today

        def reopen():
            self.sdk = FakeSession(broker)
            self.runtime = ExecutionRuntime(self.path, account_id=ACCOUNT, trade_date=today,
                session_factory=lambda: replace(self.sdk.binding(), trade_date=today),
                clock=lambda: self.now, strategy_effects=False)
            self.runtime.start()
            self.runtime.protection_market(self.sid, market(self.now))
            idle(self.runtime)

        reopen()
        self.assertEqual([a["qty"] for a in broker.attempts], [460, 500])
        self.assertTrue(self.runtime.verify())
        self.runtime.close()
        reopen()
        self.assertEqual(len(broker.attempts), 2)
        self.assertTrue(self.runtime.verify())

    def test_no_tp_even_continuous_uses_lower_limit(self):
        self.enter(targets=False)
        value = self.stop()
        self.assertEqual(self.sdk.broker.cancels, [])
        self.assertEqual(str(self.sdk.broker.attempts[-1]["price"]), "70")
        self.assertEqual(self.sdk.broker.attempts[-1]["qty"], 1)
        self.assertEqual(value["exit_reason"], "STOP")
        self.assertTrue(self.runtime.verify())

    def test_identical_market_evidence_with_new_evaluation_time_does_not_wake(self):
        self.enter(targets=False)
        original = self.runtime.strategy_status(self.sid)
        reevaluated = market(evaluated_at=(NOW - timedelta(hours=1)).isoformat())
        with patch.object(self.runtime, "_wake_strategies") as wake:
            repeated = self.runtime.protection_market(self.sid, reevaluated)
            wake.assert_not_called()
            self.assertEqual(repeated["market_evidence"], original["market_evidence"])
            self.assertEqual(repeated["audit"], original["audit"])
            self.runtime.protection_market(self.sid, {**reevaluated, "market_order_allowed": False})
            wake.assert_called_once()

    def test_last_stop_fill_clears_waiting_and_its_periodic_query(self):
        self.enter(targets=False)
        stopped = self.stop()
        self.assertTrue(self.runtime._protection_waiting)
        self.assertEqual(self.runtime._next_protection_wake(), 1.0)
        oid = stopped["exits"][0]["broker_order_id"]
        self.sdk.event(self.sdk.broker.fill(oid, 1, "stop-fill", price="76"))
        idle(self.runtime)
        self.assertEqual(self.runtime.strategy_status(self.sid)["state"], "CLOSED")
        self.assertFalse(self.runtime._protection_waiting)
        self.assertIsNone(self.runtime._next_protection_wake())

    def test_prehang_cancel_each_release_immediate_stop_and_restart(self):
        value = self.enter()
        self.assertEqual([o["quantity"] for o in value["exits"]], [500, 500])
        self.assertEqual([a["price"] for a in self.sdk.broker.attempts[1:]], [95.8, 110.5])
        log, original = [], self.sdk.cancel_order
        def cancel(oid):
            log.append(("cancel", oid, len(self.sdk.broker.attempts)))
            return original(oid)
        self.sdk.cancel_order = cancel
        value = self.stop()
        self.assertEqual(value["exit_reason"], "STOP")
        self.assertEqual([o["quantity"] for o in value["exits"]], [500, 500, 500, 500])
        self.assertEqual([a["price"] for a in self.sdk.broker.attempts[3:]], [70, 70])
        self.assertEqual(log[1][2], 4, "first released 500 must be sent before second cancel")
        self.assertEqual(value["reserved_exit_quantity"], 1000)
        self.assertTrue(self.runtime.verify())
        self.runtime.close()
        self.runtime = ExecutionRuntime(self.path, account_id=ACCOUNT, trade_date=DAY,
            session_factory=self.sdk.binding, clock=lambda: self.now, strategy_effects=False)
        self.runtime.start()
        idle(self.runtime)
        self.assertEqual(len(self.sdk.broker.attempts), 5)
        self.assertEqual(self.runtime.strategy_status(self.sid)["exit_reason"], "STOP")

    def test_unknown_other_cancel_does_not_block_released_shares(self):
        value = self.enter()
        unknown = value["exits"][0]["broker_order_id"]
        original = self.sdk.cancel_order
        def cancel(oid):
            if oid == unknown:
                self.sdk.broker.cancels.append(oid)
                raise TimeoutError("invented lost response")
            return original(oid)
        self.sdk.cancel_order = cancel
        value = self.stop()
        self.assertEqual([o["quantity"] for o in value["exits"]], [500, 500, 500])
        self.assertEqual(value["reserved_exit_quantity"], 1000)
        self.assertEqual(self.sdk.broker.cancels.count(unknown), 1)
        self.assertTrue(self.runtime.verify())

    def test_fill_during_cancel_releases_only_residual(self):
        self.enter()
        self.sdk.cancel_fill = 200
        value = self.stop()
        self.assertEqual([o["quantity"] for o in value["exits"]], [500, 500, 300, 300])
        self.assertEqual(value["exit_filled"], 400)
        self.assertEqual(value["reserved_exit_quantity"], 600)
        self.assertTrue(self.runtime.verify())

    def test_official_window_and_odd_lot_terms(self):
        m = market()
        common = order_terms(m, 1000, "Sell", NOW)
        self.assertEqual((common["price_type"], common["price"]), ("LIMIT", "70"))
        for at, quantity, lot in ((NOW.replace(hour=0, minute=30), 1000, "Common"),
                (NOW, 500, "Odd"), (NOW.replace(hour=5, minute=25), 1000, "Common"),
                (NOW.replace(hour=5, minute=40), 500, "Odd_AfterMarket")):
            terms = order_terms(m, quantity, "Sell", at)
            self.assertEqual((terms["price_type"], terms["price"], terms["lot"]), ("LIMIT", "70", lot))
        self.assertIsNone(order_terms(m, 500, "Sell", NOW.replace(hour=0, minute=30), target="95.8"))
        self.assertIsNone(order_terms({**m, "targets": {"95.8": False}}, 500, "Sell", NOW, target="95.8"))

    def test_unknown_cancel_later_proof_releases_without_repeating_cancel(self):
        value = self.enter()
        self.sdk.cancel_ack_only = True
        self.stop()
        self.assertEqual(len(self.sdk.broker.attempts), 3)
        first, second = [o["broker_order_id"] for o in value["exits"]]
        self.sdk.broker.order_rows.append(self.sdk.broker.row(first, "D", "100002"))
        self.runtime.query()
        idle(self.runtime)
        self.assertEqual(len(self.sdk.broker.attempts), 4)
        self.sdk.broker.order_rows.append(self.sdk.broker.row(second, "D", "100002"))
        self.runtime.query()
        idle(self.runtime)
        self.assertEqual(len(self.sdk.broker.attempts), 5)
        self.assertEqual(self.sdk.broker.cancels, [first, second])

    def test_tp_fill_then_raised_stop_cancels_only_remaining_tp(self):
        value = self.enter()
        self.sdk.event(self.sdk.broker.fill(value["exits"][0]["broker_order_id"], 500, "tp1", price="95.8"))
        idle(self.runtime)
        rules = StrategyRules(**{**value["rules"], "stop_loss": "83.1"})
        self.runtime.revise_strategy(self.sid, rules, SourceSnapshot("fixture-trailing", self.now.isoformat(), {}),
            request_id="raised-stop", expected_revision=1)
        self.stop_ticks()
        idle(self.runtime)
        value = self.runtime.strategy_status(self.sid)
        self.assertEqual(value["exit_filled"], 500)
        self.assertEqual([o["quantity"] for o in value["exits"]], [500, 500, 500])
        self.assertEqual(self.sdk.broker.cancels, [value["exits"][1]["broker_order_id"]])
        self.assertTrue(self.runtime.verify())

    def test_stop_persists_while_sdk_lane_busy_and_wins_queued_foreground(self):
        self.enter()
        entered, release, foreground = Event(), Event(), Event()
        log = []
        def hold():
            with self.runtime.operation("fixture_slow_read"):
                entered.set()
                release.wait(5)
        holder = Thread(target=hold)
        holder.start()
        self.assertTrue(entered.wait(2))
        original = self.sdk.cancel_order
        self.sdk.cancel_order = lambda oid: (log.append("cancel"), original(oid))[-1]
        self.stop_ticks()
        self.assertEqual(self.runtime.strategy_status(self.sid)["exit_reason"], "STOP")
        def request():
            with self.runtime.foreground_operation("fixture_foreground"):
                log.append("foreground")
                foreground.set()
        queued = Thread(target=request)
        queued.start()
        release.set()
        holder.join(3); queued.join(5)
        idle(self.runtime)
        self.assertTrue(foreground.is_set())
        self.assertEqual(log[0], "cancel")
        with self.runtime._journal.connection(readonly=True) as con:
            rows = con.execute("SELECT payload FROM journal WHERE kind='PROTECTION_STOP_INTENT'").fetchall()
        import json
        self.assertEqual(json.loads(rows[0][0])["waiting_on"]["operation"], "fixture_slow_read")

    def test_rolled_back_stop_does_not_leave_admission_stuck(self):
        self.enter(targets=False)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.runtime._transaction() as con:
                self.runtime._strategy_request(con, self.sid, "STRATEGY_PRICE_OBSERVED", 1,
                    {"request_id": "rollback-stop", "symbol": "TEST", "price": "70",
                     "source_snapshot": source_payload(SourceSnapshot("fixture", NOW.isoformat(), {}))})
                raise RuntimeError("rollback")
        self.assertFalse(self.runtime._protection_pending.is_set())
        self.assertIsNone(self.runtime.strategy_status(self.sid)["exit_reason"])

    def test_tp_claim_racing_stop_is_not_sent_and_stop_uses_same_owner(self):
        # Hold legal evidence until the SDK pre-effect seam is instrumented.
        original = self.runtime.protection_market
        self.runtime.protection_market = lambda *args: None
        self.enter()
        self.runtime.protection_market = original
        submit = self.runtime.session.submit
        once = [False]
        def raced(command, **kwargs):
            if not once[0]:
                once[0] = True
                self.stop_ticks()
            return submit(command, **kwargs)
        with patch.object(self.runtime.session, "submit", side_effect=raced):
            original(self.sid, market())
            idle(self.runtime)
        self.assertEqual(len(self.sdk.broker.attempts), 2)
        self.assertEqual(str(self.sdk.broker.attempts[-1]["price"]), "70")
        self.assertEqual(len(self.runtime.strategy_status(self.sid)["not_sent_exits"]), 1)
        self.assertTrue(self.runtime.verify())

    def test_limit_stop_roundtrip_and_terminal_fill(self):
        self.enter(targets=False)
        value = self.stop()
        oid = value["exits"][0]["broker_order_id"]
        raw = self.sdk.event_for(oid)
        self.sdk.event(raw)
        self.runtime.query()
        read = self.runtime.readback()
        projected = next(row for row in read["broker_orders"] if row["broker_key"]["order_id"] == oid)
        self.assertEqual(projected["price"], "70")
        self.assertEqual(value["exits"][0]["price_type"], "LIMIT")
        self.sdk.event(self.sdk.broker.fill(oid, 1, "stop-fill", price="76.5"))
        idle(self.runtime)
        self.assertEqual(self.runtime.strategy_status(self.sid)["state"], "CLOSED")
        self.assertIsNone(self.runtime.callback_error)
        self.assertTrue(self.runtime.verify())

    def test_formal_inventory_rechecks_expired_lot_capacity_before_stop(self):
        self.runtime.close()
        state = {"total": 1000}
        self.runtime = ExecutionRuntime(self.path, account_id=ACCOUNT, trade_date=DAY,
            session_factory=inventory_session(self.sdk, state), clock=lambda: self.now, strategy_effects=False)
        self.runtime.start()
        self.enter()
        self.now += timedelta(seconds=10)
        reads_at_send = []
        self.sdk.before_create = lambda: reads_at_send.append(state["reads"])
        prior = state["reads"]
        value = self.stop()
        self.assertEqual([o["quantity"] for o in value["exits"]], [500, 500, 500, 500])
        self.assertEqual(reads_at_send, [prior + 1, prior + 1])
        self.assertTrue(self.runtime.verify())

    def test_invalid_tick_reports_exact_time_reason_without_trigger(self):
        self.enter(targets=False)
        self.runtime._native_price(dict(symbol="TEST", datetime="not-a-date", close="70",
            simtrade=0, suspend=0, delay_time=0, volume=1, total_volume=10, odd_lot=False), self.runtime.session.generation)
        self.assertEqual(self.runtime._price_error, "PRICE_TIME_INVALID")
        self.assertEqual(len(self.sdk.broker.attempts), 1)

    def test_verified_positive_short_and_margin_exposure_request_regular_trade_ticks(self):
        self.runtime.native_prices = True
        rows = [{"Symbol": "2330", "NETQTY3": 1}, {"Symbol": "0050", "NETQTY3": 0},
                {"Symbol": "2303", "NETQTY4": 1}, {"Symbol": "3711", "Account": "other", "NETQTY4": 1}]
        self.sdk.Account.InventorySum = lambda mode: Frame(rows, {"Symbol", "NETQTY3", "NETQTY4"})
        self.runtime.refresh_inventory()
        with patch.object(self.runtime.session, "sync_prices", return_value=[]) as sync:
            self.runtime._watch_strategy_prices()
            self.assertEqual(sync.call_args.args[0], [("2330", False), ("2303", False)])
            rows[2]["NETQTY4"] = 0
            self.runtime.refresh_inventory()
            self.runtime._watch_strategy_prices()
            self.assertEqual(sync.call_args.args[0], [("2330", False)])
            sync.reset_mock()
            generation = self.runtime.session.generation
            with patch.object(self.runtime.session, "generation", generation + 1):
                self.runtime._watch_strategy_prices()
            sync.assert_not_called()
        self.assertEqual(self.sdk.broker.attempts, [])

    def test_subscription_capacity_preempts_lower_and_reconnect_preserves_order(self):
        active, calls = set(), []
        def subscribe(symbol, odd_lot=False):
            calls.append(symbol)
            if len(active) >= 1:
                return
            active.add(symbol)
        self.sdk.Quote = NS(set_cb_all=lambda cb: None, subscribe_all=subscribe,
            get_subscriptions=lambda: list(active), unsubscribe=active.remove)
        owner = self.runtime.session
        owner._on_price = lambda *args: None
        self.assertEqual(owner.sync_prices([("watch", False)]), [])
        failures = owner.sync_prices([("held", False), ("watch", False)])
        self.assertEqual(active, {"held"})
        self.assertEqual(failures[0]["symbol"], "watch")
        active.clear(); calls.clear()
        owner.reconnect()
        self.assertEqual(calls[0], "held")
        self.assertEqual(active, {"held"})
        owner.sync_prices([])
        self.assertEqual(active, set())

    def test_installed_sdk_python_wire_mapping_without_loading_native(self):
        import ast
        import datetime
        from enum import Enum
        root = Path(__file__).resolve().parents[2] / ".venv-kgi/Lib/site-packages/kgisuperpy/trading"
        tree = ast.parse((root / "_trade_base.py").read_text(encoding="utf-8"))
        wanted = {"Action", "TimeInForce", "PriceType", "OddLot", "OrderCond", "Task", "Status"}
        enums = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name in wanted]
        env = {"Enum": Enum, "datetime": datetime, "Union": __import__("typing").Union}
        exec(compile(ast.Module(body=enums, type_ignores=[]), "installed-sdk-enums", "exec"), env)
        tree = ast.parse((root / "Order.py").read_text(encoding="utf-8"))
        method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "create_order")
        env.update({name: NS for name in ("Order", "OrderStatus", "Operation", "Trade")})
        exec(compile(ast.Module(body=[method], type_ignores=[]), "installed-sdk-create-order", "exec"), env)
        wire = []
        owner = NS(_broker_id="fabricated", _account="fabricated", _rid={}, _Order=NS(
            RetriveRequestID=lambda: "fixture", SetStrategyName=lambda name: None,
            SecurityOrder=lambda *args: wire.append(args) or 0))
        env["create_order"](owner, action=env["Action"].Sell, symbol="TEST", qty=1,
            price=env["PriceType"].MKT, odd_lot=env["OddLot"].Common)
        self.assertEqual((wire[-1][2], wire[-1][8], wire[-1][9], wire[-1][10]), (0, 1, "0", 2))
        env["create_order"](owner, action=env["Action"].Sell, symbol="TEST", qty=500,
            price=70, odd_lot=env["OddLot"].Odd_AfterMarket)
        self.assertEqual((wire[-1][2], wire[-1][8], wire[-1][9], wire[-1][10]), (1, 500, "70", 0))
        self.assertEqual(labels("S", "0", "1"), ("Sell", "CASH", "Odd_AfterMarket"))
        with self.assertRaises(ValueError):
            labels("S", "0", "2")  # SDK 2 is after-hours Common fixing, not odd lot.

    def test_tp_target_already_zero_cannot_suppress_stop_takeover(self):
        self.enter()
        self.runtime.native_prices = True
        self.runtime._watch_strategy_prices()
        for volume, price in ((1, "115"), (2, "116"), (3, "76")):
            self.runtime._native_price(dict(symbol="TEST", datetime=NOW, close=price, volume=1,
                total_volume=volume, delay_time=0, simtrade=0, suspend=0, odd_lot=False), self.runtime.session.generation)
            idle(self.runtime)
        state = self.runtime.strategy_status(self.sid)
        self.assertEqual(state["exit_reason"], "STOP")
        self.assertEqual(len(self.sdk.broker.cancels), 2)
        self.assertEqual(len(self.sdk.broker.attempts), 5)

    def test_unknown_stop_submission_survives_restart_without_resend(self):
        self.enter(targets=False)
        self.sdk.submit_mode = "error_after"
        state = self.stop()
        self.assertEqual(len(self.sdk.broker.attempts), 2)
        self.assertEqual(state["reserved_exit_quantity"], 1000)
        self.runtime.close()
        self.sdk.submit_mode = "accept"
        self.runtime = ExecutionRuntime(self.path, account_id=ACCOUNT, trade_date=DAY,
            session_factory=self.sdk.binding, clock=lambda: self.now, strategy_effects=False)
        self.runtime.start()
        idle(self.runtime)
        self.assertEqual(len(self.sdk.broker.attempts), 2)
        self.assertEqual(self.runtime.strategy_status(self.sid)["exit_reason"], "STOP")

    def test_intraday_trial_cannot_trigger_and_changes_pending_stop_to_limit(self):
        self.enter(targets=False)
        self.runtime.native_prices = True
        self.runtime._watch_strategy_prices()
        # Keep the original SDK lane busy while the persisted STOP observes a
        # subsequent exchange price-stabilization auction indication.
        with self.runtime.operation("fixture_read"):
            self.stop_ticks()
            self.runtime._native_price(dict(symbol="TEST", datetime=NOW, close="76", volume=1,
                total_volume=102, delay_time=0, simtrade=1, suspend=0, odd_lot=False), self.runtime.session.generation)
        idle(self.runtime)
        self.assertEqual(self.runtime.strategy_status(self.sid)["exit_reason"], "STOP")
        self.assertEqual(self.sdk.broker.attempts[-1]["price"], 70)

    def test_evidence_ipc_bypasses_sdk_admission_without_bypassing_validation(self):
        import json
        from execution_runtime.application import ExecutionApplication
        from execution_runtime import service
        self.enter(targets=False)
        request = {"operation": "command", "request": {"id": "evidence", "argv": [
            "protection-market", self.sid, "--evidence-json", json.dumps(market())]}}
        with patch.object(self.runtime, "foreground_operation", side_effect=AssertionError("SDK admission used")):
            value, stop = service.handle(self.runtime, ExecutionApplication(self.runtime), request,
                simulation=True, loaded="fixture")
        self.assertTrue(value["ok"])
        self.assertFalse(stop)
        request["request"]["argv"][-1] = json.dumps(market(symbol="WRONG"))
        with self.assertRaisesRegex(ValueError, "IDENTITY_MISMATCH"):
            service.handle(self.runtime, ExecutionApplication(self.runtime), request, simulation=True, loaded="fixture")

    def test_flat_position_releases_runtime_owned_subscriptions(self):
        active = set()
        self.sdk.Quote = NS(set_cb_all=lambda cb: None,
            subscribe_all=lambda symbol, odd_lot=False: active.add(f"{symbol}:{odd_lot}"),
            get_subscriptions=lambda: list(active), unsubscribe=active.remove)
        self.runtime.native_prices = True
        self.runtime.session._on_price = self.runtime._native_price
        self.enter()
        self.assertIn("TEST:False", active)
        value = self.stop()
        for i, child in enumerate(value["exits"][2:]):
            self.sdk.event(self.sdk.broker.fill(child["broker_order_id"], 500, f"flat-{i}", price="76.5"))
        idle(self.runtime)
        self.assertEqual(self.runtime.strategy_status(self.sid)["state"], "CLOSED")
        self.assertEqual(active, set())


if __name__ == "__main__":
    unittest.main()
