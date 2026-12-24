"""Run bounded A Garage or AWS recovery work with existing cluster credentials."""
import configparser
import json
from pathlib import Path
import secrets
import shlex
import subprocess

from recovery_apply import Blocked, selected_batches
from recovery_write import approved_plan, record_recovery, render_job


NAMESPACE = "jammy"
REPLAY_SECRET = "jammy-replayer-selected-nats"
AIRFLOW = "ghcr.io/cloud4-final/jammy-airflow@sha256:6a1e46c016912db4c0f1bfd147b24cee958a6b18e5e7e53f449a3f9714364a22"
SECURITY = {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]}}


def python_sources(names):
    return {name: Path(__file__).with_name(name).read_text() for name in names}


def resources(operation, site, request, signer=None):
    release = f"recovery-{operation}-{secrets.token_hex(6)}"
    name = release + "-input"
    if site == "a":
        sources = python_sources(("recovery_seal.py", "recovery_b1.py"))
        entry = "recovery_seal.py"
    elif site == "b":
        sources = python_sources(("recovery_jobs.py", "recovery_write.py", "recovery_apply.py", "recovery_b1.py",
                                  "plan-archive-recovery.py"))
        entry = "recovery_jobs.py"
    else:
        raise Blocked("Only the approved A and B runtimes are supported")
    if operation in {"archive", "receipts"}:
        sources.update(python_sources(("recovery_storage.py", "recovery_write.py", "recovery_apply.py")))
    data = {**sources, "request.json": json.dumps(request, ensure_ascii=False)}
    if len(json.dumps(data, ensure_ascii=False).encode()) > 900 * 1024:
        raise Blocked("Recovery Job input exceeds the immutable ConfigMap budget")

    mounts = [{"name": "input", "mountPath": "/run/recovery", "readOnly": True},
              {"name": "tmp", "mountPath": "/tmp"}]
    volumes = [{"name": "input", "configMap": {"name": name}},
               {"name": "tmp", "emptyDir": {"sizeLimit": "16Mi"}}]
    env = [{"name": "HOME", "value": "/tmp"}]
    pod = {"restartPolicy": "Never", "automountServiceAccountToken": False, "volumes": volumes,
           "securityContext": {"runAsNonRoot": True, "runAsUser": 50000, "runAsGroup": 0,
                               "seccompProfile": {"type": "RuntimeDefault"}}}
    if site == "a":
        pod["nodeSelector"] = {"jammy.io/role": "app"}
        for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            env.append({"name": key, "valueFrom": {"secretKeyRef": {"name": "jammy-meter-s3", "key": key}}})
        env.append({"name": "AWS_CA_BUNDLE", "value": "/run/garage-ca/ca.crt"})
        volumes.append({"name": "garage-ca", "configMap": {"name": "s3-main-ca",
                         "items": [{"key": "ca.crt", "path": "ca.crt"}]}})
        mounts.append({"name": "garage-ca", "mountPath": "/run/garage-ca", "readOnly": True})
    elif operation == "receipts":
        pod["nodeSelector"] = {"kubernetes.io/hostname": "app-b2"}
        env.append({"name": "NATS_URL", "valueFrom": {"secretKeyRef": {"name": REPLAY_SECRET, "key": "NATS_URL"}}})
    else:
        pod["nodeSelector"] = {"kubernetes.io/hostname": "app-b2"}
        image, flags = signer
        pod["initContainers"] = [{"name": "roles-anywhere", "image": image, "restartPolicy": "Always",
                                  "command": ["/usr/local/bin/aws_signing_helper"],
                                  "args": ["serve", *flags, "--port", "9911", "--hop-limit", "1"],
                                  "volumeMounts": [{"name": "cert", "mountPath": "/cert", "readOnly": True}],
                                  "securityContext": dict(SECURITY, runAsUser=65532, runAsGroup=65532)}]
        volumes.append({"name": "cert", "secret": {"secretName": "jammy-replayer-b-cert", "defaultMode": 0o444}})
        env.extend({"name": key, "value": value} for key, value in {
            "AWS_EC2_METADATA_SERVICE_ENDPOINT": "http://127.0.0.1:9911", "AWS_REGION": "ap-northeast-2",
            "AWS_METADATA_SERVICE_TIMEOUT": "2", "AWS_METADATA_SERVICE_NUM_ATTEMPTS": "2",
        }.items())
    pod["containers"] = [{"name": "worker", "image": AIRFLOW, "command": ["python", f"/run/recovery/{entry}", operation],
                          "volumeMounts": mounts, "env": env, "securityContext": SECURITY,
                          "resources": {"requests": {"cpu": "20m", "memory": "96Mi"},
                                        "limits": {"cpu": "700m", "memory": "768Mi"}}}]
    return ({"apiVersion": "v1", "kind": "ConfigMap", "immutable": True, "data": data,
             "metadata": {"name": name, "namespace": NAMESPACE}},
            {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": release, "namespace": NAMESPACE},
             "spec": {"backoffLimit": 0, "activeDeadlineSeconds": 110, "ttlSecondsAfterFinished": 1800,
                      "template": {"spec": pod}}})


def roles_from_replay(request, settings):
    sample = {**request, "group": "first", "batches": selected_batches(request["plan"]["result"])[:1]}
    objects = render_job(sample, **settings)
    credential = configparser.ConfigParser()
    credential.read_string(objects[1]["data"]["config"])
    command = shlex.split(credential["profile jammy-replayer-b"]["credential_process"])
    if command[:2] != ["/usr/local/bin/aws_signing_helper", "credential-process"] or (len(command) - 2) % 2:
        raise Blocked("The renderer no longer uses the approved Roles Anywhere helper")
    flags = dict(zip(command[2::2], command[3::2]))
    if (set(flags) != {"--certificate", "--private-key", "--trust-anchor-arn", "--profile-arn", "--role-arn"}
            or not flags["--role-arn"].endswith(":role/jammy-replayer-b")
            or ":trust-anchor/" not in flags["--trust-anchor-arn"] or ":profile/" not in flags["--profile-arn"]):
        raise Blocked("The AWS credential configuration differs from the existing replay role")
    flags["--certificate"], flags["--private-key"] = "/cert/tls.crt", "/cert/tls.key"
    return settings["image"], [part for key, value in flags.items() for part in (key, value)]


def run_job(kube, objects, *, dry=False, run=subprocess.run):
    configs, job = objects
    base = [*kube, "-n", NAMESPACE]
    if dry:
        # The dry-run checks API admission and the complete rendered template.
        for obj in objects:
            run([*base, "create", "--dry-run=server", "-f", "-", "--request-timeout=10s"],
                input=json.dumps(obj), capture_output=True, text=True, timeout=14, check=True)
        return {"server_dry_run": True}
    try:
        for obj in objects:
            run([*base, "create", "-f", "-", "--request-timeout=10s"],
                input=json.dumps(obj), capture_output=True, text=True, timeout=14, check=True)
        name = job["metadata"]["name"]
        run([*base, "wait", "--for=condition=complete", f"job/{name}", "--timeout=116s"],
            capture_output=True, text=True, timeout=122, check=True)
        reply = run([*base, "logs", f"job/{name}", "-c", "worker", "--request-timeout=8s"],
                    capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise Blocked("Recovery Job result is uncertain. Check the recorded object before retrying") from error
    result = json.loads(reply.stdout)
    if type(result) is not dict:
        raise Blocked("Recovery Job did not return a valid proof")
    try:
        run([*base, "delete", "configmap", configs["metadata"]["name"], "--wait=false", "--request-timeout=5s"],
            capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.SubprocessError):
        pass  # Failure to clean up an immutable input must not hide a proven write.
    return result


def main():
    import sys
    import boto3
    from botocore.config import Config

    action = sys.argv[1]
    request = json.loads(Path("/run/recovery/request.json").read_text())
    approved_plan(request)
    session = boto3.Session(region_name="ap-northeast-2")
    if action == "receipts":
        import asyncio
        import os
        from recovery_storage import read_receipts

        allowed = {b["seq"] for b in selected_batches(request["plan"]["result"])}
        sequences = request["sequences"]
        if not sequences or len(sequences) > 120 or len(set(sequences)) != len(sequences) or not set(sequences) <= allowed:
            raise Blocked("The receipt query is outside the selected replay group")
        reply = {"receipts": asyncio.run(read_receipts(os.environ["NATS_URL"], sequences))}
    elif action == "lease":
        item = session.resource("dynamodb").Table("jammy-lease").get_item(
            Key={"lease_id": "db-primary"}, ConsistentRead=True)["Item"]
        reply = {"holder": item["holder"], "epoch": int(item["epoch"]), "expires_at": int(item["expires_at"])}
    elif action in {"plan", "receipt"}:
        reply = record_recovery(session.client("s3", config=Config(
            connect_timeout=5, read_timeout=8, retries={"total_max_attempts": 1})), action, request)
    else:
        raise ValueError("Unsupported AWS recovery operation")
    print(json.dumps(reply, sort_keys=True))


if __name__ == "__main__":
    main()
