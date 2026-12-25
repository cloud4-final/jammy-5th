from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from dr_progress_alerts import alerts_for, relay


class ProgressAlertTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, tzinfo=timezone.utc)
        self.report = {
            "mode": "live",
            "trial": "MWGL-32-20261225",
            "observed_at_utc": self.now.isoformat(),
            "steps": [
                {"step": "b_lease_acquired", "state": "confirmed", "at": self.now.isoformat()},
                {"step": "first_restored_a_device_ack", "state": "unverified", "at": None},
            ],
        }

    def test_recorded_and_stale_reports_produce_no_alerts(self):
        self.assertEqual(alerts_for({**self.report, "mode": "recorded_rehearsal"}, self.now), [])
        self.assertEqual(alerts_for(self.report, self.now + timedelta(minutes=6)), [])
        self.assertEqual(len(alerts_for(self.report, self.now)), 1)

    def test_once_per_confirmed_step_and_trial(self):
        with tempfile.TemporaryDirectory() as work:
            db = Path(work) / "alerts.sqlite"
            received = []
            self.assertEqual(relay(self.report, db, self.now, received.extend), 1)
            self.assertEqual(relay(self.report, db, self.now, received.extend), 0)
            self.assertEqual(len(received), 1)

    def test_rejected_delivery_can_retry(self):
        def reject(_):
            raise OSError("Alertmanager rejected")

        with tempfile.TemporaryDirectory() as work:
            db = Path(work) / "alerts.sqlite"
            with self.assertRaises(OSError):
                relay(self.report, db, self.now, reject)
            received = []
            self.assertEqual(relay(self.report, db, self.now, received.extend), 1)
