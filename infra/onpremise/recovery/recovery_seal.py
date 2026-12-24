"""Publish only recovery markers whose archived inputs already pass B1 verification."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
import time
from pathlib import Path
import sys

from recovery_b1 import SEAL_NAME, source_events, timestamp, verify_b1


BUCKET = "jammy-meter"
MARKER_LIMIT = 2 * 1024 * 1024
PARQUET_LIMIT = 64 * 1024 * 1024


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def marker_digest(markers):
    return sha256(json.dumps(markers, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def paths(hour):
    tail = f"profile=solar/dt={hour[:10]}/hour={hour[11:]}/"
    return "jammy-a/raw/" + tail, "jammy-a/raw-late/" + tail


def list_hour(client, folder):
    output = {}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=folder):
        for item in page.get("Contents", []):
            key = item["Key"]
            if not key.startswith(folder) or key in output or len(output) >= 1800:
                raise ValueError("Unsafe or oversized A Garage index")
            output[key] = item["ETag"]
    return output


def read_object(client, listing, key, limit):
    answer = client.get_object(Bucket=BUCKET, Key=key, IfMatch=listing[key])
    with answer["Body"] as stream:
        body = stream.read(limit + 1)
    if len(body) > limit:
        raise ValueError("An A Garage object exceeds the recovery read limit")
    return body


def scan_partition(listing, folder, read, rows, expected, *, exact):
    matches = {}
    by_file = {}
    for key in sorted(listing):
        if not key.startswith(folder) or not key.endswith(".parquet"):
            continue
        if "/" in key.removeprefix(folder):
            raise ValueError("Unexpected nested A Parquet")
        manifest_key = key.removesuffix(".parquet") + ".manifest.json"
        manifest_blob = read(manifest_key, MARKER_LIMIT)
        manifest = json.loads(manifest_blob)
        blob = read(key, PARQUET_LIMIT)
        checksum = sha256(blob).hexdigest()
        if manifest["sha256"] != checksum:
            raise ValueError("A Parquet bytes differ from the manifest")
        assets = set()
        total = 0
        hits = 0
        for row in rows(blob):
            total += 1
            event_id = row["event_id"]
            if event_id not in expected:
                continue
            fact = timestamp(row["event_time"]), sha256(row["payload"]).hexdigest()
            if not row["routing_key"] or fact != expected[event_id] or event_id in matches:
                raise ValueError("A Garage event conflicts with the approved source")
            matches[event_id] = row["routing_key"]
            assets.add(row["routing_key"])
            hits += 1
        if manifest["rows"] != total or not total:
            raise ValueError("A Parquet row count differs from the manifest")
        if hits != total and (hits or exact):
            raise ValueError("A recovery file contains unapproved rows")
        if hits:
            by_file[key] = ({"key": key, "sha256": checksum,
                             "manifest_sha256": sha256(manifest_blob).hexdigest()}, assets, total)
    if matches.keys() != expected.keys():
        raise ValueError("A Garage is missing approved recovery events")
    return by_file


def marker_plan(plan, inventory, listing, read, rows, now):
    raw, late = paths(plan["hour_utc"])
    end = timestamp(plan["hour_utc"] + ":00:00Z") + timedelta(hours=1)
    if now < end:
        raise ValueError("A recovery partition must be closed by the clock")
    result = plan["result"]
    action = result["status"]
    existing = result["sha256"]["a_seal"]
    # The same plan always produces the same marker bytes after a restart.
    stamp = max(end, timestamp(result["evidence"]["a_garage_observed_at"])).isoformat()
    identity = sha256(encoded(plan)).hexdigest()[:20]
    candidate = raw + "_SEALED-recovery-" + identity + ".json"
    base = {key: sha256(read(key, MARKER_LIMIT)).hexdigest() for key in listing
            if key.startswith(raw) and key != candidate and SEAL_NAME.fullmatch(key.removeprefix(raw))}
    expected = source_events(plan, inventory)
    approved_missing = set(result["missing_event_ids"])
    missing = approved_missing & expected.keys()
    if result.get("source_profiles") is None and missing != approved_missing:
        raise ValueError("The solar recovery input differs from the approved source")
    if result.get("source_profiles") is not None and missing != set(result["missing_solar_event_ids"]):
        raise ValueError("The solar recovery subset differs from the approved plan")
    if action == "prepare_supplement" and not missing and base == result.get("a_seal_keys") and existing in base.values():
        return base, {}
    if not missing:
        raise ValueError("A correction requires exact missing event IDs")
    if action == "prepare_initial_archive":
        if existing is not None or missing != expected.keys() or any(key.startswith(late) for key in listing):
            raise ValueError("The initial A recovery hour has unexpected prior archive objects")
        files = scan_partition(listing, raw, read, rows, expected, exact=True)
        if base:
            # The archiver may have created the first seal after the replay finished.
            return base, {}
        return {}, {candidate: encoded({"files": sorted(files), "rows": len(expected),
                                        "sealed_at": stamp, "watermark": end.isoformat(),
                                        "recovery_id": plan["recovery_id"]})}
    original = result.get("a_seal_keys")
    if (action != "prepare_supplement" or not existing or existing not in base.values()
            or (base != original if original is not None else len(base) != 1)):
        raise ValueError("The approved existing A seal is missing, changed, or ambiguous")
    files = scan_partition(listing, late, read, rows, {key: expected[key] for key in missing}, exact=False)
    by_asset = {}
    for manifest, assets, _ in files.values():
        for asset in assets:
            by_asset.setdefault(asset, []).append(manifest)
    updates = {}
    for asset, entries in by_asset.items():
        token = sha256(asset.encode()).hexdigest()[:14]
        key = late + f"_SUPPLEMENT-recovery-{identity}-{token}.json"
        updates[key] = encoded({"version": 1, "hour": plan["hour_utc"] + ":00:00Z", "asset_id": asset,
                                "base_seals": base, "files": sorted(entries, key=lambda file: file["key"])})
    return base, updates


def finalize(client, plan, inventory, parse_settlement, rows, *, publish_until=None, now=None):
    from botocore.exceptions import ClientError

    raw, late = paths(plan["hour_utc"])

    def snapshot():
        return {**list_hour(client, raw), **list_hour(client, late)}

    before = snapshot()

    def read(key, limit):
        return read_object(client, before, key, limit)

    base, updates = marker_plan(plan, inventory, before, read, rows, now or datetime.now(timezone.utc))
    markers = {**base, **{key: sha256(value).hexdigest() for key, value in updates.items()}}
    match = {}
    for key, value in updates.items():
        if key in before:
            if read(key, MARKER_LIMIT) != value:
                raise ValueError("An existing A recovery marker has different contents")
            match[key] = value

    def check_input(key, limit):
        return updates[key] if key in updates else read(key, limit)

    # Check with the same archive contract used by B1 before creating any marker.
    verify_b1(plan, inventory, markers, check_input, parse_settlement, rows)
    if snapshot() != before:
        raise ValueError("A Garage changed during verification")
    if publish_until is not None:
        for key, value in updates.items():
            if key in match:
                continue
            if int(time.time()) >= publish_until:
                raise ValueError("Fresh A lease confirmation expired before marker publication")
            try:
                client.put_object(Bucket=BUCKET, Key=key, Body=value, ContentType="application/json",
                                  IfNoneMatch="*")
            except ClientError as error:
                if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                    raise
        after = snapshot()
        if after.keys() != (before.keys() | updates.keys()) or any(after[k] != v for k, v in before.items()):
            raise ValueError("A Garage changed while publishing a recovery marker")
        for key, value in updates.items():
            if read_object(client, after, key, MARKER_LIMIT) != value:
                raise ValueError("Published A recovery marker failed readback")
        match = updates
    return {"status": "verified" if match == updates else "missing",
            "old_seal_sha256": plan["result"]["sha256"]["a_seal"],
            "seal_sha256": marker_digest(markers), "marker_sha256": markers}


def parquet_rows(blob):
    from pyarrow.parquet import ParquetFile

    with ParquetFile(BytesIO(blob)) as table:
        for page in table.iter_batches(columns=["event_id", "event_time", "payload", "routing_key"]):
            yield from page.to_pylist()


def main():
    import boto3
    from botocore.config import Config
    from jammy_b1_settlement.inputs import sealed_metering

    request = json.loads(Path("/run/recovery/request.json").read_text())
    storage = boto3.client("s3", endpoint_url="https://10.11.11.5", region_name="garage",
                           verify=os.environ["AWS_CA_BUNDLE"],
                           config=Config(s3={"addressing_style": "path"}, connect_timeout=5, read_timeout=8,
                                         retries={"total_max_attempts": 1}))
    if sys.argv[1] == "archive":
        from recovery_storage import archive_events
        from recovery_write import approved_plan

        plan = approved_plan(request)
        ids = set(request["event_ids"])
        if not ids or not ids <= set(plan["result"]["missing_event_ids"]):
            raise ValueError("A storage comparison is outside the approved missing event set")
        hour = timestamp(plan["hour_utc"] + ":00:00Z")
        result = {"events": [{"event_id": row["event_id"], "profile": row["profile"],
                              "event_time": timestamp(row["event_time"]).isoformat(),
                              "payload_sha256": sha256(row["payload"]).hexdigest()}
                             for row in archive_events(storage, hour, ids, request.get("profiles", ("solar",)))]}
        print(json.dumps(result, sort_keys=True))
        return
    deadline = request["publish_until"] if sys.argv[1] == "publish" else None
    if sys.argv[1] == "publish" and type(deadline) is not int:
        raise ValueError("A marker publication requires a bounded A lease confirmation")
    print(json.dumps(finalize(storage, request["plan"], request["source_inventory"], sealed_metering,
                              parquet_rows, publish_until=deadline), sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(str(error) if type(error) is ValueError else type(error).__name__, file=sys.stderr)
        raise SystemExit(2) from None
