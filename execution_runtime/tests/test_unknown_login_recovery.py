"""Bounded unknown-login recovery: Fake SDK, clocks, leases and Journal only."""

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import current_thread
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from execution.contracts import ExecutionRejected
from execution_runtime.application import ExecutionApplication
from execution_runtime.contracts import SessionRecoveryRequired
from execution_runtime.native import NativeSessionFactory, NativeSettings
from execution_runtime.review import Draft
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.storage import OwnerLease
from .fake_sdk import DAY, FakeSession, command
from .test_connection_lifecycle import eventually
from .test_connection_windows import Clock
from .test_native import sdk_fixture


class UnknownLoginRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("socket.create_connection", "urllib.request.urlopen"):
            guard = patch(name, side_effect=AssertionError("network forbidden"))
            guard.start()
            self.addCleanup(guard.stop)
        self.lease = OwnerLease(self.root / "native-session")
        self.lease.acquire()
        self.addCleanup(self.lease.release)
        self.clock = Clock("2026-11-10T08:25:00+08:00")
        self.session = FakeSession()
        self.sdk, self.api = sdk_fixture(self.session)
        self.factory = NativeSessionFactory(NativeSettings(True, "fake-person", "fake-password"),
            owner_lease=self.lease, sdk_loader=lambda: self.sdk, current_day=lambda: DAY)
        self.runtime = ExecutionRuntime(self.root / "journal.sqlite", account_id=None, trade_date=DAY,
            session_factory=self.factory, clock=self.clock, monotonic=lambda: self.clock.elapsed,
            strategy_effects=False)
        self.addCleanup(self.runtime.close)
        self.cleanups, self.lanes = [], []

    def partial(self, *, cleanup="verified", connected=True, logged_on=None):
        old = NS(FIsConnected=connected, FIsLogon=logged_on)
        quote = NS(stop=Mock())
        api = NS(_ObjOrder=old, _Q=quote)
        def close():
            quote.stop()
            if cleanup == "throws":
                raise RuntimeError("synthetic cleanup failure")
            if cleanup != "noop":
                if cleanup != "flag_stuck":
                    old.FIsConnected = False
                del api._ObjOrder
                del api._Q
        closed = Mock(side_effect=close)
        api._logout = closed
        self.cleanups.append(closed)
        return api

    def responses(self, *values):
        responses = iter(values)
        def login(*args):
            self.assertTrue(self.lease.held)
            self.assertTrue(self.runtime.session._lock._is_owned())
            self.assertTrue(self.runtime._operation_lock._is_owned())
            self.lanes.append(current_thread().name)
            value = next(responses)
            if isinstance(value, BaseException):
                raise value
            return value
        self.sdk.login.side_effect = login

    def start_pending(self):
        self.runtime.start_managed()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BACKOFF")
        view = self.runtime.connection_status()
        self.assertEqual(view["last_error"], "KGI_LOGIN_RESPONSE_UNKNOWN")
        self.assertEqual(view["login_recovery"]["state"], "RETRY_PENDING")
        self.assertEqual(view["login_recovery"]["retry_attempts"], 0)
        self.assertEqual(view["login_recovery"]["retry_limit"], 1)
        self.assertTrue(view["login_recovery"]["initial_cleanup_verified"])
        self.assertEqual(view["retry_at"], (self.clock() + timedelta(seconds=5)).isoformat())
        self.assertEqual(self.sdk.login.call_count, 1)

    def advance(self):
        self.clock.set((self.clock() + timedelta(seconds=5)).isoformat(), elapsed=5)

    def assert_no_future_retry(self, expected_calls):
        for stamp in ("2026-11-10T22:20:00+08:00", "2026-11-11T08:25:00+08:00"):
            self.clock.set(stamp, elapsed=50000)
            eventually(lambda: (self.runtime.connection_status()["blocked_reassessment"] or {}).get("windows")
                       == self.runtime.connection_status()["schedule"]["active_windows"])
            self.assertEqual(self.runtime.connection_status()["actual"], "BLOCKED")
            self.assertIsNone(self.runtime.connection_status()["retry_at"])
            self.assertEqual(self.sdk.login.call_count, expected_calls)
        self.assertIs(self.runtime.session._factory, self.factory)
        self.assertTrue(self.lease.held)
        competitor = OwnerLease(self.root / "native-session")
        with self.assertRaisesRegex(RuntimeError, "EXECUTION_OWNER_ALREADY_ACTIVE"):
            competitor.acquire()

    def test_first_unknown_then_success_reconciles_on_same_owner_and_lane(self):
        partial = self.partial()
        self.responses(partial, self.api)
        self.start_pending()
        self.cleanups[0].assert_called_once_with()
        self.assertFalse(hasattr(partial, "_ObjOrder"))
        self.assertFalse(hasattr(partial, "_Q"))
        self.assertNotIsInstance(SessionRecoveryRequired(), ConnectionError)
        for _ in range(10):
            self.runtime.connection_status()
        self.assertEqual(self.sdk.login.call_count, 1)
        self.advance()
        eventually(lambda: self.runtime.connection_status()["ready"])
        view = self.runtime.connection_status()
        self.assertEqual(view["login_recovery"]["state"], "RECOVERED")
        self.assertEqual(view["login_recovery"]["retry_attempts"], 1)
        self.assertEqual(view["login_recovery"]["readback_status"], "AVAILABLE")
        self.assertEqual(view["last_broker_read"]["status"], "AVAILABLE")
        self.assertEqual({r["source"] for r in view["last_broker_read"]["sources"]},
                         {"Account.OrderReport", "Order.get_trades(full=True)", "Account.ExecReport"})
        self.assertGreater(self.session.query_count, 0)
        self.assertIn(True, self.session.full_reads)
        self.assertEqual(self.sdk.login.call_count, 2)
        self.assertEqual(set(self.lanes), {"execution-connection"})
        self.assertIs(self.runtime.session._factory, self.factory)
        self.assertFalse(view["us"]["ready"])
        self.assertEqual(view["us"]["live_execution"], "NOT_BOUND")
        self.assertEqual(self.session.broker.attempts, [])
        self.assertEqual(self.session.broker.cancels, [])

    def test_two_unknowns_stop_at_two_logins_even_across_later_windows(self):
        self.responses(self.partial(), self.partial())
        self.start_pending()
        self.advance()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        view = self.runtime.connection_status()
        self.assertEqual(view["last_error"], "KGI_LOGIN_RESPONSE_UNKNOWN")
        self.assertEqual(view["login_recovery"]["state"], "BLOCKED")
        self.assertEqual(view["login_recovery"]["retry_attempts"], 1)
        for cleanup in self.cleanups:
            cleanup.assert_called_once_with()
        with self.assertRaisesRegex(ValueError, "KGI_FACTORY_FAILED_NO_RETRY"):
            self.factory()
        self.assert_no_future_retry(2)
        # An explicit recovery action cannot replenish the owner-lifetime budget.
        for _ in range(3):
            with self.assertRaisesRegex(ValueError, "EXECUTOR_NOT_READY"):
                self.runtime.request_reconnect()
        self.assertEqual(self.sdk.login.call_count, 2)

    def assert_cleanup_blocks(self, mode):
        self.responses(self.partial(cleanup=mode), self.api)
        self.runtime.start_managed()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        self.assertEqual(self.runtime.connection_status()["last_error"], "KGI_SESSION_CLOSE_UNVERIFIED")
        self.assertIsNone(self.runtime.connection_status()["login_recovery"])
        self.cleanups[0].assert_called_once_with()
        self.assert_no_future_retry(1)

    def test_cleanup_exception_does_not_retry(self):
        self.assert_cleanup_blocks("throws")

    def test_cleanup_return_without_facade_clear_does_not_retry(self):
        self.assert_cleanup_blocks("noop")

    def test_facade_clear_without_transport_disconnect_does_not_retry(self):
        self.assert_cleanup_blocks("flag_stuck")

    def assert_retry_failure(self, response, code):
        self.responses(self.partial(), response)
        self.start_pending()
        self.advance()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        self.assertEqual(self.runtime.connection_status()["last_error"], code)
        self.assertEqual(self.runtime.connection_status()["login_recovery"]["retry_attempts"], 1)
        self.assert_no_future_retry(2)

    def test_retry_constructor_unknown_is_fatal(self):
        self.assert_retry_failure(TimeoutError("synthetic constructor"), "KGI_LOGIN_OUTCOME_UNKNOWN")

    def test_retry_auth_rejected_is_fatal(self):
        self.assert_retry_failure(self.partial(logged_on=False), "KGI_LOGIN_REJECTED")

    def test_retry_transport_failure_does_not_enter_unbounded_transport_backoff(self):
        self.assert_retry_failure(self.partial(connected=False), "KGI_CONNECT_FAILED")

    def test_retry_cleanup_failure_is_fatal(self):
        self.assert_retry_failure(self.partial(cleanup="throws"), "KGI_SESSION_CLOSE_UNVERIFIED")

    def test_retry_success_without_readback_is_blocked(self):
        self.session.query_error = True
        self.responses(self.partial(), self.api)
        self.start_pending()
        self.advance()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        view = self.runtime.connection_status()
        self.assertEqual(view["last_error"], "KGI_RECOVERY_READBACK_UNVERIFIED")
        self.assertFalse(view["ready"])
        self.assertEqual(view["last_broker_read"]["status"], "UNAVAILABLE")
        self.assert_no_future_retry(2)

    def test_completed_partial_readback_remains_visible_after_connection_recovery(self):
        self.session.broker.order_rows.append({"OrderNo": "invalid-fixture", "TradeDate": DAY.replace("-", ""),
                                              "StockID": "TEST", "Qty": 1})
        self.responses(self.partial(), self.api)
        self.start_pending()
        self.advance()
        eventually(lambda: self.runtime.connection_status()["ready"])
        view = self.runtime.connection_status()
        self.assertEqual(view["login_recovery"]["state"], "RECOVERED")
        self.assertEqual(view["login_recovery"]["readback_status"], "PARTIAL")
        self.assertEqual(view["last_broker_read"]["status"], "PARTIAL")
        self.assertEqual(self.sdk.login.call_count, 2)
        self.assertEqual(self.session.broker.attempts, [])

    def test_lost_owner_prevents_retry_and_reacquiring_lease_does_not_clear_block(self):
        self.responses(self.partial(), self.api)
        self.start_pending()
        self.lease.release()
        self.advance()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        self.assertEqual(self.runtime.connection_status()["last_error"], "KGI_OWNER_LEASE_REQUIRED")
        self.assertEqual(self.sdk.login.call_count, 1)
        self.lease.acquire()
        self.assert_no_future_retry(1)

    def test_success_does_not_refill_unknown_retry_allowance_in_same_owner(self):
        self.responses(self.partial(), self.api, self.partial())
        self.start_pending()
        self.advance()
        eventually(lambda: self.runtime.connection_status()["ready"])
        self.session.disconnect_callback()
        eventually(lambda: self.runtime.connection_status()["actual"] == "RECOVERING")
        self.advance()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        self.assertEqual(self.runtime.connection_status()["last_error"], "KGI_LOGIN_RESPONSE_UNKNOWN")
        self.assertEqual(self.runtime.connection_status()["login_recovery"]["retry_attempts"], 1)
        self.assert_no_future_retry(3)  # one recovered episode, then a new failure; no fourth login

    def test_stop_during_backoff_prevents_retry_and_later_window_start(self):
        self.responses(self.partial(), self.api)
        self.start_pending()
        self.runtime.request_offline(reason="OPERATOR_STOP")
        eventually(lambda: self.runtime.connection_status()["actual"] == "OFFLINE")
        self.clock.set("2026-11-10T22:20:00+08:00", elapsed=50000)
        time.sleep(0.15)
        self.assertEqual(self.sdk.login.call_count, 1)
        self.assertEqual(self.runtime.connection_status()["desired"], "OFFLINE")
        self.assertEqual(self.session.broker.attempts, [])

    def test_weekend_never_logs_in_then_same_worker_can_recover_on_weekday(self):
        self.clock.set("2026-11-14T12:00:00+08:00")
        self.responses(self.partial(), self.api)
        self.runtime.start_managed()
        eventually(lambda: self.runtime.connection_status()["actual"] == "WAITING_WINDOW")
        time.sleep(0.15)
        self.sdk.login.assert_not_called()
        self.clock.set("2026-11-16T08:25:00+08:00", elapsed=172800)
        eventually(lambda: self.runtime.connection_status()["actual"] == "BACKOFF")
        self.advance()
        eventually(lambda: self.runtime.connection_status()["ready"])
        self.assertEqual(self.sdk.login.call_count, 2)
        self.assertEqual(self.session.broker.attempts, [])

    def test_existing_unknown_order_is_not_replayed_during_login_recovery(self):
        next_session = FakeSession(self.session.broker)
        _, next_api = sdk_fixture(next_session)
        self.responses(self.api, self.partial(), next_api)
        self.runtime.start_managed()
        eventually(lambda: self.runtime.connection_status()["ready"])
        self.session.submit_mode = "error_after"
        app = ExecutionApplication(self.runtime)
        draft = app.draft(Draft(command(), "fake-owner", "MANUAL"))
        preview = app.preview(draft["review_id"], expected_revision=1)
        sent = app.confirm(draft["review_id"], expected_revision=1, expected_digest=preview["snapshot"]["digest"])
        self.assertEqual(sent["execution"]["state"], "UNKNOWN")
        original = sent["draft"]
        self.session.disconnect_callback()
        eventually(lambda: self.runtime.connection_status()["actual"] == "RECOVERING")
        self.advance()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BACKOFF")
        self.advance()
        eventually(lambda: self.runtime.connection_status()["ready"])
        result = app.status(draft["review_id"])
        self.assertEqual(result["execution"]["state"], "UNKNOWN")
        self.assertEqual(result["draft"], original)
        self.assertEqual(len(self.session.broker.attempts), 1)
        self.assertEqual(self.session.broker.cancels, [])
        self.assertEqual(self.sdk.login.call_count, 3)  # initial healthy + unknown + one recovery
        self.assertTrue(self.runtime.verify())


if __name__ == "__main__":
    unittest.main()
