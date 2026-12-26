from datetime import datetime
import unittest

from boundary_recovery import plan


now = datetime.fromisoformat("2026-12-25T16:00:00+00:00")
event = {
    "event": "a_failback_complete", "recovery_id": "switchover-20261226-004427",
    "a_lease_epoch": 13, "b_lease_epoch": 12, "a_ready": True,
    "completed_at_utc": "2026-12-25T15:48:31Z",
}
boundary = {
    "recovery_id": event["recovery_id"], "a_lease_epoch": 13, "b_lease_epoch": 12,
    "last_b_replay_at_utc": "2026-12-25T15:30:37Z",
    "last_old_a_commit_at_utc": "2026-12-25T15:30:41.984Z",
    "a_only_receipts": [
        {"batch_id": "solar-batch", "processed_at_utc": "2026-12-25T15:30:41.984Z", "events": 1},
        {"batch_id": "resource-batch", "processed_at_utc": "2026-12-25T15:30:38.219Z", "events": 2},
    ],
}
archive = [
    {"batch_id": batch, "event_id": f"{batch}-{number:05}", "profile": profile,
     "routing_key": profile + "-test", "event_time": "2026-12-25T15:30:38.193Z",
     "sources": [f"{profile}/a1.parquet", f"{profile}/a2.parquet"], "value": 1.0, "payload_sha256": "a" * 64}
    for batch, number, profile in (
        ("solar-batch", 1, "solar"), ("resource-batch", 1, "ess"), ("resource-batch", 2, "datacenter"),
    )
]


class BoundaryRecoveryTest(unittest.TestCase):
    def test_selects_the_missing_mixed_batch_as_a_unit(self):
        result = plan(event, boundary, archive, set(), {"solar-batch"}, now)
        self.assertEqual(result["pending_batches"], ["resource-batch"])
        self.assertEqual([row["profile"] for row in result["events"]], ["ess", "datacenter"])
        self.assertEqual(result["production_writes"], 0)

    def test_repair_already_present_leads_to_no_changes(self):
        result = plan(event, boundary, archive, set(), {"solar-batch", "resource-batch"}, now)
        self.assertEqual(result["status"], "boundary_no_change")
        self.assertEqual(result["events"], [])

    def test_missing_b_history_is_an_unknown_outcome(self):
        with self.assertRaisesRegex(ValueError, "B's write history"):
            plan(event, boundary, archive, {"resource-batch"}, {"solar-batch"}, now)

    def test_rejects_incomplete_or_conflicting_archive_evidence(self):
        with self.assertRaisesRegex(ValueError, "cover"):
            plan(event, boundary, archive[:-1], set(), set(), now)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            plan(event, boundary, archive + [archive[0]], set(), set(), now)

    def test_rejects_readback_after_processed_batches_retention(self):
        expired = datetime.fromisoformat("2026-12-26T16:00:00+00:00")
        with self.assertRaisesRegex(ValueError, "interval"):
            plan(event, boundary, archive, set(), set(), expired)
