"""8227 user holding is an assertion; all broker evidence here is fabricated."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from execution_runtime.application import ExecutionApplication
from execution_runtime.contracts import Command
from execution_runtime.exit_plan import plan_from
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.review import Draft
from .fake_sdk import ACCOUNT, FakeBroker, FakeSession, Frame


PLAN = {"plan_id": "held-8227", "symbol": "8227", "venue": "TPEX", "lot": "Odd", "quantity": 300,
    "cost_basis": "199", "valid_from": "2026-11-10", "valid_until": "2026-12-31",
    "legs": [{"leg_id": "tp1", "quantity": 100, "limit_price": "229"},
             {"leg_id": "tp2", "quantity": 100, "limit_price": "239"},
             {"leg_id": "tp3", "quantity": 100, "limit_price": "246"}]}


class DatedBroker(FakeBroker):
    day = "2026-11-10"

    def row(self, oid, function, stamp, *, channel="API"):
        return {**super().row(oid, function, stamp, channel=channel),
                "TradeDate": self.orders[oid].setdefault("fixture_day", self.day).replace("-", "")}


class ExitHarness:
    def __init__(self, path, *, enabled=True, fault=None):
        self.path, self.enabled, self.fault = path, enabled, fault
        self.now = datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc)
        self.broker = DatedBroker()
        self.total = 300
        self.runtime = None
        self.open()

    @property
    def day(self):
        return (self.now + timedelta(hours=8)).date().isoformat()

    def open(self, *, mode="accept"):
        if self.runtime:
            self.runtime.close()
        self.broker.day = self.day
        self.sdk = FakeSession(self.broker, submit_mode=mode)
        self.sdk.Account.InventorySum = lambda mode: Frame([
            {"Symbol": "8227", "NETQTY0": self.total, "NETQTY9": 0,
             "SALEQTY0": self.total, "AORDQTY0": self.total,
             "SALEQTY9": min(self.total, 999), "AORDQTY9": min(self.total, 999)}],
            {"Symbol", "NETQTY0", "NETQTY9", "SALEQTY0", "AORDQTY0", "SALEQTY9", "AORDQTY9"})
        # OrderReport must include Side even when the account has no orders.
        self.sdk.Account.OrderReport = lambda: Frame(self.broker.order_rows,
            {"OrderNo", "TradeDate", "StockID", "Qty", "Side"})
        factory = lambda: replace(self.sdk.binding(), trade_date=self.day,
            current_day=lambda: self.day, cash_inventory_required=True)
        self.runtime = ExecutionRuntime(self.path, account_id=ACCOUNT, trade_date=self.day,
            session_factory=factory, clock=lambda: self.now, strategy_effects=False,
            exit_plan_effects=self.enabled, fault=self.fault)
        self.runtime.start()
        self.app = ExecutionApplication(self.runtime)

    def close(self):
        if self.runtime:
            self.runtime.close()

    def create(self, plan=None):
        return self.app.exit_plan_create(deepcopy(plan or PLAN))

    def arm(self, plan_id="held-8227", request="arm-once"):
        p = self.app.exit_plan_status(plan_id)
        return self.app.exit_plan_state(plan_id, arm=True, request_id=request,
            expected_revision=p["revision"], expected_digest=p["digest"])

    def evidence(self, plan_id="held-8227", *, legal=True):
        p = self.app.exit_plan_status(plan_id)
        start = self.now.replace(hour=0 if p["plan"]["lot"] == "Common" else 1, minute=30 if p["plan"]["lot"] == "Common" else 0)
        return {"contract": "omi.exit-market.v1", "plan_digest": p["digest"], "symbol": "8227",
            "venue": "TPEX", "lot": p["plan"]["lot"], "trade_date": self.day,
            "evaluated_at": self.now.isoformat(), "valid_until": (self.now + timedelta(seconds=90)).isoformat(),
            "accept_from": start.isoformat(), "accept_until": self.now.replace(hour=5, minute=30).isoformat(),
            "calendar_known": True, "trading_day": True, "source": {"fixture": "NOT_OFFICIAL_EVIDENCE"},
            "legs": [{"leg_id": leg["leg_id"], "limit_price": leg["limit_price"], "legal": legal,
                      "reasons": [] if legal else ["OUTSIDE_DAILY_PRICE_LIMITS"]} for leg in p["plan"]["legs"]]}

    def publish(self, **kwargs):
        return self.app.exit_plan_market("held-8227", self.evidence(**kwargs))

    def fill(self, oid, shares, fill_id):
        self.sdk.event(self.broker.fill(oid, shares, fill_id, price=self.broker.orders[oid]["price"]))
        self.total -= shares

    def terminal(self, oid):
        # Fabricated broker session-close report; NEVER an SDK cancel call.
        self.broker.order_rows.append(self.broker.row(oid, "D", "133000"))
        self.runtime.query()


class ExitPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = ExitHarness(Path(self.temp.name) / "journal.sqlite")
        self.addCleanup(self.h.close)

    def test_default_disabled_draft_no_fake_entry_or_inventory(self):
        self.h.enabled = False
        self.h.open()
        value = self.h.create()
        self.assertEqual(value["state"], "DRAFT")
        self.assertEqual(value["cost_basis_source"], "USER_ASSERTED_NOT_A_FILL")
        self.assertFalse(value["effects_enabled"])
        with self.assertRaisesRegex(ValueError, "EXIT_PLAN_EFFECTS_DISABLED"):
            self.h.arm()
        with self.h.runtime._journal.connection(readonly=True) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM fills").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT count(*) FROM intents").fetchone()[0], 0)
        self.assertEqual(self.h.broker.attempts, [])

    def test_three_exact_legs_idempotent_and_true_broker_readback(self):
        self.h.create(); self.h.arm(); self.h.publish()
        self.h.runtime.coordinate_exit_plans()
        self.h.runtime.coordinate_exit_plans()
        self.assertEqual([a["qty"] for a in self.h.broker.attempts], [100, 100, 100])
        self.assertEqual([a["price"] for a in self.h.broker.attempts], [229, 239, 246])
        self.assertTrue(all(a["odd_lot"] == "Odd" and a["action"] == "Sell"
                            and a["time_in_force"] == "ROD" and a["order_cond"] == "CASH" for a in self.h.broker.attempts))
        self.h.fill("O0001", 40, "actual-fixture-deal")
        self.h.runtime.query()
        result = self.h.app.exit_plan_status("held-8227")
        self.assertEqual(result["legs"][0]["filled_shares"], 40)
        self.assertEqual(result["legs"][0]["orders"][0]["broker_order_id"], "O0001")
        self.assertEqual(result["legs"][0]["orders"][0]["fills"][0]["fill_id"], "actual-fixture-deal")
        self.assertFalse(self.h.runtime.strategy_effects)
        self.assertTrue(self.h.runtime.verify())

    def test_common_1000_maps_exactly_one_sdk_unit(self):
        self.h.total = 1000
        p = {**PLAN, "lot": "Common", "quantity": 1000,
             "legs": [{"leg_id": "one", "quantity": 1000, "limit_price": "229"}]}
        self.h.create(p); self.h.arm(); self.h.publish()
        self.h.runtime.coordinate_exit_plans()
        self.assertEqual(len(self.h.broker.attempts), 1)
        self.assertEqual(self.h.broker.attempts[0]["qty"], 1)
        self.assertEqual(self.h.broker.attempts[0]["odd_lot"], "Common")

    def test_mixed_sizes_odd_preserved_and_invalid_shape_rejected(self):
        p = deepcopy(PLAN)
        for leg, qty in zip(p["legs"], [40, 110, 150]):
            leg["quantity"] = qty
        self.h.create(p); self.h.arm(); self.h.publish(); self.h.runtime.coordinate_exit_plans()
        self.assertEqual([a["qty"] for a in self.h.broker.attempts], [40, 110, 150])
        for changes in ({"quantity": 301}, {"lot": "Common"}, {"quantity": True}, {"mode": "PRICE_TRIGGER"}):
            with self.assertRaises(ValueError):
                plan_from({**PLAN, **changes})

    def test_unknown_crash_and_reconnect_never_resend(self):
        self.h.open(mode="error_after")
        self.h.create(); self.h.arm(); self.h.publish()
        self.h.runtime.coordinate_exit_plans()
        attempts = len(self.h.broker.attempts)
        self.h.runtime.reconnect()
        self.h.runtime.coordinate_exit_plans()
        self.h.open()
        self.h.publish(); self.h.runtime.coordinate_exit_plans()
        self.assertEqual(len(self.h.broker.attempts), attempts)
        self.assertEqual(self.h.app.exit_plan_status("held-8227")["state"], "UNKNOWN")
        self.assertTrue(self.h.runtime.verify())

    def test_claim_commit_crash_does_not_dispatch_on_restart(self):
        self.h.create(); self.h.arm(); self.h.publish()
        def crash(stage):
            if stage == "after_claim":
                raise SystemExit("crash")
        self.h.runtime._fault = crash
        with self.assertRaises(SystemExit):
            self.h.runtime.coordinate_exit_plans()
        self.h.open(); self.h.publish(); self.h.runtime.coordinate_exit_plans()
        self.assertEqual(self.h.broker.attempts, [])
        self.assertEqual(self.h.app.exit_plan_status("held-8227")["state"], "UNKNOWN")

    def test_partial_next_day_only_after_prior_terminal_proof(self):
        self.h.create(); self.h.arm(); self.h.publish(); self.h.runtime.coordinate_exit_plans()
        self.h.fill("O0001", 40, "fill40")
        for oid in list(self.h.broker.orders):
            self.h.terminal(oid)
        self.assertEqual(self.h.broker.cancels, [])
        self.h.now += timedelta(days=1)
        self.h.open()
        self.h.runtime.coordinate_exit_plans()  # No new dated evidence, no dispatch.
        self.assertEqual(len(self.h.broker.attempts), 3)
        self.h.publish(); self.h.runtime.coordinate_exit_plans()
        self.assertEqual([a["qty"] for a in self.h.broker.attempts], [100, 100, 100, 60, 100, 100])
        self.assertTrue(self.h.runtime.verify())
        self.assertEqual(self.h.app.exit_plan_status("held-8227")["legs"][0]["orders"][0]["trade_date"], "2026-11-10")

    def test_new_session_releases_rod_without_broker_terminal(self):
        self.h.create(); self.h.arm(); self.h.publish(); self.h.runtime.coordinate_exit_plans()
        self.h.fill("O0001", 40, "fill40")
        yesterday = self.h.broker
        self.h.now += timedelta(days=1)
        self.h.broker = DatedBroker()
        self.h.open()
        self.assertEqual([(s.status, s.row_count) for s in self.h.runtime.session.query().sources],
                         [("AVAILABLE", 0)] * 3)
        self.h.publish(); self.h.runtime.coordinate_exit_plans()
        self.assertEqual([a["qty"] for a in self.h.broker.attempts], [60, 100, 100])
        prior = self.h.app.exit_plan_status("held-8227")["legs"][0]["orders"][0]
        self.assertTrue(prior["rod_expired"])
        self.assertFalse(prior["terminal_proven"])
        self.assertEqual(prior["filled_shares"], 40)
        self.assertTrue(self.h.runtime.verify())
        self.h.open()
        self.h.publish(); self.h.runtime.coordinate_exit_plans()
        self.assertEqual(len(self.h.broker.attempts), 3)
        self.assertTrue(self.h.runtime.verify())

        # A later dated report cannot retroactively invalidate the 60-share
        # claim. It does reduce the remaining leg to 50 going forward.
        yesterday.fill("O0001", 10, "late", price="229")
        deal = yesterday.deal_rows[-1]
        self.h.sdk.Order.ExecReport = lambda: Frame([deal], deal)
        self.h.total -= 10
        self.h.runtime.coordinate_exit_plans()
        self.assertEqual(self.h.broker.cancels, ["O0001"])
        self.h.runtime.coordinate_exit_plans()
        self.assertEqual([a["qty"] for a in self.h.broker.attempts], [60, 100, 100, 50])
        self.assertTrue(self.h.runtime.verify())

    def test_plans_manual_and_staged_reviews_share_capacity(self):
        self.h.create(); self.h.arm()
        p = deepcopy(PLAN); p["plan_id"] = "competing"
        self.h.create(p)
        with self.assertRaisesRegex(ValueError, "EXIT_PLAN_INVENTORY_WAIT"):
            self.h.arm("competing")
        command = Command(ACCOUNT, self.h.day, "manual", "manual", "8227", "Sell", 1, "220")
        with self.assertRaisesRegex(ValueError, "EXIT_PLAN_INVENTORY_RESERVED"):
            self.h.runtime._submit_engine(command)
        self.assertEqual(self.h.broker.attempts, [])

    def test_invalid_price_expired_evidence_paused_and_read_only(self):
        self.h.create(); self.h.arm(); self.h.publish(legal=False)
        self.h.runtime.coordinate_exit_plans()
        self.assertEqual(self.h.app.exit_plan_status("held-8227")["state"], "WAITING_VALID_PRICE")
        self.h.now += timedelta(seconds=91)
        self.h.runtime.coordinate_exit_plans()
        value = self.h.app.exit_plan_status("held-8227")
        self.h.app.exit_plan_state("held-8227", arm=False, request_id="pause", expected_revision=value["revision"], expected_digest=value["digest"])
        self.h.publish(); self.h.runtime.coordinate_exit_plans()
        before = self.h.sdk.query_count
        with self.h.runtime._journal.connection(readonly=True) as con:
            seq = con.execute("SELECT max(seq) FROM journal").fetchone()[0]
        self.h.app.exit_plan_status("held-8227")
        with self.h.runtime._journal.connection(readonly=True) as con:
            self.assertEqual(con.execute("SELECT max(seq) FROM journal").fetchone()[0], seq)
        self.assertEqual(self.h.sdk.query_count, before)
        self.assertEqual(self.h.broker.attempts, [])

    def test_previewed_manual_review_reserves_before_arm(self):
        command = Command(ACCOUNT, self.h.day, "manual", "manual", "8227", "Sell", 1, "220")
        review = self.h.app.draft(Draft(command, "operator", "MANUAL"))
        self.h.app.preview(review["review_id"], expected_revision=review["review_revision"])
        self.h.create()
        with self.assertRaisesRegex(ValueError, "EXIT_PLAN_INVENTORY_WAIT"):
            self.h.arm()
        self.assertEqual(self.h.broker.attempts, [])

    def test_capacity_change_before_sdk_and_expired_proof_never_send(self):
        self.h.create(); self.h.arm(); self.h.publish()
        def change(stage):
            if stage == "after_claim":
                self.h.total = 0
        self.h.runtime._fault = change
        self.h.runtime.coordinate_exit_plans()
        self.assertEqual(self.h.broker.attempts, [])
        value = self.h.app.exit_plan_status("held-8227")
        self.assertTrue(all(leg["orders"][0]["submit_stage"] == "NOT_SENT" for leg in value["legs"]))
        self.h.total = 300
        self.h.runtime._fault = lambda stage: None
        self.h.runtime.coordinate_exit_plans()
        self.assertEqual(self.h.broker.attempts, [])
        self.assertTrue(self.h.runtime.verify())

    def test_control_idempotency_conflict_and_pause_preserves_orders(self):
        value = self.h.create()
        armed = self.h.arm()
        replay = self.h.app.exit_plan_state("held-8227", arm=True, request_id="arm-once",
            expected_revision=value["revision"], expected_digest=value["digest"])
        self.assertEqual(replay["revision"], armed["revision"])
        with self.assertRaisesRegex(ValueError, "EXIT_PLAN_IDEMPOTENCY_CONFLICT"):
            self.h.app.exit_plan_state("held-8227", arm=False, request_id="arm-once",
                expected_revision=value["revision"], expected_digest=value["digest"])
        self.h.publish(); self.h.runtime.coordinate_exit_plans()
        value = self.h.app.exit_plan_status("held-8227")
        paused = self.h.app.exit_plan_state("held-8227", arm=False, request_id="pause-once",
            expected_revision=value["revision"], expected_digest=value["digest"])
        self.assertEqual(paused["state"], "PAUSED")
        self.assertEqual(len(paused["legs"][0]["orders"]), 1)
        self.assertEqual(self.h.broker.cancels, [])

    def test_fills_complete_only_from_broker_deals(self):
        self.h.create(); self.h.arm(); self.h.publish(); self.h.runtime.coordinate_exit_plans()
        for index in range(1, 4):
            self.h.fill(f"O{index:04}", 100, f"fill-{index}")
        self.h.runtime.query()
        self.assertEqual(self.h.app.exit_plan_status("held-8227")["state"], "COMPLETED")
        self.assertTrue(self.h.runtime.verify())


if __name__ == "__main__":
    unittest.main()
