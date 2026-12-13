"""Bounded foreground admission against a busy owner, with no vendor IO."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from execution.contracts import ExecutionRejected
from execution_runtime import service
from execution_runtime.application import ExecutionApplication
from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession
from .test_connection_lifecycle import eventually


class ForegroundAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.sdk = FakeSession()
        self.runtime = ExecutionRuntime(Path(self.temp.name) / "native.sqlite", account_id=ACCOUNT,
            trade_date=DAY, session_factory=self.sdk.binding, clock=lambda: NOW, strategy_effects=False)
        self.runtime.start()
        self.addCleanup(self.runtime.close)
        self.app = ExecutionApplication(self.runtime)

    def handle(self, operation):
        return service.handle(self.runtime, self.app, {"operation": operation}, simulation=True, loaded="fixture")

    def start_request(self, operation="query"):
        done, values = Event(), []
        def run():
            try:
                values.append(self.handle(operation))
            except Exception as exc:
                values.append(exc)
            finally:
                done.set()
        worker = Thread(target=run)
        worker.start()
        return worker, done, values

    @contextmanager
    def heartbeat(self, name="heartbeat"):
        entered, release = Event(), Event()
        def hold():
            with self.runtime.operation(name):
                entered.set()
                release.wait(5)
        worker = Thread(target=hold)
        worker.start()
        self.assertTrue(entered.wait(1))
        try:
            yield release
        finally:
            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())

    def test_read_waits_for_heartbeat_while_status_stays_responsive(self):
        with self.heartbeat() as release:
            worker, done, values = self.start_request()
            try:
                self.assertFalse(done.wait(0.1), values)
                start = time.monotonic()
                status, _ = self.handle("status")
                self.assertLess(time.monotonic() - start, 0.3)
                self.assertEqual(status["connection"]["busy"]["operation"], "heartbeat")
                self.assertEqual(status["connection"]["foreground_admission"]["state"], "WAITABLE")
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(values[0][0]["status"], "AVAILABLE")
        self.assertEqual(self.sdk.broker.attempts, [])

    def test_deadline_rejects_before_dispatch_and_never_runs_later(self):
        with self.heartbeat(), patch("execution_runtime.runtime.FOREGROUND_WAIT_SECONDS", 0.08), \
                patch.object(self.app, "query") as query:
            worker, done, values = self.start_request()
            self.assertTrue(done.wait(1))
            worker.join(1)
            self.assertIsInstance(values[0], ExecutionRejected)
            self.assertEqual(values[0].code, "EXECUTOR_BUSY")
            query.assert_not_called()
        time.sleep(0.05)
        query.assert_not_called()
        self.assertEqual(self.runtime.connection_status()["foreground_admission"]["pending"], 0)

    def test_us_read_allows_bounded_tw_read_but_protection_has_priority(self):
        with self.heartbeat("US.query") as release:
            self.assertEqual(self.runtime.connection_status()["foreground_admission"]["state"], "WAITABLE")
            self.runtime._protection_pending.set()
            try:
                self.assertEqual(self.runtime.connection_status()["foreground_admission"]["state"], "BLOCKED")
            finally:
                self.runtime._protection_pending.clear()
            worker, done, values = self.start_request("readback")
            release.set()
            self.assertTrue(done.wait(2))
            worker.join()
            self.assertEqual(values[0][0]["trade_date"], DAY)

    def test_stop_cancels_waiter_without_waiting_for_sdk_release(self):
        with self.heartbeat() as release, patch.object(self.app, "query") as query:
            worker, done, values = self.start_request()
            try:
                eventually(lambda: self.runtime.connection_status()["foreground_admission"]["pending"] == 1)
                result, stopping = self.handle("stop")
                self.assertTrue(stopping)
                self.assertEqual(result["status"], "STOPPING")
                self.assertTrue(done.wait(0.5))
                self.assertEqual(values[0].code, "EXECUTOR_OFFLINE")
                query.assert_not_called()
            finally:
                release.set()
                worker.join(2)

    def test_command_deadline_has_no_late_dispatch_after_lane_is_released(self):
        with self.heartbeat(), patch("execution_runtime.runtime.FOREGROUND_WAIT_SECONDS", 0.08), \
                patch.object(service, "_command") as dispatch:
            worker, done, values = self.start_request("command")
            self.assertTrue(done.wait(1))
            worker.join(1)
            self.assertEqual(values[0].code, "EXECUTOR_BUSY")
            dispatch.assert_not_called()
        time.sleep(0.05)
        dispatch.assert_not_called()

    def test_fifo_waiters_and_background_yield_before_next_sdk_call(self):
        order, errors = [], []
        release_first, first_entered = Event(), Event()
        def foreground(label):
            try:
                with self.runtime.foreground_operation(label):
                    order.append(label)
                    if label == "first":
                        first_entered.set()
                        release_first.wait(3)
            except Exception as exc:
                errors.append(exc)
        workers = []
        try:
            with self.runtime.operation("heartbeat"):
                for label in ("first", "second"):
                    worker = Thread(target=foreground, args=(label,))
                    worker.start(); workers.append(worker)
                    eventually(lambda: self.runtime.connection_status()["foreground_admission"]["pending"] == len(workers))
                with self.assertRaisesRegex(ExecutionRejected, "EXECUTOR_BUSY"):
                    with self.runtime.operation("heartbeat", blocking=False, background=True):
                        self.fail("background must yield to admitted foreground demand")
            self.assertTrue(first_entered.wait(1))
            self.assertEqual(order, ["first"])
        finally:
            release_first.set()
            for worker in workers:
                worker.join(2)
        self.assertEqual(errors, [])
        self.assertEqual(order, ["first", "second"])
        self.assertEqual(self.runtime.connection_status()["foreground_admission"]["pending"], 0)

    def test_recovery_and_offline_never_advertise_waitable_admission(self):
        with self.heartbeat():
            self.runtime._actual = "RECOVERING"
            self.assertEqual(self.runtime.connection_status()["foreground_admission"]["state"], "BLOCKED")
            self.runtime._actual = "ONLINE"
            self.runtime.request_offline()
            self.assertEqual(self.runtime.connection_status()["foreground_admission"]["state"], "BLOCKED")

    def test_strategy_pump_yields_to_a_queued_manual_read_between_strategies(self):
        self.assertTrue(self.runtime._strategy_idle.wait(2))
        plan = [SimpleNamespace(rules=SimpleNamespace(enabled=True), exit_reason=None, market=None)
                for _ in range(2)]
        remaining, order = list(plan), []
        entered, release = Event(), Event()

        def coordinate(strategy, *, priority_stop=False):
            self.assertIs(strategy, remaining.pop(0))
            order.append("strategy")
            if strategy is plan[0]:
                entered.set()
                release.wait(3)
            return False

        actual_readback = self.app.readback
        with patch.object(self.runtime, "_coordinatable_strategies", side_effect=lambda con: list(remaining)), \
                patch.object(self.runtime, "_try_protection_strategy", side_effect=coordinate), \
                patch.object(self.app, "readback", side_effect=lambda **options: (order.append("manual"), actual_readback(**options))[1]):
            self.runtime._wake_strategies()
            try:
                self.assertTrue(entered.wait(2))
                admission = self.runtime.connection_status()["foreground_admission"]
                self.assertEqual(admission["state"], "WAITABLE")
                worker, done, values = self.start_request("readback")
                eventually(lambda: self.runtime.connection_status()["foreground_admission"]["pending"] == 1)
            finally:
                release.set()
            self.assertTrue(done.wait(3))
            worker.join(2)
            self.assertEqual(values[0][0]["trade_date"], DAY)
            self.assertTrue(self.runtime._strategy_idle.wait(3))
        self.assertEqual(order, ["strategy", "manual", "strategy"])

    def test_disabled_tw_legacy_effects_never_enter_inventory_or_strategy_reads(self):
        with patch.object(self.runtime, "_refresh_cash_inventory") as inventory, \
                patch.object(self.runtime, "_strategies") as strategies:
            self.runtime._coordinate_legacy_strategies()
        inventory.assert_not_called()
        strategies.assert_not_called()


if __name__ == "__main__":
    unittest.main()
