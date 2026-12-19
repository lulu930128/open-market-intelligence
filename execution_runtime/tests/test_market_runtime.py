"""Independent market composition. Every SDK, credential and journal is synthetic."""
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock

from execution_runtime.native import NativeSettings, market_runtime
from execution_runtime.service import receipt
from execution_runtime.storage import OwnerLease
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession, Frame
from .fake_us_sdk import FakeUs, US_ACCOUNT, US_SDK, SYMBOL
from .test_connection_lifecycle import eventually
from .test_native import sdk_fixture


class Windows:
    def __init__(self, *active):
        self.active = set(active)

    def evaluate(self, now):
        m = {k: {"window_id": k, "required_online": k in self.active} for k in ("TW", "US")}
        return {"required_online": bool(self.active), "active_windows": sorted(self.active), "markets": m}


class MarketRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.day = {"TW": DAY, "US": DAY}

    def compose(self, market, windows, *, slow=None, broker=None, rejected=False, quotes=None, clock=lambda: NOW):
        lease = OwnerLease(self.root / ("native-" + market))
        lease.acquire()
        self.stack.callback(lease.release)
        session = FakeSession()
        sdk, api = sdk_fixture(session)
        if market == "US":
            # A valid US-only login need not supply a TW facade or TW account.
            del api.Order, api.Account, api.set_Account
            broker = broker or FakeUs()
            api.SubAccount = api.SubOrder = broker
            if quotes is not None:
                api.USQuote = quotes
            api.show_account.return_value = [{"account_flag": "複委託", "account": US_ACCOUNT}]
            api.set_SubAccount = Mock(side_effect=slow)
            sdk.Currency = US_SDK.Currency
        else:
            api.set_SubAccount = Mock(side_effect=AssertionError("TW cannot select US"))
        if rejected:
            sdk.login.return_value = NS(_ObjOrder=NS(FIsConnected=True, FIsLogon=False), _logout=Mock())
        settings = NativeSettings(False, "fixture", "fixture", us_enabled=True)
        rt, factory = market_runtime(settings, market, self.root, lease, strategy_effects=False,
            exit_plan_effects=False, startup_id="1"*32, sdk_loader=lambda: sdk,
            current_day=lambda: self.day[market], clock=clock, connection_windows=windows)
        rt.start_managed(retry_base=0.01, retry_cap=0.01, heartbeat=0.05)
        self.stack.callback(rt.close)
        return rt, sdk, api, broker

    def test_manual_us_holdings_subscribe_individually_without_execution_or_empty_inference(self):
        from .test_us_quote_observation import Quote, row
        class SelectiveQuote(Quote):
            def subscribe_all(self, symbol):
                if symbol == "BAD":
                    raise ValueError("private SDK text")
                if symbol != "IGNORED":
                    super().subscribe_all(symbol)
        quote = SelectiveQuote()
        # The shared Taiwan fixture is still the previous evening in New York.
        now = [NOW.replace(hour=14)]
        broker = FakeUs()
        cols = {"symbol", "currency", "Qty", "buyqty"}
        def positions(*rows):
            return Frame([{"currency": "USD", "Qty": "5", **r} for r in rows], cols)
        broker.StockPositionReport = Mock(return_value=positions(
            {"symbol": "BAD"}, {"symbol": "IGNORED"}, {"symbol": "NVDA"}, {"symbol": "NVDA", "Qty": 0},
            {"symbol": "SHORT", "Qty": "-1"}, {"symbol": "MANUAL", "Qty": 0, "buyqty": "2"},
            {"symbol": "OTHER", "customer_id": "different-account"}, {"symbol": "MISSING", "Qty": "NaN"}))
        us, _, _, _ = self.compose("US", Windows("US"), broker=broker, quotes=quote, clock=lambda: now[0])
        def monitor():
            return us.holding_monitor(details=True)
        eventually(lambda: monitor()["registered_held_quote_count"] == 2)
        self.assertEqual(set(quote.sent), {"NVDA", "SHORT", "MANUAL"})
        self.assertEqual(monitor()["observed_held_quote_count"], 4)
        self.assertEqual(monitor()["reported_buy_quote_count"], 1)
        self.assertFalse(monitor()["inventory_complete"])
        self.assertNotIn("private", str(monitor()))
        def tick(n, **kwargs):
            quote.tick([row(n, **{"datetime": now[0], **kwargs})])
        with us.operation("fixture"):
            calls = broker.StockPositionReport.call_count
            tick(1)
            tick(2, simtrade=1)
            tick(3, datetime=now[0].replace(tzinfo=None))
            tick(4, delay_time=900)
            self.assertFalse(us.price_source_status()["native_qualified"])
            tick(5)
            self.assertEqual(monitor()["qualified_held_quote_count"], 1)
            status = us.price_source_status()
            self.assertEqual(status["holding_monitor"]["observed_held_quote_count"], 4)
            self.assertNotIn("quotes", status["holding_monitor"])
            self.assertFalse(status["protection_effects_enabled"])
            self.assertEqual(broker.StockPositionReport.call_count, calls)
            quote.event(NS(event_code="EVENT_DISCONNECTED"))
            self.assertFalse(us.price_source_status()["native_qualified"])
            quote.event(NS(event_code="EVENT_RECONNECTED"))
            tick(6)  # at reconnect barrier
            now[0] += timedelta(seconds=1)
            tick(7)
            self.assertFalse(us.price_source_status()["native_qualified"])
            tick(8)
            self.assertTrue(us.price_source_status()["native_qualified"])
            quote.labels.remove("qtAllv1.US.NVDA")
        eventually(lambda: quote.sent.count("NVDA") == 2)
        broker.StockPositionReport.side_effect = TimeoutError()
        eventually(lambda: monitor()["inventory_status"] == "unavailable")
        self.assertEqual(monitor()["last_observed_quote_count"], 5)
        broker.StockPositionReport.side_effect = None
        broker.StockPositionReport.return_value = positions({"symbol": "NVDA", "Qty": 0})
        eventually(lambda: "qtAllv1.US.NVDA" in quote.removed)
        self.assertEqual(monitor()["last_observed_quote_count"], 4)
        self.assertFalse(monitor()["inventory_complete"])
        self.assertEqual(broker.attempts, [])
        self.assertEqual(broker.cancels, [])
        self.assertTrue(us.verify())

    def test_slow_us_start_cannot_delay_tw_query_and_us_date_cannot_reconnect_tw(self):
        waiting, release = Event(), Event()
        def slow(account):
            waiting.set()
            if not release.wait(8):
                raise AssertionError("US fixture not released")
        us, us_sdk, us_api, _ = self.compose("US", Windows("US"), slow=slow)
        self.stack.callback(release.set)
        self.assertTrue(waiting.wait(3))
        tw, tw_sdk, tw_api, _ = self.compose("TW", Windows("TW"))
        eventually(lambda: tw._actual == "ONLINE")
        self.assertEqual(tw.query()["status"], "AVAILABLE")
        gen = tw.session.generation
        tw_api.set_SubAccount.assert_not_called()
        release.set()
        eventually(lambda: us._actual == "ONLINE")
        self.assertEqual(us.account_id, US_ACCOUNT)
        self.assertEqual(us.session.generation, 1)
        self.assertEqual(set(us.connection_status()["schedule"]["markets"]), {"US"})
        self.assertEqual(receipt(us, False, "fixture", disk="fixture")["broker_session"], "CONNECTED")
        self.assertEqual(receipt(tw, False, "fixture", disk="fixture")["broker_session"], "CONNECTED")
        self.day["US"] = "2026-10-30"
        eventually(lambda: us.trade_date == self.day["US"] and us._actual == "ONLINE")
        self.assertEqual(tw.session.generation, gen)
        self.assertEqual(tw.trade_date, DAY)
        self.assertEqual(us_sdk.login.call_count, 2)
        self.assertEqual(tw_sdk.login.call_count, 1)
        us_api.logout.assert_called_once()

    def test_tw_login_rejection_is_local_and_us_disconnect_recovers_only_us(self):
        tw, tw_sdk, _, _ = self.compose("TW", Windows("TW"), rejected=True)
        us, us_sdk, us_api, broker = self.compose("US", Windows("US"))
        eventually(lambda: tw._actual == "BLOCKED" and us._actual == "ONLINE")
        self.assertEqual(tw.connection_status()["last_error"], "KGI_LOGIN_REJECTED")
        self.assertFalse(tw._started)
        self.assertTrue(us.session.us_status()["ready"])
        self.assertEqual(us.query()["status"], "AVAILABLE")
        old = us.session.generation
        us_api.set_disconnect_cb.__self__.disconnect_callback()
        eventually(lambda: us._actual == "ONLINE" and us.session.generation != old and us.session.connected)
        self.assertEqual(us_sdk.login.call_count, 2)
        self.assertTrue(us._strategy_worker.is_alive())
        self.assertEqual(broker.attempts, [])
        self.assertEqual(tw._actual, "BLOCKED")
        tw_sdk.login.assert_called_once()

    def test_us_manual_identity_readback_closed_window_restart_no_retry(self):
        broker = FakeUs()
        broker.StockPositionReport = Mock(return_value=Frame([{"symbol": "AAPL", "currency": "USD", "Qty": 12}],
                                                            {"symbol", "currency", "Qty"}))
        us, sdk, _, _ = self.compose("US", Windows("US"), broker=broker)
        eventually(lambda: us._actual == "ONLINE")
        order = dict(request_id="fixture-unknown", symbol=SYMBOL, action="Buy", quantity=2,
                     price="12.5", settlement_mode="MUT")
        broker.mode = "timeout"
        r = us.manual_us_order(**order)
        self.assertEqual(r["submission_status"], "UNKNOWN")
        self.assertEqual(len(broker.attempts), 1)
        broker.mode = "normal"
        r = us.manual_us_order(**{**order, "request_id":"fixture-accepted"})
        eid = r["execution_id"]
        eventually(lambda: us.session.callback_counts["order"] >= 1)
        self.assertEqual(us.desk_order("US", eid)["execution"]["broker_order_id"], "us-order-2")
        with self.assertRaisesRegex(ValueError, "COMMAND_SESSION_MISMATCH"):
            us.desk_order("TW", eid)
        with us.operation("fixture-consistent-read"):
            def count():
                with us._journal.connection(readonly=True) as con:
                    return con.execute("SELECT count(*) FROM journal").fetchone()[0]
            pre = count()
            projection = us.readback()
            self.assertFalse(projection["fill_history_complete"])
            self.assertEqual(projection["inventory"]["cash"]["items"][0]["reported_quantity"], "12")
            self.assertEqual({r["execution_id"] for r in projection["broker_orders"]}, {None, eid})
            self.assertEqual(us.manual_us_status("fixture-unknown")["submission_status"], "UNKNOWN")
            self.assertEqual(count(), pre)
        cancel = us.manual_us_cancel("fixture-accepted")
        self.assertEqual(cancel["execution"]["cancel_stage"], "ACK_ONLY")
        self.assertEqual(broker.cancels, ["original-2"])
        us.close()
        # Keep the fixture root, relinquish only the fake process lease.
        us.session._factory._owner_lease.release()
        new, next_sdk, _, _ = self.compose("US", Windows("TW"), broker=broker)
        eventually(lambda: new._actual == "WAITING_WINDOW")
        self.assertFalse(new.manual_us_status()["ready"])
        self.assertEqual(new.manual_us_status("fixture-unknown")["submission_status"], "UNKNOWN")
        self.assertEqual(new.desk_order("US", eid)["execution"]["broker_order_id"], "us-order-2")
        next_sdk.login.assert_not_called()
        self.assertFalse((self.root / "production.sqlite").exists())
        new.request_reconnect()
        eventually(lambda: new._actual == "ONLINE")
        self.assertEqual(new.desk_order("US", eid)["execution"]["cancel_stage"], "ACK_ONLY")
        self.assertEqual(len(broker.attempts), 2)
        self.assertEqual(broker.cancels, ["original-2"])
        self.assertTrue(new.verify())
