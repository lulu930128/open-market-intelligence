"""Trade/strategy retirement and allocation bounds on offline SQLite and FakeSession."""
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from execution_runtime.contracts import command_payload
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.storage import SCHEMA
from .fake_sdk import ACCOUNT, command
from . import test_trade_lifecycle as lifecycle


class LegacyOwnership(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.addCleanup(self.db.close)
        self.runtime = ExecutionRuntime("unused", account_id=ACCOUNT, trade_date="2026-12-16",
                                        session_factory=None, market="TW")
        self.strategies = {}
        self.runtime._strategies = lambda con: self.strategies

    def filled(self, name, day, side, shares, clock="100000"):
        c = command(intent_id=name, request_id=name, trade_date=day, action=side, quantity=shares)
        self.db.execute("INSERT INTO intents VALUES(?,?,?,?,?)",
                        (c.execution_id, ACCOUNT, name, name, json.dumps(command_payload(c))))
        self.db.execute("INSERT INTO orders(execution_id,account_id,trade_date,state,submit_stage) "
                        "VALUES(?,?,?,?,?)", (c.execution_id, ACCOUNT, day,
                        json.dumps(dict(state="FILLED", events=[], quantity=shares, order_id=c.execution_id,
                                        admitted_at="2026-12-09T03:00:00+00:00", last_report_at=None, cumulative_filled=shares)),
                        "RETURNED"))
        self.db.execute("INSERT INTO fills VALUES(?,?,?,?,?,?)",
                        (c.execution_id, name, c.execution_id, shares, "90", clock))
        return c

    def owner(self, name, entry, *exits):
        self.strategies[name] = SimpleNamespace(entry=entry, exits=exits, rules=SimpleNamespace(enabled=True))

    def positions(self, balance, *, record=False):
        row = dict(account_verified=True, market="tw", symbol="TEST", position_type="cash",
                   quantity=balance, quantity_verified=True, quantity_unit="SHARES", quantity_basis="FIXTURE",
                   raw={}, reason_codes=[])
        self.runtime._current_inventory = lambda: dict(status="available", account_ref="fixture",
            snapshot_id="fixture", session_generation=1, received_at="2026-12-16T01:00:00+00:00",
            positions=[row] if balance is not None else [])
        return self.runtime._allocations(self.db, {}, record=record)[("TEST", "cash")]

    def test_partial_unlinked_sale_bounds_and_durable_flat_then_new_buy(self):
        self.owner("old", self.filled("old", "2026-12-09", "Buy", 1000))
        self.filled("manual", "2026-12-10", "Sell", 100)
        for _ in range(2):
            p = self.positions(900, record=True)
            self.assertEqual(p["allocations"]["strategy/old"], 900)
            self.assertEqual(p["unattributed_exit_shares"], {"strategy/old": 100})
        self.positions(0, record=True)
        self.owner("new", self.filled("new", "2026-12-16", "Buy", 1000))
        p = self.positions(1000)
        self.assertEqual(p["allocations"], {"strategy/old": 0, "strategy/new": 1000})
        self.assertEqual(p["unattributed_exit_shares"], {})

    def test_linked_exit_of_another_owner_and_backdated_sale(self):
        a = self.filled("a", "2026-12-10", "Buy", 1000)
        b = self.filled("b", "2026-12-10", "Buy", 500)
        linked = self.filled("b-exit", "2026-12-11", "Sell", 100)
        self.owner("a", a)
        self.owner("b", b, linked)
        self.filled("late-older", "2026-12-09", "Sell", 1000)
        self.filled("earlier-clock", "2026-12-10", "Sell", 100, "095959")
        p = self.positions(1400)
        self.assertEqual(p["allocations"], {"strategy/a": 1000, "strategy/b": 400})
        self.assertEqual(p["unattributed_exit_shares"], {})

    def test_shared_unlinked_sale_reserves_only_joint_ambiguity(self):
        self.owner("a", self.filled("a", "2026-12-10", "Buy", 1000))
        self.owner("b", self.filled("b", "2026-12-10", "Buy", 500))
        self.filled("manual", "2026-12-11", "Sell", 100)
        p = self.positions(1400)
        self.assertEqual(p["allocations"], {"strategy/a": 900, "strategy/b": 400})
        self.assertEqual(p["unattributed_exit_shares"], {"strategy/a": 100, "strategy/b": 100})
        self.assertEqual((p["disputed_quantity"], p["unmanaged_quantity"]), (100, 0))

    def test_missing_balance_and_full_unlinked_sale_do_not_capture_new_owner(self):
        self.owner("old", self.filled("old", "2026-12-09", "Buy", 1000))
        self.filled("manual", "2026-12-10", "Sell", 1000)
        self.assertIsNone(self.positions(None)["managed_quantity"])
        self.owner("new", self.filled("new", "2026-12-16", "Buy", 1000))
        p = self.positions(1000)
        self.assertEqual(p["allocations"], {"strategy/old": 0, "strategy/new": 1000})
        self.assertEqual(p["unattributed_exit_shares"], {"strategy/old": 1000})


class HistoricalTrade(unittest.TestCase):
    def test_rolled_back_plan_at_reused_sequence_never_enters_committed_cache(self):
        f = lifecycle.Lifecycle()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.create()
        with f.r._journal.connection(readonly=True) as con:
            f.r._trades(con)["p"].ended = "LOCAL_COPY"
            self.assertFalse(f.r._trades(con)["p"].ended)
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with f.r._transaction() as con:
                f.r._trade_event(con, "p", "end", reason="SPECULATIVE")
                self.assertEqual(f.r._trades(con)["p"].ended, "SPECULATIVE")
                raise RuntimeError("abort")
        f.change("arm")
        with f.r._journal.connection(readonly=True) as con:
            t = f.r._trades(con)["p"]
            self.assertTrue(t.authorized)
            self.assertFalse(t.ended)

    def test_all_tp_filled_before_end_event_preserves_partial_and_live_entry(self):
        f = lifecycle.Lifecycle()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.create(quantity=100, targets=[dict(limit_price="110", quantity=100)])
        f.change("arm")
        f.publish()
        f.pump()
        f.fill("O0001", 40, 40)
        f.pump()
        f.fill("O0002", 40, 0)
        partial = f.r.trade_status("p")
        self.assertFalse(partial["history_only"])
        self.assertTrue(partial["has_outstanding_orders"])
        f.fill("O0001", 60, 60)
        f.pump()
        f.fill("O0003", 60, 0)
        # Reproduce the older event shape with no explicit end record.
        with f.r._journal.connection(readonly=True) as con:
            from execution_runtime.trade_plan import replay
            records = [(at, e) for at, e in f.r._trade_records(con) if e["action"] != "end"]
            plans = replay(records)
            self.assertFalse(plans["p"].stopped or plans["p"].ended)
        with patch.object(f.r, "_trades", return_value=plans):
            p = f.r.trade_status("p")
            self.assertEqual((p["entry_filled"], p["managed_quantity"], p["history_only"]), (100, 0, True))
            self.assertFalse(p["protection_enabled"] or p["has_outstanding_orders"])
            self.assertNotIn("p", [s["strategy_id"] for s in f.r.protection_catalog()["strategies"]])

    def test_status_catalog_refresh_tick_and_reopen(self):
        f = lifecycle.Lifecycle()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.create(quantity=23, targets=[])
        f.change("arm")
        f.publish()
        f.pump()
        f.fill("O0001", 23, 23)
        f.tick("79")
        f.pump()
        f.fill("O0002", 23, 0)
        for _ in range(2):
            p = f.r.trade_status("p")
            self.assertTrue(p["history_only"])
            self.assertFalse(p["protection_enabled"] or p["has_outstanding_orders"])
            self.assertNotIn("p", [s["strategy_id"] for s in f.r.protection_catalog()["strategies"]])
            with patch.object(f.r, "_wake_strategies") as wake:
                f.r.trade_market("p", dict(p["market_evidence"], targets={"90": False}))
                f.tick("77")
                wake.assert_not_called()
            f.r.close()
            f.open()
            f.r.query()
        self.assertEqual(len(f.broker.attempts), 2)
