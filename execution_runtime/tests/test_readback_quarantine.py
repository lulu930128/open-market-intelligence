"""Readback corruption isolation with an injected SDK and disposable journal."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from execution_runtime.kgi import callback_observation
from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import ACCOUNT, DAY, NOW, FakeSession, command


class ReadbackQuarantineTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sdk = FakeSession()
        self.runtime = ExecutionRuntime(Path(self.temp.name) / "journal.sqlite",
            account_id=ACCOUNT, trade_date=DAY, session_factory=self.sdk.binding,
            clock=lambda: NOW, strategy_effects=False)
        self.addCleanup(self.runtime.close)
        self.runtime.start()
        self.cmd = command(symbol="2330", price="2315", quantity=1, lot="Odd", shares_per_unit=1)
        self.oid = self.runtime._submit_engine(self.cmd)["broker_order_id"]
        self.runtime.query()

    def rows(self):
        with self.runtime._journal.connection(readonly=True) as con:
            return [tuple(row) for row in con.execute("SELECT * FROM journal ORDER BY seq")]

    def add_invalid(self, payload):
        with self.runtime._transaction() as con:
            self.runtime._append(con, "BROKER_OBSERVATION", None, payload)

    def test_allocated_observation_without_order_id_remains_malformed(self):
        with self.runtime._journal.connection(readonly=True) as con:
            payload = json.loads(con.execute(
                "SELECT payload FROM journal WHERE kind='BROKER_OBSERVATION' LIMIT 1").fetchone()[0])
        invalid = deepcopy(payload)
        invalid["key"]["order_id"] = ""
        self.add_invalid(invalid)
        before, attempts = self.rows(), len(self.sdk.broker.attempts)
        first, second = self.runtime.readback(), self.runtime.readback()
        self.assertIn(self.oid, [row["broker_key"]["order_id"] for row in first["broker_orders"]])
        self.assertNotIn("", [row["broker_key"]["order_id"] for row in first["broker_orders"]])
        invalid_rows = [row for row in first["unparsed_reports"] if row["source"] == "Journal.BROKER_OBSERVATION"]
        self.assertEqual(1, len(invalid_rows))
        self.assertEqual("INVALID_JOURNAL_OBSERVATION", invalid_rows[0]["reason"])
        self.assertEqual({"JournalSeq"}, set(invalid_rows[0]["fields"]))
        self.assertEqual(first["unparsed_reports"], second["unparsed_reports"])
        self.assertEqual("PARTIAL", first["quality"])
        self.assertFalse(first["fill_history_complete"])
        self.assertEqual(before, self.rows())
        self.assertEqual(attempts, len(self.sdk.broker.attempts))
        self.assertEqual([], self.sdk.broker.cancels)

    def test_unallocated_callbacks_are_persisted_once_and_read_without_association(self):
        self.sdk.submit_mode = "pending"
        cmd = command(symbol=self.cmd.symbol, price=self.cmd.price, quantity=self.cmd.quantity,
                      request_id="unknown", intent_id="unknown")
        self.assertEqual(self.runtime._submit_engine(cmd)["state"], "UNKNOWN")
        pending = self.sdk.event_for(self.oid, status="Pending")
        pending.order_id = ""
        failed = self.sdk.event_for(self.oid, status="Failed", stamp="100001")
        failed.order_id, failed.quantity, failed.ts = "0000", 0, ""
        early_failed = self.sdk.event_for(self.oid, status="Failed", stamp="100002")
        early_failed.order_id = ""

        events = (pending, failed, early_failed)
        event_ids = {callback_observation(raw, ACCOUNT, DAY).event_id for raw in events}
        for raw in (*events, *events):
            self.sdk.event(raw)
        self.assertTrue(self.runtime._strategy_idle.wait(2))
        self.assertIsNone(self.runtime.callback_error)
        with self.runtime._journal.connection(readonly=True) as con:
            rows = con.execute("SELECT execution_id, payload FROM journal WHERE event_key IN (?,?,?)",
                               tuple("broker-" + event_id for event_id in event_ids)).fetchall()
            self.assertEqual(len(events), len(rows))
            self.assertEqual({None}, {row["execution_id"] for row in rows})
            self.assertEqual({("", pending.ts), ("0000", ""), ("", early_failed.ts)},
                             {(value["key"]["order_id"], value["source_time"])
                              for value in (json.loads(row["payload"]) for row in rows)})
            self.assertFalse(con.execute("SELECT 1 FROM applied WHERE event_id IN (?,?,?)",
                                         tuple(event_ids)).fetchone())

        before = self.rows()
        first, second = self.runtime.readback(), self.runtime.readback()
        unallocated = first["unallocated_order_events"]
        self.assertEqual(event_ids, {event["event_id"] for event in unallocated})
        self.assertEqual([("PENDING", pending.seqno), ("REJECTED", failed.seqno), ("REJECTED", early_failed.seqno)],
                         [(event["kind"], event["seqno"]) for event in unallocated])
        self.assertEqual([pending.ts, None, early_failed.ts],
                         [event["source_time"] for event in unallocated])
        self.assertTrue(unallocated[1]["received_at"])
        self.assertEqual(unallocated, second["unallocated_order_events"])
        self.assertEqual([], [row for row in first["unparsed_reports"]
                              if row["source"] == "Journal.BROKER_OBSERVATION"])
        self.assertFalse({"", "0000"} & {row["broker_key"]["order_id"] for row in first["broker_orders"]})
        self.assertFalse({"", "0000"} & {row["order_id"] for row in self.runtime.external_orders()})
        self.assertEqual(self.runtime.status(cmd.execution_id)["state"], "UNKNOWN")
        self.assertIsNone(self.runtime.status(cmd.execution_id)["broker_order_id"])
        self.assertEqual(before, self.rows())
        self.assertTrue(self.runtime.verify())

    def test_malformed_observations_remain_visible_as_diagnostics(self):
        raw = self.sdk.event_for(self.oid, status="Pending")
        raw.order_id = ""
        valid = callback_observation(raw, ACCOUNT, DAY).payload()
        malformed = ({}, {"key": None}, {"key": []}, {"key": {"order_id": ""}}, [],
                     dict(valid, quantity="1"), dict(valid, source_time="250000"),
                     dict(valid, source_time=""), dict(valid, kind="DEAL"))
        for payload in malformed:
            self.add_invalid(payload)
        before = self.rows()
        result = self.runtime.readback()
        diagnostics = [row for row in result["unparsed_reports"] if row["source"] == "Journal.BROKER_OBSERVATION"]
        self.assertEqual(len(malformed), len(diagnostics))
        self.assertEqual(len(malformed), len({row["fields"]["JournalSeq"] for row in diagnostics}))
        self.assertEqual(before, self.rows())

    def test_disconnected_read_keeps_historical_evidence_without_login_or_send(self):
        self.add_invalid({"key": {"order_id": ""}})
        before, attempts = self.rows(), len(self.sdk.broker.attempts)
        with patch.object(self.runtime.session, "query", side_effect=ConnectionError), \
                patch.object(self.runtime.session, "cash_inventory", side_effect=ConnectionError), \
                patch.object(self.runtime.session, "start", side_effect=AssertionError("no implicit login")):
            result = self.runtime.readback()
        self.assertTrue(any(row["source"] == "KGI.Session" and row["status"] == "UNAVAILABLE"
                            for row in result["sources"]))
        self.assertIn(self.oid, [row["broker_key"]["order_id"] for row in result["broker_orders"]])
        self.assertTrue(all(not fact["current_read"] for row in result["broker_orders"] for fact in row["facts"]))
        self.assertEqual(before, self.rows())
        self.assertEqual(attempts, len(self.sdk.broker.attempts))


if __name__ == "__main__":
    unittest.main()
