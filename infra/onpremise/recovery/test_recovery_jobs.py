from copy import deepcopy
import json
import subprocess
import unittest

from recovery_apply import Blocked
from recovery_jobs import REPLAY_SECRET, resources, run_job


class RecoveryJobTest(unittest.TestCase):
    def test_a_and_b_mount_only_their_existing_credentials(self):
        a_config, a_job = resources("publish", "a", {}, None)
        self.assertTrue(a_config["immutable"])
        a_pod = a_job["spec"]["template"]["spec"]
        self.assertFalse(a_pod["automountServiceAccountToken"])
        self.assertEqual(a_job["spec"]["backoffLimit"], 0)
        a_refs = [entry["valueFrom"]["secretKeyRef"] for entry in a_pod["containers"][0]["env"]
                  if "valueFrom" in entry]
        self.assertEqual({entry["name"] for entry in a_refs}, {"jammy-meter-s3"})

        _, b_job = resources("receipt", "b", {}, ("pinned-image", ["--role-arn", "approved-role"]))
        b_pod = b_job["spec"]["template"]["spec"]
        self.assertEqual(b_pod["initContainers"][0]["volumeMounts"][0]["name"], "cert")
        self.assertNotIn("cert", {mount["name"] for mount in b_pod["containers"][0]["volumeMounts"]})

        _, nats_job = resources("receipts", "b", {})
        nats_pod = nats_job["spec"]["template"]["spec"]
        self.assertNotIn("initContainers", nats_pod)
        self.assertEqual(nats_pod["containers"][0]["env"][1]["valueFrom"]["secretKeyRef"]["name"], REPLAY_SECRET)

    def test_dry_run_only_submits_api_admission_checks(self):
        calls = []

        def run(command, *, input, **kwargs):
            calls.append((command, json.loads(input)["kind"]))

        proof = run_job(["kubectl"], resources("inspect", "a", {}), dry=True, run=run)
        self.assertEqual(proof, {"server_dry_run": True})
        self.assertEqual([kind for _, kind in calls], ["ConfigMap", "Job"])
        self.assertTrue(all("--dry-run=server" in command for command, _ in calls))

    def test_uncertain_creation_is_not_retried(self):
        calls = []

        def run(command, **kwargs):
            calls.append(deepcopy(command))
            if len(calls) == 2:
                raise subprocess.TimeoutExpired(command, 10)

        with self.assertRaisesRegex(Blocked, "uncertain"):
            run_job(["kubectl"], resources("inspect", "a", {}), run=run)
        self.assertEqual(len(calls), 2)
