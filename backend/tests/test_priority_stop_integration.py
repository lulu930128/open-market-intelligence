"""Offline Backend -> CLI -> Native -> SDK -> Journal protection acceptance."""
import g3_offline_guard
g3_offline_guard.install()

from dataclasses import asdict
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import patch
import unittest

from app.market_data.contracts import (AuthorityClass, InstrumentKey, InstrumentType, Market,
    QuoteObservation, SessionPriceLimits, SourceLineage, TradingStatusObservation, InstrumentTradability, RegulatoryFlag)
from app.research.exit_plan_service import deliver_order_protection_market, deliver_protection_market, protection_market_evidence
from app.research.candidate_control import ControlUnavailable
from execution_runtime.application import ExecutionApplication
from execution_runtime.headless import dispatch
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.strategy import StrategyRules
from execution_runtime.tests.fake_sdk import ACCOUNT, DAY, NOW, FakeSession
from execution_runtime.tests.test_strategy import idle


def quote():
    lineage = SourceLineage(provider="twse_mis", source="official-fixture", authority=AuthorityClass.EXCHANGE,
        event_at=NOW, received_at=NOW, fetched_at=NOW, content_hash="a" * 64)
    return QuoteObservation(instrument=InstrumentKey(market=Market.TW, symbol="TEST", venue="TWSE",
        instrument_type=InstrumentType.STOCK), lineage=lineage, trade_date=NOW.date(),
        price_limits=SessionPriceLimits(trade_date=NOW.date(), lower="70", upper="120", lineage=lineage))


class ProtectionIntegrationTests(unittest.TestCase):
    def test_backend_cli_tick_cancel_partial_stop_broker_fill_journal_flat(self):
        with TemporaryDirectory() as root:
            sdk = FakeSession()
            with ExecutionRuntime(Path(root) / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
                    session_factory=sdk.binding, clock=lambda: NOW, strategy_effects=False) as runtime:
                app = ExecutionApplication(runtime)
                calls = []
                def control(value):
                    calls.append(value["request"]["argv"][0])
                    return dispatch(app, value["request"], selected_account=ACCOUNT)
                rules = StrategyRules("76.6", "110.5", "76.6", enabled=True,
                    targets=({"price": "95.8", "fraction": "0.5", "limit_price": "95.8"},
                             {"price": "110.5", "fraction": "0.5", "limit_price": "110.5"}))
                order = dict(symbol="TEST", action="Buy", condition="CASH", lot="Common",
                    quantity_shares=1000, price="83.1", protection=asdict(rules))
                selection = dict(candidate_id="integration", candidate_revision=1, pending_id="integration",
                    pending_revision=1, pending_digest="a" * 64)
                receipt = dispatch(app, {"id": "integration", "argv": ["desk-submit", "--order-json", json.dumps(order),
                    "--selection-json", json.dumps(selection)]}, selected_account=ACCOUNT)["result"]
                sdk.event(sdk.broker.fill(receipt["execution"]["broker_order_id"], 1, "entry", price="83.1"))
                with patch("app.market.public_quote_platform.read_taiwan_quote_snapshot",
                        return_value=NS(resolved=NS(quote=quote(), trading_status=None))):
                    delivered = deliver_order_protection_market(None, receipt, order, control=control, now=NOW)
                self.assertEqual(delivered["protection_market_delivery"][0]["status"], "DELIVERED")
                idle(runtime)
                sid = receipt["execution"]["strategy_id"]
                self.assertEqual([a["qty"] for a in sdk.broker.attempts], [1, 500, 500])
                runtime.native_prices = True
                runtime._watch_strategy_prices()
                for n, price in enumerate(("80", "76.6")):
                    runtime._native_price(dict(symbol="TEST", close=price, datetime=NOW, delay_time=0,
                        volume=1, total_volume=100+n, simtrade=0, suspend=0, odd_lot=False), runtime.session.generation)
                idle(runtime)
                state = runtime.strategy_status(sid)
                self.assertEqual([o["quantity"] for o in state["exits"]], [500, 500, 500, 500])
                for n, child in enumerate(state["exits"][2:]):
                    sdk.event(sdk.broker.fill(child["broker_order_id"], 500, f"stop-{n}", price="76.5"))
                idle(runtime)
                self.assertEqual(runtime.strategy_status(sid)["state"], "CLOSED")
                self.assertEqual(runtime.strategy_status(sid)["effective_position"], 0)
                self.assertEqual(calls, ["protection-market"])
                self.assertTrue(runtime.verify())

    def test_market_permission_and_illegal_tp_are_separate(self):
        q = quote()
        strategy = dict(symbol="TEST", targets=["95.8", "150"])
        status = TradingStatusObservation(instrument=q.instrument, lineage=q.lineage, official=True,
            status=InstrumentTradability.TRADABLE, regulatory_flags=frozenset({RegulatoryFlag.ATTENTION}))
        value = protection_market_evidence(strategy, NOW, q, status)
        self.assertTrue(value["market_order_allowed"])
        self.assertEqual(value["targets"], {"95.8": True, "150": False})
        self.assertEqual(value["reasons"], [])
        restricted = status.model_copy(update={"regulatory_flags": frozenset({RegulatoryFlag.DISPOSITION})})
        self.assertFalse(protection_market_evidence(strategy, NOW, q, restricted)["market_order_allowed"])
        unknown = protection_market_evidence(strategy, NOW, q)
        self.assertFalse(unknown["market_order_allowed"])
        self.assertEqual(unknown["limits"], {"lower": "70", "upper": "120"})
        wrong = protection_market_evidence({**strategy, "symbol": "WRONG"}, NOW, q)
        self.assertIn("INSTRUMENT_EVIDENCE_MISSING", wrong["reasons"])
        missing = protection_market_evidence(strategy, NOW, None, status)
        self.assertFalse(missing["market_order_allowed"])
        self.assertIsNone(missing["limits"])
        future = status.model_copy(update={"effective_at": NOW + timedelta(seconds=1)})
        self.assertFalse(protection_market_evidence(strategy, NOW, q, future)["market_order_allowed"])

    def test_one_evidence_delivery_failure_does_not_block_other_position(self):
        strategies = [dict(strategy_id=sid, symbol="TEST", targets=[]) for sid in ("a", "b")]
        calls = []
        def control(value):
            sid = value["request"]["argv"][1]
            calls.append(sid)
            if sid == "a":
                raise ControlUnavailable("EXECUTOR_BUSY")
            return {"ok": True, "result": {}}
        with patch("app.market.public_quote_platform.read_taiwan_quote_snapshot", return_value=NS(resolved=NS(quote=quote(), trading_status=None))):
            results = deliver_protection_market(None, control=control, now=NOW, strategies=strategies)
        self.assertEqual(calls, ["a", "b"])
        self.assertEqual([r["status"] for r in results], ["UNAVAILABLE", "DELIVERED"])
