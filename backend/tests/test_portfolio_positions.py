from datetime import datetime, timedelta, timezone
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import Base, PortfolioHolding, PortfolioReceipt, StockMaster
from app.portfolio import kgi_sync, schemas, service


def position(quantity=1, kind="short_selling", symbol="2303"):
    return dict(symbol=symbol, market="tw", position_type=kind,
                side="short" if kind == "short_selling" else "long", quantity=quantity,
                quantity_unit="SHARES", average_cost=None, cost_basis=None,
                account_verified=True, quantity_verified=True, reason_codes=[],
                raw={"NETQTY4": str(quantity), "QUNIT": "1000"} if kind == "short_selling" else {})


def snapshot(seq, *rows, started=None, generation=3):
    at = started or datetime.now(timezone.utc)
    return dict(contract_version="omi.native.inventory.v1", status="partial", market="tw",
                account_ref="kgi-tw:test", startup_id="native", session_generation=generation,
                session_connected=True, snapshot_id=f"s{seq}", snapshot_seq=seq,
                acquisition_started_at=at.isoformat(), received_at=(at + timedelta(microseconds=1)).isoformat(),
                source_as_of=None, source="Account.InventorySum(B)", requested_ftype="B",
                complete=False, positions=list(rows), ticks=[], subscriptions=[],
                reason_codes=["SDK_BATCH_COMPLETENESS_UNAVAILABLE", "SOURCE_AS_OF_UNKNOWN"])


class PositionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.db.add_all([StockMaster(stock_id=s, stock_name=s, market="TWSE", instrument_type="stock")
                         for s in ("2303", "00631L")])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def apply(self, value):
        return kgi_sync.apply_native_snapshot(self.db, value)

    def test_partial_short_only_cost_unknown_and_explicit_zero(self):
        raw = snapshot(1, position())
        result = self.apply(raw)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result, self.apply(raw))
        self.assertEqual(self.db.query(PortfolioReceipt).count(), 1)
        ctx = service.get_position_context_for_scope(self.db, scope_type="stock", scope_id="2303")
        self.assertTrue(ctx["has_position_context"])
        self.assertFalse(ctx["has_entry_price"])
        self.assertEqual((ctx["position_side"], ctx["quantity"]), ("short", 1))
        self.apply(snapshot(2))
        self.assertEqual(service.list_holdings(self.db)[0]["reconciliation_status"], "not_observed")
        self.apply(snapshot(3, position(0)))
        self.assertEqual(service.list_holdings(self.db), [])

    def test_scope_closure_idempotence_conflict_and_handoff(self):
        from unittest.mock import patch
        legacy = PortfolioHolding(market="tw", symbol="00631L", position_type="legacy_unclassified",
                                  quantity=5, currency="TWD", source="kgi_superpy")
        us = PortfolioHolding(market="us", symbol="SSO", quantity=90, currency="USD")
        self.db.add_all([legacy, us])
        self.db.commit()
        first = snapshot(1, position())
        seq = self.apply(first)["revision"]
        late = snapshot(2, position(0), position(5, "cash", "00631L"))
        req = schemas.PortfolioReplacement(
            market="tw", account_ref="kgi-tw:test", operation_id="correct", expected_revision=seq,
            scope="complete_account_market", positions=[dict(symbol="2303", quantity=1000, side="short",
                                                               position_type="short_selling")],
            close_legacy=[dict(id=legacy.id, expected_revision=0)],
        )
        with patch.object(self.db, "commit", side_effect=RuntimeError("rollback")):
            with self.assertRaises(RuntimeError):
                service.replace_account(self.db, req)
        self.assertTrue(self.db.get(PortfolioHolding, legacy.id).is_active)
        self.assertEqual(self.db.query(PortfolioReceipt).count(), 1)
        applied = service.replace_account(self.db, req)
        self.assertEqual(service.replace_account(self.db, req), applied)
        with self.assertRaises(service.RevisionConflict):
            service.replace_account(self.db, req.model_copy(update={"positions": []}))
        self.assertEqual(self.apply(late)["status"], "conflict")
        self.apply(first)
        self.assertEqual(self.apply(snapshot(3, position(), position(5, "cash", "00631L")))["status"], "conflict")
        holdings = service.list_holdings(self.db, market="tw")
        self.assertEqual([(h["symbol"], h["quantity"]) for h in holdings], [("2303", 1000)])
        self.assertEqual(holdings[0]["source"], "manual")
        self.assertEqual(holdings[0]["evidence"]["broker_observation"]["quantity"], 1)
        self.assertEqual(service.list_holdings(self.db, market="us")[0]["quantity"], 90)
        self.apply(snapshot(4, position(1000)))
        self.assertEqual(service.list_holdings(self.db, market="tw")[0]["source"], "kgi_native")
        self.apply(snapshot(5, position(0)))
        self.assertEqual(service.list_holdings(self.db, market="tw"), [])

    def test_later_native_cover_hands_back_only_with_matching_share_evidence(self):
        self.apply(snapshot(1, position(1)))
        row = service.list_holdings(self.db)[0]
        service.update_holding(self.db, row["id"], schemas.PortfolioHoldingUpdate(
            quantity=1000, expected_revision=row["revision"]))
        now = datetime.now(timezone.utc)
        future = now + timedelta(days=1)
        from zoneinfo import ZoneInfo
        def cover(when):
            return dict(source="Account.ExecReport", fill_id="bound", account_ref="kgi-tw:test",
                        session_generation=3, symbol="2303", position_type="short_selling", action="Buy",
                        trade_date=when.astimezone(ZoneInfo("Asia/Taipei")).date().isoformat(),
                        report_at=when.isoformat(), execution_at=None, quantity_shares=1000, quantity_unit="SHARES")
        same_day = dict(snapshot(2, position(0), started=now + timedelta(seconds=2)), fill_evidence=[cover(now)])
        self.assertEqual(self.apply(same_day)["status"], "conflict")
        bad = dict(snapshot(3, position(0), started=future + timedelta(seconds=1)),
                   fill_evidence=[cover(future)], fill_reason_codes=["FILL_IDENTITY_CONFLICT"])
        self.assertEqual(self.apply(bad)["status"], "conflict")
        scoped = dict(snapshot(4, position(0), started=future + timedelta(seconds=2)),
                      fill_evidence=[cover(future)], fill_reason_codes=["FILL_SHARE_UNIT_UNVERIFIED"],
                      fill_issues=[dict(reason_code="FILL_SHARE_UNIT_UNVERIFIED", symbol="2303",
                                        position_type="short_selling")])
        self.assertEqual(self.apply(scoped)["status"], "conflict")
        # A later clean native report can establish the cover even when the
        # explicit inventory refresh has no new ExecReport call of its own.
        self.apply(dict(snapshot(5, started=future + timedelta(seconds=3)),
                        fill_evidence=[cover(future)], fill_reason_codes=["FILL_SHARE_UNIT_UNVERIFIED"],
                        fill_issues=[dict(reason_code="FILL_SHARE_UNIT_UNVERIFIED", symbol="3711",
                                          position_type="short_selling")]))
        self.apply(snapshot(6, position(0), started=future + timedelta(seconds=4)))
        self.assertFalse(service.list_holdings(self.db))
        closed = service.get_holding(self.db, row["id"])
        self.assertIn('"handoff_fill_ids": ["bound"]', closed.evidence_json)

    def test_agreed_manual_close_does_not_let_an_unordered_reopening_through(self):
        self.apply(snapshot(1, position(1)))
        row = service.list_holdings(self.db)[0]
        service.delete_holding(self.db, row["id"], expected_revision=row["revision"])
        self.apply(snapshot(2, position(0)))
        self.assertEqual(self.apply(snapshot(3, position(1)))["status"], "conflict")
        self.assertEqual(service.list_holdings(self.db), [])

    def test_ordered_bound_acquisition_hands_back_quantity_without_as_of(self):
        self.apply(snapshot(1, position(1)))
        row = service.list_holdings(self.db)[0]
        service.delete_holding(self.db, row["id"], expected_revision=row["revision"])
        self.apply(snapshot(2, position(0)))
        newer = snapshot(3, position(1000))
        newer.update(trade_date=newer["received_at"][:10], inventory_sum_received_at=newer["received_at"])
        self.apply(newer)
        self.assertEqual(service.list_holdings(self.db)[0]["quantity"], 1000)
        self.assertIn("ORDERED_BOUND_ACQUISITION", service.get_holding(self.db, row["id"]).evidence_json)

    def test_independent_keys_and_bad_rows(self):
        self.apply(snapshot(1, position(1), position(4, "cash"), position(2, "margin")))
        self.apply(dict(snapshot(1, position(8)), account_ref="other", snapshot_id="other1"))
        ctx = service.get_position_context_for_scope(self.db, scope_type="stock", scope_id="2303")
        self.assertTrue(ctx["multiple_positions"])
        self.assertIsNone(ctx["position_side"])
        self.assertEqual(len(ctx["positions"]), 4)
        self.apply(snapshot(2, position(2), position(3), dict(position(0, "cash"), account_verified=False),
                            position(0, "margin")))
        self.assertEqual(self.apply(snapshot(3, position(0), generation=2))["status"], "conflict")
        rows = service.list_holdings(self.db, account_ref="kgi-tw:test")
        self.assertEqual({r["position_type"]: r["quantity"] for r in rows}, {"cash": 4, "short_selling": 1})
        self.assertEqual(service.list_holdings(self.db, account_ref="other")[0]["quantity"], 8)
        self.apply(dict(snapshot(4), status="complete", complete=True, scope_complete_verified=True))
        self.assertEqual(service.list_holdings(self.db, account_ref="kgi-tw:test"), [])

    def test_qualified_cover_survives_missing_report_and_day_rollover(self):
        from zoneinfo import ZoneInfo
        self.apply(snapshot(1, position(1)))
        row = service.list_holdings(self.db)[0]
        service.update_holding(self.db, row["id"], schemas.PortfolioHoldingUpdate(
            quantity=1000, expected_revision=row["revision"]))
        when = datetime.now(ZoneInfo("Asia/Taipei")) + timedelta(days=1)
        day = when.date().isoformat()
        fill = dict(source="Order.ExecReport", fill_id="cover", account_ref="kgi-tw:test",
                    session_generation=3, symbol="2303", position_type="short_selling", action="Buy",
                    trade_date=day, report_at=when.isoformat(), execution_at=None, quantity_shares=1000,
                    quantity_unit="SHARES")
        self.apply(dict(snapshot(2, started=when + timedelta(seconds=2)), trade_date=day, fill_evidence=[fill]))
        unavailable = dict(reason_code="EXEC_REPORT_UNAVAILABLE", symbol=None, position_type=None)
        self.apply(dict(snapshot(3, started=when + timedelta(seconds=3)), trade_date=day,
                        fill_issues=[unavailable], fill_reason_codes=[unavailable["reason_code"]]))
        self.apply(dict(snapshot(4, position(0), started=when + timedelta(days=1), generation=4),
                        trade_date=(when.date()+timedelta(days=1)).isoformat()))
        self.assertFalse(service.get_holding(self.db, row["id"]).is_active)

    def test_credit_subtotal_resolves_shares_with_own_clock_and_preserves_b(self):
        raw = dict(position(), quantity=None, quantity_verified=False, quantity_unit=None, lot_size=1000,
                   reported_quantity=1, reported_quantity_verified=True, quantity_basis="InventorySum.FType=B",
                   reason_codes=["CREDIT_QUANTITY_UNIT_UNVERIFIED"])
        start = datetime.now(timezone.utc)
        day = start.date().isoformat()
        received = (start+timedelta(seconds=4)).isoformat()
        item = dict(symbol="2303", position_type="short_selling", account_verified=True, qualified=True,
                    quantity_shares=1000, quantity_basis="Inventory.RQTY", quantity_unit="SHARES",
                    fields={"STOCK": "2303", "RQTY": "1000", "OTYPE": "4", "PRICE": "96.3"})
        subtotal = dict(source="Account.Inventory(M)", requested_ftype="M", bound=True, account_ref="kgi-tw:test",
                        session_generation=3, trade_date=day, status="partial", complete=False, source_as_of=None,
                        acquisition_started_at=(start+timedelta(seconds=3)).isoformat(), received_at=received, rows=[item])
        def observe(seq, reports):
            return self.apply(dict(snapshot(seq, raw, started=start), trade_date=day,
                                   inventory_sum_received_at=(start+timedelta(seconds=1)).isoformat(),
                                   received_at=(start+timedelta(seconds=5)).isoformat(), inventory_cross_check=reports))
        detail = dict(subtotal, requested_ftype="D", source="Account.Inventory(D)")
        for seq, report in enumerate((detail, dict(subtotal, account_ref="other"),
                                      dict(subtotal, session_generation=1), dict(subtotal, rows=[item,item])), 1):
            self.assertEqual(observe(seq, [report])["status"], "partial")
            self.assertFalse(service.list_holdings(self.db))
        # Earlier v1 envelopes omit the B clock. Their outer end still bounds M.
        early = dict(snapshot(5, raw, started=start), trade_date=day,
                     received_at=(start+timedelta(seconds=3)).isoformat(), inventory_cross_check=[subtotal])
        from app.portfolio.inventory import _valid_header
        self.assertFalse(_valid_header(dict(early, inventory_sum_received_at="invalid")))
        self.assertFalse(_valid_header(dict(early, inventory_sum_received_at=received)))
        self.assertNotIn("inventory_sum_received_at", early)
        self.assertEqual(self.apply(early)["status"], "partial")
        self.assertFalse(service.list_holdings(self.db))
        result = observe(6, [subtotal, detail])
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["complete"])
        self.assertEqual(result["unresolved_count"], 0)
        holding = service.list_holdings(self.db)[0]
        self.assertEqual((holding["quantity"], holding["side"], holding["average_cost"]), (1000, "short", None))
        self.assertEqual(holding["observed_at"].isoformat(), received)
        evidence = holding["position_context"]["broker_observation"]
        self.assertEqual(evidence["quantity_basis"], "Inventory.RQTY")
        self.assertEqual(evidence["reported_quantity"], 1)
        self.assertIsNone(evidence["source_as_of"])
        self.assertLess(evidence["reported_at"], received)
        self.assertGreater(result["received_at"], received)
        fields = dict(item["fields"], CURRENCY="TWD", PRICE_RATE="1", COST="144500", ORI_PRICE="90")
        priced = dict(subtotal, rows=[dict(item, fields=fields)],
                      packets=[dict(success=True, Detail1=[dict(fields=fields, account_verified=True)])])
        observe(7, [priced])
        holding = service.list_holdings(self.db)[0]
        self.assertEqual(holding["cost_amount"], 96300)
        self.assertEqual(holding["position_context"]["cost_basis"], "Inventory.PRICE")
        conflicting = dict(priced, source="Account.Inventory(M1)", requested_ftype="M1",
                           rows=[dict(item, fields=dict(fields, PRICE="91"))])
        observe(8, [priced, conflicting])
        holding = service.list_holdings(self.db)[0]
        self.assertEqual(holding["quantity"], 1000)
        self.assertIsNone(holding["average_cost"])
        # An acquisition already in flight cannot displace a subsequent correction.
        request = schemas.PortfolioHoldingUpdate(expected_revision=holding["revision"], quantity=1100)
        service.update_holding(self.db, holding["id"], request)
        late = observe(9, [subtotal])
        self.assertIn("2303/short_selling:OBSERVATION_PREDATES_CORRECTION", late["warnings"])
        self.assertEqual(service.list_holdings(self.db)[0]["quantity"], 1100)

    def test_uncertain_credit_unit_is_evidence_even_before_manual_position_exists(self):
        raw = dict(position(), quantity=None, quantity_verified=False, quantity_unit=None,
                   reported_quantity=1, reported_quantity_verified=True, quantity_basis="InventorySum.FType=B",
                   reason_codes=["CREDIT_QUANTITY_UNIT_UNVERIFIED"])
        first = self.apply(snapshot(1, raw))
        self.assertEqual(service.list_holdings(self.db), [])
        self.assertEqual(first["unresolved_observations"][0]["reported_quantity"], 1)
        request = schemas.PortfolioReplacement(
            market="tw", account_ref="kgi-tw:test", operation_id="credit", expected_revision=first["revision"],
            scope="complete_account_market", positions=[dict(symbol="2303", quantity=1000, side="short",
                                                              position_type="short_selling")])
        saved = service.replace_account(self.db, request)["holdings"][0]
        self.assertEqual(saved["reconciliation_status"], "conflict")
        self.assertEqual(self.apply(snapshot(2, raw))["status"], "conflict")
        row = service.list_holdings(self.db)[0]
        self.assertEqual(row["quantity"], 1000)
        self.assertIsNone(row["average_cost"])
        observation = row["position_context"]["broker_observation"]
        self.assertIsNone(observation["quantity"])
        self.assertEqual(observation["reported_quantity"], 1)
        self.assertEqual(observation["snapshot_id"], "s2")

    def test_competing_writers_and_http_replay(self):
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from threading import Barrier
        from unittest.mock import patch

        from fastapi import FastAPI
        import asyncio
        import json
        from urllib.parse import urlsplit
        from app.routers import portfolio

        with TemporaryDirectory() as directory:
            engine = create_engine("sqlite:///" + Path(directory, "cas.db").as_posix(),
                                   connect_args={"check_same_thread": False})
            try:
                with engine.connect() as conn:
                    self.assertEqual(conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar(), "wal")
                Base.metadata.create_all(engine)
                with Session(engine) as db:
                    db.add(StockMaster(stock_id="2303", stock_name="聯電", market="TWSE", instrument_type="stock"))
                    db.commit()
                    kgi_sync.apply_native_snapshot(db, snapshot(1, position()))
                    row = service.list_holdings(db)[0]
                app = FastAPI()
                app.include_router(portfolio.router)

                def database():
                    with Session(engine) as db:
                        yield db

                app.dependency_overrides[portfolio.get_db] = database
                barrier = Barrier(2)
                path = "/holdings/" + str(row["id"])
                async def request(url, body=None):
                    target = urlsplit(url)
                    messages = []

                    async def receive():
                        return {"type": "http.request", "body": json.dumps(body).encode() if body else b""}

                    async def send(message):
                        messages.append(message)

                    await app({"type": "http", "method": "PATCH" if body else "GET", "scheme": "http",
                               "path": target.path, "query_string": target.query.encode(),
                               "headers": [(b"content-type", b"application/json")]}, receive, send)
                    return messages[0]["status"], json.loads(messages[-1]["body"])

                def write(qty):
                    body = dict(expected_revision=row["revision"], quantity=qty, operation_id=f"cas-{qty}")
                    barrier.wait()
                    return asyncio.run(request(path, body)), body

                with ThreadPoolExecutor(max_workers=2) as pool:
                    replies = list(pool.map(write, [999, 1000]))
                self.assertEqual(sorted(r[0] for r, _ in replies), [200, 409])
                ok, body = next(pair for pair in replies if pair[0][0] == 200)
                stale = next(r for r, _ in replies if r[0] == 409)
                self.assertEqual(stale[1]["detail"]["revision"], ok[1]["revision"])
                self.assertEqual(asyncio.run(request(path, body)), ok)
                self.assertEqual(asyncio.run(request(path, dict(body, quantity=7)))[0], 409)
                self.assertEqual(asyncio.run(request(path, {"quantity": 7}))[0], 422)
                with patch("app.portfolio.native.request_control") as sdk:
                    result = asyncio.run(request("/holdings/summary?market=tw&account_ref=kgi-tw:test"))[1]
                    self.assertEqual(result["holdings"][0]["revision"], ok[1]["revision"])
                    self.assertEqual(asyncio.run(request(path))[1]["quantity"], body["quantity"])
                    sdk.assert_not_called()
                with Session(engine) as db:
                    self.assertEqual(db.query(PortfolioReceipt).count(), 2)
            finally:
                engine.dispose()

    def test_two_sessions_cannot_overwrite_same_revision(self):
        self.apply(snapshot(1, position(1)))
        row = service.list_holdings(self.db)[0]
        with Session(self.engine) as second:
            second.get(PortfolioHolding, row["id"])
            saved = service.update_holding(self.db, row["id"], schemas.PortfolioHoldingUpdate(
                expected_revision=row["revision"], quantity=1000))
            with self.assertRaises(service.RevisionConflict) as conflict:
                service.update_holding(second, row["id"], schemas.PortfolioHoldingUpdate(
                    expected_revision=row["revision"], quantity=8))
            self.assertEqual(conflict.exception.revision, saved["revision"])
        self.assertEqual(service.list_holdings(self.db)[0]["quantity"], 1000)

    def test_invalid_fraction_and_unavailable(self):
        with self.assertRaises(service.PortfolioError):
            service.create_holding(self.db, schemas.PortfolioHoldingCreate(
                market="tw", symbol="2303", quantity="1.0000000000000001"))
        self.apply(snapshot(1, position(2)))
        offline = dict(status="unavailable", reason_code="OFFLINE")
        self.assertEqual(self.apply(offline)["status"], "unavailable")
        self.assertTrue(kgi_sync.snapshot_projected(self.db, offline))
        self.apply(snapshot(2, position(3)))
        self.assertFalse(kgi_sync.snapshot_projected(self.db, offline))
        self.assertEqual(self.apply(offline)["status"], "unavailable")
        self.assertEqual(service.list_holdings(self.db)[0]["quantity"], 3)
