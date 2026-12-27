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
METERING_PROFILES = frozenset(("solar", "ess", "datacenter"))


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


def archived_profile(s3, profile, hour, first, last, result, read_rows):
    prefix = f"jammy-meter/jammy-b/raw/profile={profile}/dt={hour[:10]}/hour={hour[11:]}/"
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
                    or row.get("profile", "solar") != profile
                    or when.replace(minute=0, second=0, microsecond=0) != start):
                raise ValueError("Duplicate event or incorrect B Parquet owner/hour")
            seen.add(event_id)
    actual_event_hash = sha256(("\n".join(sorted(seen)) + "\n").encode()).hexdigest()
    if actual_event_hash != expected_events_hash or archive_listing(s3, prefix) != listed:
        raise ValueError("The B Parquet event identity or listing changed")
    return {"status": "not_needed_b_sealed", "source_batches": last - first + 1,
            "seal_sha256": seal_hash, "rows": len(seen), "files": len(files), "production_writes": 0}

def archived_b(s3, request, read_rows):
    plan, first, last = scope(request)
    result = plan["result"]
    hour = plan["hour_utc"]
    profiles = result.get("source_profiles")
    if profiles is None:
        return archived_profile(s3, "solar", hour, first, last, result, read_rows)
    if (not isinstance(profiles, dict) or not profiles.keys() <= METERING_PROFILES or "solar" not in profiles
            or len(profiles) < 2 or any(not isinstance(proof, dict) or type(proof.get("rows")) is not int
                                       or proof["rows"] <= 0 or not SHA256.fullmatch(proof.get("event_ids_sha256", ""))
                                       for proof in profiles.values())
            or sum(proof["rows"] for proof in profiles.values()) != result["source_events"]):
        raise ValueError("Invalid profile evidence in the approved B archive plan")
    proofs = {}
    for profile, expected in sorted(profiles.items()):
        begin, end = expected.get("sequence_range", [first, last])
        if type(begin) is not int or type(end) is not int or not first <= begin <= end <= last:
            raise ValueError("B profile range is outside the approved stream window")
        fields = {"status": result["status"], **expected}
        proof = archived_profile(s3, profile, hour, begin, end, fields, read_rows)
        if proof["status"] != "not_needed_b_sealed":
            return {"status": "verified_incomplete"}
        proofs[profile] = proof
    return {"status": "not_needed_b_sealed", "source_batches": last - first + 1,
            "seal_sha256": proofs["solar"]["seal_sha256"], "profile_proofs": proofs,
            "rows": sum(proof["rows"] for proof in proofs.values()),
            "files": sum(proof["files"] for proof in proofs.values()), "production_writes": 0}



def open_a_db():
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    path = Path(os.environ["JAMMY_RECOVERY_A_DSN"])
    if path.stat().st_mode & 0o077:
        raise ValueError("The A database connection file must be owner-only")
    config = conninfo_to_dict(path.read_text().strip())
    for key in ("host", "hostaddr", "port", "dbname", "user", "service"):
        config.pop(key, None)
    port = int(os.environ.get("JAMMY_RECOVERY_A_TUNNEL_PORT", "15432"))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid A database tunnel port")
    return psycopg.connect(
        **dict(config, host="127.0.0.1", hostaddr="127.0.0.1", port=port,
               dbname="jammy", user="jammy_reader", connect_timeout=5,
               options="-c default_transaction_read_only=on -c statement_timeout=8000 -c lock_timeout=1000"),
    )


def check_a_db(conn):
    conn.execute("SET TRANSACTION READ ONLY")
    primary, database, allowed = conn.execute(
        "SELECT NOT pg_is_in_recovery(), current_database(), "
        "NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication) "
        "AND has_table_privilege('jammy.processed_batches', 'SELECT') "
        "AND has_table_privilege('jammy.summary_1m', 'SELECT') "
        "AND NOT has_table_privilege('jammy.processed_batches', 'INSERT, UPDATE, DELETE, TRUNCATE') "
        "AND NOT has_table_privilege('jammy.summary_1m', 'INSERT, UPDATE, DELETE, TRUNCATE') "
        "FROM pg_roles WHERE rolname = current_user"
    ).fetchone()
    if not allowed:
        raise ValueError("The A database account is not the dedicated recovery reader")
    return primary and database == "jammy"


def fresh_lease(item):
    if not item or int(item["expires_at"]) <= int(datetime.now(timezone.utc).timestamp()):
        raise ValueError("No fresh A lease record")
    return ("A" if item["holder"] == "jammy-a" else item["holder"], int(item["epoch"]))


def a_ready(lease, kube):
    before = fresh_lease(lease())
    deployment = json.loads(subprocess.run(
        [*kube, "-n", "jammy", "get", "deployment", "jammy-platform-ingest-a1", "-o", "json",
         "--request-timeout=6s"], check=True, timeout=8, capture_output=True, text=True,
    ).stdout)
    status = deployment["status"]
    ready = (status.get("observedGeneration") == deployment["metadata"]["generation"]
             and status.get("readyReplicas", 0) >= 1 and status.get("availableReplicas", 0) >= 1)
    with open_a_db() as conn:
        primary = check_a_db(conn)
    if fresh_lease(lease()) != before:
        raise ValueError("The lease changed while reading A readiness")
    return {"holder": before[0], "lease_epoch": before[1], "ingest_ready": ready,
            "db_writable": primary}


def dedupe(request):
    from recovery_apply import selected_batches

    plan, _, _ = scope(request)
    allowed = {item["batch_id"]: item for item in selected_batches(plan["result"])}
    batches = request["batches"]
    ids = [item["batch_id"] for item in batches]
    if not ids or len(set(ids)) != len(ids) or any(allowed.get(item["batch_id"]) != item for item in batches):
        raise ValueError("Batch identity is outside the approved plan")
    with open_a_db() as conn:
        if not check_a_db(conn):
            raise ValueError("A is not the selected primary database")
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
    markers = request["marker_sha256"]
    checksum = sha256(json.dumps(markers, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if checksum != request["seal_sha256"]:
        raise ValueError("B1 readback must use the verified recovery marker hashes")
    evidence = {"plan": plan, "marker_hashes": markers,
                "source_inventory": private_file("JAMMY_RECOVERY_RAW_INVENTORY").decode()}
    return b1_read(kube_command("JAMMY_RECOVERY_KUBECTL_B"), "recovery_b1.py", [], evidence)


REPLAY_SECRET = "jammy-replayer-selected-nats"
RUNTIME_NAMES = ("JAMMY_RECOVERY_KUBECTL_A", "JAMMY_RECOVERY_KUBECTL_B", "JAMMY_RECOVERY_A_DSN",
                 "JAMMY_RECOVERY_RAW_MANIFEST", "JAMMY_RECOVERY_RAW_INVENTORY", "JAMMY_RECOVERY_RENDERER",
                 "JAMMY_RECOVERY_HELM_ROOT", "JAMMY_RECOVERY_REPLAYER_IMAGE")


def renderer_settings():
    return {"renderer": os.environ["JAMMY_RECOVERY_RENDERER"], "helm_root": os.environ["JAMMY_RECOVERY_HELM_ROOT"],
            "image": os.environ["JAMMY_RECOVERY_REPLAYER_IMAGE"], "nats_secret": REPLAY_SECRET}


def mini_job(request, operation, site, *, dry=False):
    from recovery_jobs import resources, roles_from_replay, run_job

    kube = kube_command(f"JAMMY_RECOVERY_KUBECTL_{site.upper()}")
    signer = roles_from_replay(request, renderer_settings()) if site == "b" and operation != "receipts" else None
    return run_job(kube, resources(operation, site, request, signer), dry=dry)


def publish_a(request, operation, *, dry=False):
    from recovery_storage import private_file
    from recovery_write import approved_plan

    plan = approved_plan(request)
    source = private_file("JAMMY_RECOVERY_RAW_INVENTORY").decode()
    if sha256(source.encode()).hexdigest() != plan["result"]["sha256"]["raw_b_inventory"]:
        raise ValueError("A publication input differs from the approved B inventory")
    payload = {**request, "source_inventory": source}
    if operation == "publish":
        lease = aws_lease(request)
        if fresh_lease(lease) != ("A", request["a_lease_epoch"]):
            raise ValueError("A lease changed before the marker write")
        now = int(datetime.now(timezone.utc).timestamp())
        deadline = min(int(lease["expires_at"]), now + 50)
        if deadline <= now + 5:
            raise ValueError("A lease expires too soon for marker publication")
        payload["publish_until"] = deadline
    return mini_job(payload, operation, "a", dry=dry)


def aws_lease(request):
    profile = os.environ.get("JAMMY_RECOVERY_AWS_LEASE_PROFILE")
    if not profile:
        return mini_job(request, "lease", "b")
    import boto3

    table = boto3.Session(profile_name=profile, region_name=REGION).resource("dynamodb").Table("jammy-lease")
    return table.get_item(Key={"lease_id": "db-primary"}, ConsistentRead=True)["Item"]


def write_ready(request):
    missing = [name for name in RUNTIME_NAMES if not os.environ.get(name)]
    if missing:
        return {"status": "blocked", "missing_configuration": missing}
    from recovery_storage import private_file
    from recovery_write import approved_plan

    approved_plan(request)
    for variable in ("JAMMY_RECOVERY_RAW_MANIFEST", "JAMMY_RECOVERY_RAW_INVENTORY", "JAMMY_RECOVERY_A_DSN"):
        private_file(variable)
    for site, objects in (
        ("A", [("secret", "jammy-meter-s3"), ("configmap", "s3-main-ca")]),
        ("B", [("secret", REPLAY_SECRET), ("secret", "jammy-replayer-b-cert"), ("secret", "jammy-replay-signing")]),
    ):
        kube = kube_command(f"JAMMY_RECOVERY_KUBECTL_{site}")
        for resource, name in objects:
            result = subprocess.run([*kube, "-n", "jammy", "get", resource, name, "-o", "name", "--request-timeout=6s"],
                                    capture_output=True, timeout=8)
            if result.returncode:
                return {"status": "blocked", "missing_or_unreadable_ref": f"{site}:{resource}/{name}"}
    with open_a_db() as conn:
        if not check_a_db(conn):
            return {"status": "blocked", "reason": "A database is not the primary"}
    publish_a(request, "inspect", dry=True)
    mini_job(request, "lease", "b", dry=True)
    return {"status": "ready"}


def main(argv):
    operation = argv[0]
    request = json.load(sys.stdin)
    if operation == "a_ready":
        reply = a_ready(lambda: aws_lease(request), kube_command("JAMMY_RECOVERY_KUBECTL_A"))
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
            BytesIO(blob), columns=["event_id", "event_time", "ingest_id", "profile"]).to_pylist())
    elif operation == "verify_b1":
        reply = read_b1_proof(request)
    elif operation == "write_ready":
        reply = write_ready(request)
    elif operation in {"inspect_seal", "seal"}:
        reply = publish_a(request, "inspect" if operation == "inspect_seal" else "publish")
    elif operation in {"record_plan", "record_receipt"}:
        reply = mini_job(request, operation.removeprefix("record_"), "b")
    elif operation == "replay":
        from recovery_write import render_job, submit_job

        reply = submit_job(kube_command("JAMMY_RECOVERY_KUBECTL_B"), render_job(request, **renderer_settings()))
    elif operation == "dedupe_ok":
        reply = dedupe(request)
    elif operation == "storage":
        from recovery_storage import read_storage

        reply = read_storage(request, open_a_db, mini_job, check_a_db)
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
