"""InventorySum(B) classification; no native import/login or broker mutations."""
import ast
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from execution_runtime.kgi import inventory_categories
from execution_runtime.read_projection import inventory_projection
from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession, Frame


def row(**changes):
    return {"Symbol": "TEST", "Account": ACCOUNT, "BrokerID": "fixture",
            **{field + suffix: "0" for field in ("NETQTY", "SALEQTY", "AORDQTY")
               for suffix in ("0", "9", "3", "4", "5")}, **changes}


def project(rows, columns=None, **changes):
    args = dict(account_id=ACCOUNT, queried_at=NOW.isoformat(),
                received_at=NOW.isoformat(), date_matches=True)
    args.update(changes)
    parts = inventory_categories(rows, set(row()) if columns is None else columns, **args)
    return asdict(inventory_projection({"categories": parts}))


class BrokerInventoryTests(unittest.TestCase):
    def test_zero_is_observed_in_each_category_but_not_complete_empty(self):
        for name, part in project([row()]).items():
            # A bare legacy credit frame has no packet proof of even a zero.
            expected = 0 if name == "cash" else None
            self.assertEqual(part["items"][0]["reported_total_shares"], expected)
            self.assertEqual(part["items"][0]["closeable_shares"], expected)
            self.assertEqual(part["items"][0]["orderable_shares"], expected)
            self.assertEqual(part["quality"], "PARTIAL")
            self.assertTrue(part["account_verified"])
            self.assertFalse(part["complete"])
            self.assertIsNone(part["empty_confirmed"])
            self.assertIsNone(part["source_as_of"])
            self.assertIsNone(part["items"][0]["sellable_shares"])

    def test_credit_survives_zero_cash_and_short_is_liability(self):
        result = project([row(NETQTY3="1000", NETQTY4="2000", SALEQTY4="800", AORDQTY4="600")])
        self.assertEqual(result["cash"]["items"][0]["reported_total_shares"], 0)
        self.assertEqual(result["margin"]["items"][0]["reported_quantity"], 1000)
        self.assertIsNone(result["margin"]["items"][0]["reported_total_shares"])
        short = result["short_selling"]
        self.assertEqual(short["direction"], "SHORT_LIABILITY")
        self.assertEqual(short["quantity_unit"], "UNVERIFIED")
        self.assertEqual(short["items"][0]["reported_quantity"], 2000)
        self.assertEqual(short["items"][0]["reported_closeable_quantity"], 800)
        self.assertEqual(short["items"][0]["reported_orderable_quantity"], 600)
        self.assertIsNone(short["items"][0]["reported_total_shares"])
        self.assertIsNone(short["items"][0]["closeable_shares"])
        self.assertIsNone(short["items"][0]["orderable_shares"])

    def test_odd_cash_ceiling_is_max_never_sum(self):
        for cash, odd, expected in ((0, 120, 120), (120, 120, 120), (1120, 120, 1120)):
            result = project([row(NETQTY0=cash, NETQTY9=odd)])["cash"]["items"][0]
            self.assertEqual(result["holding_upper_bound_shares"], expected)
            self.assertEqual(result["odd_shares"], odd)

    def test_schema_drift_is_category_local(self):
        for category, field in (("cash", "NETQTY0"), ("margin", "NETQTY3"), ("short_selling", "NETQTY4")):
            result = project([row()], set(row()) - {field})
            self.assertIsNone(result[category]["items"])
            self.assertEqual(result[category]["quality"], "UNKNOWN")
            self.assertTrue(all(p["items"] is not None for k, p in result.items() if k != category))

    def test_malformed_quantities_do_not_coerce_to_zero(self):
        for field, category in (("NETQTY0", "cash"), ("NETQTY3", "margin"), ("NETQTY4", "short_selling")):
            for bad in (None, "", "NaN", "Infinity", -1, "0.1", True):
                with self.subTest(field=field, bad=bad):
                    result = project([row(**{field: bad})])[category]
                    self.assertIsNone(result["items"])
                    self.assertEqual(result["quality"], "UNKNOWN")
        result = project([row(SALEQTY3=None)])["margin"]
        self.assertIsNone(result["items"][0]["closeable_shares"])
        self.assertIn("INVENTORY_FIELD_UNAVAILABLE:SALEQTY3", result["reasons"])

    def test_account_duplicate_and_time_rejection(self):
        for rows in ([row(Account="foreign")], [row(Account=None)], [row(), row()]):
            self.assertTrue(all(p["items"] is None for p in project(rows).values()))
        for kwargs in ({"date_matches": False}, {"received_at": "invalid"},
                       {"received_at": "2026-10-28T02:00:00+00:00"}, {"queried_at": "2026-10-29T02:00:00"}):
            self.assertTrue(all(p["items"] is None for p in project([row()], **kwargs).values()))

    def test_account_scoped_frame_without_identity_columns_remains_usable(self):
        scoped = {k: v for k, v in row().items() if k not in {"Account", "BrokerID"}}
        for account in (ACCOUNT, "SELECTED"):
            for name, part in project([scoped], set(scoped), account_id=account).items():
                self.assertEqual(part["quality"], "PARTIAL")
                self.assertEqual(part["account_basis"], "SELECTED_SESSION")
                self.assertEqual(part["items"][0]["reported_total_shares"], 0 if name == "cash" else None)
        # BrokerID is retained as a schema fact, not compared with private SDK state.
        self.assertIsNotNone(project([row(BrokerID="other-format")])["cash"]["items"])

    def test_empty_frame_not_missing_frame_or_missing_rows(self):
        for part in project([]).values():
            self.assertEqual(part["items"], ())
            self.assertFalse(part["complete"])
            self.assertIsNone(part["empty_confirmed"])
        partial = project([row(), row(Symbol="OTHER", NETQTY3=None)])["margin"]
        self.assertEqual(len(partial["items"]), 1)
        self.assertEqual(partial["row_count"], 2)
        self.assertFalse(partial["complete"])

    def test_real_owner_readback_uses_one_inventory_call_no_writes_or_effects(self):
        sdk = FakeSession()
        calls = []
        sdk.Account._broker_id = "fixture"
        sdk.Account.InventorySum = lambda mode: (calls.append(mode) or Frame([row(NETQTY3=1000)], set(row())))
        with TemporaryDirectory() as temp:
            runtime = ExecutionRuntime(Path(temp) / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
                session_factory=sdk.binding, clock=lambda: NOW, strategy_effects=False)
            runtime.start()
            try:
                with runtime._journal.connection(readonly=True) as con:
                    before = list(map(tuple, con.execute("SELECT * FROM journal")))
                calls.clear()
                with patch.object(runtime.session, "start", side_effect=AssertionError("no login")):
                    result = runtime.readback()
                self.assertEqual(calls, ["B"])
                self.assertIsNone(result["inventory"]["margin"]["items"][0]["reported_total_shares"])
                self.assertEqual(result["inventory"]["margin"]["items"][0]["reported_quantity"], 1000)
                with runtime._journal.connection(readonly=True) as con:
                    self.assertEqual(before, list(map(tuple, con.execute("SELECT * FROM journal"))))
                self.assertEqual(sdk.broker.attempts, [])
                self.assertEqual(sdk.broker.cancels, [])
                sdk.Account.InventorySum = lambda mode: None
                failed = runtime.readback()["inventory"]
                self.assertTrue(all(p["items"] is None for p in failed.values()))
            finally:
                runtime.close()

    def test_installed_sdk_has_documented_credit_fields_and_idle_collection(self):
        path = Path(__file__).resolve().parents[2] / ".venv-kgi/Lib/site-packages/kgisuperpy/trading/Order.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "InventorySum")
        doc = ast.get_docstring(method)
        for field in ("NETQTY0", "NETQTY9", "NETQTY3", "NETQTY4", "SALEQTY3", "AORDQTY4"):
            self.assertIn(field, doc)
        self.assertIn("last_data_time", ast.unparse(method))


if __name__ == "__main__":
    unittest.main()
