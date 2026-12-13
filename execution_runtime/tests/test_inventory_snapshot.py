import ast
import json
import unittest
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

from execution_runtime.application import ExecutionApplication
from execution_runtime.control import request_control
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.service import handle, requires_effect_slot
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession, Frame
from .test_native_prices import tick


def row(**fields):
    return {"Account": ACCOUNT, "BrokerID": "private-branch", "Symbol": "2303",
            "QUNIT": "1000", "NETQTY0": "0", "NETQTY9": "0", "NETQTY3": "0",
            "NETQTY4": "1", "AVG_PRICE4": "48.120", "ORI_GPRICE4": "48",
            "SALEQTY4": "3", "AORDQTY4": "2", "Private": "do-not-export", **fields}


class BoundQuery:
    _account = ACCOUNT
    _broker_id = "private-branch"

    def __init__(self):
        self.details = [[row()]]
        self.calls = []
        self.pause = None
        self.failure = False

    def inventory(self, mode):
        self.calls.append(mode)
        self._p = [{"Code": "MS0000", "Detail": deepcopy(rows)} for rows in self.details]
        if self.pause:
            self.pause()
        if self.failure:
            raise ValueError("do-not-export")
        rows = [dict(item) for batch in self.details for item in batch] if self.details[0] else []
        for item in rows:
            item["ORI_PRICE4"] = item.pop("ORI_GPRICE4")
        return Frame(rows, set(rows[0]) if rows else {"Symbol"})


class InventorySnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sdk = FakeSession()
        self.query = BoundQuery()
        self.sdk.Account.InventorySum = self.query.inventory
        self.runtime = ExecutionRuntime(Path(temp.name) / "journal.sqlite", account_id=ACCOUNT,
            trade_date=DAY, session_factory=self.sdk.binding, clock=lambda: NOW, native_prices=True,
            strategy_effects=False)
        self.sdk.Quote = SimpleNamespace(set_cb_all=lambda cb: None, subscribe_all=lambda *a, **k: None)
        self.runtime.start()
        self.addCleanup(self.runtime.close)
        self.app = ExecutionApplication(self.runtime)
        self.query.calls.clear()

    def call(self, operation="inventory-snapshot"):
        result, stop = handle(self.runtime, self.app, {"operation": operation}, simulation=False, loaded="test")
        self.assertFalse(stop)
        return result

    def refresh(self):
        return self.call("inventory-refresh")

    def test_scoped_subtotal_adds_quote_needs_without_promoting_a_balance_or_a_sale(self):
        from execution_runtime.inventory import inventory_price_demands

        self.query.details = [[row(NETQTY4="0")]]
        valid = {"STOCK": "2303", "OTYPE": "0", "RQTY": "55", "QUNIT": "1000"}
        rows = [valid, dict(valid, STOCK="2330", RQTY="1500"),
                dict(valid, STOCK="2603", OTYPE="3"), dict(valid, STOCK="2454", Account="other"),
                dict(valid, STOCK="2327"), dict(valid, STOCK="2327"), dict(valid, STOCK="0050", RQTY="0")]

        def subtotal(owner, mode):
            items = rows if mode == "M" else [dict(valid, STOCK="3711")]
            owner._px = [{"Code": "MS0000", "Detail1": items, "Detail2": [], "Detail3": []}]
            return Frame(items, valid)

        self.sdk.Account.Inventory = subtotal.__get__(self.query)
        receipt = self.refresh()
        demands = receipt["price_demands"]
        self.assertEqual({(d["symbol"], d["position_type"], d["odd_lot"]) for d in demands},
                         {("2303", "cash", True), ("2330", "cash", False), ("2603", "margin", False)})
        self.assertTrue(all(d["reason"] == "actual_held" for d in demands))
        self.assertFalse(receipt["complete"])
        self.assertEqual({p["symbol"] for p in receipt["positions"]}, {"2303"})
        cash = next(p for p in receipt["positions"] if p["position_type"] == "cash")
        self.assertFalse(cash["quantity_verified"])
        self.assertIn("CASH_SUBTOTAL_CONFLICT", cash["reason_codes"])
        self.runtime._watch_strategy_prices()
        monitor = self.runtime.holding_monitor()
        self.assertEqual(monitor["registered_held_quote_count"], 3)
        self.assertEqual(monitor["qualified_held_quote_count"], 0)
        self.assertEqual(self.sdk.broker.attempts, [])
        self.assertEqual(self.sdk.broker.cancels, [])
        report = next(r for r in receipt["inventory_cross_check"] if r["requested_ftype"] == "M")
        for changes in ({"bound": False}, {"account_ref": "different"}, {"session_generation": -1},
                        {"trade_date": "2000-01-01"}, {"status": "unavailable"}, {"source": "Account.Inventory(D)"},
                        {"received_at": (NOW + timedelta(seconds=1)).isoformat()},
                        {"acquisition_started_at": (NOW - timedelta(seconds=1)).isoformat()}):
            invalid = dict(receipt, inventory_cross_check=[dict(report, **changes)])
            self.assertEqual(inventory_price_demands(invalid, None), [])
        self.assertTrue(all(x["reason"] == "last_observed" for x in inventory_price_demands(invalid, receipt)))
        credit = dict(report, requested_ftype="M1", source="Account.Inventory(M1)")
        needs = inventory_price_demands(dict(receipt, inventory_cross_check=[credit]), None)
        self.assertEqual([(x["symbol"], x["source"]) for x in needs], [("2603", "Account.Inventory(M1)")])
        self.assertEqual(inventory_price_demands(dict(receipt, inventory_cross_check=[report, credit]), None), demands)

    def test_subtotal_missing_price_keeps_unknown_cost_and_existing_summary_cost(self):
        self.query.details = [[row(NETQTY0="1010", NETQTY9="10"),
                               row(Symbol="2330", NETQTY0="1010", AVG_PRICE0="55")]]

        def subtotal(owner, mode):
            rows = [{"STOCK": symbol, "OTYPE": "0", "RQTY": "1010"} for symbol in ("2303", "2330")]
            owner._px = [{"Code": "MS0000", "Detail1": rows, "Detail2": [], "Detail3": []}]
            return Frame(rows, rows[0])

        self.sdk.Account.Inventory = subtotal.__get__(self.query)
        receipt = self.refresh()
        cash = {p["symbol"]: p for p in receipt["positions"] if p["position_type"] == "cash"}
        self.assertEqual(cash["2303"]["quantity"], 1010)
        self.assertIn("COST_UNKNOWN", cash["2303"]["reason_codes"])
        self.assertIsNone(cash["2303"]["average_cost"])
        self.assertEqual(cash["2330"]["average_cost"], "55")
        self.assertEqual(cash["2330"]["cost_basis"], "AVG_PRICE0")
        self.assertEqual(len([d for d in receipt["price_demands"] if d["position_type"] == "cash"]), 2)

    def test_prior_odd_and_mixed_balances_require_subtotal_not_max(self):
        self.query.details = [[row(NETQTY0="1020", NETQTY9="20", R_QTY0="1020", R_QTY9="20")]]
        self.assertIsNone(self.refresh()["positions"][0]["quantity"])
        for total in (1020, 1040):
            def subtotal(owner, mode):
                rows = [{"STOCK":"2303","OTYPE":"0","RQTY":str(total),"PRICE":"50"}] if mode=="M" else []
                owner._px = [{"Code":"MS0000","Detail1":rows,"Detail2":[],"Detail3":[]}]
                return Frame(rows, ["STOCK","OTYPE","RQTY","PRICE"])
            self.sdk.Account.Inventory = subtotal.__get__(self.query)
            item = self.refresh()["positions"][0]
            self.assertEqual((item["quantity"],item["quantity_basis"]), (total,"Inventory.RQTY"))

    def test_mirrored_today_requires_exact_scoped_deals_without_subtotal(self):
        from execution_runtime.inventory import resolve_cash_overlap
        self.query.details = [[row(NETQTY0="20",NETQTY9="20",R_QTY0="0",R_QTY9="0",
                                   I_MATQTY0="20",I_MATQTY9="20",O_MATQTY0="0",O_MATQTY9="0")]]
        receipt = self.refresh()
        self.assertIsNone(receipt["positions"][0]["quantity"])
        fill = dict(symbol="2303",position_type="cash",quantity_unit="SHARES",quantity_shares=20,
                    lot="Odd",action="Buy",fill_id="exact",report_at=receipt["acquisition_started_at"],
                    **{k:receipt[k] for k in ("account_ref","trade_date","session_generation")})
        for changes in (dict(account_ref="different"),dict(lot="Common"),dict(trade_date="2026-10-28"),
                        dict(quantity_shares=19),dict(report_at=(NOW+timedelta(seconds=1)).isoformat())):
            receipt["fill_evidence"]=[dict(fill,**changes)]
            resolve_cash_overlap(receipt)
            self.assertIsNone(receipt["positions"][0]["quantity"])
        receipt["fill_evidence"]=[fill,fill]
        resolve_cash_overlap(receipt)
        self.assertEqual(receipt["positions"][0]["quantity"],20)


    def test_b_mode_packet_frame_and_partial_local_quantity(self):
        receipt = self.refresh()
        self.assertEqual(self.query.calls, ["B", "A"])
        self.assertFalse(receipt["complete"])
        self.assertIsNone(receipt["source_as_of"])
        short = next(r for r in receipt["positions"] if r["position_type"] == "short_selling")
        self.assertEqual((short["side"], short["quantity"], short["quantity_unit"]), ("short", None, None))
        self.assertEqual(short["reported_quantity"], 1)
        self.assertTrue(short["reported_quantity_verified"])
        self.assertFalse(short["quantity_verified"])
        self.assertIn("CREDIT_QUANTITY_UNIT_UNVERIFIED", short["reason_codes"])
        lot = next(p for p in receipt["lot_cross_check"]["positions"] if p["position_type"] == "short_selling")
        self.assertEqual(lot["candidate_quantity_shares"], 1000)
        self.assertFalse(lot["qualified"])
        self.assertEqual(short["average_cost"], "48.120")
        self.assertEqual(short["raw"]["QUNIT"], "1000")
        self.assertEqual(short["raw"]["ORI_PRICE4"], "48")
        self.assertEqual(receipt["evidence"]["packets"][0]["rows"][0]["fields"]["ORI_GPRICE4"], "48")
        for secret in (ACCOUNT, "private-branch", "do-not-export"):
            self.assertNotIn(secret, json.dumps(receipt))
        self.query.details = [[], [row()]]
        empty = self.refresh()
        self.assertFalse(empty["complete"])
        self.assertEqual(empty["positions"], [])
        self.assertIn("SDK_PACKET_FRAME_ROW_COUNT_MISMATCH", empty["reason_codes"])
        self.assertEqual(empty["account_ref"], receipt["account_ref"])

    def test_cache_is_atomic_offline_and_does_not_enter_foreground(self):
        self.assertFalse(requires_effect_slot({"operation": "inventory-snapshot"}))
        self.assertTrue(requires_effect_slot({"operation": "inventory-refresh"}))
        first = self.refresh()
        entered, release = Event(), Event()
        self.query.pause = lambda: (entered.set(), release.wait(3))
        thread = Thread(target=self.refresh)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            with patch.object(self.runtime, "foreground_operation", side_effect=AssertionError), \
                 patch.object(self.runtime, "query", side_effect=AssertionError):
                self.assertEqual(self.call()["snapshot_id"], first["snapshot_id"])
        finally:
            release.set()
            thread.join(4)
        second = self.call()
        self.assertGreater(second["snapshot_seq"], first["snapshot_seq"])
        self.runtime.session.disconnected.set()
        self.assertFalse(self.call()["session_current"])
        self.assertEqual(self.call()["snapshot_id"], second["snapshot_id"])
        self.assertEqual(self.call()["ticks"], [])
        self.assertEqual(self.query.calls, ["B", "A", "B", "A"])

    def test_public_desk_readback_keeps_raw_credit_separate_and_does_not_change_guard(self):
        prior = self.runtime._cash_inventory
        self.sdk.Account.Inventory = lambda mode: self.fail("desk GET must not request extra checks")
        response = self.call("readback")
        self.assertEqual(self.query.calls, ["B"])
        part = response["inventory"]["short_selling"]
        self.assertEqual(part["quantity_unit"], "UNVERIFIED")
        self.assertEqual(part["account_ref"], self.call()["account_ref"])
        self.assertEqual(part["snapshot_id"], self.call()["snapshot_id"])
        self.assertEqual(part["received_at"], self.call()["inventory_sum_received_at"])
        item, = part["items"]
        self.assertEqual(item["reported_quantity"], 1)
        self.assertTrue(item["reported_quantity_verified"])
        self.assertIn("CREDIT_QUANTITY_UNIT_UNVERIFIED", item["reason_codes"])
        for key in ("reported_total_shares", "holding_upper_bound_shares", "closeable_shares",
                    "orderable_shares", "sellable_shares"):
            self.assertIsNone(item[key])
        self.assertEqual(response["inventory"]["margin"]["items"][0]["reported_total_shares"], 0)
        self.assertEqual(response["inventory"]["cash"]["quantity_unit"], "SHARES")
        self.assertIs(self.runtime._cash_inventory, prior)
        self.assertEqual(self.sdk.broker.attempts, [])
        self.assertNotIn("private-branch", json.dumps(response))

    def test_installed_inventory_method_replay_without_login_or_native_library(self):
        # Exercise the installed SDK's exact Python DataFrame conversion against synthetic packets.
        import pandas
        source = Path(__file__).resolve().parents[2] / ".venv-kgi/Lib/site-packages/kgisuperpy/trading/Order.py"
        method, = (n for n in ast.walk(ast.parse(source.read_text(encoding="utf-8-sig")))
                   if isinstance(n, ast.FunctionDef) and n.name == "InventorySum")
        now = iter(range(100))
        namespace = {"pd": pandas, "time": SimpleNamespace(time=lambda: next(now), sleep=lambda _: None)}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "installed-sdk-inventory", "exec"), namespace)
        transport = source.parents[1] / "pushClient/pyTradeCom.py"
        lower, = (n for n in ast.walk(ast.parse(transport.read_text(encoding="utf-8-sig")))
                  if isinstance(n, ast.FunctionDef) and n.name == "RetrieveWsInventorySum")
        sent = []
        def send(owner, mode, broker, account, symbol):
            self.assertEqual((owner, broker, account, symbol), (self, b"private-branch", ACCOUNT.encode(), b""))
            sent.append(mode)
            self.query._p.extend({"Code": "MS0000", "Detail": rows} for rows in self.query.details)
        namespace["libTradeCom"] = SimpleNamespace(pyTradeCom_RetrieveWsInventorySum=send)
        exec(compile(ast.Module(body=[lower], type_ignores=[]), "installed-sdk-transport", "exec"), namespace)
        self.query._Order = SimpleNamespace(Obj=self)
        self.query._Order.RetrieveWsInventorySum = namespace["RetrieveWsInventorySum"].__get__(self.query._Order)
        self.sdk.Account.InventorySum = namespace["InventorySum"].__get__(self.query)
        self.query.details = [[row(NETQTY4=1)], [row(Symbol="0050", NETQTY4="0")]]
        first = self.refresh()
        short = next(r for r in first["positions"] if r["position_type"] == "short_selling")
        self.assertEqual(sent, [b"B", b"A"])
        self.assertTrue(first["evidence"]["retrieve_method"]["loaded_method_sha256"])
        self.assertFalse(first["evidence"]["wire_ftype_verified"])
        self.assertEqual(short["reported_quantity"], 1)
        self.assertFalse(short["quantity_verified"])
        self.assertEqual(first["evidence"]["packets"][0]["rows"][0]["field_types"]["NETQTY4"], "int")
        self.assertIn("ORI_PRICE4", first["evidence"]["frame_columns"])
        self.query._p.append({"Code": "MS0000", "Detail": [row(Symbol="2330")]})
        self.assertEqual(self.call()["evidence"], first["evidence"])
        self.query.details = [[], [row()]]
        second = self.refresh()
        self.assertEqual(second["positions"], [])
        self.assertIn("SDK_PACKET_FRAME_ROW_COUNT_MISMATCH", second["reason_codes"])
        self.assertEqual(second["price_demands"][0]["reason"], "last_observed")

    def test_lot_cross_check_requires_matching_units_account_and_success_and_keeps_raw(self):
        original = self.query.inventory
        def query(owner, mode):
            owner.details = [[row(QUNIT="1000" if mode == "B" else mismatch,
                                  NETQTY0="1000" if mode == "B" else "1",
                                  R_QTY4="2", O_MATQTY4="3", ASSET_REAL="45000")]]
            frame = original(mode)
            if mode == "A":
                owner._p[0].update(Code=code, Account=account)
            return frame
        self.sdk.Account.InventorySum = query.__get__(self.query)
        for mismatch, code, account, valid in (("1000", "MS0000", ACCOUNT, True), ("100", "MS0000", ACCOUNT, False),
                                               ("1000", "MS9999", ACCOUNT, False), ("1000", "MS0000", "foreign", False)):
            with self.subTest(unit=mismatch, code=code, valid=valid):
                receipt = self.refresh()
                cash, margin, short = receipt["lot_cross_check"]["positions"]
                self.assertEqual(cash["qualified"], valid)
                self.assertEqual(short["candidate_quantity_shares"], 1000 if valid else None)
                self.assertFalse(short["qualified"])
                self.assertEqual(short["raw"]["R_QTY4"], "2")
                self.assertEqual(receipt["positions"][2]["raw"]["ASSET_REAL"], "45000")
                self.assertIsNone(receipt["positions"][2]["quantity"])
                self.assertTrue(receipt["positions"][1]["quantity_verified"])
                self.assertEqual(receipt["positions"][1]["quantity"], 0)
                self.assertEqual(margin["reported_quantity"], 0)
        self.assertNotIn("foreign", json.dumps(receipt))

    def test_authenticated_inventory_response_keeps_full_account_evidence(self):
        self.query.details = [[row(Symbol=str(1000 + index)) for index in range(400)]]
        payload = {"ok": True, "result": self.refresh()}
        body = json.dumps(payload).encode()
        self.assertGreater(len(body), 1024 * 1024)
        with patch("execution_runtime.ipc.Client") as client, patch("execution_runtime.ipc.authenticate"):
            connection = client.return_value.__enter__.return_value
            connection.recv_bytes.side_effect = lambda limit=None: body if limit is None or len(body) <= limit else None
            self.assertEqual(request_control({"operation": "inventory-snapshot"}), payload)
            connection.recv_bytes.assert_called_once_with()

    def test_conflicts_isolate_only_affected_key(self):
        self.query.details = [[row(NETQTY3="4"), row(NETQTY3="4", NETQTY4="2"),
                               row(Symbol="2330", NETQTY9="9", NETQTY4="0"),
                               row(Symbol="3711", NETQTY9="3", NETQTY0="1000", NETQTY4="1.5"),
                               row(Symbol="0050", Account="not-selected", NETQTY4="100"),
                               row(Symbol="3105", AVG_PRICE4=None)]]
        result = self.refresh()
        by_key = {(p["symbol"], p["position_type"]): p for p in result["positions"]}
        self.assertFalse(by_key["2303", "short_selling"]["quantity_verified"])
        self.assertEqual(by_key["2303", "margin"]["reported_quantity"], 4)
        self.assertTrue(by_key["2303", "margin"]["reported_quantity_verified"])
        self.assertEqual(by_key["2330", "cash"]["quantity"], 9)
        self.assertTrue(by_key["2330", "cash"]["odd_lot_only"])
        self.assertIsNone(by_key["3711", "cash"]["quantity"])
        self.assertFalse(by_key["3711", "short_selling"]["quantity_verified"])
        self.assertFalse(by_key["0050", "short_selling"]["account_verified"])
        self.assertTrue(by_key["3105", "short_selling"]["reported_quantity_verified"])
        self.assertIsNone(by_key["3105", "short_selling"]["average_cost"])
        self.assertNotIn("not-selected", json.dumps(result))

    def test_later_error_packet_with_detail_does_not_authorize_the_failed_row(self):
        self.query.details = [[row()], [row(Symbol="3711")]]
        self.query.pause = lambda: self.query._p[1].update(Code="MS9999", CodeDesc="do-not-export")
        result = self.refresh()
        self.assertIn("SDK_PACKET_INVALID", result["reason_codes"])
        self.assertNotIn("do-not-export", json.dumps(result))
        shorts = {item["symbol"]: item for item in result["positions"] if item["position_type"] == "short_selling"}
        self.assertTrue(shorts["2303"]["reported_quantity_verified"])
        self.assertFalse(shorts["3711"]["reported_quantity_verified"])
        self.assertFalse(shorts["3711"]["positive_observed"])

    def test_failed_packet_cannot_supply_common_units_and_issues_are_scoped(self):
        deal = {"Account": ACCOUNT, "BrokerId": "private-branch", "TradeDate": DAY.replace("-", ""),
                "OrderNo": "order-x", "MarketNo": "fill-x", "CNT": "line-1", "StockID": "2303",
                "OrdLot": "0", "OrdClass": "4", "Side": "B", "DealQty": "1", "Price": "48",
                "ReportTime": "095959"}
        self.sdk.broker.deal_rows = [deal, dict(deal, StockID="3711", MarketNo="two"),
                                     dict(deal, StockID="3105", MarketNo="three", ReportTime="bad")]
        self.runtime.session.query()
        self.query.details = [[row()], [row(Symbol="3711")]]
        self.query.pause = lambda: self.query._p[1].update(Code="MS9999")
        receipt = self.refresh()
        self.assertEqual([x["symbol"] for x in receipt["fill_evidence"]], ["2303"])
        self.assertEqual({(i["symbol"], i["position_type"]) for i in receipt["fill_issues"]},
                         {("3711", "short_selling"), ("3105", "short_selling")})

    def test_explicit_cross_check_keeps_independent_detail_packets_without_overwriting_b(self):
        import pandas
        source = Path(__file__).resolve().parents[2] / ".venv-kgi/Lib/site-packages/kgisuperpy/trading/Order.py"
        method, = (n for n in ast.walk(ast.parse(source.read_text(encoding="utf-8-sig")))
                   if isinstance(n, ast.FunctionDef) and n.name == "Inventory")
        now = iter(range(100))
        namespace = {"pd": pandas, "time": SimpleNamespace(time=lambda: next(now), sleep=lambda _: None)}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "installed-sdk-detail", "exec"), namespace)
        detail = {"STOCK": "2303", "OTYPE": "4", "QTY": "500", "QTY0": "1000", "QUNIT": "1000",
                  "RQTY": "1000", "PRICE": "49", "ORI_PRICE": "48", "TDATE": "20261028",
                  "TERMSEQNO": "do-not-export", "Account": ACCOUNT}
        def send(mode, broker, account, symbol, dtype):
            self.assertEqual((broker, account, symbol, dtype), ("private-branch", ACCOUNT, "", "A"))
            self.query.calls.append(mode)
            self.query._px.append({"Code": "MS0000", "Detail1": [], "Detail2": [], "Detail3": [detail]})
            if mode == "D1":
                self.query._px.append({"Code": "MS9999", "Detail1": [], "Detail2": [dict(detail, STOCK="3711")], "Detail3": []})
        self.query._Order = SimpleNamespace(RetrieveWsInventory=send)
        self.sdk.Account.Inventory = namespace["Inventory"].__get__(self.query)
        self.runtime._refresh_cash_inventory()
        self.assertEqual(self.call()["inventory_cross_check"][0]["requested_ftype"], "M")
        result = self.refresh()
        self.assertEqual(self.query.calls, ["B", "M", "B", "A", "M1", "D1", "M", "D"])
        self.assertEqual(self.call()["inventory_cross_check"], result["inventory_cross_check"])
        self.assertEqual(next(i for i in result["positions"] if i["position_type"] == "short_selling")["reported_quantity"], 1)
        summary, details, merged, merged_detail = result["inventory_cross_check"]
        self.assertEqual([merged["requested_ftype"], merged_detail["requested_ftype"]], ["M", "D"])
        self.assertEqual(summary["account_ref"], result["account_ref"])
        self.assertIsNone(summary["source_as_of"])
        self.assertEqual(summary["rows"][0]["quantity_shares"], 1000)
        self.assertTrue(summary["rows"][0]["qualified"])
        self.assertEqual(summary["rows"][0]["position_type"], "short_selling")
        self.assertEqual(summary["packets"][0]["Detail3"][0]["fields"]["QTY"], "500")
        self.assertFalse(details["complete"])
        self.assertFalse(details["rows"][0]["qualified"])
        self.assertTrue(details["rows"][1]["qualified"])
        self.assertNotIn("do-not-export", json.dumps(result))

    def test_reconcile_with_positive_credit_reads_only_one_bound_m_and_keeps_b(self):
        detail = {"STOCK": "2303", "OTYPE": "4", "QTY": "0", "QTY0": "1000", "QUNIT": "1000",
                  "RQTY": "1000", "PRICE": "49", "ORI_PRICE": "48", "TDATE": "20261028"}
        def query(owner, mode):
            owner.calls.append(mode)
            owner._px = [{"Code": "MS0000", "Detail1": [detail], "Detail2": [], "Detail3": []}]
            return Frame([detail], detail)
        self.sdk.Account.Inventory = query.__get__(self.query)
        self.runtime.session._binding = replace(self.runtime.session._binding, cash_inventory_required=True)
        self.sdk.Account.OrderReport = lambda: Frame([], {"OrderNo", "TradeDate", "StockID", "Qty", "Side"})
        self.assertEqual(self.runtime.query()["status"], "AVAILABLE")
        result = self.call()
        self.assertEqual(self.query.calls, ["B", "M"])
        self.assertIsNone(result["lot_cross_check"])
        m, = result["inventory_cross_check"]
        line, = m["rows"]
        self.assertEqual(m["requested_ftype"], "M")
        self.assertTrue(line["qualified"])
        self.assertEqual(line["account_basis"], "SELECTED_SDK_SESSION_BINDING")
        self.assertFalse(line["row_account_echo"])
        self.assertEqual(line["quantity_shares"], 1000)
        self.assertEqual(result["positions"][2]["reported_quantity"], 1)
        self.assertIsNone(result["positions"][2]["quantity"])
        self.query.details = [[row(NETQTY4="0")]]
        self.runtime.query()
        self.assertEqual(self.query.calls, ["B", "M", "B"])
        self.assertEqual(self.call()["inventory_cross_check"], [])
        self.query.details = [[row(NETQTY4="1")]]
        self.runtime._refresh_cash_inventory()  # execution-only guard
        self.assertEqual(self.query.calls, ["B", "M", "B", "B", "M"])
        self.assertEqual(self.sdk.broker.attempts, [])

    def test_receipt_finishes_after_last_check_b_keeps_original_clock(self):
        def query(owner, mode):
            owner._px = [{"Code": "MS0000", "Detail1": [], "Detail2": [], "Detail3": []}]
            return Frame([], {"STOCK"})
        self.sdk.Account.Inventory = query.__get__(self.query)
        times = iter(NOW + timedelta(seconds=i) for i in range(20))
        receipt = self.runtime.session.refresh_inventory(lambda: next(times))
        self.assertEqual(receipt["acquisition_started_at"], NOW.isoformat())
        self.assertEqual(receipt["inventory_sum_received_at"], (NOW + timedelta(seconds=1)).isoformat())
        self.assertGreater(receipt["received_at"], receipt["inventory_cross_check"][-1]["received_at"])
        self.assertEqual(receipt["received_at"], self.call()["received_at"])

    def test_subtotal_m_quarantines_duplicate_misaligned_wrong_account_and_failed_rows(self):
        detail = {"STOCK": "2303", "OTYPE": "4", "RQTY": "1000"}
        rows = [detail, dict(detail), dict(detail, STOCK="3105"), dict(detail, STOCK="2330", Account="other"),
                dict(detail, STOCK="3711"), dict(detail, STOCK="0050", OTYPE=""), dict(detail, STOCK="2327")]
        def query(owner, mode):
            owner._px = [{"Code": "MS0000", "Detail1": rows[:-1], "Detail2": [], "Detail3": []},
                         {"Code": "MS9999", "Detail1": rows[-1:], "Detail2": [], "Detail3": []}]
            frame = deepcopy(rows)
            frame[2]["RQTY"] = "1"
            return Frame(frame, detail)
        self.sdk.Account.Inventory = query.__get__(self.query)
        m = self.refresh()["inventory_cross_check"][2]
        self.assertEqual([r["symbol"] for r in m["rows"] if r["qualified"]], ["3711"])
        self.assertFalse(m["complete"])
        self.assertNotIn("other", json.dumps(m))

    def test_only_identifiable_same_scope_exec_reports_with_supported_units_are_retained(self):
        deal = {"Account": ACCOUNT, "BrokerId": "private-branch", "TradeDate": DAY.replace("-", ""),
                "OrderNo": "order-x", "MarketNo": "fill-x", "CNT": "line-1", "StockID": "2303",
                "OrdLot": "0", "OrdClass": "4", "Side": "B", "DealQty": "1", "Price": "48",
                "ReportTime": "095959"}
        self.sdk.broker.deal_rows = [deal, dict(deal), dict(deal, MarketNo=""),
                                     dict(deal, MarketNo="other", BrokerId="foreign"),
                                     dict(deal, MarketNo="bad"), dict(deal, MarketNo="bad", DealQty="2")]
        self.runtime.session.query()
        self.query.details = [[row(NETQTY4="0")]]
        with patch.object(self.sdk, "ExecReport", side_effect=AssertionError):
            receipt = self.refresh()
        fill, = receipt["fill_evidence"]
        self.assertEqual((fill["position_type"], fill["action"], fill["quantity_shares"]),
                         ("short_selling", "Buy", 1000))
        self.assertEqual(fill["account_ref"], receipt["account_ref"])
        self.assertEqual(fill["report_at"], DAY + "T09:59:59+08:00")
        self.assertIsNone(fill["execution_at"])
        self.assertIn("BROKER_REPORT_TIME_ONLY", fill["reason_codes"])
        self.assertNotIn("order-x", json.dumps(fill))
        self.assertNotIn("fill-x", json.dumps(fill))
        self.query.details = [[row(QUNIT=None)]]
        self.assertEqual(self.refresh()["fill_evidence"], [])
        self.sdk.broker.deal_rows = [dict(deal, OrdLot="4", DealQty="9")]
        self.runtime.session.query()
        self.assertEqual(self.refresh()["fill_evidence"][0]["quantity_shares"], 9)
        with patch.object(self.runtime.session, "generation", receipt["session_generation"] + 1):
            self.assertEqual(self.refresh()["fill_evidence"], [])
        self.assertEqual(receipt["fill_evidence"], [fill])

    def test_natural_acquisition_and_explicit_failure_do_not_change_guard_or_send_orders(self):
        self.runtime._refresh_cash_inventory()
        first = self.call()
        self.assertEqual(first["status"], "partial")
        original = self.runtime._cash_inventory
        self.query.failure = True
        with patch.object(self.sdk.Account, "OrderReport", side_effect=AssertionError) as orders:
            failed = self.refresh()
            orders.assert_not_called()
        self.assertEqual(failed["status"], "unavailable")
        self.assertNotIn("do-not-export", json.dumps(failed))
        self.assertNotIn("holdings", self.runtime._cash_inventory)
        self.assertFalse(self.runtime._current_inventory())
        self.assertEqual(self.query.calls, ["B", "B"])
        self.assertEqual(self.sdk.broker.attempts, [])
        self.assertEqual(self.sdk.broker.cancels, [])

    def test_only_same_generation_formal_progress_exports_with_fixed_inventory_receipt(self):
        first = self.refresh()
        self.runtime._watch_strategy_prices()
        view = self.call()
        self.assertEqual(view["subscriptions"][0]["reasons"], ["actual_held"])
        self.assertTrue(view["subscriptions"][0]["subscribed"])
        def emit(**changes):
            self.runtime._native_price(tick(symbol="2303", odd_lot=False, **changes),
                                       self.runtime.session.generation)
            return self.call()
        self.assertEqual(emit()["ticks"], [])
        self.assertEqual(emit(total_volume=101, simtrade=1)["ticks"], [])
        self.assertEqual(emit(total_volume=101, datetime="20261028100000")["ticks"], [])
        self.assertEqual(emit()["ticks"], [])
        fresh = emit(total_volume=101)
        trade, = fresh["ticks"]
        self.assertEqual((trade["source_symbol"], trade["time_basis"], trade["trade_date"]),
                         ("2303", "SOURCE_TIMESTAMP", DAY))
        self.assertEqual(trade["session_generation"], first["session_generation"])
        for key in ("snapshot_id", "received_at", "source_as_of", "positions", "evidence"):
            self.assertEqual(fresh[key], first[key])
        with patch.object(self.runtime.session, "generation", first["session_generation"] + 1):
            self.assertFalse(self.call()["session_current"])
            self.refresh()
            self.assertEqual(emit(total_volume=102)["ticks"], [])
            self.assertEqual(len(emit(total_volume=103)["ticks"]), 1)
