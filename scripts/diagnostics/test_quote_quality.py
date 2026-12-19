import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import quote_quality as tool


HERE = Path(__file__).parent
FIXTURE = HERE / "fixtures" / "quote_quality_synthetic.jsonl"
UNKNOWN = "UNKNOWN"


def report(records, **kwargs):
    return tool.analyze(json.dumps(records).encode(), "test.json", kind="synthetic", **kwargs)


def group(*rows, **kwargs):
    return report(list(rows), **kwargs)["groups"][0]


class QuoteQualityTests(unittest.TestCase):
    def test_sparse_receipts_are_not_losses(self):
        result = report([{"symbol": "A", "received_at": f"2026-01-01T00:00:{sec}Z",
                          "total_volume": 30} for sec in ("00", "45")])
        g = result["groups"][0]
        self.assertEqual(g["observations"]["receipt_gap"], [{"from": 1, "to": 2, "us": 45_000_000}])
        self.assertEqual(g["quality"]["volume_change"]["EQUAL"], 1)
        self.assertEqual(set(result["inference"].values()), {UNKNOWN})
        self.assertEqual(g["repeated_id_count"], UNKNOWN)

    def test_signed_second_clock_and_explicit_stages(self):
        g = group({"observed_at": "2026-01-01T08:00:01+08:00", "source_precision": "SECOND",
                   "received_at": "2026-01-01T00:00:00.999999Z", "initial_decision": "FUTURE",
                   "time_qualification": "RECHECKED_AT_SOURCE_SECOND", "final_disposition": "ACCEPTED"})
        self.assertEqual(g["signed_differences"], [{"row": 1, "us": -1}])
        self.assertEqual(g["quality"]["declared_source_precision"], {"SECOND": 1})
        self.assertEqual(g["paths"], [{"initial_decision": "FUTURE", "revalidation": "RECHECKED_AT_SOURCE_SECOND",
                                      "final_disposition": "ACCEPTED", "count": 1}])

    def test_same_second_distinct_ids_and_nonadjacent_repeat(self):
        g = group(*[{"event_id": event, "observed_at": "2026-01-01T00:00:00Z"} for event in ("a", "b", "a")])
        self.assertEqual(g["repeated_id_count"], 1)
        self.assertEqual(g["observations"]["repeated_event_id"], [{"first": 1, "row": 3}])
        self.assertEqual(g["statistics"]["source_interval_us"]["n"], 2)
        self.assertEqual(g["quality"]["source_equal_adjacent"]["count"], 2)

    def test_order_is_file_order_no_sort_or_bridge(self):
        g = group(*[{"symbol": "A", "received_at": t, "observed_at": t} for t in
                    ("2026-01-01T00:00:01Z", "2026-01-01T00:00:00Z", None, "2026-01-01T00:01:00Z")])
        for clock in ("source", "receipt"):
            self.assertEqual(g["observations"][clock + "_regression"], [{"from": 1, "to": 2, "us": -1_000_000}])
            self.assertEqual(g["statistics"][clock + "_interval_us"]["n"], 1)
        self.assertNotIn("receipt_gap", g["observations"])

    def test_all_available_dimensions_isolate_streams(self):
        base = dict(symbol="A", lot="Odd", session="DAY", session_generation=0, quote_epoch=0,
                    source="P", market="TW", trade_date="2026-01-01", session_code="1", event_id="same")
        rows = [base] + [dict(base, **{k: "other"}) for k in base if k != "event_id"]
        groups = report(rows)["groups"]
        self.assertEqual(len(groups), len(rows))
        self.assertTrue(all(g["rows"] == 1 and g["repeated_id_count"] == 0 for g in groups))
        self.assertEqual(groups[0]["key"]["quote_epoch"], "0")

    def test_missing_invalid_and_fallback_never_become_zero(self):
        g = group({"symbol": "A"}, {"symbol": "A", "observed_at": "bad"},
                  {"symbol": "A", "observed_at": "2026-01-01T00:00:00.1234567Z"},
                  {"symbol": "A", "observed_at": "2026-01-01T00:00:00Z",
                   "received_at": "2026-01-01T00:00:00Z", "time_basis": "LOCAL_CALLBACK_RECEIPT"})
        self.assertEqual(g["quality"]["source_time"], {"MISSING": 1, "INVALID": 1,
                                                       "UNSUPPORTED_PRECISION": 1, "RECEIPT_FALLBACK": 1})
        self.assertEqual(g["statistics"]["receipt_minus_source_us"]["p50"], UNKNOWN)
        self.assertEqual(g["key"]["lot"], UNKNOWN)
        self.assertEqual(g["paths"][0]["initial_decision"], UNKNOWN)
        self.assertEqual(g["paths"][0]["final_disposition"], UNKNOWN)

    def test_snapshot_and_exception_counter_are_not_a_callback_stream(self):
        snapshot = {"at": "2026-01-01T01:02:04Z", "market": "TW", "generation": 5,
                    "quote": {"source": "fixture", "rejections": {"FUTURE": 42}},
                    "qualified_trade": {"symbol": "A", "odd_lot": False,
                                        "observed_at": "2026-01-01T01:02:03Z",
                                        "received_at": "2026-01-01T01:02:03.2Z"}}
        result = report(snapshot)
        g = result["groups"][0]
        self.assertEqual(g["key"]["record_type"], "QUALIFIED_TRADE")
        self.assertEqual(g["key"]["lot"], "Common")
        self.assertEqual(g["key"]["session_generation"], "5")
        self.assertEqual(g["statistics"]["receipt_minus_source_us"]["min"], 200000)
        self.assertEqual(result["input"]["snapshots"][0]["rejections"], {"FUTURE": 42})
        self.assertEqual(result["inference"]["lost_events"], UNKNOWN)

    def test_historical_trade_uses_own_epoch_and_quote_lot(self):
        snapshot = {"symbol": "A", "lot": "Odd", "quote_lot": "Common", "quote_epoch": 4,
                    "last_qualified_trade": {"age_seconds": 38.53, "quote_epoch": 3,
                                             "received_at": "2026-01-01T00:00:00Z"}}
        result = report([snapshot, snapshot])
        g = result["groups"][0]
        self.assertEqual((g["key"]["lot"], g["key"]["quote_epoch"]), ("Common", "3"))
        self.assertEqual(g["statistics"]["receipt_minus_source_us"]["n"], 0)
        self.assertEqual(g["statistics"]["receipt_interval_us"]["n"], 0)
        self.assertEqual(result["input"]["snapshots"][0]["last_qualified_trade_age_seconds"], 38.53)

    def test_gap_threshold_inclusive_and_separate_from_source(self):
        rows = [{"symbol": "A", "received_at": f"2026-01-01T00:00:0{i}Z",
                 "observed_at": "2026-01-01T00:00:00Z"} for i in range(2)]
        self.assertIn("receipt_gap", group(*rows, gap_us=1_000_000)["observations"])
        self.assertNotIn("receipt_gap", group(*rows, gap_us=1_000_001)["observations"])

    def test_rejection_snapshot_does_not_imply_final_rejection(self):
        g = group({"quote": {"last_rejected_time": {"symbol": "A", "odd_lot": "True",
                   "direction": "FUTURE", "generation": 1, "source_time_raw": "20260101090001"}}})
        self.assertEqual(g["key"]["lot"], "Odd")
        self.assertEqual(g["key"]["record_type"], "LAST_REJECTED_TIME")
        self.assertEqual(g["paths"][0]["final_disposition"], UNKNOWN)
        self.assertEqual(g["paths"][0]["revalidation"], UNKNOWN)

    def test_existing_us_receipt_ignores_candidate_timezone(self):
        result = report({"sample": {"source": "KGI.USQuote.All.v1", "generation": 7,
                         "callback_count": 2, "callbacks": [{"raw": {"symbol": "A", "datetime": "20260101090000"},
                         "normalized": {"received_at": "2026-01-01T14:00:00Z", "reason": "BASELINE",
                                        "candidate_age_seconds": {"America/New_York": 0}}}]}})
        self.assertFalse(result["input"]["capture"]["callback_count_matches"])
        g = result["groups"][0]
        self.assertEqual(g["quality"]["source_time"], {"TIMEZONE_UNKNOWN": 1})
        self.assertEqual(g["quality"]["source_format"], {"SECOND": 1})
        self.assertEqual(g["statistics"]["receipt_minus_source_us"]["n"], 0)
        self.assertEqual(g["quality"]["observation_reason"], {"BASELINE": 1})
        self.assertEqual(g["paths"][0]["final_disposition"], UNKNOWN)

    def test_insufficient_tail_samples(self):
        self.assertEqual(tool.distribution([])["min"], UNKNOWN)
        self.assertEqual(tool.distribution(range(19))["p95"], UNKNOWN)
        self.assertEqual(tool.distribution(range(1, 21))["p95"], 19)
        self.assertEqual(tool.distribution(range(99))["p99"], UNKNOWN)
        self.assertEqual(tool.distribution(range(1, 101))["p99"], 99)

    def test_synthetic_bounded_queue_with_and_without_stats(self):
        # Deterministic burst. Two of five offers exceed this toy queue's capacity.
        pending = []
        rows = []
        for item in range(5):
            full = len(pending) == 3
            if not full:
                pending.append(item)
            rows.append(dict(symbol="A", queue_stats_enabled=True, queue_overflow_delta=int(full)))
        result = report(rows)
        self.assertEqual(result["groups"][0]["queue"]["total_overflows"], 2)
        self.assertEqual(result["inference"]["loss_rate"], UNKNOWN)
        rows[-1]["queue_stats_enabled"] = False
        self.assertEqual(group(*rows)["queue"], {"measured_rows": 4, "observed_overflows": 1,
                                                 "total_overflows": UNKNOWN})
        for value in (-1, False, None):
            self.assertEqual(group(dict(rows[0], queue_overflow_delta=value))["queue"]["total_overflows"], UNKNOWN)

    def test_fixture_replay_and_kind_guard(self):
        data = FIXTURE.read_bytes()
        first = tool.analyze(data, FIXTURE.name, kind="synthetic")
        self.assertEqual(first, tool.analyze(data, FIXTURE.name, kind="synthetic"))
        self.assertEqual(first["input"]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(first["groups"][0]["queue"]["total_overflows"], 2)
        self.assertEqual(first["groups"][1]["queue"]["total_overflows"], UNKNOWN)
        with self.assertRaises(ValueError):
            tool.analyze(data, FIXTURE.name, kind="saved")

    def test_empty_and_malformed(self):
        self.assertEqual(report({"sample": {"callbacks": []}})["groups"], [])
        self.assertEqual(report({"qualified_trade": None})["groups"], [])
        for invalid in ({"unrelated": 1}, ["not a record"], {"records": 3}):
            with self.assertRaises(ValueError):
                report(invalid)

    def test_standalone_cli_and_separate_timing(self):
        args = [sys.executable, "-I", "-B", str(HERE / "quote_quality.py"), str(FIXTURE), "--kind", "synthetic"]
        run = subprocess.run(args, check=True, capture_output=True)
        timing = json.loads(run.stderr)
        self.assertGreater(timing["offline_analysis_ns"], 0)
        self.assertEqual(timing["sha256"], json.loads(run.stdout)["input"]["sha256"])
        scratch = HERE.parents[1] / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as folder:
            path = Path(folder) / "result.json"
            args.extend(["--output", str(path)])
            subprocess.run(args, check=True, capture_output=True)
            self.assertNotEqual(subprocess.run(args, capture_output=True).returncode, 0)
            self.assertEqual(json.loads(path.read_bytes()), json.loads(run.stdout))


class RecordedQualityTests(unittest.TestCase):
    def test_integral_sdk_volume_and_invalid_chain_breaks(self):
        values = ["42391.0", "42392.000", 42392.0, 42391, None, "0.01", False, -1, "1e3", "", 0]
        g = group(*[dict(symbol="A", total_volume=v) for v in values])
        self.assertEqual(g["quality"]["total_volume"], {"VALID": 5, "INVALID": 5, "MISSING": 1})
        self.assertEqual(g["quality"]["volume_change"], {UNKNOWN: 8, "UP": 1, "EQUAL": 1, "DOWN": 1})
        self.assertEqual(g["evidence"][0]["total_volume"], "42391.0")
        self.assertEqual(g["evidence"][2]["total_volume_token"], "42392.0")

    def test_volume_does_not_round_at_float_precision(self):
        data = b'{"symbol":"A","total_volume":42391.000000000000000001}'
        g = tool.analyze(data, "sample.json", kind="synthetic")["groups"][0]
        self.assertEqual(g["quality"]["total_volume"], {"INVALID": 1})
        self.assertEqual(g["evidence"][0]["total_volume_token"], "42391.000000000000000001")

    def test_nested_price_source_is_snapshot_and_preserves_original_id(self):
        snap = {"observed_at": "2026-01-01T00:00:05Z", "result": {"price_source": {
            "source": "test", "quote_transport": {"state": "CONNECTED"}, "rejections": {"FUTURE": 7},
            "qualified_trade": {"event_id": "old", "source_symbol": "A", "total_volume": "42391.0",
                                "observed_at": "2026-01-01T00:00:00Z", "received_at": "2026-01-01T00:00:01Z"},
            "last_rejected_time": {"direction": "FUTURE", "symbol": "B", "source_time_raw": "20260101000007"}
        }}}
        r = report([snap, snap])
        self.assertEqual(r["input"]["snapshots"][1]["transport"], "CONNECTED")
        self.assertEqual(r["input"]["snapshots"][1]["rejections"], {"FUTURE": 7})
        self.assertEqual(r["diagnostic"]["events"], UNKNOWN)
        a, b = r["groups"]
        self.assertEqual(a["key"]["symbol"], "A")
        self.assertEqual(a["evidence"][1]["event_id"], "old")
        self.assertEqual(a["diagnostic"]["last_trade_age_us"], 5_000_000)
        self.assertEqual(a["diagnostic"]["last_event_age_us"], UNKNOWN)
        self.assertEqual(b["diagnostic"]["clock"]["source"], {"TIMEZONE_UNKNOWN": 2})
        self.assertEqual(b["diagnostic"]["last_trade_age_us"], UNKNOWN)
        self.assertTrue(all(g["statistics"]["receipt_interval_us"]["n"] == 0 for g in (a, b)))
        self.assertEqual(group(dict(snap, symbol="outer"))["key"]["symbol"], "A")

    def test_snapshot_status_without_a_trade_has_no_invented_event(self):
        r = report({"quote_diagnostics": {"subscription": {"state": "LOCAL_LABELS_PRESENT"},
                    "quote_state": "CONNECTED", "current_stream_trade_seen": False, "last_qualified_trade": None}})
        self.assertEqual(r["groups"], [])
        self.assertEqual(r["input"]["snapshots"][0]["subscription"], "LOCAL_LABELS_PRESENT")
        self.assertEqual(r["diagnostic"]["events"], UNKNOWN)
        flat = dict(symbol="A", record_type="SNAPSHOT", received_at="2026-01-01T00:00:00Z",
                    queue_stats_enabled=True, queue_dropped_delta=7)
        g = group(flat, flat)
        self.assertEqual(g["diagnostic"]["integrity"], UNKNOWN)
        self.assertEqual(g["statistics"]["receipt_interval_us"]["n"], 0)

    def test_zero_callbacks_not_missing_evidence_or_a_capture_gap(self):
        for value in ([], {"symbol": "A"}, {"sample": {"callbacks": []}}, {"qualified_trade": None}):
            self.assertEqual(report(value)["diagnostic"]["events"], UNKNOWN)
        for count, events, gap in ((False, UNKNOWN, UNKNOWN), (0, "NO_EVENTS", UNKNOWN),
                                   (4, UNKNOWN, "CONFIRMED_GAP")):
            d = report({"sample": {"callback_count": count, "callbacks": []}})["diagnostic"]
            self.assertEqual((d["events"], d["integrity"]), (events, gap))

    def test_callback_id_and_status_without_implicit_trade(self):
        sample = {"source": "KGI.USQuote.All.v1", "ended_at": "2026-01-01T00:01:00Z",
                  "subscription_ok_event": True, "callback_count": 2, "callbacks": [{
                      "event_id": "raw-1", "raw": {"symbol": "A", "datetime": "20260101000001",
                                                  "total_volume": "42391.0"},
                      "normalized": {"session_connected": False, "received_at": "2026-01-01T00:00:30Z",
                                     "trade_activity": True, "qualified_trade": None}}]}
        r = report(sample)
        self.assertEqual(r["diagnostic"]["events"], "OBSERVED")
        self.assertEqual(r["diagnostic"]["gap_evidence"], ["DECLARED_CALLBACKS_MISSING_FROM_CAPTURE"])
        g = r["groups"][0]
        self.assertEqual(g["evidence"][0]["event_id"], "raw-1")
        d = g["diagnostic"]
        self.assertEqual(d["last_event_age_us"], 30_000_000)
        self.assertEqual(d["last_trade_age_us"], UNKNOWN)
        self.assertEqual(d["subscription"], {"OK_EVENT_OBSERVED_IN_SAMPLE": 1})
        self.assertEqual(d["transport"], {"DISCONNECTED": 1})
        self.assertEqual(d["integrity"], UNKNOWN)

    def test_partial_queue_coverage_and_observed_drops(self):
        row = dict(event_id="a", queue_stats_enabled=True, queue_depth=2, queue_overflow_delta=1)
        self.assertEqual(group(row)["diagnostic"]["integrity"], UNKNOWN)
        for invalid in (False, "3", None, -1):
            self.assertEqual(group(dict(row, queue_dropped_delta=invalid))["diagnostic"]["integrity"], UNKNOWN)
        g = group(dict(row, queue_dropped_delta=2), dict(row, queue_stats_enabled=False, queue_dropped_delta=5))
        self.assertEqual(g["diagnostic"]["integrity"], "CONFIRMED_GAP")
        self.assertEqual(g["diagnostic"]["queue"], {"peak_depth": 2, "depth_rows": 1, "drop_rows": 1,
                                                    "observed_drops": 2, "total_drops": UNKNOWN})

    def test_sparse_trade_and_recent_callback_do_not_imply_loss(self):
        g = group({"event_id": "a", "trade_progress": True, "observed_at": "2026-01-01T00:00:00Z",
                   "received_at": "2026-01-01T00:00:01Z"},
                  {"event_id": "b", "received_at": "2026-01-01T00:01:00Z"},
                  as_of="2026-01-01T00:01:02.000001Z")
        d = g["diagnostic"]
        self.assertEqual((d["last_event_age_us"], d["last_trade_age_us"]), (2_000_001, 62_000_001))
        self.assertEqual(d["integrity"], UNKNOWN)
        self.assertEqual(d["transport"], {UNKNOWN: 2})
        self.assertEqual(g["observation_counts"], {"receipt_gap": 1})

    def test_bad_clock_reference_rejected_and_fallback_excluded(self):
        for bad in ("2026-01-01T00:00:00+00:77", "2026-01-01T00:00:00", "20260101120000", "bad"):
            with self.assertRaises(ValueError):
                report([], as_of=bad)
        g = group({"record_type": "TRADE", "time_basis": "LOCAL_CALLBACK_RECEIPT",
                   "observed_at": "2026-01-01T00:00:00Z"}, as_of="2026-01-01T00:00:01Z")
        self.assertEqual(g["diagnostic"]["last_trade_age_us"], UNKNOWN)

    def test_detail_limit_does_not_limit_counts_or_cross_segment_identity(self):
        from io import BytesIO
        line = b'{"event":{"event_id":"x","received_at":"2026-01-01T00:00:00Z"}}\n'
        streams = [("a.jsonl", BytesIO(line)), ("b.jsonl", BytesIO(b"\n" + line * 4))]
        r = tool.analyze_streams(streams, kind="synthetic", limit=1)
        self.assertEqual(r["input"]["segments"][1]["row_range"], [2, 5])
        self.assertEqual(r["input"]["segments"][0]["sha256"], hashlib.sha256(line).hexdigest())
        g = r["groups"][0]
        self.assertEqual(g["observations"]["repeated_event_id"], [{"first": 1, "row": 2}])
        self.assertEqual(g["observation_counts"]["repeated_event_id"], 4)
        self.assertEqual(g["repeated_id_count"], 4)
        self.assertEqual(g["last_evidence"]["row"], 5)
        self.assertEqual(g["statistics"]["receipt_interval_us"]["n"], 4)

    def test_nested_kind_guard_and_bad_second_segment(self):
        for row in ({"event": {"kind": "saved", "symbol": "A"}},
                    {"price_source": {"qualified_trade": {"kind": "saved"}}},
                    {"callbacks": [{"raw": {"kind": "saved"}, "normalized": {}}]}):
            with self.assertRaises(ValueError):
                report(row)
        scratch = HERE.parents[1] / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as folder:
            path = Path(folder) / "tail.jsonl"
            output = path.with_suffix(".report")
            path.write_bytes(b'{"event_id":"ok"}\n{"event_id":')
            proc = subprocess.run([sys.executable, "-I", "-B", str(HERE / "quote_quality.py"),
                                   str(FIXTURE), str(path), "--kind", "synthetic", "--output", str(output)],
                                  capture_output=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn(b"tail.jsonl:2", proc.stderr)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
