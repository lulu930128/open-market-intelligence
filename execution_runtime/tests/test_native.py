"""Sanitized SDK-shaped fixtures only. No installed SDK import/login/network."""

from contextlib import ExitStack
from dataclasses import replace
import io
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from execution_runtime import __main__ as entry
from execution_runtime.application import ExecutionApplication
from execution_runtime.contracts import SessionTransportError
from execution_runtime.kgi import KgiSessionOwner
from execution_runtime.launch import child_environment, main as launch_main
from execution_runtime.native import NativeSessionFactory, NativeSettings, select_account
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.storage import OwnerLease
from .fake_sdk import ACCOUNT, DAY, NOW, SDK, FakeSession, command
from .test_strategy import activate, source
from .test_connection_lifecycle import eventually
from execution_runtime.strategy import StrategyRules


ROOT = Path(__file__).resolve().parents[2]
SETTINGS = NativeSettings(True, "sanitized-person", "sanitized-password")


def sdk_fixture(session):
    # Installed 2.1.0 facade: Account.ExecReport, NOT Order.ExecReport.
    order = NS(**{name: getattr(session, name) for name in
                  ("set_event", "create_order", "cancel_order", "get_trades")})
    api = NS(Order=order, Account=NS(OrderReport=session.account_report, ExecReport=session.ExecReport),
             show_account=Mock(return_value=[{"account_flag": "證券", "account": ACCOUNT}]),
             set_Account=Mock(), logout=Mock(side_effect=session.logout),
             set_disconnect_cb=session.set_disconnect_cb)
    sdk = NS(**vars(SDK), login=Mock(return_value=api))
    return sdk, api


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(TemporaryDirectory(dir=ROOT / "execution_runtime/tests"))
        self.root = Path(directory)
        for name in ("socket.create_connection", "urllib.request.urlopen"):
            self.stack.enter_context(patch(name, side_effect=AssertionError("network forbidden")))
        self.lease = OwnerLease(self.root / "native-session")
        self.lease.acquire()
        self.stack.callback(self.lease.release)
        self.session = FakeSession(callback_before_return=True)
        self.sdk, self.api = sdk_fixture(self.session)

    def factory(self, **kwargs):
        return NativeSessionFactory(SETTINGS, owner_lease=self.lease,
                                    sdk_loader=lambda: self.sdk, current_day=lambda: DAY, **kwargs)

    def test_explicit_mode_and_settings_repr_never_exposes_values(self):
        for mode, expected in (("true", True), ("false", False), ("1", True), ("off", False), ('"true"', True)):
            settings = NativeSettings.from_environment({"KGI_SUPERPY_SIMULATION": mode,
                "KGI_SUPERPY_PERSON_ID": "sanitized-person", "KGI_SUPERPY_PASSWORD": "sanitized-password"})
            self.assertIs(settings.simulation, expected)
            self.assertIs(settings.us_enabled, not expected)
            self.assertNotIn("sanitized", repr(settings))
        disabled = NativeSettings.from_environment({"KGI_SUPERPY_SIMULATION": "false",
            "KGI_SUPERPY_PERSON_ID": "sanitized-person", "KGI_SUPERPY_PASSWORD": "sanitized-password",
            "KGI_SUPERPY_US_ENABLED": "false"})
        self.assertFalse(disabled.us_enabled)
        for env in ({}, {"KGI_SUPERPY_SIMULATION": "tru"}, {"KGI_SUPERPY_SIMULATION": "false"}):
            with self.assertRaises(ValueError):
                NativeSettings.from_environment(env)

    def test_account_selection_matches_omi_bridge(self):
        rows = [{"account_flag": "證券", "account": ACCOUNT}, {"account_flag": "證券", "account": ACCOUNT},
                {"account_flag": "複委託", "account": "foreign-fixture"}]
        self.assertEqual(select_account(rows, ""), ACCOUNT)
        rows.append({"account_flag": "證券", "account": "second-fixture"})
        with self.assertRaisesRegex(ValueError, "KGI_ACCOUNT_SELECTION_REQUIRED"):
            select_account(rows, "")
        self.assertEqual(select_account(rows, ACCOUNT), ACCOUNT)
        for rows, configured in ((None, ""), ([], ""), (rows, "missing-fixture")):
            with self.assertRaises(ValueError):
                select_account(rows, configured)

    def test_prepare_adopts_exactly_one_session_and_installed_exec_report_facade(self):
        factory = self.factory()
        self.sdk.login.assert_not_called()
        binding = factory.prepare()
        self.assertEqual(binding.account_id, ACCOUNT)
        self.assertTrue(binding.cash_inventory_required)
        self.assertEqual(self.sdk.login.call_args.args, (SETTINGS.person_id, SETTINGS.password, True))
        self.api.set_Account.assert_called_once_with(ACCOUNT)
        runtime = ExecutionRuntime(self.root / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
            session_factory=factory, clock=lambda: NOW, strategy_effects=False)
        with runtime:
            self.assertEqual(self.sdk.login.call_count, 1)
            result = runtime._submit_engine(command())
            oid = result["broker_order_id"]
            self.session.event(self.session.broker.fill(oid, 3))
            self.session.broker.deal_rows[-1]["MarketNo"] = "fixture-market-fill"
            result = runtime.query()
            self.assertEqual(result["status"], "AVAILABLE")
            self.assertEqual(runtime.status(command().execution_id)["filled_shares"], 3)
            batch = runtime.session.query()
            self.assertTrue(any(o.source == "Account.ExecReport" for o in batch.observations))
            self.assertTrue(runtime.verify())
        self.api.logout.assert_called_once()

    def test_factory_requires_held_lease_before_any_login(self):
        self.lease.release()
        with self.assertRaisesRegex(ValueError, "KGI_OWNER_LEASE_REQUIRED"):
            self.factory()
        self.sdk.login.assert_not_called()

    def test_disconnect_during_account_binding_is_not_lost(self):
        self.api.set_Account.side_effect = lambda account: self.session.disconnect_callback()
        with self.assertRaisesRegex(ConnectionError, "KGI_CONNECT_FAILED"):
            self.factory().prepare()
        self.api.logout.assert_called_once_with()
        self.sdk.login.assert_called_once()
        self.assertEqual(self.session.broker.attempts, [])

    def test_disconnect_during_journal_handoff_keeps_the_same_latch(self):
        factory = self.factory()
        binding = factory.prepare()
        runtime = ExecutionRuntime(self.root / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
            session_factory=factory, clock=lambda: NOW, strategy_effects=False)
        original_bind = runtime.session._on_binding

        def interrupted(value):
            self.assertIs(value.disconnect_latch, binding.disconnect_latch)
            original_bind(value)
            self.session.disconnect_callback()

        with patch.object(runtime.session, "_on_binding", side_effect=interrupted):
            with self.assertRaisesRegex(ConnectionError, "KGI_CONNECT_FAILED"):
                runtime.start()
        self.assertTrue(binding.disconnect_latch.is_set())
        self.assertFalse(runtime.session.bound)
        self.sdk.login.assert_called_once()
        self.api.logout.assert_called_once_with()
        self.assertEqual(self.session.query_count, 0)

    def test_disconnect_before_owner_has_three_transport_proofs(self):
        for phase in ("already_disconnected", "during_registration", "after_prepare"):
            with self.subTest(phase=phase):
                self.api.logout.reset_mock()
                self.sdk.login.reset_mock()
                factory = self.factory()
                owner = KgiSessionOwner(factory, ACCOUNT, DAY, lambda *args: None)
                raw = NS(FIsConnected=phase != "already_disconnected")

                def register(callback):
                    self.session.set_disconnect_cb(callback)
                    if phase == "during_registration":
                        callback()

                with patch.object(self.api, "_ObjOrder", raw, create=True), \
                        patch.object(self.api, "set_disconnect_cb", side_effect=register):
                    if phase == "after_prepare":
                        factory.prepare()
                        self.session.disconnect_callback()
                    with self.assertRaisesRegex(ConnectionError, "KGI_CONNECT_FAILED"):
                        owner.start()
                self.api.logout.assert_called_once_with()
                self.sdk.login.assert_called_once()
                self.assertFalse(owner.bound)
                self.assertEqual(self.session.broker.attempts, [])

    def test_sdk_cnt_association_is_durable_and_scoped_to_the_original_session(self):
        factory = self.factory()
        path = self.root / "lineage.sqlite"
        order = self.api.Order
        self.session.submit_mode = "reject"
        create = order.create_order
        pending = NS(task="NewOrder", status="Pending", order_id="", seqno="CNT-1", ts="100000",
                     symbol="TEST", action="Buy", quantity=10, price=50, order_cond="CASH",
                     time_in_force="ROD", odd_lot="Odd")

        def pending_trade(impl, **args):
            trade = create(**args)
            trade.operations = [NS(task="NewOrder", status="Pending", nid=pending.seqno)]
            # Installed main._set_Account assigns bound methods to a facade.
            # Private maps live on the implementation, never on that facade.
            impl._rid = {"SDK-Request-1": trade}
            impl._cnt = {pending.seqno: "SDK-Request-1"}
            self.session.event(pending)
            return trade

        def run():
            return ExecutionRuntime(path, account_id=ACCOUNT, trade_date=DAY,
                session_factory=factory, clock=lambda: NOW, strategy_effects=False)

        with run() as runtime, patch.object(order, "create_order",
                                             new=MethodType(pending_trade, self.session)):
            submitted = runtime._submit_engine(command())
            self.assertEqual((submitted["state"], submitted["broker_order_id"]), ("UNKNOWN", None))
            self.assertTrue(runtime._strategy_idle.wait(2))
            self.assertEqual(runtime.readback()["unallocated_order_events"][0]["execution_id"], submitted["execution_id"])
        with run() as runtime:
            self.session.event(pending)  # Same CNT in a different login, no exact Trade proof.
            self.assertTrue(runtime._strategy_idle.wait(2))
            events = runtime.readback()["unallocated_order_events"]
            self.assertEqual([event["execution_id"] for event in events], [submitted["execution_id"], None])
            self.assertEqual(runtime.status(submitted["execution_id"])["state"], "UNKNOWN")
            self.assertEqual(runtime.external_orders(), [])

    def test_competing_native_entry_is_blocked_before_config_or_factory(self):
        with (patch.object(entry, "STATE", self.root), patch.object(entry, "NativeSessionFactory") as factory,
              patch.object(entry.NativeSettings, "from_environment") as settings):
            with self.assertRaisesRegex(RuntimeError, "EXECUTION_OWNER_ALREADY_ACTIVE"):
                entry.native_run(io.StringIO())
            factory.assert_not_called()
            settings.assert_not_called()

    def test_second_process_cannot_reach_factory_while_owner_is_held(self):
        code = "\n".join((
            "import io, sys",
            "from pathlib import Path",
            "from execution_runtime import __main__ as entry",
            "entry.STATE = Path(sys.argv[1])",
            "def forbidden(*a, **k): raise AssertionError('factory reached before lease')",
            "entry.NativeSessionFactory = forbidden",
            "try: entry.native_run(io.StringIO())",
            "except RuntimeError as exc:",
            "    assert str(exc) == 'EXECUTION_OWNER_ALREADY_ACTIVE'",
            "    print('OWNER_BLOCKED_BEFORE_LOGIN')",
            "else: raise AssertionError('second owner admitted')"))
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.root)], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "OWNER_BLOCKED_BEFORE_LOGIN")

    def test_prepare_failure_closes_and_never_retries(self):
        self.api.show_account.return_value = []
        factory = self.factory()
        with self.assertRaisesRegex(ValueError, "KGI_ACCOUNT_UNAVAILABLE"):
            factory.prepare()
        self.api.logout.assert_called_once()
        with self.assertRaisesRegex(ValueError, "KGI_FACTORY_FAILED_NO_RETRY"):
            factory()
        self.assertEqual(self.sdk.login.call_count, 1)

    def test_constructor_transport_unknown_does_not_retry_but_cleaned_up_transient_can(self):
        factory = self.factory()
        self.sdk.login.side_effect = TimeoutError("synthetic constructor result unknown")
        with self.assertRaisesRegex(ValueError, "KGI_LOGIN_OUTCOME_UNKNOWN"):
            factory.prepare()
        with self.assertRaisesRegex(ValueError, "KGI_FACTORY_FAILED_NO_RETRY"):
            factory()
        self.assertEqual(self.sdk.login.call_count, 1)
        self.sdk.login.side_effect = None
        self.api.show_account.side_effect = [ConnectionError("synthetic"), [{"account_flag": "證券", "account": ACCOUNT}]]
        factory = self.factory()
        with self.assertRaises(ConnectionError):
            factory.prepare()
        self.api.logout.assert_called_once()
        self.assertEqual(factory.prepare().account_id, ACCOUNT)
        factory.close_unclaimed()

    def test_failed_account_interface_does_not_become_connected(self):
        self.api.Account.ExecReport = None
        with self.assertRaisesRegex(ValueError, "KGI_ORDER_INTERFACE_UNAVAILABLE"):
            self.factory().prepare()
        self.api.logout.assert_called_once()

    def test_prelogin_transport_flags_retry_only_after_partial_facade_cleanup(self):
        for connected, code in ((False, "KGI_CONNECT_FAILED"), (None, "KGI_CONNECT_TIMEOUT")):
            with self.subTest(connected=connected):
                closed = Mock()
                partial = NS(_ObjOrder=NS(FIsConnected=connected, FIsLogon=None, Logout=closed))
                responses = iter((partial, self.api))
                def login(*args):
                    result = next(responses)
                    if result is self.api:
                        closed.assert_called_once_with()
                    return result
                self.sdk.login.reset_mock()
                self.sdk.login.side_effect = login
                factory = self.factory()
                with self.assertRaises(SessionTransportError) as failed:
                    factory.prepare()
                self.assertEqual(failed.exception.code, code)
                closed.assert_called_once_with()
                self.assertEqual(factory.prepare().account_id, ACCOUNT)
                self.assertEqual(self.sdk.login.call_count, 2)
                factory.close_unclaimed()

    def test_auth_unknown_and_malformed_login_states_never_retry(self):
        cases = (
            ({"FIsConnected": True, "FIsLogon": False}, "KGI_LOGIN_REJECTED"),
            ({"FIsConnected": False, "FIsLogon": False}, "KGI_LOGIN_REJECTED"),
            ({"FIsConnected": True, "FIsLogon": None}, "KGI_SESSION_CLOSE_UNVERIFIED"),
            ({}, "KGI_LOGIN_INCOMPLETE"),
            ({"FIsConnected": False}, "KGI_LOGIN_INCOMPLETE"),
            ({"FIsLogon": None}, "KGI_LOGIN_INCOMPLETE"),
            ({"FIsConnected": 0, "FIsLogon": None}, "KGI_LOGIN_INCOMPLETE"),
            ({"FIsConnected": False, "FIsLogon": 0}, "KGI_LOGIN_INCOMPLETE"),
            ({"FIsConnected": "False", "FIsLogon": None}, "KGI_LOGIN_INCOMPLETE"),
            ({"FIsConnected": False, "FIsLogon": True}, "KGI_LOGIN_INCOMPLETE"),
        )
        for flags, code in cases:
            with self.subTest(flags=flags):
                closed = Mock()
                self.sdk.login.reset_mock()
                self.sdk.login.return_value = NS(_ObjOrder=NS(**flags, Logout=closed))
                factory = self.factory()
                with self.assertRaisesRegex(ValueError, code):
                    factory.prepare()
                closed.assert_called_once_with()
                with self.assertRaisesRegex(ValueError, "KGI_FACTORY_FAILED_NO_RETRY"):
                    factory()
                self.assertEqual(self.sdk.login.call_count, 1)

    def test_known_partial_login_reassessment_requires_original_owner_and_completed_cleanup(self):
        partial = NS(_ObjOrder=NS(FIsConnected=True, FIsLogon=True), _logout=Mock())
        self.sdk.login.return_value = partial
        factory = self.factory()
        with self.assertRaisesRegex(ValueError, "KGI_LOGIN_INCOMPLETE"):
            factory.prepare()
        partial._logout.assert_called_once_with()
        self.assertFalse(factory.reassess_blocked("KGI_LOGIN_RESPONSE_UNKNOWN"))
        self.lease.release()
        with self.assertRaisesRegex(ValueError, "KGI_OWNER_LEASE_REQUIRED"):
            factory.reassess_blocked("KGI_LOGIN_INCOMPLETE")
        self.assertEqual(self.sdk.login.call_count, 1)
        self.lease.acquire()
        self.assertTrue(factory.reassess_blocked("KGI_LOGIN_INCOMPLETE"))
        self.assertFalse(factory.reassess_blocked("KGI_LOGIN_INCOMPLETE"))
        self.sdk.login.return_value = self.api
        factory.prepare()
        factory.close_unclaimed()
        self.assertEqual(self.sdk.login.call_count, 2)

    def test_known_partial_login_with_failed_cleanup_never_gets_window_permission(self):
        partial = NS(_ObjOrder=NS(FIsConnected=True, FIsLogon=True),
                     _logout=Mock(side_effect=RuntimeError("synthetic cleanup")))
        self.sdk.login.return_value = partial
        factory = self.factory()
        with self.assertRaisesRegex(ValueError, "KGI_SESSION_CLOSE_UNVERIFIED"):
            factory.prepare()
        self.assertFalse(factory.reassess_blocked("KGI_LOGIN_INCOMPLETE"))
        self.assertFalse(factory.reassess_blocked("KGI_SESSION_CLOSE_UNVERIFIED"))
        with self.assertRaisesRegex(ValueError, "KGI_FACTORY_FAILED_NO_RETRY"):
            factory()
        self.assertEqual(self.sdk.login.call_count, 1)

    def test_adopted_session_reassessment_checks_owner_before_closing(self):
        factory = self.factory()
        owner = KgiSessionOwner(factory, ACCOUNT, DAY, lambda *args: None)
        owner.start()
        self.stack.callback(owner.close)
        self.lease.release()
        with self.assertRaisesRegex(ValueError, "KGI_OWNER_LEASE_REQUIRED"):
            owner.reassess_blocked("SESSION_DISCONNECTED")
        self.api.logout.assert_not_called()
        self.assertTrue(owner.bound)
        self.assertEqual(self.sdk.login.call_count, 1)
        self.lease.acquire()
        self.assertTrue(owner.reassess_blocked("SESSION_DISCONNECTED"))
        self.api.logout.assert_called_once_with()
        self.assertFalse(owner.bound)
        self.assertEqual(self.sdk.login.call_count, 1)  # reassessment itself never logs in

    def test_partial_login_uses_full_sdk_cleanup_before_retry(self):
        quote_stop, trading_logout = Mock(), Mock()
        def cleanup():
            quote_stop()
            trading_logout()
        partial = NS(_Q=NS(stop=quote_stop), _logout=Mock(side_effect=cleanup),
            _ObjOrder=NS(FIsConnected=False, FIsLogon=None, Logout=trading_logout))
        self.sdk.login.side_effect = [partial, self.api]
        factory = self.factory()
        with self.assertRaises(SessionTransportError):
            factory.prepare()
        partial._logout.assert_called_once_with()
        quote_stop.assert_called_once_with()
        trading_logout.assert_called_once_with()
        self.assertEqual(factory.prepare().account_id, ACCOUNT)
        factory.close_unclaimed()

    def test_quote_worker_without_successful_full_cleanup_never_retries(self):
        for full_logout in (None, Mock(side_effect=RuntimeError("synthetic cleanup failed"))):
            with self.subTest(full_logout=full_logout):
                trading_logout = Mock()
                self.sdk.login.reset_mock()
                self.sdk.login.return_value = NS(_Q=NS(stop=Mock()), _logout=full_logout,
                    _ObjOrder=NS(FIsConnected=False, FIsLogon=None, Logout=trading_logout))
                factory = self.factory()
                with self.assertRaisesRegex(ValueError, "KGI_SESSION_CLOSE_UNVERIFIED"):
                    factory.prepare()
                trading_logout.assert_not_called()
                with self.assertRaisesRegex(ValueError, "KGI_FACTORY_FAILED_NO_RETRY"):
                    factory()
                self.assertEqual(self.sdk.login.call_count, 1)

    def test_prelogin_cleanup_failure_or_missing_close_blocks_another_login(self):
        for logout in (None, Mock(side_effect=RuntimeError("private synthetic detail"))):
            with self.subTest(logout=logout):
                self.sdk.login.reset_mock()
                self.sdk.login.return_value = NS(_ObjOrder=NS(FIsConnected=False, FIsLogon=None, Logout=logout))
                factory = self.factory()
                with self.assertRaisesRegex(ValueError, "KGI_SESSION_CLOSE_UNVERIFIED"):
                    factory.prepare()
                with self.assertRaisesRegex(ValueError, "KGI_FACTORY_FAILED_NO_RETRY"):
                    factory()
                self.assertEqual(self.sdk.login.call_count, 1)

    def test_native_disconnect_prelogin_failures_recover_without_resending_unknown(self):
        from execution_runtime.review import Draft
        next_session = FakeSession(self.session.broker)
        _, next_api = sdk_fixture(next_session)
        closed = Mock()
        partial = NS(_ObjOrder=NS(FIsConnected=False, FIsLogon=None, Logout=closed))
        self.sdk.login.side_effect = [self.api, partial, partial, next_api]
        runtime = ExecutionRuntime(self.root / "managed.sqlite", account_id=None, trade_date=DAY,
            session_factory=self.factory(), clock=lambda: NOW, strategy_effects=False)
        self.addCleanup(runtime.close)
        runtime.start_managed(retry_base=0.15, retry_cap=0.3, heartbeat=60)
        eventually(lambda: runtime.connection_status()["ready"])
        self.session.submit_mode = "error_after"
        app = ExecutionApplication(runtime)
        draft = app.draft(Draft(command(), "synthetic-owner", "MANUAL"))
        preview = app.preview(draft["review_id"], expected_revision=1)
        sent = app.confirm(draft["review_id"], expected_revision=1, expected_digest=preview["snapshot"]["digest"])
        self.assertEqual(sent["execution"]["state"], "UNKNOWN")
        self.session.disconnect_callback()
        eventually(lambda: runtime.connection_status()["actual"] == "BACKOFF")
        view = runtime.connection_status()
        self.assertEqual(view["last_error"], "KGI_CONNECT_FAILED")
        self.assertFalse(view["ready"])
        self.assertIsNotNone(view["retry_at"])
        self.assertGreaterEqual(view["retry_attempt"], 1)
        self.api.logout.assert_called_once_with()
        eventually(lambda: runtime.connection_status()["ready"])
        self.assertEqual(self.sdk.login.call_count, 4)
        self.assertEqual(closed.call_count, 2)
        self.assertIsNone(runtime.connection_status()["last_error"])
        self.assertIsNone(runtime.connection_status()["retry_at"])
        recovered = app.status(draft["review_id"])
        self.assertEqual(recovered["draft"], sent["draft"])
        self.assertEqual(recovered["execution"]["submit_claims"], 1)
        self.assertEqual(recovered["execution"]["state"], "UNKNOWN")
        self.assertEqual(len(self.session.broker.attempts), 1)
        self.assertEqual(self.session.broker.cancels, [])
        self.assertTrue(runtime.verify())

    def test_date_rollover_blocks_submit_query_and_cancel(self):
        factory = self.factory()
        binding = factory.prepare()
        owner = KgiSessionOwner(lambda: replace(binding, current_day=lambda: "2026-10-30"),
                                ACCOUNT, DAY, lambda *args: None)
        owner.start()
        try:
            from execution_runtime.contracts import BrokerKey
            self.assertEqual(owner.submit(command()).not_sent, "SESSION_DATE_EXPIRED")
            for call in (owner.query,
                         lambda: owner.cancel(BrokerKey(ACCOUNT, DAY, "fixture-order"), command())):
                with self.assertRaisesRegex(ValueError, "SESSION_DATE_EXPIRED"):
                    call()
            self.assertEqual(self.session.broker.attempts, [])
        finally:
            owner.close()

    def test_midnight_confirm_does_not_claim_or_submit(self):
        from execution_runtime.review import Draft
        current = [DAY]
        factory = NativeSessionFactory(SETTINGS, owner_lease=self.lease,
            sdk_loader=lambda: self.sdk, current_day=lambda: current[0])
        factory.prepare()
        with ExecutionRuntime(self.root / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
            session_factory=factory, clock=lambda: NOW, strategy_effects=False) as runtime:
            app = ExecutionApplication(runtime)
            drafted = app.draft(Draft(command(), "fixture-owner", "MANUAL"))
            preview = app.preview(drafted["review_id"], expected_revision=1)
            current[0] = "2026-10-30"
            with self.assertRaisesRegex(ValueError, "SESSION_DATE_EXPIRED"):
                app.confirm(drafted["review_id"], expected_revision=1, expected_digest=preview["snapshot"]["digest"])
            self.assertIsNone(app.status(drafted["review_id"])["execution_id"])
            self.assertEqual(self.session.broker.attempts, [])

    def test_reconnect_closes_first_and_keeps_account_pin(self):
        factory = self.factory()
        factory.prepare()
        owner = KgiSessionOwner(factory, ACCOUNT, DAY, lambda *args: None)
        owner.start()
        original_login = self.sdk.login.side_effect
        def second_login(*args):
            self.assertTrue(self.session.closed)
            return self.api
        self.sdk.login.side_effect = second_login
        owner.reconnect()
        self.assertEqual(self.sdk.login.call_count, 2)
        self.sdk.login.side_effect = original_login
        self.api.show_account.return_value = [{"account_flag": "證券", "account": "changed-fixture"}]
        with self.assertRaisesRegex(ValueError, "KGI_RECONNECT_ACCOUNT_CHANGED"):
            owner.reconnect()
        self.assertEqual(self.session.broker.attempts, [])

    def test_logout_failure_never_reconnects_or_releases_owner(self):
        factory = self.factory()
        factory.prepare()
        owner = KgiSessionOwner(factory, ACCOUNT, DAY, lambda *args: None)
        owner.start()
        self.api.logout.side_effect = RuntimeError("sanitized")
        with self.assertRaises(RuntimeError):
            owner.reconnect()
        self.assertEqual(self.sdk.login.call_count, 1)
        self.assertTrue(self.lease.held)
        self.api.logout.side_effect = self.session.logout
        owner.close()

    def test_default_native_strategy_effects_disabled_but_revision_remains_mutable(self):
        with ExecutionRuntime(self.root / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
                              session_factory=self.session.binding, clock=lambda: NOW,
                              strategy_effects=False) as runtime:
            app = ExecutionApplication(runtime)
            activate(app)
            updated = app.revise_strategy("strategy-1", StrategyRules("470", "560", "470"), source(),
                                          request_id="revision-2", expected_revision=1)
            self.assertEqual(updated["strategy_revision"], 2)
            self.assertIsNotNone(runtime._strategy_worker)
            with self.assertRaisesRegex(ValueError, "STRATEGY_EFFECTS_DISABLED"):
                app.exit_strategy("strategy-1", source(), request_id="exit-1", expected_revision=2)
            self.assertEqual(len(self.session.broker.attempts), 1)
            self.assertEqual(self.session.broker.cancels, [])

    def test_config_bootstrap_uses_only_sanitized_local_files_and_env_precedence(self):
        (self.root / ".env").write_text('KGI_SUPERPY_PERSON_ID="sanitized-person"\nKGI_SUPERPY_PASSWORD=one\nKGI_SUPERPY_SIMULATION=true\nUNRELATED=discard\n', encoding="utf-8")
        (self.root / ".env.runtime").write_text('KGI_SUPERPY_PASSWORD="two"\n', encoding="utf-8")
        child = child_environment(self.root, {"PATH": "fixture-path", "KGI_SUPERPY_SIMULATION": "false"})
        self.assertEqual(child["KGI_SUPERPY_PASSWORD"], "two")
        self.assertEqual(child["KGI_SUPERPY_SIMULATION"], "false")
        self.assertNotIn("UNRELATED", child)
        self.assertEqual(child["PATH"], "fixture-path")

    def test_launch_has_no_secrets_in_arguments_and_no_implicit_config_read(self):
        with patch("execution_runtime.launch.child_environment") as config, patch("execution_runtime.launch.subprocess.Popen") as run:
            with self.assertRaises(SystemExit):
                with patch("sys.stderr", io.StringIO()):
                    launch_main([])
            config.assert_not_called()
            config.return_value = {"KGI_SUPERPY_PASSWORD": "sanitized"}
            run.return_value.wait.side_effect = [KeyboardInterrupt(), 0]
            self.assertEqual(launch_main(["--connect"]), 0)
            self.assertNotIn("sanitized", str(run.call_args.args))
            self.assertEqual(run.call_args.kwargs["env"], config.return_value)
            self.assertNotIn("--enable-strategy-effects", run.call_args.args[0])
            run.return_value.kill.assert_not_called()
            run.return_value.terminate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
