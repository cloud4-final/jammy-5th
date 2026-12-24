"""Read the recovery proof through the deployed B1 settlement input contract."""
from collections import Counter
import csv
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO, StringIO
import json
import re
import sys
from types import SimpleNamespace


SHA256 = re.compile(r"[a-f0-9]{64}")
SEAL_NAME = re.compile(r"_SEALED-[A-Za-z0-9_-]+\.json")
SUPPLEMENT_NAME = re.compile(r"_SUPPLEMENT-[A-Za-z0-9_-]+\.json")
METERING_PROFILES = frozenset(("solar", "ess", "datacenter"))


def metering_profile(row):
    profile = row.get("profile", "solar")
    if not isinstance(profile, str) or profile not in METERING_PROFILES:
        raise ValueError("Unknown recovery metering profile")
    return profile


def timestamp(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Recovery evidence contains a timezone-free timestamp")
    return stamp.astimezone(timezone.utc)


def source_events(plan, inventory):
    result = plan["result"]
    if sha256(inventory.encode()).hexdigest() != result["sha256"]["raw_b_inventory"]:
        raise ValueError("B1 source inventory differs from the approved plan")
    start = timestamp(plan["hour_utc"] + ":00:00Z")
    observed = {}
    for row in csv.DictReader(StringIO(inventory, newline="")):
        key, body, stamp = row["event_id"], row["payload_sha256"], timestamp(row["event_time_utc"])
        if not key or key in observed or not SHA256.fullmatch(body) or stamp.replace(
                minute=0, second=0, microsecond=0) != start:
            raise ValueError("Invalid or repeated source event")
        observed[key] = (metering_profile(row), stamp, body)
    if not observed or len(observed) != result["source_events"]:
        raise ValueError("B1 proof must cover the entire approved source")
    solar = {key: (stamp, body) for key, (profile, stamp, body) in observed.items() if profile == "solar"}
    if not solar:
        raise ValueError("B1 settlement proof has no solar events")
    return solar


def verify_b1(plan, inventory, marker_hashes, read, parse_settlement, parquet_rows):
    expected = source_events(plan, inventory)
    hour = plan["hour_utc"]
    partition = f"profile=solar/dt={hour[:10]}/hour={hour[11:]}/"
    raw_prefix = "jammy-a/raw/" + partition
    late_prefix = "jammy-a/raw-late/" + partition
    base, by_asset, entries = {}, {}, {}
    if not marker_hashes:
        raise ValueError("B1 proof is missing seal objects")

    for key, digest in marker_hashes.items():
        if not SHA256.fullmatch(digest):
            raise ValueError("Invalid B1 marker hash")
        if key.startswith(raw_prefix) and SEAL_NAME.fullmatch(key.removeprefix(raw_prefix)):
            base[key] = digest
            continue
        if not key.startswith(late_prefix) or not SUPPLEMENT_NAME.fullmatch(key.removeprefix(late_prefix)):
            raise ValueError("B1 marker must be in the approved A recovery hour")
        data = read(key, 2 * 1024 * 1024)
        if sha256(data).hexdigest() != digest:
            raise ValueError("B1 supplement hash mismatch")
        document = json.loads(data)
        asset = document["asset_id"]
        if not asset or asset in by_asset:
            raise ValueError("Multiple B1 supplements for the same asset")
        by_asset[asset] = (key, digest)
        entries[key] = document

    if not base:
        raise ValueError("B1 proof requires an initial seal")
    existing = plan["result"]["sha256"].get("a_seal")
    if existing is not None and existing not in base.values():
        raise ValueError("The original A seal is missing from the B1 evidence")
    needs_solar_supplement = plan["result"].get("missing_solar_event_ids", True)
    if existing is not None and needs_solar_supplement and not by_asset:
        raise ValueError("A correction requires a B1 supplement")

    cache = {}
    read_total = 0

    def archive_read(key, limit):
        nonlocal read_total
        if key not in cache:
            blob = read(key, limit)
            read_total += len(blob)
            if read_total > 256 * 1024 * 1024:
                raise ValueError("B1 readback exceeds the recovery evidence limit")
            cache[key] = blob
        if len(cache[key]) > limit:
            raise ValueError("B1 archive object exceeds the requested limit")
        return cache[key]

    object_keys = set()
    for key, digest in base.items():
        payload = archive_read(key, 2 * 1024 * 1024)
        if sha256(payload).hexdigest() != digest:
            raise ValueError("B1 base seal hash mismatch")
        for file in json.loads(payload)["files"]:
            if not file.startswith(raw_prefix) or "/" in file.removeprefix(raw_prefix) or not file.endswith(".parquet"):
                raise ValueError("A seal lists a file outside its raw partition")
            object_keys.add(file)
    for document in entries.values():
        for record in document["files"]:
            file = record["key"]
            if not file.startswith(late_prefix) or "/" in file.removeprefix(late_prefix) or not file.endswith(".parquet"):
                raise ValueError("A supplement lists a file outside its raw-late partition")
            object_keys.add(file)

    matched, counts, match_files, match_times = set(), Counter(), {}, {}
    for key in sorted(object_keys):
        for row in parquet_rows(archive_read(key, 64 * 1024 * 1024)):
            event = row["event_id"]
            if event not in expected:
                continue
            value = (timestamp(row["event_time"]), sha256(row["payload"]).hexdigest())
            if event in matched or expected[event] != value:
                raise ValueError("Duplicate event or different body in B1 proof")
            asset = row["routing_key"]
            matched.add(event)
            counts[asset] += 1
            match_times.setdefault(asset, set()).add(value[0])
            match_files.setdefault(asset, set()).add(key)
    if matched != expected.keys() or not by_asset.keys() <= counts.keys():
        raise ValueError("B1 did not read all approved source events and supplements")

    for asset, count in counts.items():
        request = SimpleNamespace(asset_id=asset, seal_keys=sorted(base), supplement=by_asset.get(asset))
        readings, actual_base, files = parse_settlement(request, archive_read)
        reading_times = {timestamp(instant) for instant, _ in readings}
        if (len(match_times[asset]) != count or not match_times[asset] <= reading_times
                or actual_base != base or not match_files[asset] <= files.keys()):
            raise ValueError("B1 settlement did not accept all recovery files for an asset")

    proof_hash = sha256(json.dumps(marker_hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"status": "b1_recovery_verified", "seal_sha256": proof_hash, "events": len(matched), "duplicates": 0,
            "marker_sha256": marker_hashes, "rows_by_asset": dict(counts), "files": len(object_keys),
            "production_writes": 0}


def main():
    from pyarrow.parquet import ParquetFile
    from jammy_b1_settlement.inputs import garage_reader, sealed_metering

    def parquet_rows(blob):
        with ParquetFile(BytesIO(blob)) as file:
            for batch in file.iter_batches(columns=["event_id", "event_time", "payload", "routing_key"]):
                yield from batch.to_pylist()

    request = json.load(sys.stdin)
    reply = verify_b1(request["plan"], request["source_inventory"], request["marker_hashes"],
                      garage_reader(), sealed_metering, parquet_rows)
    print(json.dumps(reply, sort_keys=True))


if __name__ == "__main__":
    main()
