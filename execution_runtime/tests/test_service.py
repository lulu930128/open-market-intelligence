"""Actual Windows named-pipe lifecycle with sanitized existing runtime fixtures."""

import io
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from execution_runtime.application import ExecutionApplication
from execution_runtime import service, control
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.launch import read_receipt, wait_startup
from execution.contracts import ExecutionRejected
from .test_connection_lifecycle import Factory, eventually
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession
from .test_strategy import activate, source, idle


ROOT = Path(__file__).resolve().parents[2]


class ServiceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows pipe acceptance")
    def test_busy_pipe_reads_wait_and_stop_remains_responsive(self):
        with self.managed_pipe([NOW]) as fixture:
            eventually(lambda: fixture.runtime.connection_status()["ready"])
            entered, release = Event(), Event()
            results = []
            def heartbeat():
                with fixture.runtime.operation("heartbeat"):
                    entered.set()
                    release.wait(5)
            busy = Thread(target=heartbeat)
            busy.start()
            self.assertTrue(entered.wait(1))
            readers = [Thread(target=lambda: results.append(control.request_control({"operation": "query"})))
                       for _ in range(2)]
            try:
                for reader in readers:
                    reader.start()
                eventually(lambda: fixture.runtime.connection_status()["foreground_admission"]["pending"] == 2)
                started = time.monotonic()
                view = control.request_control({"operation": "status"})
                self.assertTrue(view["ok"])
                self.assertEqual(view["result"]["connection"]["foreground_admission"]["pending"], 2)
                self.assertTrue(control.request_control({"operation": "stop"})["ok"])
                self.assertLess(time.monotonic() - started, 1)
                for reader in readers:
                    reader.join(1)
                    self.assertFalse(reader.is_alive())
                self.assertEqual([r.get("code") for r in results], ["EXECUTOR_OFFLINE"] * 2)
            finally:
                release.set()
                busy.join(2)
                for reader in readers:
                    reader.join(2)
                fixture.thread.join(3)
            self.assertEqual(fixture.factory.broker.attempts, [])

    @unittest.skipUnless(os.name == "nt", "Windows pipe acceptance")
    def test_explicit_cold_recovery_through_same_pipe_owner(self):
        now = [datetime.fromisoformat("2026-11-14T12:00:00+08:00")]
        with self.managed_pipe(now) as fixture:
            eventually(lambda: bool(fixture.records))
            result = control.request_control({"operation": "reconnect"})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["result"]["status"], "RECOVERY_REQUESTED")
            eventually(lambda: fixture.runtime.connection_status()["ready"])
            self.assertTrue(control.request_control({"operation": "query"})["ok"])
            self.assertEqual(fixture.factory.attempts, 1)
            self.assertEqual(fixture.factory.broker.attempts, [])
            self.assertEqual(fixture.factory.broker.cancels, [])

    @contextmanager
    def managed_pipe(self, now, startup_hook=None):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory)
            factory = Factory()
            runtime = ExecutionRuntime(path / "journal.sqlite", account_id=None, trade_date=DAY,
                session_factory=factory, clock=lambda: now[0], strategy_effects=False)
            address = r"\\.\pipe\omi-waiting-fixture-" + uuid4().hex
            identity, records, errors = uuid4().hex, [], []
            def startup(value):
                service.record_startup(path, identity, value)
                records.append(value)
                if startup_hook is not None:
                    startup_hook(value)
            def serve():
                try:
                    service.serve_runtime(runtime, ExecutionApplication(runtime), True, path, startup=startup)
                except BaseException as exc:
                    errors.append(exc)
            with patch.object(service, "ADDRESS", address), patch.object(control, "ADDRESS", address):
                runtime.start_managed(retry_base=0.03, retry_cap=0.1)
                thread = Thread(target=serve, daemon=True)
                thread.start()
                try:
                    yield NS(runtime=runtime, factory=factory, path=path, identity=identity,
                             records=records, errors=errors, thread=thread)
                finally:
                    if thread.is_alive():
                        control.request_control({"operation": "stop"})
                        thread.join(5)
                    runtime.close()
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(errors, [])

    @unittest.skipUnless(os.name == "nt", "Windows pipe acceptance")
    def test_weekend_cold_start_receipt_waits_then_tracks_online_and_blocked(self):
        now = [datetime.fromisoformat("2026-11-14T12:00:00+08:00")]
        with self.managed_pipe(now) as fixture:
            target = fixture.path / ("startup-" + fixture.identity + ".json")
            eventually(lambda: any(r["status"] == "WAITING_WINDOW" for r in fixture.records))
            process = NS(poll=Mock(side_effect=AssertionError("must return without waiting")))
            started = time.monotonic()
            value = wait_startup(process, fixture.path, fixture.identity, timeout=30)
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(value["status"], "WAITING_WINDOW")
            self.assertEqual(value["code"], "WAITING_FOR_TRADING_WINDOW")
            self.assertTrue(value["service_ready"])
            self.assertFalse(value["broker_ready"])
            self.assertFalse(value["connection"]["ready"])
            count = len(fixture.records)
            time.sleep(0.25)
            self.assertEqual(len(fixture.records), count)  # no per-poll receipt writes
            self.assertEqual(fixture.factory.attempts, 0)
            self.assertFalse(fixture.runtime.path.exists())
            status = control.request_control({"operation": "status"})["result"]
            self.assertEqual(status["broker_session"], "DISCONNECTED")
            competitor = ExecutionRuntime(fixture.runtime.path, account_id=ACCOUNT, trade_date=DAY,
                session_factory=fixture.factory, strategy_effects=False)
            with self.assertRaisesRegex(RuntimeError, "EXECUTION_OWNER_ALREADY_ACTIVE"):
                competitor.start_managed()
            now[0] = datetime.fromisoformat("2026-11-16T08:25:00+08:00")
            eventually(lambda: any(r["status"] == "READY" for r in fixture.records))
            value = read_receipt(target)
            self.assertTrue(value["broker_ready"])
            self.assertTrue(value["connection"]["ready"])
            self.assertEqual(fixture.factory.attempts, 1)
            self.assertEqual(value["connection"]["us"]["live_execution"], "NOT_BOUND")
            fixture.factory.errors = [ExecutionRejected("KGI_LOGIN_RESPONSE_UNKNOWN")]
            fixture.factory.sessions[-1].disconnect_callback()
            eventually(lambda: any(r["status"] == "BLOCKED" for r in fixture.records))
            value = read_receipt(target)
            self.assertEqual(value["status"], "BLOCKED")
            self.assertEqual(value["code"], "KGI_LOGIN_RESPONSE_UNKNOWN")
            self.assertTrue(value["service_ready"])
            self.assertFalse(value["broker_ready"])
            self.assertEqual(fixture.factory.attempts, 2)
            self.assertTrue(control.request_control({"operation": "stop"})["ok"])
            fixture.thread.join(5)
            self.assertEqual(read_receipt(target)["status"], "STOPPING")
            self.assertEqual(fixture.factory.broker.attempts, [])
            self.assertEqual(fixture.factory.broker.cancels, [])

    @unittest.skipUnless(os.name == "nt", "Windows pipe acceptance")
    def test_waiting_startup_unknown_login_stays_blocked_in_later_window(self):
        now = [datetime.fromisoformat("2026-11-14T12:00:00+08:00")]
        with self.managed_pipe(now) as fixture:
            eventually(lambda: any(r["status"] == "WAITING_WINDOW" for r in fixture.records))
            fixture.factory.errors = [ExecutionRejected("KGI_LOGIN_RESPONSE_UNKNOWN")]
            now[0] = datetime.fromisoformat("2026-11-16T08:25:00+08:00")
            eventually(lambda: any(r["status"] == "BLOCKED" for r in fixture.records))
            now[0] = datetime.fromisoformat("2026-11-16T22:20:00+08:00")
            eventually(lambda: (fixture.runtime.connection_status()["blocked_reassessment"] or {}).get("outcome")
                       == "STILL_BLOCKED")
            target = fixture.path / ("startup-" + fixture.identity + ".json")
            eventually(lambda: read_receipt(target).get("connection", {}).get("schedule", {}).get("active_windows")
                       == ["US:2026-11-16"])
            value = read_receipt(target)
            self.assertEqual(value["status"], "BLOCKED")
            self.assertEqual(value["code"], "KGI_LOGIN_RESPONSE_UNKNOWN")
            self.assertFalse(value["broker_ready"])
            self.assertEqual(fixture.factory.attempts, 1)
            self.assertFalse(any(r["status"] == "READY" for r in fixture.records))
            self.assertEqual(fixture.factory.broker.attempts, [])

    @unittest.skipUnless(os.name == "nt", "Windows pipe acceptance")
    def test_stop_wins_pending_waiting_publication_and_next_window_never_logs_in(self):
        entered, release = Event(), Event()
        now = [datetime.fromisoformat("2026-11-10T15:00:00+08:00")]
        def hold_waiting(value):
            if value["status"] == "WAITING_WINDOW":
                entered.set()
                self.assertTrue(release.wait(5))
        with self.managed_pipe(now, hold_waiting) as fixture:
            results = []
            stopper = Thread(target=lambda: results.append(control.request_control({"operation": "stop"})))
            try:
                self.assertTrue(entered.wait(2))
                stopper.start()
                eventually(lambda: fixture.runtime.connection_status()["desired"] == "OFFLINE")
                now[0] = datetime.fromisoformat("2026-11-10T22:20:00+08:00")
            finally:
                release.set()
                if stopper.ident is not None:
                    stopper.join(5)
            fixture.thread.join(5)
            self.assertFalse(stopper.is_alive())
            self.assertTrue(results[0]["ok"])
            self.assertEqual(fixture.records[-1]["status"], "STOPPING")
            self.assertEqual(fixture.records[-1]["desired"], "OFFLINE")
            self.assertEqual(fixture.runtime.connection_status()["actual"], "OFFLINE")
            self.assertEqual(fixture.factory.attempts, 0)
            self.assertEqual(fixture.factory.broker.attempts, [])

    def test_process_lifetime_suppression_includes_native_fd_and_atexit(self):
        code = "\n".join((
            "import atexit, os, sys",
            "from execution_runtime.__main__ import private_sdk_output",
            "atexit.register(lambda: os.write(1, b'vendor teardown\\n'))",
            "with private_sdk_output(process_lifetime=True) as output:",
            "    output.write('{\"ok\":true}\\n'); output.flush()",
            "    os.write(1,b'vendor during logout\\n')",
            "os.write(1,b'vendor after context\\n')",
            "sys.__stderr__.write('vendor stderr')"))
        result = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '{"ok":true}\n')
        self.assertEqual(result.stderr, "")

    @unittest.skipUnless(os.name == "nt", "Windows pipe acceptance")
    def test_same_user_pipe_status_query_reconnect_stop_and_informational_source_hash(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory)
            sdk = FakeSession()
            with ExecutionRuntime(path / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
                session_factory=sdk.binding, clock=lambda: NOW, strategy_effects=False) as runtime:
                app = ExecutionApplication(runtime)
                address = r"\\.\pipe\omi-test-" + uuid4().hex
                with patch.object(service, "ADDRESS", address), patch.object(control, "ADDRESS", address), \
                     patch.object(service, "source_identity", return_value="loaded-fixture") as identity:
                    errors = []
                    listening = Event()
                    def worker():
                        try:
                            service.serve_runtime(runtime, app, True, path,
                                                  startup=lambda _: listening.set())
                        except BaseException as exc:
                            errors.append(type(exc).__name__)
                    thread = Thread(target=worker, daemon=True)
                    thread.start()
                    # STARTING is published inside the listener context. Windows
                    # cannot wait on a pipe that has not yet been created.
                    self.assertTrue(listening.wait(5), errors)
                    status = control.request_control({"operation": "status"})
                    self.assertTrue(status["ok"], status)
                    self.assertEqual(status["result"]["pid"], os.getpid())
                    sdk.Account.InventorySum = Mock(return_value=None)
                    inventory = control.request_control({"operation": "inventory-refresh"})
                    self.assertTrue(inventory["ok"], inventory)
                    self.assertEqual(inventory["result"]["status"], "unavailable")
                    self.assertTrue(inventory["result"]["snapshot_id"])
                    cached = control.request_control({"operation": "inventory-snapshot"})
                    self.assertEqual(cached["result"]["snapshot_id"], inventory["result"]["snapshot_id"])
                    sdk.Account.InventorySum.assert_called_once_with("B")
                    identity.return_value = "edited-source"
                    status = control.request_control({"operation": "status"})
                    self.assertFalse(status["result"]["source_matches"])
                    self.assertTrue(control.request_control({"operation": "query"})["ok"])
                    self.assertTrue(control.request_control({"operation": "reconnect"})["ok"])
                    self.assertTrue(control.request_control({"operation": "stop"})["ok"])
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(errors, [])
                    self.assertEqual(sdk.broker.attempts, [])

    def test_source_change_never_blocks_exact_cancel_or_strategy_manual_exit(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            sdk = FakeSession()
            with ExecutionRuntime(Path(directory) / "journal.sqlite", account_id=ACCOUNT, trade_date=DAY,
                session_factory=sdk.binding, clock=lambda: NOW) as runtime:
                app = ExecutionApplication(runtime)
                value = activate(app)
                idle(runtime)
                with patch.object(service, "source_identity", return_value="changed"):
                    for argv in (["cancel", "--execution-id", value["entry_execution_id"], "--account-id", "SELECTED",
                                  "--trade-date", DAY, "--broker-order-id", value["entry"]["broker_order_id"]],
                                 ["strategy-exit", "strategy-1", "--request-id", "manual-exit", "--expected-revision", "1",
                                  "--source-json", json.dumps({"source_id": "fixture", "observed_at": NOW.isoformat(), "content": {}})]):
                        result, stopped = service.handle(runtime, app, {"operation": "command", "request": {"id": "receipt", "argv": argv}},
                                                          simulation=True, loaded="old-source")
                        self.assertTrue(result["ok"])
                        self.assertFalse(stopped)


if __name__ == "__main__":
    unittest.main()
