from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from recovery_apply import Blocked, apply


DIGEST = "0" * 64
SUMMARY = "c" * 64
SEAL = "e" * 64


class FakeDriver:
    identity = "f" * 64

    def __init__(self):
        self.epoch = 11
        self.receipts = {}
        self.replies = []
        self.records = set()
        self.sealed = False
        self.archive = "verified_incomplete"
        self.interruption = None
        self.dedupe_age = 0
        self.missing_dedupe = False
        self.summary = SUMMARY
        self.backed = True

    def call(self, operation, request):
        batches = request.get("batches", [])
        if operation == "a_ready":
            return dict(holder="A", lease_epoch=self.epoch, ingest_ready=True, db_writable=True)
        if operation == "b_archive":
            return {"status": self.archive}
        if operation == "write_ready":
            return {"status": "ready" if self.backed else "blocked"}
        if operation == "dedupe_ok":
            stamp = datetime.now(timezone.utc) - timedelta(hours=self.dedupe_age, seconds=1)
            return dict(consumer="processor", processed_at={
                b["batch_id"]: stamp.isoformat() for b in (batches[:-1] if self.missing_dedupe else batches)})
        if operation == "storage":
            return dict(verified_batches={b["batch_id"]: self.receipts[b["batch_id"]] for b in batches
                                         if b["batch_id"] in self.receipts},
                        duplicates=0, conflicts=0, summary_sha256=self.summary)
        if operation == "replay":
            self.replies.append([b["batch_id"] for b in batches])
            stored = batches[:-1] if self.interruption == "partial" else batches
            self.receipts.update((b["batch_id"], b["sha256"]) for b in stored)
            if self.interruption:
                raise Blocked("no response from the Job")
            return {"job": "succeeded"}
        if operation == "inspect_seal":
            return dict(status="verified" if self.sealed else "missing", old_seal_sha256=None, seal_sha256=SEAL)
        if operation == "seal":
            self.sealed = True
            return {}
        if operation == "verify_b1":
            return dict(status="b1_recovery_verified", seal_sha256=SEAL, duplicates=0,
                        events=request["plan"]["result"]["source_events"])
        if operation in {"record_plan", "record_receipt"}:
            self.records.add(operation)
            return {}
        raise AssertionError(operation)


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.driver = FakeDriver()
        rows = [dict(seq=n, batch_id=f"batch-{n}", sha256="a" * 64, events=4) for n in range(1, 124)]
        self.plan = {"result": dict(status="prepare_initial_archive", a_lease_epoch=11, sha256={"a_seal": None},
                      source_events=len(rows) * 4, fully_missing_sequences=list(range(1, 124)),
                      raw_b_sequence_range=[1, 123], partially_present_sequences=[], conflicting_event_ids=[],
                      duplicate_event_ids=[], selected_replay={
                          "batch_count": len(rows), "source_manifest_sha256": "a" * 64,
                          "selections": [{"stream": "raw-b", "batches": group} for group in (rows[:120], rows[120:])],
                      })}

    def run_stage(self, stage, approval=DIGEST):
        return apply(self.path, self.plan, DIGEST, approval, stage, self.driver)

    def test_first_rest_and_no_extra_write(self):
        self.assertEqual(self.run_stage("first"), "first_verified")
        self.assertEqual(list(map(len, self.driver.replies)), [1])
        self.assertEqual(self.run_stage("rest"), "b1_recovery_verified")
        self.assertEqual(self.run_stage("rest"), "b1_recovery_verified")
        self.assertEqual(list(map(len, self.driver.replies)), [1, 120, 2])
        self.assertEqual(self.driver.records, {"record_plan", "record_receipt"})

    def test_interrupted_after_store_rereads_and_does_not_resend(self):
        self.run_stage("first")
        self.driver.interruption = "after"
        with self.assertRaisesRegex(Blocked, "no response"):
            self.run_stage("rest")
        self.driver.interruption = None
        self.assertEqual(self.run_stage("rest"), "b1_recovery_verified")
        self.assertEqual(list(map(len, self.driver.replies)), [1, 120, 2])

    def test_uncertain_partial_job_is_never_repeated(self):
        self.run_stage("first")
        self.driver.interruption = "partial"
        with self.assertRaises(Blocked):
            self.run_stage("rest")
        self.driver.interruption = None
        with self.assertRaisesRegex(Blocked, "불확실"):
            self.run_stage("rest")
        self.assertEqual(len(self.driver.replies), 2)

    def test_bad_hash_rest_before_first_and_epoch_drift_block(self):
        with self.assertRaisesRegex(Blocked, "SHA-256"):
            self.run_stage("first", "1" * 64)
        with self.assertRaisesRegex(Blocked, "첫 1배치"):
            self.run_stage("rest")
        self.run_stage("first")
        self.driver.epoch = 12
        with self.assertRaisesRegex(Blocked, "epoch"):
            self.run_stage("rest")
        self.assertEqual(len(self.driver.replies), 1)

    def test_missing_or_expired_dedupe_blocks_before_any_write(self):
        self.driver.missing_dedupe = True
        with self.assertRaisesRegex(Blocked, "중복 방지"):
            self.run_stage("first")
        self.driver.missing_dedupe = False
        self.driver.dedupe_age = 23
        with self.assertRaisesRegex(Blocked, "22시간"):
            self.run_stage("first")
        self.assertEqual((self.driver.replies, self.driver.records), ([], set()))

    def test_unconnected_backend_blocks_before_recording_or_replaying(self):
        self.driver.backed = False
        with self.assertRaisesRegex(Blocked, "B1"):
            self.run_stage("first")
        self.assertEqual((self.driver.replies, self.driver.records), ([], set()))
        self.assertFalse((self.path / "state.json").exists())

    def test_conflict_partial_selection_and_existing_b_seal(self):
        self.plan["result"]["conflicting_event_ids"] = ["collision"]
        with self.assertRaises(Blocked):
            self.run_stage("first")
        self.plan["result"]["conflicting_event_ids"] = []
        self.plan["result"]["partially_present_sequences"] = [1]
        with self.assertRaises(Blocked):
            self.run_stage("first")
        self.plan["result"]["partially_present_sequences"] = []
        self.driver.archive = "not_needed_b_sealed"
        self.assertEqual(self.run_stage("first"), "not_needed_b_sealed")
        self.assertEqual((self.driver.replies, self.driver.records), ([], set()))


if __name__ == "__main__":
    unittest.main()
