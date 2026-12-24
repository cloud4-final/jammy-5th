#!/usr/bin/env python3
"""Check saved raw-b and AWS archive evidence without publishing a seal."""

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re


def evaluate(evidence):
    stream = evidence["nats"]
    archive = evidence["aws_archive"]
    start, end = stream["first_hour_seq"], stream["last_hour_seq"]
    rows, digest = stream["distinct_events"], stream["sorted_id_sha256"]
    prefix = archive["prefix"]
    hour = re.fullmatch(
        r"jammy-meter/jammy-b/raw/profile=([a-z0-9_-]+)/dt=(\d{4}-\d{2}-\d{2})/hour=([01]\d|2[0-3])/",
        prefix,
    )
    if (evidence["observed_pipeline_mode"]["B"] != "jetstream" or stream["stream"] != "raw-b"
            or hour is None):
        raise ValueError("proof is outside the B JetStream archive scope")
    if any(type(n) is not int or n <= 0 for n in (start, end, rows)) or end < start:
        raise ValueError("invalid stream window or row count")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid event ID digest")

    positions = stream.get("sequence_positions")
    if positions is not None and (type(positions) is not int or not 0 < positions <= end - start + 1):
        raise ValueError("invalid observed profile sequence count")
    checks = {
        "adjacent_sequences_outside_hour": (stream["preceding_seq_in_window"] is False
                                            and stream["following_seq_in_window"] is False),
        "archive_read_and_listing_stable": archive["list_http"] == 200
                                           and archive["listing_unchanged_during_check"] is True,
        "manifest_for_every_parquet": type(archive["parquet_objects"]) is int
                                      and archive["parquet_objects"] > 0
                                      and archive["parquet_objects"] == archive["manifest_objects"]
                                      and bool(re.fullmatch(r"[0-9a-f]{64}", archive["object_hash_index_sha256"])),
        "sequences_match": (archive["first_seq"] == start and archive["last_seq"] == end
                            and archive["sequence_positions"] == (end - start + 1 if positions is None else positions)
                            and archive["contiguous_sequences"] is (positions is None or positions == end - start + 1)),
        "unique_event_ids_match": (archive["verified_parquet_rows"] == rows
                                   and archive["duplicate_event_id"] == 0
                                   and archive["sorted_archive_ids_sha256"] == digest),
    }
    return {
        "method": "saved_jetstream_and_aws_evidence",
        "checks": checks,
        "archive_matches_stream": all(checks.values()),
        "scope": {"profile": hour[1], "utc_partition": f"{hour[2]}T{hour[3]}:00:00Z",
                  "first_seq": start, "last_seq": end, "rows": rows, "event_ids_sha256": digest},
        "observed_seal_count": len(archive["sealed_markers"]),
        "publication_authorized_by_this_check": False,
    }



def publication_evidence(report, attestation, *, failback_id, lease_epoch,
                         ingest_gone_at, owner, profile, stream_first, stream_last):
    """Bind reviewed archive evidence to the current, already closed ingress."""
    epoch = int(lease_epoch)
    first, last = int(stream_first), int(stream_last)
    expected = {
        "failback_id": failback_id, "lease_epoch": epoch, "ingest_gone_at": ingest_gone_at,
        "owner": owner, "profile": profile, "stream_first_seq": first, "stream_last_seq": last,
        "owner_verified": True,
    }
    if epoch < 1 or first < 1 or last < first or attestation != expected:
        raise ValueError("closure proof does not match the current owner, range and failback")
    checked_at = datetime.fromisoformat(report["aws_archive"]["checked_at_utc"].replace("Z", "+00:00"))
    gone_at = datetime.fromisoformat(ingest_gone_at.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    if not gone_at <= checked_at <= now + timedelta(seconds=5) or now - checked_at > timedelta(minutes=5):
        raise ValueError("archive verification must be fresh and follow ingress closure")
    verified = evaluate(report)
    scope = verified["scope"]
    if (not verified["archive_matches_stream"] or scope["profile"] != profile
            or not first <= scope["first_seq"] <= scope["last_seq"] <= last
            or (profile == "solar" or "sequence_positions" not in report["nats"]) and scope["last_seq"] != last):
        raise ValueError("archive must match the closed final JetStream sequence range")
    return scope["utc_partition"], {
        "failback_id": failback_id, "lease_epoch": epoch, "ingest_gone_at": ingest_gone_at,
        "stream": "raw-b", "stream_last_seq": last, "first_seq": scope["first_seq"],
        "final_seq": scope["last_seq"], "rows": scope["rows"],
        "event_ids_sha256": scope["event_ids_sha256"],
    }


def closure_set(report, failback_id, epoch, gone, owner, profile, first, last):
    if profile != "all":
        hour, seal = publication_evidence(
            report, report["closeout"], failback_id=failback_id, lease_epoch=epoch,
            ingest_gone_at=gone, owner=owner, profile=profile, stream_first=first, stream_last=last,
        )
        return {"hour": hour, "seal": seal}
    entries = report["profiles"]
    if (report["schema_version"] != 2 or not isinstance(entries, dict)
            or "solar" not in entries or not set(entries) <= {"solar", "ess", "datacenter"}):
        raise ValueError("Invalid set of raw-b profiles")
    closures, hours = {}, set()
    for name, proof in entries.items():
        hour, seal = publication_evidence(
            proof, proof["closeout"], failback_id=failback_id, lease_epoch=epoch,
            ingest_gone_at=gone, owner=owner, profile=name, stream_first=first, stream_last=last,
        )
        closures[name] = seal
        hours.add(hour)
    if len(hours) != 1:
        raise ValueError("B profile seals must use the same hour")
    return {"hour": hours.pop(), "seal": closures["solar"], "closures_by_profile": closures}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--closeout", nargs=7, metavar=(
        "ID", "EPOCH", "GONE_AT", "OWNER", "PROFILE", "RETAINED_FIRST", "FINAL_SEQ"))
    args = parser.parse_args()
    try:
        raw = args.evidence.read_bytes()
        report = json.loads(raw)
        if args.closeout:
            failback_id, epoch, gone, owner, profile, first, last = args.closeout
            print(json.dumps(closure_set(report, failback_id, epoch, gone, owner, profile, first, last)))
            return 0
        result = evaluate(report)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(2, f"seal proof unavailable: {exc}\n")
    print(json.dumps({"input_sha256": sha256(raw).hexdigest(), **result}, indent=2))
    return 0 if result["archive_matches_stream"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
