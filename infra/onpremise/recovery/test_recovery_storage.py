from hashlib import sha256
import json
import unittest

from recovery_apply import Blocked
from recovery_storage import evidence_summary
from recovery_write import canonical_plan
from test_recovery_write import request


WHEN = "2026-12-22T06:01:00+00:00"
MINUTES = [("solar", "plant-test-01", WHEN, 12, 10.25)]


class StorageProofTest(unittest.TestCase):
    def setUp(self):
        self.request = request()
        self.batch = self.request["batches"][0]
        self.rows = [{"event_id": f"test-{i}", "event_time": WHEN, "payload": f"test-{i}".encode()}
                     for i in range(4)]
        line = {"sequence": 1, "batch_id": self.batch["batch_id"], "sha256": self.batch["sha256"],
                "events": [{"event_id": row["event_id"], "event_time_utc": WHEN,
                            "payload_sha256": sha256(row["payload"]).hexdigest()} for row in self.rows]}
        self.manifest = (json.dumps(line) + "\n").encode()
        plan = self.request["plan"]
        plan["result"]["selected_replay"]["source_manifest_sha256"] = sha256(self.manifest).hexdigest()
        self.request["plan_sha256"] = sha256(canonical_plan(plan)).hexdigest()
        self.receipt = {"seq": 1, "batch_id": self.batch["batch_id"], "events": 4,
                        "source_sha256": self.batch["sha256"], "duplicate": False, "accepted": 4, "rejected": 0}

    def probe(self, rows, receipts, minutes=MINUTES):
        return evidence_summary(self.request, self.manifest, rows, receipts, minutes)

    def test_receipt_and_all_payloads_required(self):
        before = self.probe([], {})
        self.assertEqual(before["verified_batches"], {})
        self.assertEqual(self.probe(self.rows[:3], {1: self.receipt})["verified_batches"], {})
        after = self.probe(self.rows, {1: self.receipt})
        self.assertEqual(after["verified_batches"], {self.batch["batch_id"]: self.batch["sha256"]})
        self.assertEqual(after["summary_sha256"], before["summary_sha256"])
        self.assertEqual(after["conflicts"], 0)

    def test_mixed_batch_requires_every_profile_in_a_storage(self):
        source = json.loads(self.manifest)
        for index, profile in ((1, "ess"), (2, "datacenter")):
            source["events"][index]["profile"] = profile
            self.rows[index]["profile"] = profile
        self.manifest = json.dumps(source).encode()
        plan = self.request["plan"]
        plan["result"]["selected_replay"]["source_manifest_sha256"] = sha256(self.manifest).hexdigest()
        self.request["plan_sha256"] = sha256(canonical_plan(plan)).hexdigest()
        proof = self.probe(self.rows, {1: self.receipt})
        self.assertEqual(proof["verified_batches"], {self.batch["batch_id"]: self.batch["sha256"]})
        self.assertEqual(self.probe(self.rows[:2], {1: self.receipt})["verified_batches"], {})
        mismatch = [{**row, "profile": "solar"} for row in self.rows]
        self.assertEqual(self.probe(mismatch, {1: self.receipt})["conflicts"], 2)

    def test_inconsistent_evidence_reports_conflicts_and_duplicates(self):
        altered = [{**self.rows[0], "payload": b"unexpected"}, *self.rows]
        proof = self.probe(altered, {1: {**self.receipt, "source_sha256": "0" * 64}})
        self.assertEqual(proof["conflicts"], 2)
        self.assertEqual(proof["duplicates"], 1)
        self.assertEqual(proof["verified_batches"], {})
        self.assertEqual(self.probe(self.rows, {})["conflicts"], 1)

    def test_minute_change_is_detected_and_empty_receipt_fails(self):
        before = self.probe([], {})
        after = self.probe([], {}, [("solar", "plant-test-01", WHEN, 13, 10.30)])
        self.assertNotEqual(before["summary_sha256"], after["summary_sha256"])
        with self.assertRaisesRegex(Blocked, "summary_1m"):
            self.probe([], {}, [])
