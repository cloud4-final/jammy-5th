from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import schedule


class SchedulerTest(unittest.TestCase):
    start = int(datetime(2026, 12, 26, 15, 0, tzinfo=schedule.KST).timestamp())

    def setUp(self):
        context = ExitStack()
        self.addCleanup(context.close)
        folder = context.enter_context(tempfile.TemporaryDirectory())
        context.enter_context(patch.object(schedule, "STATE", Path(folder) / "state"))
        self.clock = context.enter_context(patch.object(schedule, "now", return_value=self.start))
        self.reader = context.enter_context(patch.object(schedule, "check_snapshot", return_value={"groups": 100}))
        schedule.enqueue("run-audit", self.start + 60, self.start + 420)

    def test_approved_deferral_replaces_due_time_and_is_idempotent(self):
        change = ("run-audit", self.start + 60, self.start + 120, "approval-1")
        self.assertEqual(schedule.defer(*change)["scheduler_ack"], "deferred")
        self.clock.return_value = self.start + 60
        self.assertIsNone(schedule.tick())
        self.clock.return_value = self.start + 120
        self.assertEqual(schedule.tick()["started_at"], schedule.iso(self.start + 120))
        self.assertEqual(schedule.defer(*change)["scheduler_ack"], "duplicate")
        self.assertIsNone(schedule.tick())
        self.reader.assert_called_once()

    def test_late_deferral_keeps_the_original_booking(self):
        with self.assertRaisesRegex(ValueError, "deadline"):
            schedule.defer("run-audit", self.start + 60, self.start + 420, "approval-1")
        self.assertEqual(schedule.status("run-audit")["scheduled_at"], schedule.iso(self.start + 60))

    def test_expired_run_has_no_data_access(self):
        self.clock.return_value = self.start + 420
        self.assertIsNone(schedule.tick())
        self.assertEqual(schedule.status("run-audit")["state"], "expired")
        self.reader.assert_not_called()

    def test_failure_is_preserved(self):
        self.clock.return_value = self.start + 60
        self.reader.side_effect = ValueError("missing snapshot")
        details = schedule.tick()
        self.assertEqual(details["state"], "failed")
        self.assertEqual(details["result"]["error"], "ValueError")
        self.assertIsNone(schedule.tick())


if __name__ == "__main__":
    unittest.main()
