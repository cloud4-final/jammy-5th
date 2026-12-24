#!/usr/bin/env python3
"""Compare a freshly exported raw-b index with the B AWS archive, without writing either."""

import argparse
import asyncio
import ctypes
import ctypes.util
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re


BUCKET = "jammy-hybrid-files-2026"
MAX_PARQUET_BYTES = 128 * 1024 * 1024
MAX_BATCH_BYTES = 64 * 1024 * 1024
MAX_RETAINED_MESSAGES = 10000
PROFILES = frozenset(("solar", "ess", "datacenter"))


def utc(value):
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("timestamp has no offset")
    return value.astimezone(timezone.utc)


def ids_sha(ids):
    return hashlib.sha256(b"".join(item.encode() + b"\n" for item in sorted(ids))).hexdigest()


def batch_type():
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    # Match the fields used by the provider in contracts/proto/jammy/v1/envelope.proto.
    descriptor = descriptor_pb2.FileDescriptorProto(name="envelope.proto", package="jammy.v1", syntax="proto3")
    field = descriptor_pb2.FieldDescriptorProto
    event = descriptor.message_type.add(name="Event")
    for name, number, kind in [("event_id", 1, field.TYPE_STRING), ("profile", 3, field.TYPE_STRING),
                               ("event_time_unix_ms", 5, field.TYPE_INT64), ("payload", 6, field.TYPE_BYTES)]:
        event.field.add(name=name, number=number, type=kind, label=field.LABEL_OPTIONAL)
    batch = descriptor.message_type.add(name="EventBatch")
    batch.field.add(name="batch_id", number=1, type=field.TYPE_STRING, label=field.LABEL_OPTIONAL)
    batch.field.add(name="events", number=3, type=field.TYPE_MESSAGE, label=field.LABEL_REPEATED,
                    type_name=".jammy.v1.Event")
    pool = descriptor_pool.DescriptorPool()
    pool.Add(descriptor)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("jammy.v1.EventBatch"))


def decompress_zstd(source):
    library = ctypes.util.find_library("zstd")
    if library is None:
        raise ValueError("the zstd runtime is unavailable")
    zstd = ctypes.CDLL(library)
    zstd.ZSTD_decompressBound.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    zstd.ZSTD_decompressBound.restype = ctypes.c_ulonglong
    limit = zstd.ZSTD_decompressBound(source, len(source))
    if not 0 < limit <= MAX_BATCH_BYTES:
        raise ValueError("invalid or oversized zstd batch")
    target = ctypes.create_string_buffer(limit)
    zstd.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    zstd.ZSTD_decompress.restype = ctypes.c_size_t
    size = zstd.ZSTD_decompress(target, limit, source, len(source))
    if not 0 < size <= limit:
        raise ValueError("zstd batch could not be decoded")
    return target.raw[:size]


def decode_raw_message(message, position, cls):
    headers = {name.lower(): value for name, value in (message.headers or {}).items()}
    owner = headers.get("jammy-ingest-id")
    if (message.seq != position or message.subject != "jammy.raw.raw-b" or not owner
            or headers.get("content-type") != "application/x-protobuf"
            or not message.data or len(message.data) > MAX_BATCH_BYTES):
        raise ValueError(f"invalid archive routing or payload for raw-b sequence {position}")
    encoding = headers.get("content-encoding", "")
    if encoding not in ("", "zstd"):
        raise ValueError(f"unsupported raw-b encoding at {position}")
    data = decompress_zstd(message.data) if encoding else message.data
    batch = cls.FromString(data)
    if not batch.batch_id or batch.batch_id != headers.get("nats-msg-id") or not batch.events:
        raise ValueError(f"raw-b batch ID or events invalid at {position}")
    return {"seq": position, "events": [
        {"owner": owner, "profile": item.profile, "event_id": item.event_id,
         "event_time": datetime.fromtimestamp(item.event_time_unix_ms / 1000, timezone.utc).isoformat(),
         "payload_sha256": hashlib.sha256(item.payload).hexdigest()}
        for item in batch.events
    ]}


async def read_raw_b(first, last, *, probe=False):
    import nats

    if first < 1 or not first <= last < first + MAX_RETAINED_MESSAGES:
        raise ValueError("raw-b range exceeds the verified read budget")
    connection = await nats.connect(
        servers=[os.environ["B1_CONTROL_HISTORY_NATS_URL"]],
        user=os.environ["B1_CONTROL_HISTORY_NATS_USER"],
        password=os.environ["B1_CONTROL_HISTORY_NATS_PASSWORD"],
        allow_reconnect=False, connect_timeout=4,
    )
    try:
        js = connection.jetstream(timeout=4)
        cls = batch_type()

        async def fetch(seq):
            return decode_raw_message(await js.get_msg("raw-b", seq=seq), seq, cls)

        if probe:
            return await fetch(last)
        messages = []
        for start in range(first, last + 1, 20):
            messages.extend(await asyncio.gather(*(fetch(seq) for seq in range(start, min(start + 20, last + 1)))))
        return {"stream": "raw-b", "first_seq": first, "last_seq": last, "messages": messages,
                "observed_at_utc": datetime.now(timezone.utc).isoformat()}
    finally:
        await connection.close()


def raw_scope(index, first, last, gone_at, owner, profile):
    if (index["stream"], index["first_seq"], index["last_seq"]) != ("raw-b", first, last):
        raise ValueError("raw-b stream bounds changed")
    if not gone_at <= utc(index["observed_at_utc"]) <= datetime.now(timezone.utc) + timedelta(seconds=5):
        raise ValueError("raw-b index must be captured after ingress closes")
    messages = index["messages"]
    if first < 1 or last < first or len(messages) != last - first + 1:
        raise ValueError("raw-b retained sequence coverage is incomplete")
    final = messages[-1]["events"]
    hours = {utc(event["event_time"]).replace(minute=0, second=0, microsecond=0) for event in final
             if (event["owner"], event["profile"]) == (owner, profile)}
    if len(hours) != 1:
        raise ValueError("final batch does not identify one owner/hour")
    hour = hours.pop()
    end = hour + timedelta(hours=1)
    positions, ids = [], set()
    for position, message in enumerate(messages, first):
        if message["seq"] != position or not message["events"]:
            raise ValueError("raw-b contains an empty, missing or reordered sequence")
        matched = False
        for event in message["events"]:
            if (event["owner"], event["profile"]) != (owner, profile):
                continue
            if not hour <= utc(event["event_time"]) < end:
                continue
            event_id = event["event_id"]
            if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", event_id) or event_id in ids:
                raise ValueError("raw-b contains an invalid or repeated event ID")
            ids.add(event_id)
            matched = True
        if matched:
            positions.append(position)
    if not positions or positions[-1] != last or positions != list(range(positions[0], last + 1)):
        raise ValueError("final hour is not a contiguous raw-b suffix")
    return hour, positions[0], ids


def profiled_scope(index, first, last, gone_at, owner):
    hour, start, _ = raw_scope(index, first, last, gone_at, owner, "solar")
    end = hour + timedelta(hours=1)
    groups, seen = {}, set()
    for message in index["messages"]:
        for event in message["events"]:
            instant = utc(event["event_time"])
            position = message["seq"]
            if not hour <= instant < end:
                if position >= start:
                    raise ValueError("The closed raw-b suffix crosses the hour boundary")
                continue
            profile, identifier, digest = event["profile"], event["event_id"], event["payload_sha256"]
            if (position < start or event["owner"] != owner or profile not in PROFILES
                    or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", identifier)
                    or not re.fullmatch(r"[a-f0-9]{64}", digest) or identifier in seen):
                raise ValueError("Invalid, duplicated or out-of-scope raw-b profile event")
            seen.add(identifier)
            positions, facts = groups.setdefault(profile, (set(), {}))
            positions.add(position)
            facts[identifier] = (instant, digest)
    return hour, groups


def profile_reports(index, s3, first, last, gone, owner, failback_id, epoch):
    hour, groups = profiled_scope(index, first, last, utc(gone), owner)
    reports = {}
    for profile, (positions, facts) in sorted(groups.items()):
        prefix = f"jammy-meter/jammy-b/raw/profile={profile}/dt={hour:%Y-%m-%d}/hour={hour:%H}/"
        reports[profile] = {
            "observed_pipeline_mode": {"B": "jetstream"},
            "nats": {"stream": "raw-b", "first_hour_seq": min(positions), "last_hour_seq": max(positions),
                     "sequence_positions": len(positions), "distinct_events": len(facts), "sorted_id_sha256": ids_sha(facts),
                     "preceding_seq_in_window": False, "following_seq_in_window": False},
            "aws_archive": aws_scope(s3, prefix, owner, hour, min(positions), max(positions), facts,
                                     wanted_positions=positions, profile=profile),
            "closeout": {"failback_id": failback_id, "lease_epoch": epoch, "ingest_gone_at": gone, "owner": owner,
                         "profile": profile, "stream_first_seq": first, "stream_last_seq": last, "owner_verified": True},
        }
    return {"schema_version": 2, "profiles": reports}


def list_objects(s3, prefix):
    response = s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix)
    if response["ResponseMetadata"]["HTTPStatusCode"] != 200 or response.get("IsTruncated"):
        raise ValueError("archive listing is incomplete")
    return {obj["Key"]: (obj["ETag"], obj["Size"]) for obj in response.get("Contents", [])}


def get(s3, key, size_limit, etag):
    response = s3.get_object(Bucket=BUCKET, Key=key, IfMatch=etag)
    with response["Body"] as body:
        if not 0 < response["ContentLength"] <= size_limit:
            raise ValueError(f"archive object is empty or too large: {key}")
        content = body.read(size_limit + 1)
    if len(content) != response["ContentLength"]:
        raise ValueError(f"archive object read is incomplete: {key}")
    return content


def aws_scope(s3, prefix, owner, hour, first, last, ids, *, wanted_positions=None, profile=None):
    import pyarrow.parquet as pq

    listing = list_objects(s3, prefix)
    name_pattern = re.compile(re.escape(prefix + owner) + r"-(\d+)-(\d+)\.parquet")
    parquet_keys = {key: name_pattern.fullmatch(key) for key in listing
                    if key.startswith(prefix + owner + "-") and key.endswith(".parquet")}
    manifest_keys = {key for key in listing if key.startswith(prefix + owner + "-") and key.endswith(".manifest.json")}
    if not parquet_keys or not all(parquet_keys.values()) or manifest_keys != {
        key[:-8] + ".manifest.json" for key in parquet_keys
    }:
        raise ValueError("expected one manifest per Parquet object")
    expected = set(range(first, last + 1)) if wanted_positions is None else wanted_positions
    compared = set()
    seen, file_hashes = set(), {}
    for key, name_match in sorted(parquet_keys.items()):
        manifest_key = key[:-8] + ".manifest.json"
        raw_manifest = get(s3, manifest_key, 1024 * 1024, listing[manifest_key][0])
        manifest = json.loads(raw_manifest)
        bounds = tuple(map(int, name_match.groups()))
        if (manifest["source"], manifest["stream"], manifest["first_seq"], manifest["last_seq"]) != (
            "jetstream", "raw-b", *bounds
        ) or manifest["partition_name"] not in (None, hour.strftime("%Y-%m-%dT%H")) or (
            type(manifest["rows"]) is not int or manifest["rows"] <= 0
        ):
            raise ValueError(f"manifest does not match its name/hour: {manifest_key}")
        ranges = manifest.get("sequence_ranges") or [list(bounds)]
        if ranges[0][0] != bounds[0] or ranges[-1][1] != bounds[1]:
            raise ValueError(f"manifest sequence range does not match its name: {manifest_key}")
        for start, stop in ranges:
            if (type(start) is not int or type(stop) is not int or not first <= start <= stop <= last):
                raise ValueError("Invalid archive manifest sequence interval")
            covered = set(range(start, stop + 1))
            if not covered <= expected or covered & compared:
                raise ValueError("Archive manifest sequence coverage differs from the original profile")
            compared.update(covered)
        data = get(s3, key, MAX_PARQUET_BYTES, listing[key][0])
        file_hashes[key] = hashlib.sha256(data).hexdigest()
        file_hashes[manifest_key] = hashlib.sha256(raw_manifest).hexdigest()
        parquet = pq.ParquetFile(io.BytesIO(data))
        if file_hashes[key] != manifest["sha256"] or parquet.metadata.num_rows != manifest["rows"]:
            raise ValueError(f"Parquet hash or row count mismatch: {key}")
        # JetStream manifests leave the DB partition name unset. Use the object
        # prefix and every Parquet row to verify the archived UTC hour.
        first_event_time = last_event_time = None
        columns = ["event_id", "event_time", "ingest_id"]
        if profile is not None:
            columns.extend(("profile", "payload"))
        for batch in parquet.iter_batches(columns=columns):
            for row in batch.to_pylist():
                event_id, event_time = row["event_id"], row["event_time"]
                if (row["ingest_id"] != owner or not hour <= event_time < hour + timedelta(hours=1)
                        or event_id not in ids or event_id in seen):
                    raise ValueError(f"unexpected owner, hour or event ID in {key}")
                if profile is not None and (row["profile"] != profile or
                        ids[event_id] != (event_time, hashlib.sha256(row["payload"]).hexdigest())):
                    raise ValueError("Archive event differs from the original profile, time or payload")
                seen.add(event_id)
                first_event_time = event_time if first_event_time is None else min(first_event_time, event_time)
                last_event_time = event_time if last_event_time is None else max(last_event_time, event_time)
        if (first_event_time, last_event_time) != (utc(manifest["min_event_time"]), utc(manifest["max_event_time"])):
            raise ValueError(f"manifest event time range does not match Parquet: {manifest_key}")

    if compared != expected or seen != set(ids) or list_objects(s3, prefix) != listing:
        raise ValueError("archive range, event set or listing changed")

    return {
        "prefix": prefix, "list_http": 200, "listing_unchanged_during_check": True,
        "parquet_objects": len(parquet_keys), "manifest_objects": len(manifest_keys),
        "verified_parquet_rows": len(seen), "duplicate_event_id": 0,
        "first_seq": first, "last_seq": last, "contiguous_sequences": len(compared) == last - first + 1,
        "sequence_positions": len(compared), "sorted_archive_ids_sha256": ids_sha(seen),
        "object_hash_index_sha256": hashlib.sha256(json.dumps(file_hashes, sort_keys=True).encode()).hexdigest(),
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "sealed_markers": [key for key in listing if key == prefix + f"_SEALED-{owner}.json"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, help="Use a supplied raw-b index for independent comparison.")
    probes = parser.add_mutually_exclusive_group()
    probes.add_argument("--probe-raw-only", action="store_true", help="Read one raw-b sequence without producing proof.")
    probes.add_argument("--probe-raw-range", action="store_true", help="Check the complete raw-b range without producing proof.")
    probes.add_argument("--probe-aws-hour", help="Check List and an existing seal if present for one YYYY-MM-DDTHH UTC hour.")
    parser.add_argument("failback_id")
    parser.add_argument("lease_epoch", type=int)
    parser.add_argument("ingest_gone_at")
    parser.add_argument("owner", choices=["ingest-b"])
    parser.add_argument("profile", choices=["solar", "all"])
    parser.add_argument("retained_first", type=int)
    parser.add_argument("stream_last", type=int)
    args = parser.parse_args()
    from botocore.exceptions import BotoCoreError, ClientError
    from google.protobuf.message import DecodeError
    from jammy_b1_settlement.archive_reader import aws_s3_client
    from nats.errors import Error as NatsError

    try:
        if args.probe_aws_hour:
            if args.profile == "all":
                raise ValueError("Use a single solar prefix for the connectivity probe")
            hour = datetime.strptime(args.probe_aws_hour, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
            if hour.strftime("%Y-%m-%dT%H") != args.probe_aws_hour:
                raise ValueError("expected YYYY-MM-DDTHH UTC")
            prefix = f"jammy-meter/jammy-b/raw/profile={args.profile}/dt={hour:%Y-%m-%d}/hour={hour:%H}/"
            s3 = aws_s3_client()
            listing = list_objects(s3, prefix)
            seal = prefix + f"_SEALED-{args.owner}.json"
            if seal in listing:
                get(s3, seal, 1024 * 1024, listing[seal][0])
            print(json.dumps({"prefix": prefix, "objects": len(listing), "seal_get_verified": seal in listing,
                              "publication_authorized": False}))
            return
        if args.lease_epoch < 1 or (args.index and args.index.stat().st_size > 32 * 1024 * 1024):
            raise ValueError("invalid lease epoch or retained index exceeds size limit")
        if args.probe_raw_only:
            row = asyncio.run(read_raw_b(args.retained_first, args.stream_last, probe=True))
            print(json.dumps({"stream": "raw-b", "sequence": row["seq"], "events": len(row["events"]),
                              "owner_matches": {item["owner"] for item in row["events"]} == {args.owner},
                              "publication_authorized": False}))
            return
        if args.probe_raw_range:
            index = asyncio.run(read_raw_b(args.retained_first, args.stream_last))
            print(json.dumps({"stream": index["stream"], "first_seq": index["first_seq"], "last_seq": index["last_seq"],
                              "messages": len(index["messages"]), "observed_at_utc": index["observed_at_utc"],
                              "publication_authorized": False}))
            return
        index = json.loads(args.index.read_bytes()) if args.index else asyncio.run(
            read_raw_b(args.retained_first, args.stream_last)
        )
        if args.profile == "all":
            print(json.dumps(profile_reports(index, aws_s3_client(), args.retained_first, args.stream_last,
                                             args.ingest_gone_at, args.owner, args.failback_id, args.lease_epoch)))
            return
        hour, first, events = raw_scope(index, args.retained_first,
                                        args.stream_last, utc(args.ingest_gone_at), args.owner, args.profile)
        prefix = f"jammy-meter/jammy-b/raw/profile={args.profile}/dt={hour:%Y-%m-%d}/hour={hour:%H}/"
        archive = aws_scope(aws_s3_client(), prefix, args.owner, hour, first, args.stream_last, events)
    except (OSError, ValueError, TypeError, KeyError, DecodeError, BotoCoreError, ClientError, NatsError) as error:
        parser.exit(1, f"B archive proof unavailable: {error}\n")
    print(json.dumps({
        "observed_pipeline_mode": {"B": "jetstream"},
        "nats": {"stream": "raw-b", "first_hour_seq": first, "last_hour_seq": args.stream_last,
                 "distinct_events": len(events), "sorted_id_sha256": ids_sha(events),
                 "preceding_seq_in_window": False, "following_seq_in_window": False},
        "aws_archive": archive,
        "closeout": {"failback_id": args.failback_id, "lease_epoch": args.lease_epoch,
                     "ingest_gone_at": args.ingest_gone_at, "owner": args.owner, "profile": args.profile,
                     "stream_first_seq": args.retained_first, "stream_last_seq": args.stream_last,
                     "owner_verified": True},
    }))


if __name__ == "__main__":
    main()
