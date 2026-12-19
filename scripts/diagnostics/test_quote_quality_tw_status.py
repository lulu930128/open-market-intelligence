"""No pipe, Launcher or SDK is opened by these tests."""
from unittest import TestCase
from unittest.mock import Mock

import quote_quality_tw_status as probe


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
