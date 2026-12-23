"""Exercise the seal-retry route with local Bash command stubs."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("a-failback.sh")
RUN = "switchover-20261222-154707"
MOCKS = r'''
set -euo pipefail
MODE=seal-retry
SEAL_RETRY_ID=switchover-20261222-154707
SEAL_OWNER=ingest-b
SEAL_PROFILE=solar
SEAL_PROOF_PROVIDER="$STATE/provider"
LEASE_CTL="$STATE/provider"
approve() { printf 'approved\n' >> "$STATE/actions"; }
plan() { :; }
die() { echo "$*" >&2; exit 1; }
lease_login() { :; }
lease_state() { L_HOLDER=A; L_EPOCH=11; L_PAST=-30; }
js_pending() { echo 0; }
js_stream_bounds() { echo '2158 2489'; }
wait_zero() { test "$(cat "$STATE/count")" = 0; }
kxb() { printf '{"spec":{"suspend":%s}}\n' "$HELD"; }
kb() {
  case "$1 $2" in
    'get deploy') printf '{"items":[{"metadata":{"name":"jammy-platform-ingest-b"},"spec":{"replicas":%s}},{"metadata":{"name":"jammy-platform-archiver-b"},"spec":{"replicas":0}}]}\n' "$(cat "$STATE/count")" ;;
    'get pods') : ;;
    'get job') echo '{"status":{"active":1}}' ;;
    'scale deploy')
      printf '%s\n' "$5" >> "$STATE/actions"
      printf '%s\n' "${5#*=}" > "$STATE/count" ;;
    'rollout status') printf 'ready\n' >> "$STATE/actions" ;;
    *) return 1 ;;
  esac
}
seal_from_stream() {
  printf 'seal\n' >> "$STATE/actions"
  case "$OUTCOME" in
    failure) SEAL_RESULT=failed; return 1 ;;
    signal) kill -TERM "$$" ;;
    live_job) retry_job_name=archiver-seal-fixture; return 1 ;;
  esac
}
'''


class SealRetryTests(unittest.TestCase):
    def execute(self, *, dry=False, held=True, outcome="success", replicas=1):
        source = SCRIPT.read_text()
        stop = source.index("\nseal_from_stream() {")
        sources = source[source.index("\nseal_sources_closed() {"):stop]
        route_start = source.index('\nif [ "$MODE" = seal-retry ]; then')
        route_end = source.index('\necho "A 복귀 $MODE')
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            provider = state / "provider"
            provider.touch(mode=0o700)
            (state / "count").write_text(f"{replicas}\n")
            (state / "actions").touch()
            (state / f"seal-retry-{RUN}.json").write_text(json.dumps({
                "id": RUN, "epoch": "10", "gone": "2026-12-22T06:47:07Z", "owner": "ingest-b",
                "profile": "solar", "first": "2158", "last": "2489",
            }))
            result = subprocess.run(["bash", "-c", MOCKS + sources + source[route_start:route_end]],
                                    text=True, capture_output=True, check=False, env={
                                        **os.environ, "STATE": directory, "DRY": str(int(dry)),
                                        "HELD": json.dumps(held), "OUTCOME": outcome,
                                    })
            actions = (state / "actions").read_text().splitlines()
            still_locked = (state / "seal-retry-ingest.restore").exists()
            self.output = result.stdout + result.stderr
            return result.returncode, actions, still_locked

    def test_dry_run_does_not_scale_or_publish(self):
        self.assertEqual(self.execute(dry=True, held=False), (0, [], False), self.output)

    def test_running_flux_prevents_scaling(self):
        self.assertEqual(self.execute(held=False), (1, ["approved"], False))

    def test_success_restores_exact_prior_replica_count(self):
        self.assertEqual(self.execute(replicas=2), (
            0, ["approved", "--replicas=0", "seal", "--replicas=2", "ready"], False,
        ))

    def test_failure_and_interrupt_restore_replicas(self):
        for outcome, code in (("failure", 1), ("signal", 143)):
            with self.subTest(outcome=outcome):
                self.assertEqual(self.execute(outcome=outcome), (
                    code, ["approved", "--replicas=0", "seal", "--replicas=1", "ready"], False,
                ))

    def test_uncertain_publish_leaves_ingest_stopped_and_recovery_record(self):
        self.assertEqual(self.execute(outcome="live_job"), (
            1, ["approved", "--replicas=0", "seal"], True,
        ))


if __name__ == "__main__":
    unittest.main()
