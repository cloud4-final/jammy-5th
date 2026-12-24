"""Compare selected replay receipts with the same events in A storage."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path

from recovery_apply import Blocked, SHA256, selected_batches
from recovery_b1 import METERING_PROFILES, metering_profile
from recovery_write import approved_plan


GARAGE_BUCKET = "jammy-meter"
REPLAY_RECEIPTS = "replay-receipts-b2-1216-selected"


def private_file(variable):
    path = Path(os.environ[variable])
    if path.stat().st_mode & 0o077:
        raise Blocked(f"{variable} must point to an owner-only file")
    return path.read_bytes()


def utc(value):
    timestamp = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.utcoffset() is None:
        raise Blocked("Replay evidence contains a timezone-free event")
    return timestamp.astimezone(timezone.utc)


def selected_source(request, manifest_bytes):
    plan = approved_plan(request)
    selected = {row["seq"]: row for row in selected_batches(plan["result"])}
    if sha256(manifest_bytes).hexdigest() != plan["result"]["selected_replay"]["source_manifest_sha256"]:
        raise Blocked("The replay source manifest differs from the approved plan")
    wanted = {item["seq"]: item for item in request["batches"]}
    if len(wanted) != len(request["batches"]) or not wanted or any(selected.get(k) != v for k, v in wanted.items()):
        raise Blocked("The storage probe requests an unapproved batch")
    actual = {}
    all_ids = set()
    for line in manifest_bytes.splitlines():
        row = json.loads(line)
        seq = row["sequence"]
        if seq not in wanted:
            continue
        if seq in actual:
            raise Blocked("The source manifest contains a duplicated sequence")
        expected = wanted[seq]
        events = row["events"]
        if (row["batch_id"], row["sha256"], len(events)) != (expected["batch_id"], expected["sha256"], expected["events"]):
            raise Blocked("The source batch differs from the approved selection")
        event_map = {}
        for event in events:
            identifier = event["event_id"]
            value = event["payload_sha256"]
            if not identifier or identifier in all_ids or not SHA256.fullmatch(value):
                raise Blocked("The source event IDs or payload digests are invalid")
            all_ids.add(identifier)
            event_map[identifier] = (metering_profile(event), utc(event["event_time_utc"]), value)
        actual[seq] = event_map
    if actual.keys() != wanted.keys():
        raise Blocked("Approved batch evidence is missing from the source manifest")
    return wanted, actual


def valid_receipt(receipt, batch):
    if (receipt.get("seq"), receipt.get("batch_id"), receipt.get("events"), receipt.get("source_sha256")) != (
            batch["seq"], batch["batch_id"], batch["events"], batch["sha256"]):
        return False
    if receipt.get("duplicate") is True:
        return receipt.get("accepted") is None and receipt.get("rejected") is None
    return (receipt.get("duplicate") is False and receipt.get("accepted") == batch["events"]
            and receipt.get("rejected") == 0)


def evidence_summary(request, manifest_bytes, archive_rows, receipts, minute_rows):
    wanted, events_by_seq = selected_source(request, manifest_bytes)
    expected = {event_id: fact for rows in events_by_seq.values() for event_id, fact in rows.items()}
    exact = set()
    seen = Counter()
    conflicts = 0
    for row in archive_rows:
        key = row["event_id"]
        if key not in expected:
            continue
        seen[key] += 1
        body = row["payload_sha256"] if "payload_sha256" in row else sha256(row["payload"]).hexdigest()
        value = (metering_profile(row), utc(row["event_time"]), body)
        if value == expected[key]:
            exact.add(key)
        else:
            conflicts += 1
    duplicates = sum(max(0, seen_count - 1) for seen_count in seen.values())
    verified = {}
    for seq, batch in wanted.items():
        receipt = receipts.get(seq)
        event_ids = events_by_seq[seq].keys()
        if receipt is not None and not valid_receipt(receipt, batch):
            conflicts += 1
        elif receipt is not None and event_ids <= exact:
            verified[batch["batch_id"]] = batch["sha256"]
        elif receipt is None and event_ids & exact:
            # Rows appearing without the matching receipt are an uncertain write.
            conflicts += 1
    minutes = sorted((str(profile), str(key), utc(stamp).isoformat(), int(count), float(total).hex())
                     for profile, key, stamp, count, total in minute_rows)
    if not minutes:
        raise Blocked("A summary_1m baseline is required")
    checksum = sha256(json.dumps(minutes, separators=(",", ":")).encode()).hexdigest()
    return {"verified_batches": verified, "duplicates": duplicates, "conflicts": conflicts,
            "summary_sha256": checksum}


def archive_listing(s3, prefix):
    listed = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=GARAGE_BUCKET, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            if not key.startswith(prefix) or key in listed or len(listed) >= 1800:
                raise Blocked("The A Garage partition listing is invalid or too large")
            listed[key] = item["ETag"]
    return listed


def garage_object(s3, key, etag, maximum):
    result = s3.get_object(Bucket=GARAGE_BUCKET, Key=key, IfMatch=etag)
    with result["Body"] as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise Blocked("An A Garage object is larger than its verification limit")
    return data


def archive_events(s3, hour, identifiers, profiles=("solar",)):
    from pyarrow.parquet import read_table

    if not profiles or not set(profiles) <= METERING_PROFILES:
        raise Blocked("A Garage recovery profiles are invalid")
    for profile in profiles:
        yield from archive_profile_events(s3, hour, identifiers, profile, read_table)


def archive_profile_events(s3, hour, identifiers, profile, read_table):
    for base in ("raw", "raw-late"):
        prefix = f"jammy-a/{base}/profile={profile}/dt={hour:%Y-%m-%d}/hour={hour:%H}/"
        listed = archive_listing(s3, prefix)
        for key in sorted(f for f in listed if f.endswith(".parquet")):
            proof = key.removesuffix(".parquet") + ".manifest.json"
            if proof not in listed:
                raise Blocked("An A Garage file has no committed manifest")
            meta = json.loads(garage_object(s3, proof, listed[proof], 1024 * 1024))
            blob = garage_object(s3, key, listed[key], 64 * 1024 * 1024)
            if sha256(blob).hexdigest() != meta["sha256"]:
                raise Blocked("An A Garage Parquet SHA-256 does not match its manifest")
            table = read_table(BytesIO(blob), columns=["event_id", "event_time", "payload", "profile"])
            if table.num_rows != meta["rows"]:
                raise Blocked("An A Garage Parquet row count does not match its manifest")
            for row in table.to_pylist():
                if row["event_id"] in identifiers:
                    if row["profile"] != profile:
                        raise Blocked("An A Garage event is stored under the wrong profile")
                    yield row
        if archive_listing(s3, prefix) != listed:
            raise Blocked("The A Garage partition changed during verification")


async def read_receipts(source, sequences):
    import nats
    from nats.js.errors import KeyNotFoundError

    conn = await nats.connect(servers=[source], allow_reconnect=False, connect_timeout=4)
    try:
        bucket = await conn.jetstream(domain="jammy-b", timeout=4).key_value(REPLAY_RECEIPTS)

        async def read(seq):
            try:
                item = await bucket.get(str(seq))
            except KeyNotFoundError:
                return seq, None
            return seq, json.loads(item.value)

        output = {}
        ids = list(sequences)
        for start in range(0, len(ids), 20):
            output.update(await asyncio.gather(*(read(seq) for seq in ids[start:start + 20])))
        return output
    finally:
        await conn.close()


def read_storage(request, open_db, collect, validate_db):
    manifest = private_file("JAMMY_RECOVERY_RAW_MANIFEST")
    wanted, events_by_seq = selected_source(request, manifest)
    hour = utc(request["plan"]["hour_utc"] + ":00:00Z")
    identifiers = sorted({i for events in events_by_seq.values() for i in events})
    profiles = sorted({profile for events in events_by_seq.values() for profile, _, _ in events.values()})
    receipts = collect("receipts", "b", {**request, "sequences": list(wanted)})["receipts"]
    archive = collect("archive", "a", {**request, "event_ids": identifiers, "profiles": profiles})["events"]
    with open_db() as db:
        if not validate_db(db):
            raise Blocked("A is not the selected primary database")
        minute_rows = db.execute(
            "SELECT profile, routing_key, minute, count, sum FROM jammy.summary_1m "
            "WHERE profile = ANY(%s) AND minute >= %s AND minute < %s ORDER BY profile, routing_key, minute",
            (profiles, hour, hour + timedelta(hours=1)),
        ).fetchall()
    return evidence_summary(request, manifest, archive, {int(k): v for k, v in receipts.items()}, minute_rows)
