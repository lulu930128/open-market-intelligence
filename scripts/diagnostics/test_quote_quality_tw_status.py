"""Only fake the owner process. These tests never open a pipe, Launcher or SDK."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from uuid import uuid4
from unittest import TestCase
from unittest.mock import patch

import quote_quality_tw_status as probe


class StatusTests(TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.raw = Path(self.scratch.name) / "snapshots.jsonl"
        self.receipt = dict(schema="omi.tw.quote-status.v1", gateway_pid=7, loaded_source="a"*64, snapshot_count=61)
        self.rows = [dict(kind="saved", market="TW", pid=9, trade_date="2026-01-01", session_generation=2)
                     for _ in range(61)]

    def fake_observer(self, args, **options):
        self.assertEqual(args, [sys.executable, "-I", "-B", str(probe.OBSERVER), "--expected-pid", "7"])
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertTrue(options["check"])
        self.assertLessEqual(options["timeout"], 400)
        for row in self.rows:
            options["stdout"].write((json.dumps(row) + "\n").encode())
        return subprocess.CompletedProcess(args, 0, stderr=json.dumps(self.receipt).encode())

    def test_only_fixed_observer_is_invoked_once(self):
        with patch.object(subprocess, "run", side_effect=self.fake_observer) as invoke:
            self.assertEqual(probe.collect(7, self.raw), ("a"*64, self.rows))
        invoke.assert_called_once()

    def test_observer_format_reaches_real_offline_analyzer(self):
        launcher = dict(request_id=str(uuid4()), owner_id="fixture", native_pid=7, supervisor_pid=8)
        for row in self.rows:
            row.update(at="2026-01-01T02:02:03Z", price_source={"status": "FRESH"})
        run = subprocess.run

        def process(args, **options):
            if args[3] == str(probe.OBSERVER):
                return self.fake_observer(args, **options)
            self.assertEqual(args[3], str(probe.TOOL))
            return run(args, **options)

        with patch.object(probe, "launcher", return_value=launcher) as status, \
                patch.object(subprocess, "run", side_effect=process) as invoke, \
                patch.object(sys, "path", sys.path.copy()), patch("builtins.print"):
            probe.main()
        self.assertEqual(status.call_count, 2)
        self.assertEqual(invoke.call_count, 2)
        folder = self.raw.parent.parent / ("tw-status-" + launcher["request_id"])
        proof = json.loads((folder / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(proof["status_counts"], {"FRESH": 61})
        self.assertEqual(proof["distinct_snapshots"], 1)
        self.assertEqual(proof["loaded_source"], self.receipt["loaded_source"])

    def test_wrong_owner_incomplete_or_mixed_series_rejected(self):
        with patch.object(subprocess, "run", side_effect=self.fake_observer):
            self.receipt["gateway_pid"] = 8
            with self.assertRaisesRegex(RuntimeError, "OBSERVER_MISMATCH"):
                probe.collect(7, self.raw)
            self.receipt["gateway_pid"] = 7
            self.rows[-1]["pid"] = 99
            with self.assertRaisesRegex(RuntimeError, "SESSION_CHANGED"):
                probe.collect(7, self.raw.with_suffix(".mixed"))
            self.rows.pop()
            with self.assertRaisesRegex(RuntimeError, "INCOMPLETE_SERIES"):
                probe.collect(7, self.raw.with_suffix(".partial"))

    def test_timeout_preserves_partial_data_without_retry(self):
        def timeout(args, **options):
            options["stdout"].write(b"partial")
            raise subprocess.TimeoutExpired(args, 400)
        with patch.object(subprocess, "run", side_effect=timeout) as invoke:
            with self.assertRaises(subprocess.TimeoutExpired):
                probe.collect(7, self.raw)
        invoke.assert_called_once()
        self.assertEqual(self.raw.read_bytes(), b"partial")

    def test_invalid_pid_rejected_before_issuing_request(self):
        with patch.object(subprocess, "run") as invoke:
            with self.assertRaisesRegex(RuntimeError, "INVALID_GATEWAY_PID"):
                probe.collect(True, self.raw)
        invoke.assert_not_called()
        self.assertFalse(self.raw.exists())
