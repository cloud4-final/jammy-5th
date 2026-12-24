"""Build the approved replay Job and retain immutable recovery records."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess
from tempfile import TemporaryDirectory

from recovery_apply import MAX_JOB_BATCHES, Blocked, SHA256, selected_batches


PLAN_HELPERS = Path(__file__).with_name("plan-archive-recovery.py")
IMAGE = re.compile(r"ghcr\.io/cloud4-final/jammy-application/replayer-go@sha256:[0-9a-f]{64}")
GROUP = re.compile(r"rest-([1-9][0-9]*)")
TARGET = "http://10.11.20.2:31801"
RECEIPTS = "replay-receipts-b2-1216-selected"
NAMESPACE = "jammy"


def canonical_plan(plan):
    return (json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def approved_plan(request):
    plan = request["plan"]
    checksum = request["plan_sha256"]
    epoch = request["a_lease_epoch"]
    if (not SHA256.fullmatch(checksum) or sha256(canonical_plan(plan)).hexdigest() != checksum
            or type(epoch) is not int or epoch <= 0 or plan["result"]["a_lease_epoch"] != epoch
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", plan["recovery_id"])):
        raise Blocked("The runtime request differs from the approved plan or epoch")
    return plan


def replay_group(request):
    plan = approved_plan(request)
    result = deepcopy(plan["result"])
    approved = selected_batches(result)
    groups = [approved[:1]]
    groups.extend(approved[start:start + MAX_JOB_BATCHES] for start in range(1, len(approved), MAX_JOB_BATCHES))
    group = request["group"]
    if group == "first":
        index = 0
    else:
        match = GROUP.fullmatch(group)
        if match is None:
            raise Blocked("The replay group name is invalid")
        index = int(match[1])
    if index >= len(groups) or request["batches"] != groups[index]:
        raise Blocked("The requested batch group differs from the approved plan")
    rendered_plan = result
    rendered_plan["selected_replay"]["selections"] = [
        {"stream": "raw-b", "batches": batch_set} for batch_set in groups
    ]
    identity = sha256(f"{request['plan_sha256']}:{request['a_lease_epoch']}:{group}".encode()).hexdigest()
    return rendered_plan, index, "b-replay-lease-" + identity[:20]


def validate_resources(objects, release, image, epoch, nats_secret, selection):
    if len(objects) != 3:
        raise Blocked("Expected the replay Job and exactly two ConfigMaps")
    indexed = {(item.get("kind"), item["metadata"]["name"]): item for item in objects}
    if any(item["metadata"].get("namespace") != NAMESPACE for item in objects):
        raise Blocked("A rendered resource is outside the replay namespace")
    job = indexed[("Job", release + "-replayer")]
    if job.get("apiVersion") != "batch/v1":
        raise Blocked("Unsupported Kubernetes Job API")
    spec = job["spec"]
    pod = spec["template"]["spec"]
    containers = pod["containers"]
    if (spec.get("backoffLimit") != 0 or spec.get("activeDeadlineSeconds") != 120
            or pod.get("restartPolicy") != "Never" or len(containers) != 1
            or pod.get("initContainers") or pod.get("hostNetwork") or pod.get("hostPID") or pod.get("hostIPC")
            or pod.get("nodeSelector", {}).get("kubernetes.io/hostname") != "app-b2"
            or pod.get("automountServiceAccountToken") is not False):
        raise Blocked("The rendered Job does not have its required retry and isolation settings")
    container = containers[0]
    if (container["image"] != image or container.get("command") != ["/replayer-selected"]
            or container.get("securityContext", {}).get("privileged") or container.get("envFrom")):
        raise Blocked("The rendered Job would run a different image or operation")
    volumes = {volume["name"]: {k: v for k, v in volume.items() if k != "name"} for volume in pod["volumes"]}
    if (len(volumes) != 4 or len(pod["volumes"]) != 4
            or volumes["replay-keys"].get("secret", {}).get("secretName") != "jammy-replay-signing"
            or volumes["replayer-aws-cert"].get("secret", {}).get("secretName") != "jammy-replayer-b-cert"
            or volumes["replayer-aws-config"].get("configMap", {}).get("name") != release + "-replayer-aws"
            or volumes["replay-selection"].get("configMap", {}).get("name") != release + "-selection"
            or any(len(volume) != 1 for volume in volumes.values())):
        raise Blocked("The rendered Job no longer mounts only the approved inputs")
    entries = container["env"]
    env = {item["name"]: item for item in entries}
    wanted = {"REPLAY_EXPECTED_EPOCH": str(epoch), "REPLAY_STREAM": "raw-b",
              "REPLAY_TARGETS": TARGET, "REPLAY_RECEIPTS_BUCKET": RECEIPTS,
              "REPLAY_JETSTREAM_DOMAIN": "jammy-b", "REPLAY_LEASE_HOLDER": "A",
              "LEASE_TABLE": "jammy-lease", "LEASE_KEY_VALUE": "db-primary",
              "REPLAY_SELECTION_FILE": "/var/run/jammy/replay-selection/batches.json"}
    if (len(env) != len(entries) or any(env.get(key, {}).get("value") != value for key, value in wanted.items())
            or env.get("NATS_URL", {}).get("valueFrom", {}).get("secretKeyRef") != {"name": nats_secret, "key": "NATS_URL"}
            or (set(env) & {"REPLAY_CONSUMER", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"})):
        raise Blocked("The rendered Job target, A lease or credentials reference changed")
    mapped = indexed[("ConfigMap", release + "-selection")]
    if mapped.get("immutable") is not True or json.loads(mapped["data"]["batches.json"]) != selection:
        raise Blocked("The rendered selection does not match the approved batch contents")
    credential_config = indexed[("ConfigMap", release + "-replayer-aws")]
    if "credential_process = /usr/local/bin/aws_signing_helper credential-process " not in credential_config["data"]["config"]:
        raise Blocked("The rendered Job no longer uses the approved AWS credential process")
    return [mapped, credential_config, job]


def render_job(request, *, renderer, helm_root, image, nats_secret):
    import yaml

    if not IMAGE.fullmatch(image) or nats_secret != "jammy-replayer-selected-nats":
        raise Blocked("An immutable replayer image and the dedicated replayer Secret are required")
    plan, index, release = replay_group(request)
    epoch = request["a_lease_epoch"]
    with TemporaryDirectory(prefix="jammy-replay-render-") as location:
        root = Path(location)
        source, output = root / "selection-plan.json", root / "job.yaml"
        source.write_text(json.dumps(plan))
        command = ["bash", str(Path(renderer).resolve(strict=True)), str(Path(helm_root).resolve(strict=True)),
                   "recovery-plan", release, nats_secret, image, str(epoch), str(output), str(source), str(index + 1)]
        subprocess.run(command, capture_output=True, timeout=30, check=True)
        objects = [item for item in yaml.safe_load_all(output.read_text()) if item is not None]
    return validate_resources(objects, release, image, epoch, nats_secret,
                              plan["selected_replay"]["selections"][index])


def submit_job(kube, objects, run=subprocess.run):
    """Create one bounded Job. A missing result is uncertain, never authorization to retry."""
    job = objects[-1]["metadata"]["name"]
    payload = json.dumps({"apiVersion": "v1", "kind": "List", "items": objects})
    try:
        run([*kube, "-n", NAMESPACE, "create", "-f", "-", "--request-timeout=8s"],
            input=payload, text=True, capture_output=True, timeout=12, check=True)
        run([*kube, "-n", NAMESPACE, "wait", "--for=condition=complete", f"job/{job}", "--timeout=124s"],
            text=True, capture_output=True, timeout=132, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise Blocked("Replay Job did not provide a definitive success; read storage before any new submission") from error
    return {"job": job, "status": "succeeded"}


def record_recovery(client, kind, request, put=None):
    plan = approved_plan(request)
    result = plan["result"]
    body = {"plan_sha256": request["plan_sha256"], "a_lease_epoch": request["a_lease_epoch"], "plan": plan}
    if kind == "receipt":
        proof = request["proof"]
        if (proof.get("status") != "b1_recovery_verified" or proof.get("duplicates") != 0
                or proof.get("events") != result.get("source_profiles", {}).get("solar", {}).get("rows", result["source_events"]) or not SHA256.fullmatch(proof.get("seal_sha256", ""))):
            raise Blocked("The B1 proof cannot be recorded as a verified receipt")
        body["proof"] = proof
    elif kind != "plan":
        raise Blocked("Only recovery plans and verified receipts can be recorded")
    key = f"{plan['recovery_id']}/{kind}-{request['plan_sha256']}.json"
    content = (json.dumps(body, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    if put is None:
        put = runpy.run_path(str(PLAN_HELPERS))["record_s3"]
    return {"uri": put(client, key, content), "sha256": sha256(content).hexdigest()}
