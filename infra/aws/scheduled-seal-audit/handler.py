"""Verify independently recorded manifests and Parquet hashes of a closed B hour."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


PROFILES = ("solar", "ess", "datacenter")
MAX_FILES = 200
MAX_OBJECT_BYTES = 32 * 1024 * 1024
HASH = re.compile(r"[0-9a-f]{64}")
PARQUET = re.compile(r"ingest-b-[0-9]+-[0-9]+\.parquet")


def read(s3, bucket, key, maximum):
    value = s3.get_object(Bucket=bucket, Key=key)
    with closing(value["Body"]) as stream:
        if not 0 < value["ContentLength"] <= maximum:
            raise ValueError("archive object outside its bound")
        data = stream.read(maximum + 1)
    if len(data) != value["ContentLength"]:
        raise ValueError("archive object length mismatch")
    return data


def records(s3, bucket, hour, failback):
    """Check the closure, pin each file to its seal evidence, and bound the work."""
    jobs = []
    for profile in PROFILES:
        prefix = f"jammy-meter/jammy-b/raw/profile={profile}/dt={hour:%Y-%m-%d}/hour={hour:%H}/"
        seal = json.loads(read(s3, bucket, prefix + "_SEALED-ingest-b.json", 256 * 1024))
        closure = seal["closure"]
        if closure["reason"] != "ingest_stopped" or closure["failback_id"] != failback or closure["stream"] != "raw-b":
            raise ValueError("unexpected archive closure")
        files = seal["files"]
        verified = closure["verified_files"]
        if not 0 < len(files) <= MAX_FILES or len(set(files)) != len(files):
            raise ValueError("invalid sealed file list")
        if set(files) != {item["key"] for item in verified} or len(verified) != len(files):
            raise ValueError("sealed list and verified list differ")
        total = 0
        for item in verified:
            key, rows, checksum = item["key"], item["rows"], item["sha256"]
            if (not key.startswith(prefix) or not PARQUET.fullmatch(key[len(prefix):])
                    or type(rows) is not int or rows < 1 or not HASH.fullmatch(checksum)):
                raise ValueError("invalid verified file")
            total += rows
            jobs.append((profile, key, checksum, rows))
        if total != seal["rows"] or total != closure["rows"]:
            raise ValueError("seal row count mismatch")
    if len(jobs) > MAX_FILES:
        raise ValueError("batch file budget exceeded")
    return jobs


def verify_file(s3, bucket, job):
    profile, key, checksum, rows = job
    manifest = json.loads(read(s3, bucket, key.removesuffix(".parquet") + ".manifest.json", 64 * 1024))
    if manifest.get("stream") != "raw-b" or manifest.get("sha256") != checksum or manifest.get("rows") != rows:
        raise ValueError("manifest differs from its seal")
    data = read(s3, bucket, key, MAX_OBJECT_BYTES)
    if not data.startswith(b"PAR1") or not data.endswith(b"PAR1") or sha256(data).hexdigest() != checksum:
        raise ValueError("Parquet bytes differ from their seal")
    return {"profile": profile, "key": key, "sha256": checksum, "rows": rows, "bytes": len(data)}


def put_once(s3, bucket, key, message):
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(message, sort_keys=True).encode(),
                      ContentType="application/json", IfNoneMatch="*")
    except ClientError as error:
        if error.response["Error"]["Code"] in {"PreconditionFailed", "ConditionalRequestConflict", "412", "409"}:
            return False
        raise
    return True


def lambda_handler(event, _context):
    run = os.environ["RUN_ID"]
    if event != {"run_id": run}:
        raise ValueError("unexpected scheduled run")
    hour = datetime.fromisoformat(os.environ["AUDIT_HOUR"]).astimezone(timezone.utc)
    if hour.minute or hour.second or hour.microsecond:
        raise ValueError("an hour-aligned archive is required")
    bucket = os.environ["AUDIT_BUCKET"]
    prefix = f"jammy-audit/b-seal/{run}/"
    s3 = boto3.client("s3", config=Config(connect_timeout=3, read_timeout=8, retries={"max_attempts": 1}))
    started_at = datetime.now(timezone.utc).isoformat()
    clock = time.monotonic()
    if not put_once(s3, bucket, prefix + "claim.json", {"run_id": run, "started_at": started_at}):
        return {"run_id": run, "state": "duplicate", "result_key": prefix + "result.json"}
    outcome = {"run_id": run, "started_at": started_at, "audit_hour": hour.isoformat()}
    try:
        jobs = records(s3, bucket, hour, os.environ["FAILBACK_ID"])
        with ThreadPoolExecutor(max_workers=5) as workers:
            files = list(workers.map(lambda job: verify_file(s3, bucket, job), jobs))
        outcome.update(state="completed", files=len(files), rows=sum(f["rows"] for f in files),
                       bytes=sum(f["bytes"] for f in files), verified=files)
    except (ClientError, OSError, KeyError, TypeError, ValueError) as error:
        outcome.update(state="failed", error=type(error).__name__)
    outcome.update(finished_at=datetime.now(timezone.utc).isoformat(),
                   seconds=round(time.monotonic() - clock, 3))
    if not put_once(s3, bucket, prefix + "result.json", outcome):
        raise ValueError("this run already has a stored result")
    print(json.dumps({k: v for k, v in outcome.items() if k != "verified"}))
    return {"run_id": run, "state": outcome["state"], "result_key": prefix + "result.json"}
