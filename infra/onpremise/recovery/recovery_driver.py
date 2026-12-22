#!/usr/bin/env python3
"""Connect an approved recovery plan to the lease, archive, and A processor."""
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys

REGION = "ap-northeast-2"
SOURCE_BUCKET = "jammy-hybrid-files-2026"
MARKER_LIMIT = 2 * 1024 * 1024
PARQUET_LIMIT = 64 * 1024 * 1024
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
UTC_HOUR = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}")
SHA256 = re.compile(r"[a-f0-9]{64}")


def scope(request):
    plan = request["plan"]
    recovery_id = plan["recovery_id"]
    hour = plan["hour_utc"]
    first, last = plan["sequence_range"]
    if (not SAFE_ID.fullmatch(recovery_id) or not UTC_HOUR.fullmatch(hour)
            or type(first) is not int or type(last) is not int or not 0 < first <= last):
        raise ValueError("Invalid recovery scope")
    datetime.strptime(hour, "%Y-%m-%dT%H")
    result = plan["result"]
    archived_scope = result.get("raw_b_sequence_range")
    if archived_scope is not None and archived_scope != [first, last]:
        raise ValueError("The recovery result does not match the plan sequence range")
    return plan, first, last


def archive_listing(s3, prefix):
    objects = {}
    pager = s3.get_paginator("list_objects_v2")
    for page in pager.paginate(Bucket=SOURCE_BUCKET, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            if not key.startswith(prefix) or key in objects or len(objects) >= 5000:
                raise ValueError("Invalid or oversized archive index")
            objects[key] = item["ETag"]
    return objects


def get_archive_object(s3, key, etag, limit):
    obj = s3.get_object(Bucket=SOURCE_BUCKET, Key=key, IfMatch=etag)
    with obj["Body"] as stream:
        body = stream.read(limit + 1)
    if len(body) > limit:
        raise ValueError("An archive object exceeded its size limit")
    return body


def manifest_files(seal, prefix, first, last):
    closure = seal["closure"]
    if ((closure["first_seq"], closure["final_seq"]) != (first, last)
            or closure["stream"] != "raw-b" or closure["reason"] != "ingest_stopped"):
        raise ValueError("The B seal covers a different stream, range, or closure reason")
    files = {}
    for item in closure["verified_files"]:
        key = item["key"]
        filename = key.removeprefix(prefix)
        if (not key.startswith(prefix) or not re.fullmatch(r"ingest-b-\d+-\d+\.parquet", filename)
                or key in files or not SHA256.fullmatch(item["sha256"])
                or type(item["rows"]) is not int or item["rows"] <= 0):
            raise ValueError("The B seal contains an invalid file proof")
        files[key] = item
    if (not files or sorted(seal["files"]) != sorted(files)
            or seal["rows"] != closure["rows"] or seal["rows"] != sum(item["rows"] for item in files.values())):
        raise ValueError("The B seal manifest is incomplete")
    return files


def archived_b(s3, request, read_rows):
    plan, first, last = scope(request)
    result = plan["result"]
    hour = plan["hour_utc"]
    prefix = f"jammy-meter/jammy-b/raw/profile=solar/dt={hour[:10]}/hour={hour[11:]}/"
    marker = prefix + "_SEALED-ingest-b.json"
    listed = archive_listing(s3, prefix)
    if marker not in listed:
        if result.get("status") not in {"prepare_initial_archive", "prepare_supplement"}:
            raise ValueError("The previously verified B seal did not appear in the live listing")
        if archive_listing(s3, prefix) != listed:
            raise ValueError("The B archive changed while checking for its seal")
        return {"status": "verified_incomplete"}
    encoded = get_archive_object(s3, marker, listed[marker], MARKER_LIMIT)
    seal_hash = sha256(encoded).hexdigest()
    seal = json.loads(encoded)
    files = manifest_files(seal, prefix, first, last)
    closure = seal["closure"]
    expected_events_hash = result.get("event_ids_sha256") or result.get("sha256", {}).get("source_event_ids")
    expected_count = result.get("rows", result.get("source_events"))
    if (not expected_events_hash or expected_events_hash != closure["event_ids_sha256"]
            or seal["rows"] != expected_count or result.get("seal_sha256", seal_hash) != seal_hash):
        raise ValueError("The B seal differs from the approved raw-b identity or prior proof")
    seen = set()
    start = datetime.fromisoformat(hour + ":00:00+00:00")
    for key, item in files.items():
        blob = get_archive_object(s3, key, listed[key], PARQUET_LIMIT)
        if sha256(blob).hexdigest() != item["sha256"]:
            raise ValueError("A B Parquet file failed SHA-256 verification")
        rows = read_rows(blob)
        if len(rows) != item["rows"]:
            raise ValueError("The B Parquet row count does not match its seal")
        for row in rows:
            event_id = row["event_id"]
            when = row["event_time"].astimezone(timezone.utc)
            if (not event_id or event_id in seen or row["ingest_id"] != "ingest-b"
                    or when.replace(minute=0, second=0, microsecond=0) != start):
                raise ValueError("Duplicate event or incorrect B Parquet owner/hour")
            seen.add(event_id)
    actual_event_hash = sha256(("\n".join(sorted(seen)) + "\n").encode()).hexdigest()
    if actual_event_hash != expected_events_hash or archive_listing(s3, prefix) != listed:
        raise ValueError("The B Parquet event identity or listing changed")
    return {"status": "not_needed_b_sealed", "source_batches": last - first + 1,
            "seal_sha256": seal_hash, "rows": len(seen), "files": len(files), "production_writes": 0}


def open_a_db():
    import psycopg

    path = Path(os.environ["JAMMY_RECOVERY_A_DSN"])
    if path.stat().st_mode & 0o077:
        raise ValueError("The A database connection file must be owner-only")
    return psycopg.connect(path.read_text().strip(), connect_timeout=5,
                           options="-c statement_timeout=8000 -c lock_timeout=1000")


def lease_state(dynamo):
    reply = dynamo.get_item(Key={"lease_id": "db-primary"}, ConsistentRead=True)
    item = reply.get("Item")
    now = int(datetime.now(timezone.utc).timestamp())
    if not item or int(item["expires_at"]) <= now:
        raise ValueError("No fresh A lease record")
    return ("A" if item["holder"] == "jammy-a" else item["holder"], int(item["epoch"]))


def a_ready(dynamo, kube):
    before = lease_state(dynamo)
    deployment = json.loads(subprocess.run(
        [*kube, "-n", "jammy", "get", "deployment", "jammy-platform-ingest-a1", "-o", "json",
         "--request-timeout=6s"], check=True, timeout=8, capture_output=True, text=True,
    ).stdout)
    status = deployment["status"]
    ready = (status.get("observedGeneration") == deployment["metadata"]["generation"]
             and status.get("readyReplicas", 0) >= 1 and status.get("availableReplicas", 0) >= 1)
    with open_a_db() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        writable, database = conn.execute(
            "SELECT NOT pg_is_in_recovery() AND current_setting('default_transaction_read_only') = 'off', current_database()"
        ).fetchone()
    if lease_state(dynamo) != before:
        raise ValueError("The lease changed while reading A readiness")
    return {"holder": before[0], "lease_epoch": before[1], "ingest_ready": ready,
            "db_writable": writable and database == "jammy"}


def dedupe(request):
    from recovery_apply import selected_batches

    plan, _, _ = scope(request)
    allowed = {item["batch_id"]: item for item in selected_batches(plan["result"])}
    batches = request["batches"]
    ids = [item["batch_id"] for item in batches]
    if not ids or len(set(ids)) != len(ids) or any(allowed.get(item["batch_id"]) != item for item in batches):
        raise ValueError("Batch identity is outside the approved plan")
    with open_a_db() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute(
            "SELECT batch_id, processed_at FROM jammy.processed_batches "
            "WHERE consumer = %s AND batch_id = ANY(%s)",
            ("processor", ids),
        ).fetchall()
    return {"consumer": "processor", "processed_at": {key: stamp.isoformat() for key, stamp in rows}}


def kube_command(variable):
    command = json.loads(os.environ[variable])
    if not isinstance(command, list) or not command or not all(isinstance(v, str) and v for v in command):
        raise ValueError("Set the approved kubectl command")
    return command


def b1_read(kube, module, operation, request):
    source = Path(__file__).with_name(module).read_text()
    command = [*kube, "-n", "airflow-test", "exec", "-i", "airflow-b1-scheduler-0",
               "-c", "scheduler", "--", "python", "-c", source, *operation]
    result = subprocess.run(command, input=json.dumps(request), capture_output=True, text=True, check=True, timeout=150)
    return json.loads(result.stdout)


def read_b1_proof(request):
    from recovery_storage import private_file
    from recovery_write import approved_plan

    plan = approved_plan(request)
    markers = json.loads(private_file("JAMMY_RECOVERY_A_MARKERS"))
    checksum = sha256(json.dumps(markers, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if checksum != request["seal_sha256"]:
        raise ValueError("B1 readback must use the verified recovery marker hashes")
    evidence = {"plan": plan, "marker_hashes": markers,
                "source_inventory": private_file("JAMMY_RECOVERY_RAW_INVENTORY").decode()}
    return b1_read(kube_command("JAMMY_RECOVERY_KUBECTL_B"), "recovery_b1.py", [], evidence)


def main(argv):
    operation = argv[0]
    request = json.load(sys.stdin)
    if operation == "a_ready":
        import boto3

        kubectl = kube_command("JAMMY_RECOVERY_KUBECTL_A")
        table = boto3.resource("dynamodb", region_name=REGION).Table("jammy-lease")
        reply = a_ready(table, kubectl)
    elif operation == "b_archive" and "JAMMY_RECOVERY_KUBECTL_B" in os.environ:
        reply = b1_read(kube_command("JAMMY_RECOVERY_KUBECTL_B"), "recovery_driver.py", ["b_archive"], request)
    elif operation == "b_archive":
        from pyarrow.parquet import read_table
        try:
            from jammy_b1_settlement.archive_reader import aws_s3_client
        except ImportError:
            import boto3
            from botocore.config import Config
            client = boto3.client("s3", region_name=REGION, config=Config(connect_timeout=4, read_timeout=8))
        else:
            client = aws_s3_client()
        reply = archived_b(client, request, lambda blob: read_table(
            BytesIO(blob), columns=["event_id", "event_time", "ingest_id"]).to_pylist())
    elif operation == "verify_b1":
        reply = read_b1_proof(request)
    elif operation == "write_ready":
        reply = {"status": "blocked", "reason": "A seal publication and B1 write-flow wiring are not active"}
    elif operation == "dedupe_ok":
        reply = dedupe(request)
    elif operation == "storage":
        from recovery_storage import read_storage

        reply = read_storage(request, open_a_db)
    else:
        raise ValueError(f"{operation}: the approved production backend is not connected")
    print(json.dumps(reply, sort_keys=True))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as error:
        # Report a safe reason while avoiding JDBC/DSN, cloud URLs, or command dumps.
        reason = str(error) if type(error) is ValueError else type(error).__name__
        print(reason, file=sys.stderr)
        raise SystemExit(2) from None
