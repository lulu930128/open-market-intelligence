"""Real child exit and same canonical leases, exclusively synthetic fixtures."""
import json
import io
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from execution_runtime.launch import supervise, request_supervisor_stop, read_receipt, optional_receipt
from execution_runtime import launch
from execution_runtime.service import record_startup
from execution_runtime import control
from .test_connection_lifecycle import eventually
from execution_runtime.storage import OwnerLease


def stop_ipc_fixture():
    """Authenticated temporary gateway. No SDK, deployment state or broker configuration."""
    from multiprocessing.connection import Listener
    state, address, scenario = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    assert (state / "synthetic-only").exists() and "omi-test-stop-" in address
    identity = sys.argv[-1]
    lease = OwnerLease(state / "native-session")
    lease.acquire()
    try:
        with Listener(address, family="AF_PIPE", authkey=None) as listener:
            record_startup(state, identity, {"status": "READY", "pid": os.getpid()})
            with listener.accept() as conn:
                assert json.loads(conn.recv_bytes()) == {"operation": "stop"}
                # Capture what the supervisor persisted before crossing the pipe.
                heartbeat = read_receipt(state / "supervisor-status.json")
                (state / "at-stop.json").write_text(json.dumps(heartbeat), encoding="utf-8")
                if scenario == "logout-failed":
                    conn.send_bytes(json.dumps({"ok": True, "result": {"pid": os.getpid(),
                                                                        "status": "STOPPING"}}).encode())
                # In the other scenario close without a response, as when the
                # supervisor cannot tell if the stop reached its gateway.
    finally:
        lease.release()
    terminal = dict(pid=os.getpid(), owner_released=True, desired="OFFLINE", logout_verified=False)
    if scenario == "logout-failed":
        terminal.update(status="BLOCKED", reason="OPERATOR_STOP", code="MARKET_SHUTDOWN_UNVERIFIED",
                        markets={"US": {"pid": os.getpid(), "process_generation": uuid4().hex,
                                        "exit_code": 2, "error": "KGI_SESSION_CLOSE_UNVERIFIED"}})
    else:
        terminal.update(status="STOPPED", reason="SUPERVISOR_EXITED")
    record_startup(state, identity, terminal)


def supervise_stop_fixture():
    state = Path(sys.argv[1])
    address, scenario, startup = sys.argv[2:5]
    control.ADDRESS = address
    command = [sys.executable, "-B", "-c",
               "from execution_runtime.tests.test_launch_supervision import stop_ipc_fixture; stop_ipc_fixture()",
               str(state), address, scenario]
    owner = launch.LauncherOwner(int(sys.argv[5]), sys.argv[6])
    try:
        result = supervise(command, os.environ.copy(), state, startup, owner=owner)
    except Exception as error:
        launch.record_supervisor_failure(state, startup, owner, error)
        result = 2
    finally:
        owner.close()
    raise SystemExit(result)


class StartupReceiptTests(unittest.TestCase):
    def test_waiting_window_is_terminal_without_poll_sleep_or_relaunch(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root, identity = Path(directory), uuid4().hex
            expected = {"status": "WAITING_WINDOW", "service_ready": True, "broker_ready": False,
                        "code": "WAITING_FOR_TRADING_WINDOW"}
            record_startup(root, identity, expected)
            process = Mock()
            with patch.object(launch.time, "sleep", side_effect=AssertionError("must not wait")):
                result = launch.wait_startup(process, root, identity, timeout=30)
            self.assertEqual(result, {**expected, "startup_id": identity})
            process.poll.assert_not_called()
            process.kill.assert_not_called()
            process.terminate.assert_not_called()

    def test_waiting_window_still_requires_this_startup_identity(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root, identity = Path(directory), uuid4().hex
            (root / ("startup-" + identity + ".json")).write_text(json.dumps({
                "status": "WAITING_WINDOW", "startup_id": uuid4().hex}), encoding="utf-8")
            self.assertEqual(launch.wait_startup(Mock(), root, identity, timeout=30)["code"],
                             "STARTUP_RECEIPT_INVALID")

    @unittest.skipUnless(os.name == "nt", "Windows background launcher")
    def test_background_exit_success_for_waiting_service_preserves_broker_readiness(self):
        for status, code in (("WAITING_WINDOW", 0), ("READY", 0), ("BLOCKED", 2),
                             ("STARTING", 2), ("STOPPED", 2)):
            with self.subTest(status=status), patch.object(launch, "child_environment", return_value={}), \
                    patch.object(launch.subprocess, "Popen") as spawn, \
                    patch.object(launch, "wait_startup") as wait, patch("sys.stdout", io.StringIO()) as output:
                wait.side_effect = lambda process, root, identity: {
                    "status": status, "startup_id": identity, "service_ready": True,
                    "broker_ready": status == "READY"}
                self.assertEqual(launch.main(["--connect", "--background"]), code)
                result = json.loads(output.getvalue())
                self.assertEqual(result["status"], status)
                self.assertEqual(result["broker_ready"], status == "READY")
                spawn.assert_called_once()
                self.assertEqual(result["startup_id"], wait.call_args.args[2])
                self.assertNotIn("--enable-strategy-effects", spawn.call_args.args[0])
                spawn.return_value.kill.assert_not_called()
                spawn.return_value.terminate.assert_not_called()


class SupervisorReconciliationTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows process identities, leases and named pipes")
    def test_real_stop_keeps_generation_for_lost_reply_and_unverified_market_logout(self):
        for scenario in ("lost-reply", "logout-failed"):
            with self.subTest(scenario=scenario), TemporaryDirectory() as directory:
                root, startup = Path(directory), uuid4().hex
                (root / "synthetic-only").touch()
                address = r"\\.\pipe\omi-test-stop-" + uuid4().hex
                created = launch.supervisor_identity()["OMI_NATIVE_SUPERVISOR_CREATED"]
                owner = launch.LauncherOwner(os.getpid(), created)
                args = [sys.executable, "-B", "-c", "from execution_runtime.tests.test_launch_supervision "
                        "import supervise_stop_fixture; supervise_stop_fixture()", str(root), address, scenario,
                        startup, str(owner.pid), created]
                env = {k: v for k, v in os.environ.items() if not k.startswith("KGI_SUPERPY_")}
                path = root / f"startup-{startup}.json"
                try:
                    with subprocess.Popen(args, cwd=launch.ROOT, env=env) as supervisor:
                        eventually(lambda: (optional_receipt(path) or {}).get("status") == "READY")
                        ready = read_receipt(path)
                        ack = request_supervisor_stop(root)
                        self.assertTrue(ack["acknowledged"])
                        self.assertEqual(supervisor.wait(timeout=10), 2)
                    child_id = ready["child_startup_id"]
                    child_path = root / f"startup-{child_id}.json"
                    eventually(lambda: launch.process_exited(ready["pid"]) and
                               launch.process_exited(ready["child_launcher_pid"]))
                    failed, native = read_receipt(path), read_receipt(child_path)
                    stopping = read_receipt(root / "at-stop.json")
                    self.assertEqual(stopping["status"], "STOPPING")
                    for receipt in (stopping, failed, read_receipt(root / "supervisor-status.json")):
                        for key in ("pid", "supervisor_pid", "child_launcher_pid", "child_startup_id",
                                    "startup_id", "owner_pid", "owner_created"):
                            self.assertEqual(receipt[key], ready[key])
                        self.assertEqual(receipt["stop_request_id"], ack["stop_request_id"])
                    self.assertEqual(failed["status"], "BLOCKED")
                    self.assertEqual(failed["code"], "MARKET_SHUTDOWN_UNVERIFIED" if scenario == "logout-failed"
                                     else "SUPERVISOR_FAILED_CHECK_OWNER")
                    if scenario == "logout-failed":
                        for change in ({"logout_verified": True}, {"owner_released": False},
                                       {"desired": "ONLINE"}, {"reason": "UNKNOWN"},
                                       {"markets": {"US": {"error": None}}}, {"code": "UNRELATED_FAILURE"}):
                            record_startup(root, child_id, {**native, **change})
                            with self.assertRaisesRegex(RuntimeError, "NATIVE_EXIT_UNVERIFIED"):
                                launch.reconcile_stopped_supervisor(root, startup, owner)
                        record_startup(root, child_id, native)
                    for name in ("native-us-session", "production.sqlite", "production.us.sqlite"):
                        held = OwnerLease(root / name)
                        held.acquire()
                        try:
                            with self.assertRaisesRegex(RuntimeError, "EXECUTION_OWNER_ALREADY_ACTIVE"):
                                launch.reconcile_stopped_supervisor(root, startup, owner)
                        finally:
                            held.release()
                    self.assertEqual(read_receipt(path), failed)
                    repaired = launch.reconcile_stopped_supervisor(root, startup, owner)
                    self.assertEqual(repaired["status"], "STOPPED")
                    self.assertFalse(repaired["logout_verified"])
                    self.assertEqual(repaired["native_shutdown"], native)
                    self.assertEqual(repaired["prior_failure"], failed)
                finally:
                    owner.close()

    def test_only_bound_clean_native_exit_reconciles_failed_supervisor(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            startup, child = uuid4().hex, uuid4().hex
            owner = Mock(pid=10, created="1234", alive=Mock(return_value=True))
            heartbeat = {"startup_id": startup, "owner_pid": 10, "owner_created": "1234",
                         "supervisor_pid": 11, "child_launcher_pid": 12, "pid": 13,
                         "child_startup_id": child}
            (root / "supervisor-status.json").write_text(json.dumps(heartbeat), encoding="utf-8")
            failure = {"status": "BLOCKED", "code": "SUPERVISOR_FAILED_CHECK_OWNER"}
            record_startup(root, startup, failure)  # The deployed legacy receipt lacks owner metadata.
            target = root / f"startup-{startup}.json"
            original = read_receipt(target)
            native = {"status": "STOPPED", "reason": "OPERATOR_STOP", "owner_released": True, "pid": 13}
            record_startup(root, child, native)
            exited = Mock(return_value=True)
            lease = OwnerLease(root / "native-session")
            lease.acquire()
            try:
                with self.assertRaises(RuntimeError):
                    launch.reconcile_stopped_supervisor(root, startup, owner, exited=exited)
            finally:
                lease.release()
            for change in ({"status": "STOPPING"}, {"owner_released": False}, {"pid": 99},
                           {"reason": "SUPERVISOR_EXITED", "logout_verified": True},
                           {"reason": None}):
                with self.subTest(change=change):
                    record_startup(root, child, {**native, **change})
                    with self.assertRaisesRegex(RuntimeError, "NATIVE_EXIT_UNVERIFIED"):
                        launch.reconcile_stopped_supervisor(root, startup, owner, exited=exited)
            record_startup(root, child, native)
            with self.assertRaisesRegex(RuntimeError, "NATIVE_EXIT_UNVERIFIED"):
                launch.reconcile_stopped_supervisor(root, startup, owner, exited=lambda pid: pid != 13)
            with self.assertRaisesRegex(RuntimeError, "SUPERVISOR_IDENTITY_UNVERIFIED"):
                launch.reconcile_stopped_supervisor(root, startup, Mock(pid=10, created="999"), exited=exited)
            self.assertEqual(read_receipt(target), original)
            result = launch.reconcile_stopped_supervisor(root, startup, owner, exited=exited)
            self.assertEqual(result, read_receipt(target))
            self.assertEqual(result["prior_failure"], original)
            self.assertEqual((result["status"], result["reason"], result["owner_pid"]),
                             ("STOPPED", "SUPERVISOR_EXIT_RECONCILED", 10))
            self.assertEqual(launch.reconcile_stopped_supervisor(root, startup, owner, exited=exited), result)
            self.assertEqual(read_receipt(root / "supervisor-status.json"), heartbeat)

    def test_legacy_stopping_requires_exact_ack_and_original_pipe_identity(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            startup, child, stop = (uuid4().hex for _ in range(3))
            owner = Mock(pid=10, created="1234", alive=Mock(return_value=True))
            heartbeat = dict(startup_id=startup, child_startup_id=child, status="STOPPING", desired="OFFLINE",
                             stop_request_id=stop, supervisor_pid=11, child_launcher_pid=12,
                             owner_pid=10, owner_created="1234")
            path = state / "supervisor-status.json"
            path.write_text(json.dumps(heartbeat))
            intent = state / f"supervisor-stop-{startup}.json"
            intent.write_text(json.dumps(dict(startup_id=startup, request_id=stop, desired="OFFLINE")))
            record_startup(state, startup, dict(status="BLOCKED", code="SUPERVISOR_FAILED_CHECK_OWNER"))
            record_startup(state, child, dict(status="STOPPED", reason="OPERATOR_STOP", owner_released=True, pid=13))
            for evidence in (None, ("wrong", child, 13), (stop, startup, 13), (stop, child, 14)):
                with self.subTest(evidence=evidence), self.assertRaises(RuntimeError):
                    launch.reconcile_stopped_supervisor(state, startup, owner, exited=lambda pid: True, legacy_stop=evidence)
            valid = (stop, child, 13)
            path.write_text(json.dumps({**heartbeat, "pid": 14}))
            with self.assertRaises(RuntimeError):
                launch.reconcile_stopped_supervisor(state, startup, owner, exited=lambda pid: True, legacy_stop=valid)
            path.write_text(json.dumps(heartbeat))
            with self.assertRaises(RuntimeError):
                launch.reconcile_stopped_supervisor(state, startup, owner, exited=lambda pid: pid != 13, legacy_stop=valid)
            result = launch.reconcile_stopped_supervisor(state, startup, owner, exited=lambda pid: True, legacy_stop=valid)
            self.assertEqual((result["pid"], result["status"], result["stop_request_id"]), (13, "STOPPED", stop))

    def test_failure_receipt_keeps_owner_and_omits_exception_message(self):
        with TemporaryDirectory() as directory:
            root, startup = Path(directory), uuid4().hex
            try:
                raise OSError(13, "synthetic private exception text")
            except OSError as error:
                launch.record_supervisor_failure(root, startup, Mock(pid=10, created="1234"), error)
            result = read_receipt(root / f"startup-{startup}.json")
            self.assertEqual((result["owner_pid"], result["owner_created"], result["errno"]), (10, "1234", 13))
            self.assertEqual(result["failure_function"], self._testMethodName)
            self.assertNotIn("synthetic private exception text", str(result))


@unittest.skipUnless(os.name == "nt", "Windows process/pipe")
class SupervisionTests(unittest.TestCase):
    def test_same_child_waiting_ready_blocked_receipts_are_forwarded_without_new_owner(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root, identity, records = Path(directory), uuid4().hex, []
            def record(path, startup_id, value):
                if startup_id == identity:
                    records.append(value)
                record_startup(path, startup_id, value)
            def spawn(command, **kwargs):
                child_id = command[-1]
                record_startup(root, child_id, {"status": "WAITING_WINDOW", "pid": 123,
                    "service_ready": True, "broker_ready": False})
                class Child:
                    pid = 123
                    calls = 0
                    def poll(self):
                        self.calls += 1
                        if self.calls == 1:
                            record_startup(root, child_id, {"status": "READY", "pid": self.pid,
                                "service_ready": True, "broker_ready": True})
                        elif self.calls == 2:
                            record_startup(root, child_id, {"status": "BLOCKED", "pid": self.pid,
                                "service_ready": True, "broker_ready": False,
                                "code": "KGI_LOGIN_RESPONSE_UNKNOWN"})
                        return 2 if self.calls >= 3 else None
                return Child()
            called = Mock(side_effect=spawn)
            with patch.object(launch, "record_startup", side_effect=record):
                self.assertEqual(supervise([], {}, root, identity, spawn=called), 2)
            progress = [r for r in records if "broker_ready" in r]
            self.assertEqual([r["status"] for r in progress[:3]], ["WAITING_WINDOW", "READY", "BLOCKED"])
            self.assertEqual([r["broker_ready"] for r in progress[:3]], [False, True, False])
            self.assertTrue(all(r["status"] == "BLOCKED" and not r["broker_ready"] for r in progress[3:]))
            self.assertTrue(all(r["service_ready"] for r in progress))
            called.assert_called_once()

    def scenario(self, mode):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory).resolve()
            (root / "SYNTHETIC_ONLY").touch()
            startup = uuid4().hex
            address = r"\\.\pipe\omi-supervisor-fixture-" + uuid4().hex
            command = [sys.executable, "-B", "-m", "execution_runtime.tests.connection_process_worker",
                       "--directory", str(root), "--address", address,
                       "--scenario", mode]
            children = []
            def start(arguments, **kwargs):
                child = subprocess.Popen(arguments, **kwargs)
                children.append((child, arguments[-1]))
                return child
            spawn = Mock(side_effect=start)
            try:
                code = supervise(command, {}, root, startup, spawn=spawn, retry_base=0.02, retry_cap=0.1)
            finally:
                for child, identity in children:
                    if child.poll() is None:
                        receipt = optional_receipt(root / ("startup-" + identity + ".json"))
                        if receipt and receipt.get("pid"):
                            with patch.object(control, "ADDRESS", address):
                                try:
                                    control.request_control({"operation": "stop"}, expected_pid=receipt["pid"], timeout=2)
                                except FileNotFoundError:
                                    pass  # Fixture can finish its deliberate crash before this stop.
                        child.wait(timeout=5)  # No kill/terminate; prove exit before temp cleanup.
            receipt = json.loads((root / ("startup-" + startup + ".json")).read_text(encoding="utf-8"))
            if mode == "crash_then_stop":
                error = root / "fixture-error.txt"
                self.assertEqual(code, 0, error.read_text(encoding="utf-8") if error.exists() else receipt)
                self.assertEqual(spawn.call_count, 2)
                self.assertTrue((root / "no-replay-verified").exists())
                self.assertEqual(receipt["reason"], "OPERATOR_STOP")
            elif mode == "fatal":
                self.assertEqual(code, 2)
                self.assertEqual(spawn.call_count, 1)
            else:
                self.assertEqual(code, 0)
                self.assertEqual(spawn.call_count, 1)
                self.assertEqual(receipt["desired"], "OFFLINE")

    def test_actual_crash_restart_same_journal_unknown_not_replayed_then_stop(self):
        self.scenario("crash_then_stop")

    def test_fatal_child_not_restarted(self):
        self.scenario("fatal")

    def test_durable_operator_stop_followed_by_crash_not_restarted(self):
        self.scenario("stop_then_crash")

    def test_unknown_native_owner_and_duplicate_supervisor_never_spawn(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory)
            spawn = Mock(side_effect=AssertionError("must not spawn"))
            for name in ("native-session", "launch-supervisor"):
                lease = OwnerLease(root / name)
                lease.acquire()
                try:
                    if name == "native-session":
                        self.assertEqual(supervise([], {}, root, uuid4().hex, spawn=spawn), 2)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "EXECUTION_OWNER_ALREADY_ACTIVE"):
                            supervise([], {}, root, uuid4().hex, spawn=spawn)
                finally:
                    lease.release()
            spawn.assert_not_called()

    def test_stop_arriving_between_receipt_read_and_exit_check_wins(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory)
            def spawn(command, **kwargs):
                identity = command[-1]
                record_startup(root, identity, {"status": "READY", "pid": 123})
                class Child:
                    def poll(self):
                        record_startup(root, identity, {"status": "STOPPING", "reason": "OPERATOR_STOP", "desired": "OFFLINE"})
                        return 73
                return Child()
            called = Mock(side_effect=spawn)
            self.assertEqual(supervise([], {}, root, uuid4().hex, spawn=called), 0)
            self.assertEqual(called.call_count, 1)

    def test_launch_stop_in_backoff_persists_offline_without_native_pipe(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory)
            def spawn(command, **kwargs):
                record_startup(root, command[-1], {"status": "READY", "pid": 123})
                return Mock(poll=Mock(return_value=73))
            called = Mock(side_effect=spawn)
            results = []
            thread = Thread(target=lambda: results.append(supervise([], {}, root, uuid4().hex,
                spawn=called, retry_base=2, retry_cap=2)), daemon=True)
            thread.start()
            path = root / "supervisor-status.json"
            eventually(lambda: (optional_receipt(path) or {}).get("status") == "RECOVERING")
            response = request_supervisor_stop(root, timeout=2)
            self.assertTrue(response["acknowledged"])
            self.assertEqual(response["desired"], "OFFLINE")
            thread.join(3)
            self.assertEqual(results, [0])
            self.assertEqual(called.call_count, 1)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "STOPPED")

    def test_stale_supervisor_receipt_does_not_acknowledge_stop(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory)
            (root / "supervisor-status.json").write_text(json.dumps({"startup_id": uuid4().hex, "status": "READY"}), encoding="utf-8")
            result = request_supervisor_stop(root, timeout=0)
            self.assertEqual(result["status"], "UNKNOWN")
            self.assertFalse(result["acknowledged"])
            # An exclusive fixture reader proves persistent sharing contention is
            # bounded and reported, never converted to READY or stale content.
            import ctypes
            from ctypes import wintypes as W
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE]
            kernel.CreateFileW.restype = W.HANDLE
            kernel.CloseHandle.argtypes = [W.HANDLE]
            target = root / "supervisor-status.json"
            handle = kernel.CreateFileW(os.path.abspath(target), 0x80000000, 0, None, 3, 0, None)
            self.assertNotEqual(handle, W.HANDLE(-1).value)
            started = time.monotonic()
            try:
                with self.assertRaises(PermissionError) as failure:
                    read_receipt(target)
                self.assertEqual(failure.exception.winerror, 32)
                self.assertLess(time.monotonic() - started, 1.5)
            finally:
                kernel.CloseHandle(handle)


if __name__ == "__main__":
    unittest.main()
