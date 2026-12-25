import tempfile
import unittest
from pathlib import Path

from dr_watch import assess, publish


def point(value, **labels):
    return {"metric": labels, "value": [0, str(value)]}


def live_signals():
    consumers = [point(0, site="jammy-b", consumer_name=name) for name in ("archiver", "processor")]
    return {
        "lease": [point(1, site="jammy-a")],
        "db_role": [point(int(node != "db-main"), db_node=node)
                    for node in ("db-main", "db-a1", "db-a2", "db-b2")],
        "raw_b_pending": consumers,
        "raw_b_ack_pending": consumers,
    }


class WatchTests(unittest.TestCase):
    def test_active_site_a_and_site_b(self):
        signals = live_signals()
        signals["lease"].extend([point(0, site="jammy-a", pod="standby")])
        self.assertEqual(assess(signals), ("site_a_observed", "db-main"))
        signals["lease"].append(point(1, site="jammy-a", pod="second-active"))
        self.assertEqual(assess(signals)[0], "needs_attention")
        signals["lease"] = [point(1, site="jammy-b")]
        signals["db_role"][0] = point(1, db_node="db-main")
        signals["db_role"][-1] = point(0, db_node="db-b2")
        self.assertEqual(assess(signals), ("site_b_observed", "db-b2"))

    def test_missing_metrics_and_conflict_require_attention(self):
        for key in ("lease", "db_role", "raw_b_pending", "raw_b_ack_pending"):
            signals = live_signals()
            signals[key] = []
            self.assertEqual(assess(signals)[0], "needs_attention")
        signals = live_signals()
        signals["db_role"][-1] = point(0, db_node="db-b2")
        self.assertEqual(assess(signals), ("needs_attention", "unexpected_owner_or_primary_count"))
        signals["db_role"].append(point(1, db_node="db-b2"))
        self.assertEqual(assess(signals), ("needs_attention", "conflicting_metrics"))

    def test_state_refresh_does_not_repeat_same_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            state = {"status": "site_a_observed", "reason": "db-main", "observed_at_utc": "first"}
            self.assertTrue(publish(folder, state))
            self.assertFalse(publish(folder, {**state, "observed_at_utc": "second"}))
            self.assertTrue(publish(folder, {**state, "status": "needs_attention", "reason": "read"}))
            self.assertEqual(len((folder / "events.jsonl").read_text().splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
