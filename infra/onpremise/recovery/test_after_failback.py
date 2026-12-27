from datetime import datetime, timedelta
import json
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

METHODS = runpy.run_path(str(Path(__file__).with_name("after-failback.py")))
RELAY = runpy.run_path(str(Path(__file__).with_name("failback-relay.py")))
CASE = "switchover-20261222-154707"


class FailbackTriggerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.event = folder / f"a-recovered-{CASE}.json"
        self.state = folder / "recovery"
        self.installation = folder / "installed"
        self.installation.mkdir()
        self.checker = self.installation / "check"
        self.checker.touch()
        self.record = {
            "schema_version": 1,
            "event": "a_failback_complete",
            "recovery_id": CASE,
            "a_ready": True,
            "completed_at_utc": "2026-12-22T06:54:00Z",
            "a_lease_epoch": 11,
            "b_lease_epoch": 10,
            "b_seal_status": "published",
            "raw_b_retained_range": [2100, 2489],
            "b_seal": {"hour_utc": "2026-12-22T06:00:00Z", "closure": {
                "failback_id": CASE, "lease_epoch": 10, "stream": "raw-b", "first_seq": 2158,
                "final_seq": 2489, "stream_last_seq": 2489, "rows": 1328,
                "event_ids_sha256": "a" * 64,
            }},
        }

    def run_event(self):
        self.event.write_text(json.dumps(self.record))
        return METHODS["run"](self.event, self.state, self.installation)

    def test_failback_emits_current_epoch_and_starts_the_checker(self):
        script = Path(__file__).parents[1] / "postgresql/scripts/a-failback.sh"
        source = script.read_text().split("emit_recovery_check() {", 1)[1].split("\nseal_from_stream() {", 1)[0]
        state = self.event.parent
        (state / f"seal-retry-{CASE}.json").write_text(json.dumps({
            "id": CASE, "epoch": "10", "first": "2100", "last": "2489",
        }))
        (state / f"seal-evidence-{CASE}.json").write_text(json.dumps(self.record["b_seal"]["closure"]))
        subprocess.run(["bash", "-c", 'emit_recovery_check() {' + source + """
STATE=$1
HOME="$STATE/home"
mkdir -p "$HOME/.local/share/jammy-recovery/current"
touch "$HOME/.local/share/jammy-recovery/current/check"
chmod 700 "$HOME/.local/share/jammy-recovery/current/check"
SCRIPT_DIR=/fixture
SEAL_PUBLISHED=1
SEAL_WINDOW_UTC=2026-12-22T06:00:00Z
nohup() { printf '%s\n' "$@" > "$STATE/checker-call"; }
emit_recovery_check "$2" 10 11
wait
""", "test", str(state), CASE], check=True, stdout=subprocess.DEVNULL)
        receipt = json.loads(self.event.read_text())
        self.assertEqual(receipt["a_lease_epoch"], 11)
        self.assertEqual(receipt["raw_b_retained_range"], [2100, 2489])
        self.assertEqual(receipt["b_seal"]["closure"]["final_seq"], 2489)
        self.assertEqual((state / "checker-call").read_text().splitlines()[-1], str(self.event))

    def test_failback_relays_the_exact_receipt_when_checker_is_elsewhere(self):
        script = Path(__file__).parents[1] / "postgresql/scripts/a-failback.sh"
        source = script.read_text().split("emit_recovery_check() {", 1)[1].split("\nseal_from_stream() {", 1)[0]
        state = self.event.parent
        subprocess.run(["bash", "-c", 'emit_recovery_check() {' + source + """
STATE=$1
HOME="$STATE/home-without-checker"
FAILBACK_EVENT_HOST=operator@cp-b2
SEAL_PUBLISHED=0
SEAL_WINDOW_UTC=2026-12-22T06:00:00Z
timeout() { shift; "$@"; }
ssh() { printf '%s\n' "$@" > "$STATE/relay-call"; cat > "$STATE/queued"; }
emit_recovery_check "$2" 10 11
""", "test", str(state), CASE], check=True, stdout=subprocess.DEVNULL)
        self.assertIn("operator@cp-b2", (state / "relay-call").read_text().splitlines())
        self.assertEqual((state / "queued").read_bytes(), self.event.read_bytes())

    def test_relay_preserves_original_receipt_and_rejects_conflicts(self):
        folder = self.event.parent / "relay"
        folder.mkdir()
        body = json.dumps(self.record).encode()
        self.assertEqual(RELAY["publish"](folder, body), self.event.name)
        self.assertEqual(RELAY["publish"](folder, body), self.event.name)
        self.assertEqual(RELAY["read_receipt"](folder, self.event.name), body)
        with self.assertRaises(ValueError):
            RELAY["publish"](folder, body + b"\n")
        with self.assertRaises(ValueError):
            RELAY["read_receipt"](folder, "../outside.json")

    def test_published_b_is_checked_automatically_and_once(self):
        reply = {"recovery_id": CASE, "status": "verify_published_b_archive", "plan_sha256": "b" * 64,
                 "live": {"status": "not_needed_b_sealed"}, "production_writes": 0}
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps(reply))) as run:
            report = self.run_event()
            self.assertEqual(self.run_event(), report)
        self.assertEqual(report["status"], "not_needed_b_sealed")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], [str(self.checker), CASE, "11"])
        plan = json.loads((self.state / CASE / "plan.json").read_text())
        self.assertEqual(plan["sequence_range"], [2158, 2489])

    def test_incomplete_archive_waits_for_verified_inputs(self):
        self.record["b_seal_status"] = "incomplete"
        with patch("subprocess.run") as check:
            report = self.run_event()
        self.assertEqual(report["status"], "waiting_for_verified_inputs")
        check.assert_not_called()

    def test_b_seal_success_cannot_close_an_a_boundary_gap(self):
        self.record["a_boundary_capture"] = {"a_receipts": [{"batch_id": "missing"}]}
        seal = {"recovery_id": CASE, "status": "verify_published_b_archive", "plan_sha256": "b" * 64,
                "live": {"status": "not_needed_b_sealed"}, "production_writes": 0}
        boundary = {"recovery_id": CASE, "a_lease_epoch": 11, "status": "boundary_archives_required",
                    "pending_batches": ["missing"], "production_writes": 0}
        replies = (seal, boundary, {**boundary, "status": "boundary_no_change", "pending_batches": []})
        with patch("subprocess.run", side_effect=[subprocess.CompletedProcess([], 0, json.dumps(reply))
                                                    for reply in replies]) as run:
            first = self.run_event()
            self.assertTrue(first["b_check_complete"])
            self.assertTrue(first["scan_complete"])
            self.assertFalse(first["check_complete"])
            self.assertEqual(first["a_boundary"]["pending_batches"], ["missing"])
            self.assertTrue(self.run_event()["check_complete"])
        self.assertEqual(run.call_count, 3)

    def test_arriving_archive_proof_reopens_only_a_fresh_incomplete_scan(self):
        self.record["a_boundary_capture"] = {
            "last_b_replay_at_utc": "2026-12-22T06:43:00Z", "captured_at_utc": "2026-12-22T06:50:00Z",
            "b_lease_epoch": 10, "a_receipts": [{"batch_id": "missing", "processed_at_utc": "2026-12-22T06:43:10Z"}],
        }
        seal = {"recovery_id": CASE, "status": "verify_published_b_archive", "plan_sha256": "b" * 64,
                "live": {"status": "not_needed_b_sealed"}, "production_writes": 0}
        boundary = {"recovery_id": CASE, "a_lease_epoch": 11, "status": "boundary_archives_required",
                    "pending_batches": ["missing"], "production_writes": 0}
        replies = [seal, boundary, {**boundary, "status": "boundary_write_approval_required"}]
        with patch("subprocess.run", side_effect=[subprocess.CompletedProcess([], 0, json.dumps(reply))
                                                    for reply in replies]) as run:
            first = self.run_event()
            directory = self.state / CASE
            now = datetime.fromisoformat("2026-12-22T07:00:00+00:00")
            self.assertIsNone(first["boundary_proof_sha256"])
            self.assertFalse(RELAY["needs_check"](directory, now))
            proof = directory / "a-boundary-verified-input.json"
            proof.write_text("{}")
            proof.chmod(0o600)
            self.assertTrue(RELAY["needs_check"](directory, now))
            self.assertFalse(RELAY["needs_check"](directory, now + timedelta(hours=22)))
            last = self.run_event()
            self.assertEqual(last["a_boundary"]["status"], "boundary_write_approval_required")
            self.assertFalse(RELAY["needs_check"](directory, now))
        self.assertEqual(run.call_count, 3)

    def test_incomplete_archive_runs_existing_planner_then_check(self):
        self.record["b_seal_status"] = "incomplete"
        case_dir = self.state / CASE
        case_dir.mkdir(parents=True)
        record = {
            "recovery_id": CASE, "hour_utc": "2026-12-22T06:00:00Z",
            "raw_b_sequence_range": [2158, 2489], "a_recovery": {"lease_epoch": 11},
        }
        (case_dir / "record.json").write_text(json.dumps(record))
        for name in ("raw-inventory.csv", "garage-inventory.csv", "raw-manifest.jsonl"):
            (case_dir / name).touch()

        def simulate(command, **kwargs):
            if str(self.checker) != command[0]:
                self.assertIn("plan", command)
                self.assertIn("--replay-manifest", command)
                (case_dir / "plan.json").write_text(json.dumps({
                    "recovery_id": CASE, "sequence_range": [2158, 2489], "result": {"a_lease_epoch": 11}
                }))
                return subprocess.CompletedProcess(command, 0)
            return subprocess.CompletedProcess(command, 0, json.dumps({
                "recovery_id": CASE, "plan_sha256": "b" * 64, "status": "prepare_initial_archive",
                "production_writes": 0, "live": {"status": "live_read_verified", "runtime": {"status": "ready"}},
            }))

        with patch("subprocess.run", side_effect=simulate) as run:
            self.assertEqual(self.run_event()["status"], "live_read_verified")
        self.assertEqual(run.call_args.args[0], [str(self.checker), CASE, "11"])

    def test_read_only_success_keeps_missing_write_path_visible(self):
        reply = {"recovery_id": CASE, "status": "prepare_initial_archive", "plan_sha256": "b" * 64,
                 "live": {"status": "live_read_verified", "runtime": {"status": "blocked"}},
                 "production_writes": 0}
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps(reply))):
            result = self.run_event()
        self.assertEqual(result["status"], "write_path_not_ready")
        self.assertFalse(result["check_complete"])

    def test_failed_a_return_cannot_trigger_check(self):
        self.record["a_ready"] = False
        with patch("subprocess.run") as check:
            with self.assertRaises(ValueError):
                self.run_event()
        check.assert_not_called()

    def test_wrong_case_proof_cannot_start_check(self):
        self.record["b_seal"]["closure"]["failback_id"] = "other"
        with patch("subprocess.run") as check:
            self.assertEqual(self.run_event()["status"], "check_blocked")
        check.assert_not_called()

    def test_unverified_checker_response_does_not_complete(self):
        reply = {"recovery_id": CASE, "status": "prepare_initial_archive", "plan_sha256": "b" * 64,
                 "production_writes": 1}
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps(reply))):
            self.assertEqual(self.run_event()["status"], "check_blocked")


if __name__ == "__main__":
    unittest.main()
