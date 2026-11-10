"""Explicit managed recovery uses only fake SDKs and temporary Journals."""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import current_thread
import time
import unittest
from unittest.mock import patch

from execution.contracts import ExecutionRejected
from execution_runtime.application import ExecutionApplication
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.service import handle
from .fake_sdk import DAY
from .test_connection_lifecycle import Factory, eventually
from .test_connection_windows import Clock


class RecordingFactory(Factory):
    def __init__(self):
        super().__init__()
        self.threads = []

    def __call__(self):
        self.threads.append(current_thread().name)
        return super().__call__()


class ManualConnectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.clock = Clock("2026-11-14T12:00:00+08:00")
        self.factory = RecordingFactory()
        self.runtime = ExecutionRuntime(Path(temp.name) / "journal.sqlite", account_id=None,
            trade_date=DAY, session_factory=self.factory, clock=self.clock,
            monotonic=lambda: self.clock.elapsed, strategy_effects=False)
        self.addCleanup(self.runtime.close)
        self.addCleanup(self.factory.release.set)
        self.app = ExecutionApplication(self.runtime)
        self.runtime.start_managed()
        eventually(lambda: self.runtime.connection_status()["actual"] == "WAITING_WINDOW")

    def request(self, operation="reconnect", **extra):
        return handle(self.runtime, self.app, {"operation": operation, **extra},
                      simulation=True, loaded="fixture")[0]

    def test_cold_reconnect_uses_existing_worker_and_does_not_send_orders(self):
        for _ in range(3):
            self.request("status")
        self.assertEqual(self.factory.attempts, 0)
        result = self.request()
        self.assertEqual(result["status"], "RECOVERY_REQUESTED")
        self.assertFalse(result["resend"])
        eventually(lambda: self.runtime.connection_status()["ready"])
        self.assertEqual(self.factory.threads, ["execution-connection"])
        self.assertEqual(self.runtime.connection_status()["last_broker_read"]["status"], "AVAILABLE")
        self.assertEqual(self.factory.broker.attempts, [])
        self.assertEqual(self.factory.broker.cancels, [])

    def test_repeated_requests_coalesce_and_do_not_interrupt_inflight_login(self):
        self.factory.release.clear()
        first = self.request()["connection"]["manual_demand"]
        self.assertTrue(self.factory.entered.wait(2))
        started = time.monotonic()
        for _ in range(10):
            self.assertEqual(self.request()["connection"]["manual_demand"], first)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(self.factory.attempts, 1)
        self.factory.release.set()
        eventually(lambda: self.runtime.connection_status()["ready"])
        self.request()
        time.sleep(0.15)
        self.assertEqual(self.factory.attempts, 1)

    def test_expiry_ends_off_hours_retry_but_keeps_healthy_session(self):
        self.request()
        eventually(lambda: self.runtime.connection_status()["ready"])
        self.clock.set("2026-11-14T12:16:00+08:00", elapsed=960)
        self.assertFalse(self.runtime.connection_status()["manual_demand"]["active"])
        self.assertFalse(self.factory.sessions[-1].closed)
        self.factory.sessions[-1].disconnect_callback()
        eventually(lambda: self.runtime.connection_status()["actual"] == "WAITING_WINDOW")
        self.assertEqual(self.factory.attempts, 1)
        self.request()
        self.clock.elapsed += 5
        eventually(lambda: self.runtime.connection_status()["ready"])
        self.assertEqual(self.factory.attempts, 2)

    def test_repeated_request_preserves_transport_backoff(self):
        self.factory.errors = [ConnectionError("synthetic")]
        self.request()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BACKOFF")
        due = self.runtime.connection_status()["retry_at"]
        for _ in range(5):
            self.request()
        self.assertEqual(self.runtime.connection_status()["retry_at"], due)
        self.assertEqual(self.factory.attempts, 1)
        self.clock.elapsed += 7
        eventually(lambda: self.runtime.connection_status()["ready"])

    def test_blocked_cannot_be_reset_by_manual_demand(self):
        self.factory.errors = [ExecutionRejected("KGI_LOGIN_INCOMPLETE")]
        self.request()
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        for _ in range(3):
            with self.assertRaisesRegex(ValueError, "EXECUTOR_NOT_READY"):
                self.request()
        self.assertEqual(self.factory.attempts, 1)
        self.assertEqual(self.runtime.connection_status()["last_error"], "KGI_LOGIN_INCOMPLETE")

    def test_stop_wins_over_inflight_login_and_rejects_new_demand(self):
        self.factory.release.clear()
        self.request()
        self.assertTrue(self.factory.entered.wait(2))
        self.request("stop")
        with self.assertRaisesRegex(ValueError, "EXECUTOR_OFFLINE"):
            self.request()
        self.assertFalse(self.runtime.connection_status()["manual_demand"]["active"])
        self.factory.release.set()
        eventually(lambda: self.runtime.connection_status()["actual"] == "OFFLINE")
        self.assertEqual(self.factory.attempts, 1)
        self.assertTrue(self.factory.sessions[-1].closed)

    def test_queries_and_invalid_requests_do_not_create_demand(self):
        for operation in ("query", "readback"):
            with self.assertRaisesRegex(ValueError, "EXECUTOR_NOT_READY"):
                self.request(operation)
        with self.assertRaises(ValueError):
            self.request(unexpected=True)
        self.assertEqual(self.factory.attempts, 0)
        self.assertFalse(self.runtime.path.exists())

    def test_missing_worker_cannot_acknowledge_recovery(self):
        with patch.object(self.runtime, '_lifecycle_worker', None):
            with self.assertRaisesRegex(ValueError, 'EXECUTOR_NOT_READY'):
                self.request()
        self.assertEqual(self.factory.attempts, 0)


if __name__ == "__main__":
    unittest.main()
