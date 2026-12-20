"""No pipe, Launcher or SDK is opened by these tests."""
import io
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from execution_runtime.diagnostics import tw_quote_status as probe


class StatusTests(TestCase):
    def setUp(self):
        self.status = dict(market="TW", project_root=str(probe.ROOT), environment="PRODUCTION",
                           gateway_pid=7, pid=9, source_matches=True, loaded_source="sha",
                           gateway_loaded_source="sha", session_date_matches=True, broker_session="CONNECTED",
                           connection=dict(actual="ONLINE", session_generation=2), trade_date="2026-01-01",
                           observed_at="2026-01-01T02:02:03Z", cash_inventory={"private": True},
                           price_source=dict(status="FRESH", holding_monitor={"private": True},
                                             qualified_trade=dict(symbol="DEMO")))
        self.request = Mock(return_value={"ok": True, "result": self.status})

    def test_status_only_and_limited_fields(self):
        row = probe.snapshot(self.request, 7, "sha")
        self.request.assert_called_once_with({"market": "TW", "operation": "status"}, expected_pid=7, timeout=5)
        self.assertNotIn("private", str(row))
        self.assertEqual(row["price_source"]["qualified_trade"]["symbol"], "DEMO")
        self.assertEqual(row["session_generation"], 2)

    def test_fail_closed(self):
        for key, value in [("gateway_pid", 8), ("environment", "SIMULATION"), ("source_matches", False),
                           ("loaded_source", "different"), ("session_date_matches", False),
                           ("market", "US"), ("broker_session", "DISCONNECTED")]:
            with self.subTest(key=key):
                request = Mock(return_value={"ok": True, "result": dict(self.status, **{key: value})})
                with self.assertRaises(RuntimeError):
                    probe.snapshot(request, 7, "sha")
                request.assert_called_once()

    def test_timeout_does_not_retry_or_reconnect(self):
        request = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            probe.snapshot(request, 7, "sha")
        request.assert_called_once()

    def test_invalid_pid_never_reaches_pipe(self):
        for invalid in (0, None, -1, True, "7"):
            with self.subTest(pid=invalid), self.assertRaisesRegex(RuntimeError, "INVALID_GATEWAY_PID"):
                probe.snapshot(self.request, invalid, "sha")
        self.request.assert_not_called()

    def test_series_is_bounded_and_projected_by_owner(self):
        stream = io.StringIO()
        with patch.object(probe, "request_control", self.request), patch.object(probe, "sleep") as wait, \
                patch.object(probe, "source_identity", return_value="sha"):
            receipt = probe.sample(7, stream)
        self.assertEqual(receipt, {"schema": "omi.tw.quote-status.v1", "gateway_pid": 7,
                                   "loaded_source": "sha", "snapshot_count": 61})
        self.assertEqual(wait.call_count, 60)
        self.assertEqual(self.request.call_count, 61)
        self.assertNotIn("private", stream.getvalue())
        rows = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(len(rows), 61)
        self.assertTrue(all(row["kind"] == "saved" and row["pid"] == 9 for row in rows))

    def test_source_or_worker_change_prevents_completion(self):
        for change in ("SESSION_CHANGED", "SOURCE_CHANGED"):
            stream = io.StringIO()
            replies = [{"ok": True, "result": self.status}] * 61
            if change == "SESSION_CHANGED":
                replies[1] = {"ok": True, "result": dict(self.status, pid=10)}
            with self.subTest(change=change), patch.object(probe, "request_control", side_effect=replies), \
                    patch.object(probe, "sleep"), patch.object(probe, "source_identity", side_effect=["sha", "new"]), \
                    self.assertRaisesRegex(RuntimeError, change):
                probe.sample(7, stream)
            self.assertEqual(len(stream.getvalue().splitlines()), 1 if change == "SESSION_CHANGED" else 61)
