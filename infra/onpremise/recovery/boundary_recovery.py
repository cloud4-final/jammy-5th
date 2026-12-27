"""Plan repairs for A-only receipts captured before A rejoins B."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
import os
import re
import stat


PROFILES = {"solar", "ess", "datacenter"}
HASH = re.compile(r"[a-f0-9]{64}")
BATCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}")
WINDOW_LIMIT = timedelta(minutes=15)
RECEIPT_LIFETIME = timedelta(hours=22)
ARCHIVE_PROOF = "a-boundary-verified-input.json"
ARCHIVE_PROOF_LIMIT = 8 << 20


def read_archive_proof(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > ARCHIVE_PROOF_LIMIT):
            raise ValueError("The archive proof must be a bounded private file")
        content = stream.read(ARCHIVE_PROOF_LIMIT + 1)
    if len(content) > ARCHIVE_PROOF_LIMIT:
        raise ValueError("The archive proof exceeded its size limit")
    return content


def archive_proof_fingerprint(directory):
    try:
        return sha256(read_archive_proof(directory / ARCHIVE_PROOF)).hexdigest()
    except (OSError, ValueError):
        return None


def captured_digest(record):
    count = record.get("source_event_count")
    digest = record.get("source_events_sha256")
    if count is None and digest is None:
        return None
    if type(count) is not int or not 1 <= count <= 1000 or not isinstance(digest, str) or not HASH.fullmatch(digest):
        raise ValueError("Invalid independent source evidence")
    return count, digest


def archive_digest(rows):
    entries = []
    for row in rows:
        identifier = row["event_id"].encode()
        entries.append(str(len(identifier)).encode() + b":" + identifier + row["payload_sha256"].encode() + b"\n")
    return sha256(b"".join(sorted(entries))).hexdigest()


def timestamp(value):
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Boundary evidence must include an explicit timezone")
    return instant.astimezone(timezone.utc)


def captured_batches(event, now):
    capture = event["a_boundary_capture"]
    if (event.get("event") != "a_failback_complete" or event.get("a_ready") is not True
            or capture["b_lease_epoch"] != event["b_lease_epoch"]
            or event["a_lease_epoch"] != event["b_lease_epoch"] + 1):
        raise ValueError("The old A capture does not match the current recovery epoch")
    lower = timestamp(capture["last_b_replay_at_utc"])
    observed = timestamp(capture["captured_at_utc"])
    returned = timestamp(event["completed_at_utc"])
    if not lower <= observed <= returned <= now < lower + RECEIPT_LIFETIME:
        raise ValueError("The old A capture has expired or is inconsistent")
    receipts = capture["a_receipts"]
    if not isinstance(receipts, list) or len(receipts) > 128:
        raise ValueError("The old A capture is not a bounded receipt list")
    batch_ids = set()
    for record in receipts:
        captured_digest(record)
        batch = record["batch_id"]
        if (not BATCH.fullmatch(batch) or batch in batch_ids
                or not lower <= timestamp(record["processed_at_utc"]) <= min(lower + WINDOW_LIMIT, observed)):
            raise ValueError("The old A capture contains an invalid batch or processing timestamp")
        batch_ids.add(batch)
    return batch_ids


def plan(event, evidence, archived_events, b_batches, a_batches, now):
    """Select complete missing batches using the captured commit interval."""
    if (not event.get("a_ready") or event.get("event") != "a_failback_complete"
            or event.get("a_lease_epoch") != event.get("b_lease_epoch", 0) + 1):
        raise ValueError("A return and both successive lease epochs must be verified")
    if any(event.get(key) != evidence.get(key) for key in ("recovery_id", "b_lease_epoch", "a_lease_epoch")):
        raise ValueError("The boundary capture belongs to a different recovery")
    lower = timestamp(evidence["last_b_replay_at_utc"])
    upper = timestamp(evidence["last_old_a_commit_at_utc"])
    returned = timestamp(event["completed_at_utc"])
    if not (lower <= upper <= returned <= now < lower + RECEIPT_LIFETIME) or upper - lower > WINDOW_LIMIT:
        raise ValueError("The captured commit interval is outside its validated bounds")
    receipts = evidence["a_only_receipts"]
    if len(receipts) > 128:
        raise ValueError("The boundary capture contains too many batches")
    capture = event.get("a_boundary_capture")
    captured = {}
    if capture:
        captured_batches(event, now)
        captured = {receipt["batch_id"]: receipt for receipt in capture["a_receipts"]}
    expected = {}
    independent = {}
    for receipt in receipts:
        batch = receipt["batch_id"]
        if (not BATCH.fullmatch(batch) or batch in expected
                or not lower <= timestamp(receipt["processed_at_utc"]) <= upper
                or type(receipt["events"]) is not int or not 1 <= receipt["events"] <= 1000):
            raise ValueError("Invalid old A processor receipt")
        expected[batch] = receipt["events"]
        if capture and (batch not in captured or timestamp(captured[batch]["processed_at_utc"]) != timestamp(receipt["processed_at_utc"])):
            raise ValueError("Archive evidence is outside the pre-rejoin capture")
        committed = captured_digest(captured[batch]) if capture else None
        if committed is not None:
            if committed[0] != receipt["events"]:
                raise ValueError("Archive evidence disagrees with the committed event count")
            independent[batch] = committed[1]
    if set(b_batches) - set(expected) or set(a_batches) - set(expected):
        raise ValueError("Readback returned batches outside the boundary capture")
    missing = set(expected) - set(a_batches)
    if missing.intersection(b_batches):
        raise ValueError("A missing batch is in B's write history and requires investigation")

    events = {batch: {} for batch in expected}
    for row in archived_events:
        batch = row["batch_id"]
        identifier = row["event_id"]
        if (batch not in expected or not re.fullmatch(re.escape(batch) + r"-\d{5}", identifier)
                or row["profile"] not in PROFILES or not BATCH.fullmatch(row["routing_key"])
                or not HASH.fullmatch(row["payload_sha256"]) or type(row["value"]) not in (float, int)
                or not isfinite(row["value"])):
            raise ValueError("Invalid verified A archive row")
        timestamp(row["event_time"])
        copies = row["sources"]
        if len(set(copies)) < 2 or any(not key.endswith(".parquet") for key in copies):
            raise ValueError("Two independently verified A archive copies are required")
        if identifier in events[batch]:
            raise ValueError("Duplicate or conflicting A archive event")
        events[batch][identifier] = row
    if any(len(events[batch]) != count for batch, count in expected.items()):
        raise ValueError("The archive rows do not cover the old A receipt exactly")
    if any(archive_digest(events[batch].values()) != digest for batch, digest in independent.items()):
        raise ValueError("The archive content differs from the committed source digest")
    selected = [events[batch][key] for batch in sorted(missing) for key in sorted(events[batch])]
    result = {"recovery_id": event["recovery_id"], "a_lease_epoch": event["a_lease_epoch"],
              "status": "boundary_repair_candidates" if selected else "boundary_no_change",
              "pending_batches": sorted(missing), "events": selected, "production_writes": 0,
              "source_evidence_verified": sorted(independent)}
    content = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {**result, "plan_sha256": sha256(content.encode()).hexdigest()}


def qualify(event, present, path, now):
    """Surface the exact repair plan if a bounded, operator-owned archive proof is available."""
    captured = captured_batches(event, now)
    if set(present) - captured:
        raise ValueError("Unexpected A batch in boundary readback")
    missing = captured - set(present)
    result = {"recovery_id": event["recovery_id"], "a_lease_epoch": event["a_lease_epoch"],
              "status": "boundary_archives_required" if missing else "boundary_no_change",
              "checked_batches": len(captured), "pending_batches": sorted(missing), "production_writes": 0}
    if not missing:
        return result
    try:
        proof = json.loads(read_archive_proof(path))
    except FileNotFoundError:
        return result
    except OSError as error:
        raise ValueError("The archive proof could not be read safely") from error
    if set(proof) != {"boundary", "archived_events", "b_batches_checked", "b_batches_present"}:
        raise ValueError("Unexpected archive proof keys")
    seen, in_b = proof["b_batches_checked"], proof["b_batches_present"]
    if (not isinstance(seen, list) or not isinstance(in_b, list)
            or len(seen) > 128 or len(in_b) > 128
            or set(seen) != missing or set(in_b) - missing):
        raise ValueError("The B DB proof does not cover the current missing A batches")
    boundary = proof["boundary"]
    receipts = boundary["a_only_receipts"]
    if (len(receipts) != len(missing) or {row["batch_id"] for row in receipts} != missing
            or timestamp(boundary["last_b_replay_at_utc"])
            != timestamp(event["a_boundary_capture"]["last_b_replay_at_utc"])):
        raise ValueError("The archive proof does not match the captured gap")
    proposed = plan(event, boundary, proof["archived_events"], set(in_b), set(), now)
    if proposed["pending_batches"] != sorted(missing) or set(proposed["source_evidence_verified"]) != missing:
        result["status"] = "boundary_source_digest_required"
        return result
    result.update(status="boundary_write_approval_required", plan_sha256=proposed["plan_sha256"],
                  plan_events=len(proposed["events"]))
    return result
