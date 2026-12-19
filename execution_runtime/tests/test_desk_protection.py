"""Human Desk command -> existing session -> per-order, filled-size exits."""
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.strategy import StrategyRules, trigger_target
from execution_runtime.strategy import exit_command, SourceSnapshot
from .fake_sdk import ACCOUNT, DAY, NOW
from .fake_us_sdk import DualFactory, SYMBOL
from .test_strategy import idle
from .test_priority_stop import market as protection_market


class DeskProtectionTests(unittest.TestCase):
    def test_mid_swing_holding_and_cash_half_lot_use_existing_journal(self):
        days = [(date.fromisoformat(DAY) + timedelta(days=i)).isoformat() for i in range(24)]
        management = dict(contract="omi.mid-swing-management.v1", creation_id="research-3702", revision_id="r1",
            holding_sessions=20, entry_validity_sessions=5, planned_trade_dates=days,
            holding_clock="actual_fill_inclusive", stop_policy="structural_buffered_price_touch")
        rules = StrategyRules("76.6", "110.5", "76.6", enabled=True, research_management=management,
            targets=({"price": "95.8", "fraction": "0.5", "limit_price": "95.8"},
                     {"price": "110.5", "fraction": "0.5", "limit_price": "110.5"}))
        rules.validate()
        before = days[19] + "T13:29:00+08:00"
        after = days[19] + "T13:30:00+08:00"
        self.assertEqual(trigger_target(rules, "90", 0, entry_date=DAY, observed_at=after), (None, None))
        self.assertEqual(trigger_target(rules, "90", 1000, entry_date=DAY, observed_at=before), (None, None))
        self.assertEqual(trigger_target(rules, "90", 1000, entry_date=DAY, observed_at=after), (None, None))
        self.assertEqual(trigger_target(rules, "90", 1000, entry_date=days[4], observed_at=after), (None, None))
        with TemporaryDirectory() as root:
            factory = DualFactory()
            runtime = ExecutionRuntime(Path(root) / "mid.sqlite", account_id=ACCOUNT, trade_date=DAY,
                session_factory=factory, clock=lambda: NOW, strategy_effects=False)
            with runtime:
                selection = dict(candidate_id="mid", candidate_revision=1, pending_id="mid", pending_revision=1, pending_digest="c" * 64)
                result = runtime.desk_submit(dict(symbol="TEST", action="Buy", condition="CASH", lot="Common",
                    quantity_shares=1000, price="83.1", protection=asdict(rules)), selection)
                sdk = factory.sessions[0]
                sdk.event(sdk.broker.fill(result["execution"]["broker_order_id"], 1, "actual-fill", price="83.1"))
                idle(runtime)
                eid = result["execution"]["execution_id"]
                status = runtime.desk_order("TW", eid)["protection"]
                runtime.protection_market(status["strategy_id"], protection_market())
                idle(runtime)
                self.assertEqual(status["rules"]["research_management"], management)
                with runtime._journal.connection(readonly=True) as con:
                    strategy = runtime._strategies(con)[status["strategy_id"]]
                child = exit_command(strategy, 500)
                self.assertEqual((child.quantity, child.lot, child.shares_per_unit), (500, "Odd", 1))
                runtime.native_prices = True
                runtime._watch_strategy_prices()
                for i, price in enumerate(("90", "95.8")):
                    runtime._native_price(dict(symbol="TEST", close=price, total_volume=i + 1, datetime=NOW,
                        delay_time="0.001", volume=1, suspend=False, simtrade=False, odd_lot=False), runtime.session.generation)
                    idle(runtime)
                final = runtime.desk_order("TW", eid)["protection"]
                self.assertEqual(final["reserved_exit_quantity"], 1000, final)
                self.assertTrue(runtime.verify())

    def test_inactive_draft_revision_does_not_run_effects(self):
        from unittest.mock import patch
        from execution_runtime.application import ExecutionApplication
        from execution_runtime.headless import dispatch
        import json

        with TemporaryDirectory() as root:
            with ExecutionRuntime(Path(root) / "draft.sqlite", account_id=ACCOUNT, trade_date=DAY,
                    session_factory=DualFactory(), clock=lambda: NOW, strategy_effects=False) as runtime:
                rules = asdict(StrategyRules("90", "110", "90", enabled=False))
                selection = dict(candidate_id="draft", candidate_revision=1, pending_id="draft",
                                 pending_revision=1, pending_digest="b" * 64)
                order = runtime.desk_submit(dict(symbol="TEST", action="Buy", condition="CASH", lot="Common",
                    quantity_shares=1000, price="100", protection=rules), selection)
                eid = order["execution"]["execution_id"]
                app = ExecutionApplication(runtime)

                def revise(request="draft", revision=1, **changes):
                    argv = ["desk-protection-draft", "--market", "TW", "--execution-id", eid,
                            "--rules-json", json.dumps(dict(rules, **changes)), "--request-id", request,
                            "--expected-revision", str(revision)]
                    return dispatch(app, {"id": "fixture", "argv": argv}, selected_account=ACCOUNT)["result"]

                idle(runtime)
                with patch.object(runtime, "_wake_strategies") as wake, patch.object(runtime, "_evaluate_latest_prices") as evaluate:
                    for _ in range(2):
                        state = revise(stop_loss="89")["protection"]
                        self.assertEqual(state["strategy_revision"], 2)
                        self.assertIs(state["rules"]["enabled"], False)
                        self.assertEqual(state["source_snapshot"]["source_id"], "draft")
                    with self.assertRaisesRegex(ValueError, "IDEMPOTENCY_CONFLICT"):
                        revise(stop_loss="88")
                    with self.assertRaisesRegex(ValueError, "STALE_STRATEGY_REVISION"):
                        revise("stale")
                    with self.assertRaisesRegex(ValueError, "DISABLED_PROTECTION_REQUIRED"):
                        revise("enable", 2, enabled=True)
                    with patch.object(runtime, "strategy_effects", True), self.assertRaisesRegex(ValueError, "INACTIVE_PROTECTION_REQUIRED"):
                        revise("legacy", 2)
                    wake.assert_not_called()
                    evaluate.assert_not_called()
                runtime.desk_protection("TW", eid, dict(rules, enabled=True), "app", 2)
                with self.assertRaisesRegex(ValueError, "INACTIVE_PROTECTION_REQUIRED"):
                    revise("race", 3)
                self.assertTrue(runtime.desk_order("TW", eid)["protection"]["rules"]["enabled"])

    def test_short_direction_and_user_revision_keep_entry_identity(self):
        with TemporaryDirectory() as root:
            factory = DualFactory()
            runtime = ExecutionRuntime(Path(root) / "short.sqlite", account_id=ACCOUNT, trade_date=DAY,
                session_factory=factory, clock=lambda: NOW, strategy_effects=False)
            with runtime:
                rules = StrategyRules("110", "90", "110", direction=-1, enabled=True)
                selection = {"candidate_id": "short", "candidate_revision": 1, "pending_id": "short", "pending_revision": 1, "pending_digest": "b" * 64}
                receipt = runtime.desk_submit({"symbol": "TEST", "action": "Sell", "condition": "SHORT_SELLING", "lot": "Common", "quantity_shares": 2000, "price": "100", "protection": asdict(rules)}, selection)
                eid = receipt["execution"]["execution_id"]
                updated = runtime.desk_protection("TW", eid, asdict(StrategyRules("108", "85", "108", direction=-1, enabled=True)), "change-stop", 1)
                self.assertEqual(updated["execution"]["execution_id"], eid)
                self.assertEqual(updated["protection"]["strategy_revision"], 2)
                with runtime._journal.connection(readonly=True) as con:
                    strategy = runtime._strategies(con)[updated["execution"]["strategy_id"]]
                child = exit_command(strategy, 1000)
                self.assertEqual((child.action, child.condition), ("Buy", "SHORT_SELLING"))
                self.assertEqual(trigger_target(strategy.rules, "108", 2000), ("STOP", 0))
                self.assertEqual(trigger_target(strategy.rules, "85", 2000), ("TAKE_PROFIT", 0))
                self.assertEqual(len(factory.sessions[0].broker.attempts), 1)

    def test_small_position_does_not_silently_exit_tp2_at_tp1(self):
        rules = StrategyRules("9", "14", "9", targets=({"price": "12", "fraction": "0.5", "limit_price": "12"}, {"price": "14", "fraction": "0.5", "limit_price": "14"}), enabled=True)
        self.assertEqual(trigger_target(rules, "12", 1), (None, None))
        self.assertEqual(trigger_target(rules, "14", 1), ("TAKE_PROFIT:1", 0))

    def test_tw_us_protection_is_per_order_and_uses_actual_fills(self):
        for market in ("TW", "US"):
            with self.subTest(market=market), TemporaryDirectory() as root:
                factory, now = DualFactory(), [NOW]
                runtime = ExecutionRuntime(Path(root) / "desk.sqlite", account_id=ACCOUNT, trade_date=DAY,
                    session_factory=factory, clock=lambda: now[0], strategy_effects=False)
                runtime.start()
                try:
                    rules = StrategyRules("9", "14", "9", targets=({"price": "12", "fraction": "0.5", "limit_price": "12"}, {"price": "14", "fraction": "0.5", "limit_price": "14"}), enabled=True)
                    order = {"market": market, "symbol": SYMBOL if market == "US" else "TEST", "action": "Buy", "condition": "CASH", "lot": "Shares" if market == "US" else "Odd", "quantity_shares": 10, "price": "10", "protection": asdict(rules)}
                    selection = {"candidate_id": "candidate-one", "candidate_revision": 1, "pending_id": "pending-one", "pending_revision": 1, "pending_digest": "a" * 64}
                    sent = runtime.desk_submit(order, selection)
                    target = runtime.us_runtime if market == "US" else runtime
                    eid = sent["execution"]["execution_id"]
                    self.assertEqual(runtime.desk_submit(order, selection)["execution"]["execution_id"], eid)
                    if market == "US":
                        factory.us.rows[0]["exe_qty"] = 10
                        target.query()
                        target.query()
                        self.assertEqual(target.status(eid)["filled_shares"], 10)
                        self.assertEqual(target.status(eid)["fills"], [])
                    else:
                        sdk = factory.sessions[0]
                        sdk.event(sdk.broker.fill(sent["execution"]["broker_order_id"], 10, "entry-fill", price="10"))
                    idle(runtime)
                    if market == "TW":
                        target.protection_market(sent["execution"]["strategy_id"], protection_market(targets=("12", "14"), limits={"lower": "8", "upper": "15"}))
                        idle(runtime)
                    target.native_prices = True
                    target._watch_strategy_prices()
                    def tick(price, volume):
                        now[0] += timedelta(seconds=1)
                        target._native_price({"symbol": order["symbol"], "close": price, "total_volume": volume,
                            "datetime": now[0], "delay_time": "0.001", "volume": 1, "suspend": False,
                            "simtrade": False, "odd_lot": market == "TW"}, target.session.generation)
                        idle(runtime)
                    if market == "US":
                        # The shared Taiwan fixture clock is outside the US regular session.
                        tick("11", 1)
                        tick("12", 2)
                        self.assertEqual(len(factory.us.attempts), 1)
                        self.assertEqual(runtime.desk_order(market, eid)["protection"]["reserved_exit_quantity"], 0)
                        now[0] = NOW.replace(hour=14)
                    tick("11", 1)
                    tick("12", 2)
                    status = runtime.desk_order(market, eid)["protection"]
                    self.assertEqual(status["reserved_exit_quantity"], 10 if market == "TW" else 5, status)
                    self.assertTrue(status["strategy_effects"])
                    self.assertEqual(status["rules"]["targets"][1]["price"], "14")
                    tick("14", 3)
                    status = runtime.desk_order(market, eid)["protection"]
                    self.assertEqual(status["reserved_exit_quantity"], 10)
                    self.assertTrue(target.verify())
                    self.assertEqual(len(factory.us.attempts) if market == "US" else len(factory.sessions[0].broker.attempts), 3)
                finally:
                    runtime.close()
