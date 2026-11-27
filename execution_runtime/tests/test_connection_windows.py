"""Fake wall/monotonic clocks and SDKs only; no broker or production state."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from execution_runtime.connection_windows import ConnectionWindows
from execution_runtime.native import NativeSessionFactory, NativeSettings
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.storage import OwnerLease
from .fake_sdk import DAY, FakeSession
from .test_connection_lifecycle import Factory, eventually
from .test_native import sdk_fixture


class Clock:
    def __init__(self, value):
        self.value = datetime.fromisoformat(value)
        self.elapsed = 100.0

    def __call__(self):
        return self.value

    def set(self, value, *, elapsed=1):
        self.value = datetime.fromisoformat(value)
        self.elapsed += elapsed


class ConnectionWindowTests(unittest.TestCase):
    def test_tw_half_open_boundaries_and_weekend(self):
        schedule = ConnectionWindows()
        for stamp, required in (("2026-11-10T08:24:59+08:00", False),
                                ("2026-11-10T08:25:00+08:00", True),
                                ("2026-11-10T13:34:59+08:00", True),
                                ("2026-11-10T14:34:59+08:00", True),
                                ("2026-11-10T14:35:00+08:00", False),
                                ("2026-11-14T09:00:00+08:00", False)):
            with self.subTest(stamp=stamp):
                result = schedule.evaluate(datetime.fromisoformat(stamp))
                self.assertEqual(result["markets"]["TW"]["required_online"], required)

    def test_us_dst_transition_and_taipei_next_day_boundaries(self):
        schedule = ConnectionWindows()
        # First weekdays around the actual 2026 NY spring/fall offset changes.
        for day, opening, closing in (("2026-03-06", "22:20", "05:05"),
                                     ("2026-03-09", "21:20", "04:05"),
                                     ("2026-10-30", "21:20", "04:05"),
                                     ("2026-11-02", "22:20", "05:05")):
            start = datetime.fromisoformat(f"{day}T{opening}:00+08:00")
            end = datetime.fromisoformat(f"{day}T{closing}:00+08:00") + timedelta(days=1)
            for stamp, required in ((start - timedelta(seconds=1), False), (start, True),
                                    (end - timedelta(seconds=1), True), (end, False)):
                with self.subTest(stamp=stamp):
                    value = schedule.evaluate(stamp)["markets"]["US"]
                    self.assertEqual(value["required_online"], required)
                    self.assertEqual(value["local_date"], day)
                    if required:
                        self.assertEqual(value["window_id"], "US:" + day)

    def test_holiday_and_early_close_are_explicitly_unqualified(self):
        schedule = ConnectionWindows()
        # Weekday fixtures only, not a second exchange holiday inventory.
        for stamp in ("2026-12-25T10:00:00-05:00", "2026-11-27T14:00:00-05:00",
                      "2026-02-17T09:00:00+08:00"):
            market = "TW" if stamp.endswith("+08:00") else "US"
            value = schedule.evaluate(datetime.fromisoformat(stamp))["markets"][market]
            self.assertTrue(value["required_online"])
            self.assertIsNone(value["trading_day_confirmed"])
            self.assertEqual(value["calendar_status"], "WEEKDAYS_ONLY_HOLIDAYS_EARLY_CLOSE_UNSUPPORTED")

    def test_friday_us_window_continues_into_taipei_saturday(self):
        value = ConnectionWindows().evaluate(datetime.fromisoformat("2026-11-14T04:00:00+08:00"))
        self.assertFalse(value["markets"]["TW"]["required_online"])
        self.assertTrue(value["markets"]["US"]["required_online"])
        self.assertEqual(value["active_windows"], ["US:2026-11-13"])


class WindowLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.clock = Clock("2026-11-10T08:24:00+08:00")
        self.factory = Factory()
        self.factory.day = DAY
        self.runtime = None

    def start(self, factory=None):
        self.runtime = ExecutionRuntime(self.root / "journal.sqlite", account_id=None, trade_date=DAY,
            session_factory=factory or self.factory, clock=self.clock, monotonic=lambda: self.clock.elapsed,
            strategy_effects=False)
        self.addCleanup(self.runtime.close)
        self.runtime.start_managed(retry_base=5, retry_cap=300, heartbeat=60)

    def online(self):
        eventually(lambda: self.runtime.connection_status()["ready"])

    def test_wait_open_disconnect_backoff_close_and_stop_without_order_effects(self):
        self.start()
        eventually(lambda: self.runtime.connection_status()["actual"] == "WAITING_WINDOW")
        for _ in range(5):
            self.assertFalse(self.runtime.connection_status()["schedule"]["required_online"])
        self.assertEqual(self.factory.attempts, 0)
        self.assertFalse(self.runtime.path.exists())  # status did not open a Journal
        self.clock.set("2026-11-10T08:25:00+08:00")
        self.online()
        previous = self.factory.sessions[-1]
        self.factory.errors = [ConnectionError("synthetic transport")]
        with patch("execution_runtime.runtime.random.uniform", side_effect=lambda low, high: (low + high) / 2):
            previous.disconnect_callback()
            eventually(lambda: self.runtime.connection_status()["actual"] == "RECOVERING")
            self.clock.set("2026-11-10T08:25:05+08:00", elapsed=5)
            eventually(lambda: self.runtime.connection_status()["actual"] == "BACKOFF")
            view = self.runtime.connection_status()
            self.assertEqual(view["retry_attempt"], 1)
            self.assertEqual(view["retry_at"], "2026-11-10T08:25:10+08:00")
            self.assertTrue(previous.closed)
            for _ in range(10):
                self.runtime.connection_status()
            self.assertEqual(self.factory.attempts, 2)
            self.clock.set("2026-11-10T08:25:10+08:00", elapsed=5)
            self.online()
        self.assertEqual(self.factory.attempts, 3)
        self.clock.set("2026-11-10T14:35:00+08:00")
        time.sleep(0.15)
        self.assertFalse(self.factory.sessions[-1].closed)
        self.factory.sessions[-1].disconnect_callback()
        eventually(lambda: self.runtime.connection_status()["actual"] == "WAITING_WINDOW")
        self.assertEqual(self.factory.attempts, 3)
        self.assertIsNone(self.runtime.connection_status()["retry_at"])
        self.runtime.request_offline(reason="OPERATOR_STOP")
        eventually(lambda: self.runtime.connection_status()["actual"] == "OFFLINE")
        self.clock.set("2026-11-10T22:20:00+08:00", elapsed=36000)
        time.sleep(0.15)
        self.assertEqual(self.factory.attempts, 3)
        self.assertEqual(self.runtime.connection_status()["desired"], "OFFLINE")
        self.assertEqual(self.factory.broker.attempts, [])
        self.assertEqual(self.factory.broker.cancels, [])

    def native(self, partial):
        lease = OwnerLease(self.root / "native-session")
        lease.acquire()
        self.addCleanup(lease.release)
        session = FakeSession()
        sdk, api = sdk_fixture(session)
        def login(*args):
            if sdk.login.call_count == 1:
                return partial
            partial._logout.assert_called_once_with()
            return api
        sdk.login.side_effect = login
        factory = NativeSessionFactory(NativeSettings(True, "fake-person", "fake-password"),
            owner_lease=lease, sdk_loader=lambda: sdk, current_day=lambda: DAY)
        return factory, sdk, session

    def test_production_backoff_reaches_300_second_cap_with_fake_clock(self):
        self.clock.set("2026-11-10T08:25:00+08:00")
        self.factory.errors = [ConnectionError("synthetic") for _ in range(8)]
        with patch("execution_runtime.runtime.random.uniform", side_effect=lambda low, high: (low + high) / 2):
            self.start()
            for attempt, delay in enumerate((5, 10, 20, 40, 80, 160, 300, 300), 1):
                eventually(lambda: self.runtime.connection_status()["actual"] == "BACKOFF"
                           and self.runtime.connection_status()["retry_attempt"] == attempt)
                view = self.runtime.connection_status()
                self.assertEqual(self.factory.attempts, attempt)
                due = datetime.fromisoformat(view["retry_at"])
                self.assertEqual((due - self.clock()).total_seconds(), delay)
                self.clock.set(due.isoformat(), elapsed=delay)
            self.online()
        self.assertEqual(self.factory.attempts, 9)
        self.assertEqual(self.factory.broker.attempts, [])

    def test_repeated_known_partial_failure_gets_only_one_login_per_later_window(self):
        partial = NS(_ObjOrder=NS(FIsConnected=True, FIsLogon=True), _logout=Mock())
        factory, sdk, _ = self.native(partial)
        sdk.login.side_effect = lambda *args: partial
        self.clock.set("2026-11-10T08:25:00+08:00")
        self.start(factory)
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        for stamp, attempts in (("2026-11-10T22:20:00+08:00", 2),
                                ("2026-11-11T00:30:00+08:00", 2),
                                ("2026-11-11T08:25:00+08:00", 3)):
            self.clock.set(stamp, elapsed=36000)
            eventually(lambda: sdk.login.call_count == attempts and
                       self.runtime.connection_status()["actual"] == "BLOCKED")
            time.sleep(0.15)
            self.assertEqual(sdk.login.call_count, attempts)
            self.assertEqual(partial._logout.call_count, attempts)

    def test_clean_known_login_incomplete_reassessed_once_next_window_under_same_owner(self):
        partial = NS(_ObjOrder=NS(FIsConnected=True, FIsLogon=True), _logout=Mock())
        factory, sdk, session = self.native(partial)
        self.clock.set("2026-11-10T08:25:00+08:00")
        self.start(factory)
        eventually(lambda: self.runtime.connection_status()["actual"] == "BLOCKED")
        partial._logout.assert_called_once_with()
        time.sleep(0.15)
        self.assertEqual(sdk.login.call_count, 1)
        with self.assertRaisesRegex(ValueError, "KGI_FACTORY_FAILED_NO_RETRY"):
            factory()  # Same-window callers cannot evade the latch.
        competitor = OwnerLease(self.root / "native-session")
        with self.assertRaisesRegex(RuntimeError, "EXECUTION_OWNER_ALREADY_ACTIVE"):
            competitor.acquire()
        # Skip the off-hours interval: identity still detects the next window.
        self.clock.set("2026-11-10T22:20:00+08:00", elapsed=50000)
        self.online()
        view = self.runtime.connection_status()
        self.assertEqual(view["blocked_reassessment"]["outcome"], "RETRY_ALLOWED")
        self.assertEqual(sdk.login.call_count, 2)
        self.assertEqual(view["us"]["live_execution"], "NOT_BOUND")
        self.assertFalse(view["us"]["account_bound"])
        self.assertFalse(view["us"]["ready"])
        self.assertEqual(session.broker.attempts, [])
        self.assertEqual(session.broker.cancels, [])

    def test_unknown_rejected_constructor_and_cleanup_stay_blocked_across_windows(self):
        for failure in ("unknown", "rejected", "constructor", "cleanup", "malformed"):
            with self.subTest(failure=failure), TemporaryDirectory(dir=self.root) as folder:
                lease = OwnerLease(Path(folder) / "native-session")
                lease.acquire()
                cleanup = Mock(side_effect=RuntimeError("synthetic")) if failure == "cleanup" else Mock()
                flags = NS(FIsConnected=True, FIsLogon=False if failure == "rejected" else None)
                if failure == "malformed":
                    flags = NS()
                sdk = NS(login=Mock(return_value=NS(_ObjOrder=flags, _logout=cleanup)))
                if failure == "constructor":
                    sdk.login.side_effect = TimeoutError("synthetic constructor")
                factory = NativeSessionFactory(NativeSettings(True, "fake", "fake"), owner_lease=lease,
                    sdk_loader=lambda: sdk, current_day=lambda: DAY)
                clock = Clock("2026-11-10T08:25:00+08:00")
                runtime = ExecutionRuntime(Path(folder) / "journal.sqlite", account_id=None, trade_date=DAY,
                    session_factory=factory, clock=clock, strategy_effects=False)
                try:
                    runtime.start_managed()
                    eventually(lambda: runtime.connection_status()["actual"] == "BLOCKED")
                    original_error = runtime.connection_status()["last_error"]
                    for stamp in ("2026-11-10T22:20:00+08:00", "2026-11-11T08:25:00+08:00"):
                        clock.set(stamp)
                        eventually(lambda: (runtime.connection_status()["blocked_reassessment"] or {}).get("windows")
                            == runtime.connection_status()["schedule"]["active_windows"])
                        view = runtime.connection_status()
                        self.assertEqual(view["actual"], "BLOCKED")
                        self.assertEqual(view["last_error"], original_error)
                        self.assertEqual(view["blocked_reassessment"]["outcome"], "STILL_BLOCKED")
                        self.assertIsNone(view["retry_at"])
                    self.assertEqual(sdk.login.call_count, 1)
                finally:
                    runtime.close()
                    lease.release()


if __name__ == "__main__":
    unittest.main()
