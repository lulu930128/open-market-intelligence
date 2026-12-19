import unittest
from unittest.mock import MagicMock, patch

import requests

import omi_stability as tool


class StabilityTests(unittest.TestCase):
    @patch.object(tool.requests, "Session")
    def test_latency_pair_keeps_failed_probe_without_retries(self, session):
        live, ready = MagicMock(), MagicMock()
        session.side_effect = [live, ready]
        live.__enter__.return_value.get.side_effect = requests.Timeout()
        ready.__enter__.return_value.get.return_value.__enter__.return_value.status_code = 503
        pair, = tool.paired_latency(8400, 2, 1)
        self.assertEqual(pair["livez"]["result"], "Timeout")
        self.assertEqual(pair["readyz"]["result"], 503)
        for client in [live, ready]:
            client.__enter__.return_value.get.assert_called_once()

    def test_unobserved_is_not_flat_and_no_account_ref_leaks(self):
        result = tool.catalog({"plans": [], "positions": [
            dict(retired=False, state="RECONCILING", broker_reported_quantity=None, account_ref="secret")
        ]})
        self.assertEqual(result["unknown_quantity_records"], 1)
        self.assertEqual(result["observed"], [])
        self.assertNotIn("secret", str(result))

    def test_armed_history_and_unknown_exposure_remain_distinguishable(self):
        plan = dict(plan={"symbol": "2330", "account_ref": "secret"}, state="ARMED", archived=False,
                    entry_filled=10, managed_quantity=None, managed_quantity_upper=None,
                    protection_enabled=False, protection_ready=False, tp_working_quantity=0,
                    stop_monitoring_ready=False, stop_triggered=False, has_outstanding_orders=False,
                    reasons=["SESSION_UNAVAILABLE"])
        plans = [dict(plan, history_only=True, entry_state="STOP"),
                 dict(plan, history_only=False, entry_state="FILLED", protection_enabled=True), plan]
        rows = tool.catalog({"plans": plans, "positions": []})["plans"]
        self.assertEqual([(p["history_only"], p["entry_state"]) for p in rows],
                         [(True, "STOP"), (False, "FILLED"), (None, None)])
        self.assertIsNone(rows[1]["managed_quantity_upper"])
        self.assertFalse(rows[1]["stop_monitoring_ready"])
        self.assertNotIn("secret", str(rows))

    def test_roster_requires_membership_and_complete_page(self):
        data = dict(basis="2026-12-16", session_recorded=True, has_more=False,
                    session={"enabled_stock_ids": ["A", "B"]},
                    items=[dict(stock_id="A", status="NO_SETUP")] * 2)
        self.assertFalse(tool.fixed(data)["roster_match"])
        data["items"][1] = dict(stock_id="B", status="OBSERVED")
        self.assertTrue(tool.fixed(data)["roster_match"])
        data["has_more"] = True
        self.assertIsNone(tool.fixed(data)["roster_match"])

    @patch.object(tool, "tw_scan", side_effect=FileNotFoundError)
    def test_timeout_missing_checkpoint_and_redirect_do_not_stop_other_reads(self, _scan):
        client = MagicMock(spec=requests.Session)
        response = MagicMock()
        response.__enter__.return_value.status_code = 302
        client.get.side_effect = [requests.Timeout()] + [response] * 11
        report = tool.observe(client, 8400, 2, "weekly")
        self.assertEqual(report["database"]["error"], "Timeout")
        self.assertEqual(report["TW_scan"]["error"], "FileNotFoundError")
        self.assertEqual(report["ready"]["http"], 302)
        self.assertNotIn("data", report["ready"])
        for call in client.get.call_args_list:
            self.assertTrue(call.args[0].startswith("http://127.0.0.1:8400/api/"))
            self.assertFalse(call.kwargs["allow_redirects"])
