from datetime import datetime, timezone
from hashlib import sha256
import json
import unittest

from recovery_b1 import verify_b1


PREFIX = "jammy-a/raw/profile=solar/dt=2026-12-20/hour=11/"
KEY = PREFIX + "_SEALED-ingest-b.json"
FILE = PREFIX + "ingest-b-827-827.parquet"
WHEN = datetime(2026, 12, 20, 11, tzinfo=timezone.utc)
BODY = b"recorded source payload"
INVENTORY = "event_id,event_time_utc,payload_sha256\nevent-1," + WHEN.isoformat() + "," + sha256(BODY).hexdigest() + "\n"
MARKER = json.dumps({"files": [FILE]}).encode()


class B1ProofTest(unittest.TestCase):
    def setUp(self):
        self.plan = {"hour_utc": "2026-12-20T11", "result": {"source_events": 1, "sha256": {
            "raw_b_inventory": sha256(INVENTORY.encode()).hexdigest(), "a_seal": None}}}
        self.keys = {KEY: sha256(MARKER).hexdigest()}
        self.data = {KEY: MARKER, FILE: b"parquet"}
        self.rows = [{"event_id": "event-1", "event_time": WHEN, "payload": BODY, "routing_key": "plant-test-01"}]

    def verified(self, parser=None):
        def parse(request, read):
            self.assertEqual(request.asset_id, "plant-test-01")
            self.assertEqual(request.seal_keys, [KEY])
            return [(WHEN, 10)], self.keys, {FILE: {}}
        return verify_b1(self.plan, INVENTORY, self.keys, lambda key, limit: self.data[key],
                         parser or parse, lambda blob: self.rows)

    def test_same_source_reaches_settlement_reader_with_zero_writes(self):
        proof = self.verified()
        self.assertEqual((proof["events"], proof["duplicates"], proof["production_writes"]), (1, 0, 0))

    def test_mixed_inventory_keeps_settlement_scoped_to_solar(self):
        header, solar = INVENTORY.splitlines()
        inventory = (header + ",profile\n" + solar + ",solar\n"
                     + solar.replace("event-1", "event-ess") + ",ess\n"
                     + solar.replace("event-1", "event-dc") + ",datacenter\n")
        result = self.plan["result"]
        result["source_events"] = 3
        result["sha256"]["raw_b_inventory"] = sha256(inventory.encode()).hexdigest()
        proof = verify_b1(self.plan, inventory, self.keys, lambda key, limit: self.data[key],
                          lambda *_: ([(WHEN, 10)], self.keys, {FILE: {}}), lambda _: self.rows)
        self.assertEqual(proof["events"], 1)

    def test_body_drift_and_repeated_events_are_rejected(self):
        self.rows = [{**self.rows[0], "payload": b"different"}]
        with self.assertRaisesRegex(ValueError, "different body"):
            self.verified()
        self.rows = [{**self.rows[0], "payload": BODY}] * 2
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.verified()

    def test_missing_approved_timestamp_does_not_pass_settlement(self):
        with self.assertRaisesRegex(ValueError, "did not accept"):
            self.verified(lambda *_: ([], self.keys, {FILE: {}}))

    def test_changed_original_seal_is_rejected(self):
        self.plan["result"]["sha256"]["a_seal"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "original A seal"):
            self.verified()
