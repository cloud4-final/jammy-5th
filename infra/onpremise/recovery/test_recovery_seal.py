from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import time
import unittest

from botocore.exceptions import ClientError
from recovery_seal import BUCKET, finalize


HOUR = "2026-12-20T11"
STAMP = datetime(2026, 12, 20, 11, 20, tzinfo=timezone.utc)
RAW = "jammy-a/raw/profile=solar/dt=2026-12-20/hour=11/"
LATE = RAW.replace("/raw/", "/raw-late/")
OLD = RAW + "_SEALED-original.json"


class Storage:
    def __init__(self):
        self.objects = {}
        self.puts = []

    def get_paginator(self, operation):
        return self

    def paginate(self, *, Bucket, Prefix):
        assert Bucket == BUCKET
        return [{"Contents": [{"Key": key, "ETag": sha256(blob).hexdigest()}
                              for key, blob in self.objects.items() if key.startswith(Prefix)]}]

    def get_object(self, *, Bucket, Key, IfMatch):
        assert Bucket == BUCKET and sha256(self.objects[Key]).hexdigest() == IfMatch
        return {"Body": BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch):
        assert Bucket == BUCKET and IfNoneMatch == "*" and ContentType == "application/json"
        if Key in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        self.puts.append(Key)
        self.objects[Key] = Body


class SealTest(unittest.TestCase):
    def setUp(self):
        self.s3 = Storage()
        self.fixture = {}
        self.digest = sha256(b"value").hexdigest()
        self.inventory = f"event_id,event_time_utc,payload_sha256\nevent-1,{STAMP.isoformat()},{self.digest}\n"
        self.plan = {"recovery_id": "case", "hour_utc": HOUR, "result": {
            "source_events": 1, "status": "prepare_initial_archive", "missing_event_ids": ["event-1"],
            "sha256": {"raw_b_inventory": sha256(self.inventory.encode()).hexdigest(), "a_seal": None},
            "evidence": {"a_garage_observed_at": "2026-12-20T12:40:00+00:00"}}}

    def add_file(self, key, event_id, asset):
        blob = key.encode()
        self.fixture[blob] = [{"event_id": event_id, "event_time": STAMP, "routing_key": asset, "payload": b"value"}]
        self.s3.objects[key] = blob
        self.s3.objects[key.removesuffix(".parquet") + ".manifest.json"] = json.dumps(
            {"sha256": sha256(blob).hexdigest(), "rows": 1}).encode()
        return key

    def parse(self, request, read):
        files = set()
        base = {}
        for key in request.seal_keys:
            blob = read(key, 8192)
            base[key] = sha256(blob).hexdigest()
            files.update(json.loads(blob)["files"])
        if request.supplement:
            key, digest = request.supplement
            data = read(key, 8192)
            assert digest == sha256(data).hexdigest()
            files.update(entry["key"] for entry in json.loads(data)["files"])
        return [(STAMP, 1)], base, dict.fromkeys(files, {})

    def finish(self, *, write=False, expiry=None):
        return finalize(self.s3, self.plan, self.inventory, self.parse, self.fixture.__getitem__,
                        publish_until=expiry if expiry is not None else int(time.time()) + 180 if write else None)

    def test_initial_seal_and_same_plan_readback_are_idempotent(self):
        self.add_file(RAW + "a1-1-1.parquet", "event-1", "asset")
        pending = self.finish()
        self.assertEqual((pending["status"], self.s3.puts), ("missing", []))
        first = self.finish(write=True)
        self.assertEqual(first["status"], "verified")
        self.assertEqual(first["seal_sha256"], pending["seal_sha256"])
        self.assertEqual(self.finish(write=True), first)
        self.assertEqual(len(self.s3.puts), 1)

    def test_supplement_preserves_original_seal_and_points_at_late_file(self):
        old = self.add_file(RAW + "a1-1-1.parquet", "old", "asset")
        new = self.add_file(LATE + "a1-2-2.parquet", "event-1", "asset")
        original = json.dumps({"files": [old]}).encode()
        self.s3.objects[OLD] = original
        self.plan["result"]["status"] = "prepare_supplement"
        self.plan["result"]["sha256"]["a_seal"] = sha256(original).hexdigest()
        proof = self.finish(write=True)
        self.assertEqual(self.s3.objects[OLD], original)
        self.assertEqual(len(self.s3.puts), 1)
        correction = json.loads(self.s3.objects[self.s3.puts[0]])
        self.assertEqual((correction["asset_id"], correction["files"][0]["key"]), ("asset", new))
        self.assertEqual(proof["status"], "verified")

    def test_expired_a_lease_rejects_publication(self):
        self.add_file(RAW + "a1-1-1.parquet", "event-1", "asset")
        with self.assertRaisesRegex(ValueError, "lease confirmation expired"):
            self.finish(expiry=1)
        self.assertEqual(self.s3.puts, [])

    def test_missing_and_duplicate_body_do_not_create_a_seal(self):
        with self.assertRaisesRegex(ValueError, "missing approved"):
            self.finish(write=True)
        self.add_file(RAW + "a1-1-1.parquet", "event-1", "asset")
        self.add_file(RAW + "a1-2-2.parquet", "event-1", "asset")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.finish(write=True)
        self.assertEqual(self.s3.puts, [])

    def test_changed_existing_marker_is_rejected(self):
        self.add_file(RAW + "a1-1-1.parquet", "event-1", "asset")
        key = next(iter(self.finish()["marker_sha256"]))
        self.s3.objects[key] = b"unexpected"
        with self.assertRaisesRegex(ValueError, "different contents"):
            self.finish(write=True)
        self.assertEqual(self.s3.puts, [])
