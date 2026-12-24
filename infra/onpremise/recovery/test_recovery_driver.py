from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import unittest

from recovery_driver import archived_b


PREFIX = "jammy-meter/jammy-b/raw/profile=solar/dt=2026-12-22/hour=06/"
SEALED = PREFIX + "_SEALED-ingest-b.json"
PARQUET = PREFIX + "ingest-b-2158-2158.parquet"
EVENT = "event-a"
CHECKSUM = sha256((EVENT + "\n").encode()).hexdigest()
BODY = b"parquet fixture"
CLOSURE = {"first_seq": 2158, "final_seq": 2158, "stream": "raw-b", "reason": "ingest_stopped",
           "event_ids_sha256": CHECKSUM, "rows": 1,
           "verified_files": [{"key": PARQUET, "sha256": sha256(BODY).hexdigest(), "rows": 1}]}
MARKER = json.dumps({"closure": CLOSURE, "rows": 1, "files": [PARQUET]}).encode()


class S3:
    def __init__(self, objects):
        self.objects = objects
        self.gets = []

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, **kwargs):
        return [{"Contents": [{"Key": key, "ETag": "stable"} for key in self.objects
                             if key.startswith(kwargs["Prefix"])]}]

    def get_object(self, *, Bucket, Key, IfMatch):
        self.gets.append(Key)
        return {"Body": BytesIO(self.objects[Key])}


class RecoveryDriverTest(unittest.TestCase):
    def setUp(self):
        self.plan = {"recovery_id": "mwgl32", "hour_utc": "2026-12-22T06", "sequence_range": [2158, 2158],
                     "result": {"status": "not_needed_b_sealed", "rows": 1, "event_ids_sha256": CHECKSUM,
                                "seal_sha256": sha256(MARKER).hexdigest()}}
        self.read = lambda _: [{"event_id": EVENT, "event_time": datetime(2026,12,22,6,tzinfo=timezone.utc),
                                "ingest_id": "ingest-b"}]

    def test_complete_archive_uses_only_get_and_list(self):
        s3 = S3({SEALED: MARKER, PARQUET: BODY})
        result = archived_b(s3, {"plan": self.plan}, self.read)
        self.assertEqual(result["status"], "not_needed_b_sealed")
        self.assertEqual(result["production_writes"], 0)
        self.assertEqual(s3.gets, [SEALED, PARQUET])

    def test_missing_and_unreadable_are_not_equivalent(self):
        with self.assertRaisesRegex(ValueError, "previously verified"):
            archived_b(S3({}), {"plan": self.plan}, self.read)
        self.plan["result"]["status"] = "prepare_initial_archive"
        self.assertEqual(archived_b(S3({}), {"plan": self.plan}, self.read)["status"], "verified_incomplete")
        class Denied(S3):
            def paginate(self, **kwargs):
                raise PermissionError("denied")
        with self.assertRaises(PermissionError):
            archived_b(Denied({}), {"plan": self.plan}, self.read)

    def test_parquet_body_mismatch_blocks(self):
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            archived_b(S3({SEALED: MARKER, PARQUET: b"changed"}), {"plan": self.plan}, self.read)

    def test_archive_identity_mismatch_blocks(self):
        wrong = [{**self.read(BODY)[0], "event_id": "other"}]
        with self.assertRaisesRegex(ValueError, "event identity"):
            archived_b(S3({SEALED: MARKER, PARQUET: BODY}), {"plan": self.plan}, lambda _: wrong)

    def test_mixed_b_archive_requires_independent_ess_proof(self):
        ess_key = PARQUET.replace("profile=solar", "profile=ess")
        ess_seal = SEALED.replace("profile=solar", "profile=ess")
        ess_id = "event-ess"
        digest = sha256((ess_id + "\n").encode()).hexdigest()
        body = b"ess fixture"
        marker = json.dumps({"closure": {**CLOSURE, "event_ids_sha256": digest,
                            "verified_files": [{"key": ess_key, "sha256": sha256(body).hexdigest(), "rows": 1}]},
                            "files": [ess_key], "rows": 1}).encode()
        result = self.plan["result"]
        result.update(status="prepare_initial_archive", source_events=2, source_profiles={
            "solar": {"rows": 1, "event_ids_sha256": CHECKSUM},
            "ess": {"rows": 1, "event_ids_sha256": digest},
        })
        objects = {SEALED: MARKER, PARQUET: BODY}
        request = {"plan": self.plan}
        self.assertEqual(archived_b(S3(objects), request, self.read)["status"], "verified_incomplete")
        objects.update({ess_seal: marker, ess_key: body})

        def rows(raw):
            if raw == body:
                return [{**self.read(raw)[0], "profile": "ess", "event_id": ess_id}]
            return self.read(raw)

        verified = archived_b(S3(objects), request, rows)
        self.assertEqual(verified["status"], "not_needed_b_sealed")
        self.assertEqual(verified["rows"], 2)
