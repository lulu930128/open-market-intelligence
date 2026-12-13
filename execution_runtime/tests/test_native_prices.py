"""SDK source-contract and bounded native-price integration, sanitized evidence only."""

import ast
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from execution_runtime.application import ExecutionApplication
from execution_runtime.kgi_quote import enable_reconnect
from execution_runtime.kgi import price_observation
from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession
from .test_strategy import activate, idle, source
from execution_runtime.strategy import StrategyRules


ROOT = Path(__file__).resolve().parents[2]


def tick(**changes):
    return NS(**{**dict(symbol="TEST", close="500", odd_lot=True, datetime="20261029100000",
                       delay_time=0, volume=1, total_volume=100, simtrade=0, suspend=0), **changes})


class NativePriceTests(unittest.TestCase):
    def test_subscription_replay_audits_owned_labels_and_late_removal(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            sdk = FakeSession()
            labels, requests, reads = set(), [], []
            replay = [(0, "IDLE")]
            desired = [("2345", True), ("2345", False), ("2303", False)]

            def subscribe(symbol, *, odd_lot):
                key = symbol, odd_lot
                requests.append(key)
                labels.add(key)

            def read_labels():
                reads.append(True)
                return set(labels)

            sdk.Quote = NS(set_cb_all=lambda _: None, subscribe_all=subscribe,
                           get_subscriptions=read_labels, unsubscribe=labels.discard)
            with ExecutionRuntime(Path(directory) / "test.sqlite", account_id=ACCOUNT, trade_date=DAY,
                    session_factory=sdk.binding, clock=lambda: NOW, native_prices=True) as runtime:
                owner = runtime.session
                with patch("execution_runtime.kgi.kgi_quote.enable_reconnect", return_value=lambda: replay[0]):
                    self.assertEqual(owner.sync_prices(desired), [])
                reads.clear()
                replay[0] = (1, "PENDING")
                self.assertEqual(owner.sync_prices(desired)[0]["reason"], "NATIVE_SUBSCRIPTION_REPLAY_PENDING")
                self.assertEqual(reads, [])
                replay[0] = (1, "COMPLETE")
                labels.remove(desired[0])
                self.assertEqual(owner.sync_prices(desired), [
                    {"symbol": "2345", "odd_lot": True, "reason": "NATIVE_SUBSCRIPTION_REPLAY_MISSING"}])
                self.assertEqual(len(reads), 1)
                labels.add(desired[0])
                self.assertEqual(owner.sync_prices(desired), [])
                labels.remove(desired[1])  # Async rejection after a clean audit.
                self.assertEqual(owner.sync_prices(desired)[0]["odd_lot"], False)
                self.assertEqual(owner.tw_subscription_replay(desired[1]), "NATIVE_SUBSCRIPTION_REPLAY_MISSING")
                labels.add(desired[1])
                self.assertEqual(owner.sync_prices(desired), [])
                self.assertEqual(len(reads), 4)
                owner._tw_quote_status_event(NS(event_code="DISCONNECTED"), owner.generation)
                self.assertEqual(owner.sync_prices(desired)[0]["reason"], "NATIVE_SUBSCRIPTION_TRANSPORT_DISCONNECTED")
                for state, failure in (("FAILED", "REPLAY_FAILED"), ("STOPPED", "TRANSPORT_STOPPED"),
                                       ("REJECTED", "TRANSPORT_REJECTED")):
                    replay[0] = (2, state)
                    self.assertEqual(owner.sync_prices(desired)[0]["reason"], "NATIVE_SUBSCRIPTION_" + failure)
                self.assertEqual(set(labels), set(desired))
                self.assertEqual(requests, desired)
                self.assertEqual(len(reads), 4)
                replay[0] = (3, "COMPLETE")
                owner._tw_quote_status_event(NS(event_code="RECONNECTED"), owner.generation)
                labels.remove(desired[0])
                self.assertEqual(owner.sync_prices(desired[1:]), [])
                self.assertIsNone(owner.tw_subscription_replay(desired[0]))
                self.assertEqual(owner.sync_prices(desired), [])
                self.assertEqual(requests, [*desired, desired[0]])

    def test_installed_us_client_accepts_reconnect_before_first_socket(self):
        with patch("socket.socket.connect", side_effect=AssertionError("SDK test attempted network")), \
                patch("socket.socket.connect_ex", side_effect=AssertionError("SDK test attempted network")):
            from kgisuperpy.Quote import _USQuote, _USQuoteManager
            from kgisuperpy.marketdata.quote import USStockMarketDataClient
            client = USStockMarketDataClient(NS(), "ws://127.0.0.1:1", NS(token=None), "offline",
                                             auto_reconnect_when_disconnected=False)
            stock = NS(Contracts={}, set_cb_event=lambda _: None, _marketdata_client=client)
            facade = _USQuoteManager([_USQuote(NS(USQuote=stock))])
            socket = client._MarketDataClient__wsclient
            self.assertIsNone(socket._ws_app)
            replay = enable_reconnect(facade, market="US")
            self.assertTrue(client._auto_reconnect_when_disconnected)
            self.assertEqual(replay(), (0, "DISCONNECTED"))
            self.assertIsNone(socket._ws_app)

    def test_installed_tw_client_accepts_reconnect_before_first_socket(self):
        with patch("socket.socket.connect", side_effect=AssertionError("SDK test attempted network")), \
                patch("socket.socket.connect_ex", side_effect=AssertionError("SDK test attempted network")):
            from kgisuperpy.Quote import _Quote, _STKQuoteManager
            from kgisuperpy.marketdata.quote import TWStockMarketDataClient

            client = TWStockMarketDataClient(NS(), "ws://127.0.0.1:1", NS(token=None), "offline",
                                             auto_reconnect_when_disconnected=False)
            stock = NS(Contracts={}, set_cb_event=lambda _: None, _marketdata_client=client)
            facade = _STKQuoteManager([_Quote(NS(Quote=stock))])
            socket = client._MarketDataClient__wsclient
            self.assertIsNone(socket._ws_app)
            self.assertTrue(enable_reconnect(facade))
            self.assertTrue(client._auto_reconnect_when_disconnected)
            self.assertIsNone(socket._ws_app)

    def test_vendor_reconnect_replays_subscriptions_and_cannot_revive_after_manual_stop(self):
        # Execute the installed SDK's close/retry/stop methods against a fake
        # transport. No proprietary login, SDK instance, socket or worker thread.
        path = ROOT / ".venv-kgi/Lib/site-packages/kgisuperpy/marketdata/quote_data/basic_quote.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        client_class = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                            and node.name == "MarketDataClient")
        methods = {"__on_ws_close", "reconnect_worker", "disconnect"}
        client_class.bases = []
        client_class.body = [node for node in client_class.body if isinstance(node, ast.FunctionDef)
                             and node.name in methods]
        tree.body = [client_class]
        events, workers, transport = [], [], []
        names = NS(DISCONNECTED="DISCONNECTED", RECONNECTING="RECONNECTING", RECONNECTED="RECONNECTED")
        codes = NS(QUOTE_WS_DISCONNECTED="closed", SUCCESSFUL_OPERATION="ok",
                   QUOTE_WS_RECONNECT_ATTEMPT_FAILED=NS(value="failed"))
        scope = {"__name__": "kgisuperpy.marketdata.quote_data.basic_quote",
                 "threading": NS(Thread=lambda target: NS(start=lambda: workers.append(target))),
                 "LoggingType": NS(WARNING=0, INFO=0, ERROR=0, CRITICAL=0),
                 "QuoteEventCode": names, "QuotationCode": codes,
                 "MAX_WS_RECONNECT_RETRIES": 2, "WS_RECONNECT_DELAY_BASE_SEC": 5,
                 "time": NS(sleep=lambda seconds: None)}
        exec(compile(tree, str(path), "exec"), scope)
        sdk_type = type("TWStockMarketDataClient", (scope["MarketDataClient"],), {"__module__": "quote"})
        for stop_at in (None, "before-worker", "during-handshake", "after-reconnect"):
            with self.subTest(stop_at=stop_at):
                events.clear()
                workers.clear()
                transport.clear()
                client = sdk_type()
                socket = NS(connected=False, subscriptions={}, _ws_app=None)
                app = NS(closed=False)
                app.close = lambda: setattr(app, "closed", True)
                socket._on_open = lambda _: transport.append("opened")
                socket._on_message = lambda *_: setattr(socket, "connected", True)
                def reconnect(_):
                    transport.append("reconnect")
                    socket._ws_app = app
                    socket.connected = stop_at != "during-handshake"
                def disconnect():
                    transport.append("close")
                    socket._ws_app.close()
                    socket._ws_app = None
                    socket.connected = False
                socket.reconnect = reconnect
                socket.disconnect = disconnect
                client._MarketDataClient__wsclient = socket
                client._MarketDataClient__auth = NS(token=None)
                client._name = "TW"
                client._BasicQuote = NS(_market=NS(value="TW"),
                    _log_and_trigger_event_with_locate=lambda _, event, *args, **kwargs: events.append(event),
                    _trigger_event_cb=lambda event, *args: events.append(event))
                client._log_message = lambda *args: None
                client._unsubscribeAll = lambda: None
                client._use_async_handler = False
                client._manual_disconnect = client._no_permission_subscriptions_flag = client._reconnecting = False
                client._auto_reconnect_when_disconnected = False
                client._manual_disconnect_lock = RLock()
                client._subscription_lock = RLock()
                client._reconnect_lock = RLock()
                client._sub_id_to_destination = {"2345-Odd": "destination"}
                client._subscribe_websocket = lambda dest, sub, auto=False: transport.append((sub, auto)) or True
                quote = type("_Quote", (), {"__module__": "kgisuperpy.Quote"})()
                quote._api = NS(_marketdata_client=client)
                replay_status = enable_reconnect(quote)
                self.assertTrue(replay_status)
                client._MarketDataClient__on_ws_close()
                self.assertEqual(events, ["DISCONNECTED"])
                self.assertEqual(len(workers), 1)
                self.assertEqual(replay_status()[1], "PENDING")
                if stop_at == "before-worker":
                    client.disconnect()
                def after_reconnect(_):
                    if stop_at in {"during-handshake", "after-reconnect"}:
                        client.disconnect()
                    if stop_at == "during-handshake":
                        self.assertTrue(app.closed)
                        # Deliver the late callbacks even though close was issued.
                        socket._on_open(app)
                        socket._on_message(app, "CONNECTED")
                        self.assertFalse(socket.connected)
                scope["time"].sleep = after_reconnect
                workers.pop()()
                if stop_at:
                    self.assertEqual(transport, [] if stop_at == "before-worker" else ["reconnect", "close"])
                    self.assertFalse(socket.connected)
                    self.assertTrue(client._manual_disconnect)
                    self.assertNotIn("RECONNECTED", events)
                else:
                    self.assertEqual(transport, ["reconnect", ("2345-Odd", True)])
                    self.assertEqual(events, ["DISCONNECTED", "RECONNECTING", "RECONNECTED"])
                    self.assertEqual(replay_status()[1], "COMPLETE")
                    client.disconnect()
                self.assertEqual(replay_status()[1], "STOPPED")
                client._MarketDataClient__on_ws_close()
                self.assertEqual(workers, [])
                self.assertFalse(client._reconnecting)
                # A later explicit owner subscription is distinct from retry.
                self.assertTrue(client._subscribe_websocket("destination", "2345-Odd"))
                self.assertTrue(client._manual_disconnect)  # The bridge never clears the SDK latch.

    def test_reconnected_event_needs_new_lot_specific_advancing_trade(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            sdk = FakeSession()
            callbacks = {}
            sdk.Quote = NS(set_cb_all=lambda cb: callbacks.update(tick=cb),
                           set_cb_event=lambda cb: callbacks.update(event=cb),
                           subscribe_all=lambda *args, **kwargs: None)
            now = [NOW]
            with ExecutionRuntime(Path(directory) / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
                    session_factory=sdk.binding, clock=lambda: now[0], native_prices=True) as runtime:
                runtime.session.watch_price("2345", True)
                generation = runtime.session.generation
                def qualified():
                    return runtime.price_source_status("2345", True)["native_qualified"]
                # tick() uses exchange-local wall time, while NOW is UTC.
                callbacks["tick"](tick(symbol="2345", total_volume=100))
                callbacks["tick"](tick(symbol="2345", total_volume=101))
                self.assertTrue(qualified())
                for name in ("DISCONNECTED", "RECONNECTING", "RECONNECTED"):
                    callbacks["event"](NS(event_code=name, event_msg="DO_NOT_EXPOSE"))
                    self.assertFalse(qualified())
                self.assertEqual(runtime.session.generation, generation)
                self.assertEqual(runtime.price_source_status()["quote_transport"]["state"], "RECONNECTED")
                self.assertNotIn("DO_NOT_EXPOSE", str(runtime.price_source_status()))
                callbacks["tick"](tick(symbol="2345", total_volume=102))
                self.assertFalse(qualified())  # Queued event at the recovery barrier.
                now[0] += timedelta(seconds=1)
                for odd, volume in ((False, 200), (False, 201), (True, 101)):
                    callbacks["tick"](tick(symbol="2345", odd_lot=odd, total_volume=volume,
                                           datetime="20261029100001"))
                self.assertFalse(qualified())
                callbacks["tick"](tick(symbol="2345", total_volume=102, datetime="20261029100001"))
                self.assertTrue(qualified())
                now[0] += timedelta(seconds=1)

                def disconnect_while_mapping(*args, **kwargs):
                    result = price_observation(*args, **kwargs)
                    callbacks["event"](NS(event_code="DISCONNECTED"))
                    return result

                with patch("execution_runtime.runtime.price_observation", side_effect=disconnect_while_mapping):
                    callbacks["tick"](tick(symbol="2345", total_volume=103, datetime="20261029100002"))
                self.assertEqual(runtime._prices[("2345", True)]["total_volume"], 102)
                callbacks["event"](NS(event_code="RECONNECTED"))
                now[0] += timedelta(seconds=6)
                self.assertFalse(qualified())
                now[0] = NOW + timedelta(hours=5, minutes=10)
                callbacks["event"](NS(event_code="RECONNECTED"))
                callbacks["tick"](tick(symbol="2345", total_volume=104, datetime="20261029133000"))
                self.assertFalse(qualified())
                self.assertEqual(runtime.price_source_status()["last_rejected_time"]["direction"], "STALE")

    def test_installed_taiwan_facade_signature_and_payload_contract(self):
        tree = ast.parse((ROOT / ".venv-kgi/Lib/site-packages/kgisuperpy/Quote.py").read_text(encoding="utf-8"))
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        self.assertIn("_Quote", [n.id for n in classes["_STKQuoteManager"].bases if isinstance(n, ast.Name)])
        methods = {n.name: n for n in classes["_Quote"].body if isinstance(n, ast.FunctionDef)}
        self.assertEqual([a.arg for a in methods["subscribe_all"].args.args], ["self", "symbol", "odd_lot", "version"])
        self.assertEqual([a.arg for a in methods["set_cb_all"].args.args], ["self", "callback", "version"])
        facade = ast.parse((ROOT / ".venv-kgi/Lib/site-packages/kgisuperpy/marketdata/quote_data/quotedata_facade.py").read_text(encoding="utf-8"))
        classes = {n.name: n for n in facade.body if isinstance(n, ast.ClassDef)}
        all_class = next(c for name, c in classes.items() if name.startswith("All_Stock_v1"))
        fields = {n.name for n in all_class.body if isinstance(n, ast.FunctionDef)}
        self.assertTrue({"datetime", "symbol", "close", "odd_lot", "volume", "simtrade", "suspend", "delay_time"} <= fields)

    def test_real_timestamp_lot_and_freshness_contract(self):
        result = price_observation(tick(odd_lot="0"), NOW)
        self.assertFalse(result["odd_lot"])
        self.assertEqual(result["observed_at"], NOW.isoformat())
        self.assertTrue(price_observation(tick(odd_lot="1"), NOW)["odd_lot"])
        self.assertEqual(price_observation(tick(datetime=20261029100000), NOW)["observed_at"], NOW.isoformat())
        for changes in ({"datetime": "20261029095950"}, {"datetime": "20261029100001"},
                        {"datetime": None}, {"datetime": "202610291000"}, {"simtrade": 1},
                        {"suspend": 1}, {"delay_time": 6}, {"volume": 0}, {"odd_lot": None}, {"close": "NaN"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                price_observation(tick(**changes), NOW)

    def test_normal_ticks_have_no_journal_io_and_real_trigger_is_once(self):
        for trigger in ("470", "560"):
            with self.subTest(trigger=trigger), TemporaryDirectory(dir=Path(__file__).parent) as directory:
                sdk = FakeSession()
                subscriptions, callbacks = [], []
                sdk.Quote = NS(set_cb_all=lambda cb: callbacks.append(cb),
                               subscribe_all=lambda symbol, odd_lot=False: subscriptions.append((symbol, odd_lot)))
                now = [NOW]
                with ExecutionRuntime(Path(directory) / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
                    session_factory=sdk.binding, clock=lambda: now[0], native_prices=True) as runtime:
                    self.assertEqual(callbacks, [])  # Account-only startup is not a quote subscription.
                    app = ExecutionApplication(runtime)
                    state = activate(app)
                    idle(runtime)
                    self.assertEqual(subscriptions, [("TEST", True)])
                    self.assertEqual(app.strategy_status("strategy-1")["price_source_status"]["status"], "WAITING_NATIVE_TRADE")
                    with patch.object(runtime._journal, "connection", side_effect=AssertionError("normal tick performed IO")):
                        for n in range(20):
                            callbacks[-1](tick(close=str(490 + n % 10), total_volume=100+n))
                    self.assertIsNone(runtime._price_error)
                    with runtime._journal.connection(readonly=True) as con:
                        self.assertEqual(con.execute("SELECT count(*) FROM journal WHERE kind='STRATEGY_PRICE_OBSERVED'").fetchone()[0], 0)
                    oid = state["entry"]["broker_order_id"]
                    sdk.event(sdk.broker.fill(oid, 60, price="500"))
                    idle(runtime)
                    # A depth update with unchanged cumulative volume cannot trigger.
                    callbacks[-1](tick(close=trigger, total_volume=119))
                    idle(runtime)
                    self.assertEqual(len(sdk.broker.attempts), 1)
                    callbacks[-1](tick(close=trigger, total_volume=120))
                    idle(runtime)
                    for _ in range(5):
                        callbacks[-1](tick(close=trigger, total_volume=120))
                    idle(runtime)
                    with runtime._journal.connection(readonly=True) as con:
                        self.assertEqual(con.execute("SELECT count(*) FROM journal WHERE kind='STRATEGY_PRICE_OBSERVED'").fetchone()[0], 1)
                    self.assertEqual(len(sdk.broker.attempts), 2)  # Entry plus one reserved exit.
                    self.assertEqual(sdk.broker.attempts[-1]["qty"], 60)
                    app.revise_strategy("strategy-1", StrategyRules("460", "570", "460"), source(),
                                        request_id="after-submit-revision", expected_revision=1)
                    self.assertEqual(app.strategy_status("strategy-1")["strategy_revision"], 2)
                    with self.assertRaisesRegex(ValueError, "NATIVE_PRICE_CALLBACK_REQUIRED"):
                        app.observe_strategy_price("strategy-1", source(), request_id="manual-price", expected_revision=2,
                                                   symbol="TEST", price="1")
                    now[0] += timedelta(seconds=6)
                    self.assertEqual(app.strategy_status("strategy-1")["price_source_status"]["status"], "STALE")
                    self.assertTrue(runtime.verify())


if __name__ == "__main__":
    unittest.main()
