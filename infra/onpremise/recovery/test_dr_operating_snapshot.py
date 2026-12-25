from datetime import datetime, timedelta, timezone
import unittest

from dr_operating_snapshot import snapshot


NOW = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)


def point(site, value, **labels):
    return {"metric": {"site": site, **labels}, "value": [NOW.timestamp(), str(value)]}


class OperatingSnapshotTests(unittest.TestCase):
    def setUp(self):
        pending = [
            point("jammy-b", 3, consumer_name="archiver", is_consumer_leader="true"),
            point("jammy-b", 5, consumer_name="processor", is_consumer_leader="true"),
        ]
        self.observation = {
            "observed_at_utc": NOW.isoformat(),
            "signals": {
                "lease": [point("jammy-a", 1)],
                "db_role": [
                    point("jammy-a", 0, db_node="db-main"),
                    point("jammy-a", 1, db_node="db-a1"),
                    point("jammy-a", 1, db_node="db-a2"),
                    point("jammy-b", 1, db_node="db-b2"),
                ],
                "raw_b_pending": pending,
                "raw_b_ack_pending": pending,
            },
        }

    def test_reports_current_state_without_confirming_a_recovery(self):
        report = snapshot(self.observation, NOW)
        self.assertEqual(report["signals"], {"lease_active": "A", "raw_b_pending": 5})
        self.assertEqual(report["steps"], [])
        self.assertFalse(report["recovery_verified"])

    def test_does_not_report_a_holder_when_metrics_disagree(self):
        self.observation["signals"]["lease"].append(point("jammy-b", 1))
        self.assertIsNone(snapshot(self.observation, NOW)["signals"]["lease_active"])

    def test_rejects_stale_and_future_observations(self):
        for now in (NOW - timedelta(seconds=1), NOW + timedelta(seconds=120)):
            with self.subTest(now=now), self.assertRaises(ValueError):
                snapshot(self.observation, now)


if __name__ == "__main__":
    unittest.main()
