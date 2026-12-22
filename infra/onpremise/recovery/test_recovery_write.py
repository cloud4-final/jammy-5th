from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from importlib.util import find_spec
import subprocess
import unittest
from unittest.mock import Mock

from recovery_apply import Blocked
from recovery_write import canonical_plan, record_recovery, replay_group, submit_job


def request():
    rows = [{"seq": seq, "batch_id": f"batch-{seq}", "sha256": "a" * 64, "events": 4}
            for seq in range(1, 124)]
    result = {"a_lease_epoch": 11, "raw_b_sequence_range": [1, 123], "source_events": 492,
              "fully_missing_sequences": list(range(1, 124)),
              "selected_replay": {"batch_count": 123, "source_manifest_sha256": "f" * 64,
                                  "selections": [{"stream": "raw-b", "batches": rows[:120]},
                                                 {"stream": "raw-b", "batches": rows[120:]}]}}
    plan = {"recovery_id": "mwgl-32", "result": result}
    return {"plan": plan, "plan_sha256": sha256(canonical_plan(plan)).hexdigest(),
            "a_lease_epoch": 11, "group": "first", "batches": rows[:1]}


class WriteConnectionTest(unittest.TestCase):
    def test_group_derivation_requires_the_exact_approved_slice(self):
        first = request()
        derived, index, job = replay_group(first)
        groups = derived["selected_replay"]["selections"]
        self.assertEqual(index, 0)
        self.assertEqual([len(item["batches"]) for item in groups], [1, 120, 2])
        self.assertEqual(job, replay_group(first)[2])
        rest = {**first, "group": "rest-1", "batches": groups[1]["batches"]}
        self.assertNotEqual(replay_group(rest)[2], job)
        changed = {**rest, "batches": rest["batches"][1:]}
        with self.assertRaisesRegex(Blocked, "batch group"):
            replay_group(changed)

    def test_changed_plan_or_epoch_blocks_rendering(self):
        changed = request()
        changed["plan"]["recovery_id"] = "other"
        with self.assertRaisesRegex(Blocked, "approved plan"):
            replay_group(changed)
        with self.assertRaisesRegex(Blocked, "epoch"):
            replay_group({**request(), "a_lease_epoch": 12})

    def test_timeout_does_not_submit_again(self):
        run = Mock(side_effect=[None, subprocess.TimeoutExpired("kubectl wait", 2)])
        resources = [{"kind": "Job", "metadata": {"name": "selected"}}]
        with self.assertRaisesRegex(Blocked, "read storage"):
            submit_job(["kubectl"], resources, run=run)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(sum("create" in call.args[0] for call in run.call_args_list), 1)

    def test_invalid_b1_receipt_never_calls_storage(self):
        put = Mock()
        bad = {**request(), "proof": {"status": "b1_recovery_verified", "duplicates": 1}}
        with self.assertRaisesRegex(Blocked, "B1 proof"):
            record_recovery(None, "receipt", bad, put=put)
        put.assert_not_called()

    def test_plan_and_receipt_have_separate_immutable_keys(self):
        objects = {}

        def conditional_put(_client, key, body):
            original = objects.setdefault(key, body)
            if original != body:
                raise Blocked("The existing archive receipt differs")
            return "s3://backup/" + key

        initial = request()
        self.assertEqual(record_recovery(None, "plan", initial, put=conditional_put),
                         record_recovery(None, "plan", initial, put=conditional_put))
        receipt = {**initial, "proof": {"status": "b1_recovery_verified", "duplicates": 0,
                                        "events": 492, "seal_sha256": "b" * 64}}
        record_recovery(None, "receipt", receipt, put=conditional_put)
        self.assertEqual(len(objects), 2)
        altered = deepcopy(receipt)
        altered["proof"]["seal_sha256"] = "c" * 64
        with self.assertRaisesRegex(Blocked, "receipt differs"):
            record_recovery(None, "receipt", altered, put=conditional_put)
        self.assertEqual(len(objects), 2)

    @unittest.skipUnless(find_spec("botocore"), "the S3 integration package is not installed")
    def test_existing_s3_object_is_read_back_without_overwrite(self):
        from botocore.exceptions import ClientError

        initial = request()
        objects = {}
        stats = {"writes": 0, "precondition_rejections": 0}

        class Client:
            def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch):
                if IfNoneMatch != "*" or Bucket != "jammy-hybrid-backup-2026" or not Key.startswith("recovery/b-to-a/"):
                    raise AssertionError("The existing bucket or conditional write changed")
                if Key in objects:
                    stats["precondition_rejections"] += 1
                    raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
                stats["writes"] += 1
                objects[Key] = Body

            def get_object(self, *, Bucket, Key):
                return {"Body": BytesIO(objects[Key])}

        client = Client()
        first = record_recovery(client, "plan", initial)
        second = record_recovery(client, "plan", initial)
        self.assertEqual(first, second)
        self.assertEqual(stats, {"writes": 1, "precondition_rejections": 1})


if __name__ == "__main__":
    unittest.main()
