#!/usr/bin/env python3
"""Compare verified raw-b and A Garage inventories for one recovery hour."""

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile

from recovery_b1 import metering_profile


AWS_BUCKET = "jammy-hybrid-backup-2026"
AWS_PREFIX = "recovery/b-to-a/"
REPLAY_JOB_BATCH_LIMIT = 120


def utc(value):
    if not isinstance(value, str):
        raise ValueError("시각은 UTC 오프셋이 포함된 문자열이어야 합니다.")
    value = value.replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        # Go can omit trailing zeroes; Python 3.9 accepts only three or six
        # fractional digits in fromisoformat, while %f accepts one to six.
        stamp = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
    if stamp.utcoffset() is None:
        raise ValueError("시각에 UTC 오프셋이 필요합니다.")
    return stamp.astimezone(timezone.utc)


def inventory(path, hour, *, source=False):
    required = {"event_id", "event_time_utc", "payload_sha256"}
    if source:
        required.update(("stream_seq", "batch_id"))
    events, batches = {}, {}
    duplicate_ids = set()
    raw = path.read_bytes()
    with io.StringIO(raw.decode("utf-8"), newline="") as stream:
        reader = csv.DictReader(stream)
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError(f"{path.name}에 필수 열이 없습니다.")
        for row in reader:
            event_id, digest = row["event_id"], row["payload_sha256"]
            observed = utc(row["event_time_utc"])
            if not event_id or not digest or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise ValueError(f"{path.name}에 비어 있거나 잘못된 ID·해시가 있습니다.")
            if observed.replace(minute=0, second=0, microsecond=0) != hour:
                raise ValueError(f"{path.name}에 지정 UTC 시간 밖의 계량이 있습니다.")
            if event_id in events:
                duplicate_ids.add(event_id)
            events[event_id] = (metering_profile(row), observed, digest)
            if source:
                sequence = int(row["stream_seq"])
                batch_id = row["batch_id"]
                if sequence < 1 or not batch_id:
                    raise ValueError("raw-b 순번과 배치 ID를 확인하세요.")
                prior_id, batch_events = batches.setdefault(sequence, (batch_id, []))
                if prior_id != batch_id:
                    raise ValueError(f"순번 {sequence}에 배치 ID가 여러 개입니다.")
                batch_events.append(event_id)
    return events, batches, duplicate_ids, hashlib.sha256(raw).hexdigest()


def replay_selections(path, source, batches, missing_sequences):
    """Bind the existing replayer input to exactly the wholly missing original batches."""
    rows = {}
    digest = hashlib.sha256()
    with path.open("rb") as manifest:
        for line in manifest:
            digest.update(line)
            row = json.loads(line)
            sequence = row["sequence"]
            if type(sequence) is not int or sequence in rows:
                raise ValueError("배치 원본 목록에 잘못된 순번 또는 중복 순번이 있습니다.")
            rows[sequence] = row
    selection = []
    for sequence in missing_sequences:
        batch_id, event_ids = batches[sequence]
        row = rows.get(sequence)
        if row is None or row["batch_id"] != batch_id or not re.fullmatch(r"[a-f0-9]{64}", row["sha256"]):
            raise ValueError(f"순번 {sequence}의 원본 배치 ID 또는 해시를 확인할 수 없습니다.")
        events = row["events"]
        by_id = {event["event_id"]: (metering_profile(event), utc(event["event_time_utc"]), event["payload_sha256"]) for event in events}
        if len(events) != len(event_ids) or by_id != {event_id: source[event_id] for event_id in event_ids}:
            raise ValueError(f"순번 {sequence}의 원본 계량 목록이 검증한 자료와 다릅니다.")
        selection.append({"seq": sequence, "batch_id": batch_id, "sha256": row["sha256"], "events": len(events)})
    return {
        "source_manifest_sha256": digest.hexdigest(),
        "batch_count": len(selection),
        "selections": [
            {"stream": "raw-b", "batches": selection[offset:offset + REPLAY_JOB_BATCH_LIMIT]}
            for offset in range(0, len(selection), REPLAY_JOB_BATCH_LIMIT)
        ],
    }


def reconcile(record, raw_b, garage, b1_inventory=None, *, replay_manifest=None):
    recovery_id = record["recovery_id"]
    if not isinstance(recovery_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", recovery_id):
        raise ValueError("안정적인 복구 ID가 필요합니다.")
    hour = utc(record["hour_utc"])
    if hour != hour.replace(minute=0, second=0, microsecond=0):
        raise ValueError("복구 범위는 UTC 정각부터 시작해야 합니다.")
    first, last = record["raw_b_sequence_range"]
    if type(first) is not int or type(last) is not int or not 1 <= first <= last:
        raise ValueError("raw-b 순번 구간이 잘못됐습니다.")
    gate = record["a_recovery"]
    snapshot = record["a_garage"]
    epoch = gate["lease_epoch"]
    if (gate["holder"] != "A" or type(epoch) is not int or epoch < 1 or gate["write_ready"] is not True
            or not gate["evidence_ref"] or utc(snapshot["observed_at"]) < utc(gate["observed_at"])):
        raise ValueError("A 복귀 증거와 복귀 이후 Garage 조회가 필요합니다.")
    if snapshot["complete"] is not True or sorted(snapshot["paths"]) != ["raw", "raw-late"]:
        raise ValueError("같은 시간의 Garage raw와 raw-late를 끝까지 조회해야 합니다.")
    if snapshot["seal"] not in {"missing", "verified"} or not snapshot["evidence_ref"]:
        raise ValueError("봉인 부재 또는 검증 완료 상태와 조회 근거가 필요합니다.")
    if snapshot["seal"] == "verified" and not re.fullmatch(r"[a-f0-9]{64}", snapshot.get("seal_sha256") or ""):
        raise ValueError("기존 봉인의 SHA-256이 필요합니다.")

    source, batches, duplicates, raw_sha = inventory(raw_b, hour, source=True)
    target, _, target_duplicates, garage_sha = inventory(garage, hour)
    if (duplicates or not batches or len(batches) != last - first + 1 or min(batches) != first
            or max(batches) != last or len({batch_id for batch_id, _ in batches.values()}) != len(batches)):
        raise ValueError("raw-b 원본에 순번 공백 또는 중복 순번·배치 ID·이벤트 ID가 있습니다.")
    overlap = source.keys() & target.keys()
    conflicts = {event_id for event_id in overlap if source[event_id] != target[event_id]}
    repeated = overlap & target_duplicates
    missing = source.keys() - target.keys()
    partial = []
    missing_batches = []
    for sequence, (_, event_ids) in sorted(batches.items()):
        absent = sum(event_id in missing for event_id in event_ids)
        if absent == len(event_ids):
            missing_batches.append(sequence)
        elif absent:
            partial.append(sequence)

    if conflicts or repeated:
        step = "blocked_archive_conflict"
    elif not missing and snapshot["seal"] == "verified":
        step = "verify_in_b1"
    elif not missing or (snapshot["seal"] == "missing" and target):
        step = "review_unsealed_archive"
    elif snapshot["seal"] == "missing":
        step = "prepare_initial_archive"
    else:
        step = "prepare_supplement"

    result = {
        "recovery_id": recovery_id,
        "hour_utc": hour.isoformat(),
        "a_lease_epoch": epoch,
        "raw_b_sequence_range": [first, last],
        "next_step": step,
        "source_batches": len(batches),
        "source_events": len(source),
        "event_ids_sha256": hashlib.sha256(("\n".join(sorted(source)) + "\n").encode()).hexdigest(),
        "matched_events": len(overlap - conflicts - repeated),
        "missing_events": len(missing),
        "missing_event_ids": sorted(missing),
        "fully_missing_sequences": missing_batches,
        "partially_present_sequences": partial,
        "conflicting_event_ids": sorted(conflicts),
        "duplicate_event_ids": sorted(repeated),
        "sha256": {"raw_b_inventory": raw_sha, "a_garage_inventory": garage_sha,
                   "a_seal": snapshot.get("seal_sha256")},
        "evidence": {"a_recovery": gate["evidence_ref"], "a_garage": snapshot["evidence_ref"],
                     "a_garage_observed_at": snapshot["observed_at"]},
    }
    profiles = {}
    for event_id, (profile, _, _) in source.items():
        profiles.setdefault(profile, []).append(event_id)
    if set(profiles) != {"solar"}:
        if "solar" not in profiles:
            raise ValueError("A mixed recovery requires solar settlement evidence")
        positions = {event_id: seq for seq, (_, ids) in batches.items() for event_id in ids}
        result["source_profiles"] = {
            profile: {"rows": len(ids), "sequence_range": [min(positions[key] for key in ids),
                                                           max(positions[key] for key in ids)],
                      "event_ids_sha256": hashlib.sha256(
                ("\n".join(sorted(ids)) + "\n").encode()).hexdigest()}
            for profile, ids in profiles.items()
        }
        result["missing_solar_event_ids"] = sorted(event_id for event_id in missing if source[event_id][0] == "solar")
    if snapshot.get("seal_keys") is not None:
        seal_keys = snapshot["seal_keys"]
        prefix = f"jammy-a/raw/profile=solar/dt={hour:%Y-%m-%d}/hour={hour:%H}/"
        if (snapshot["seal"] != "verified" or not isinstance(seal_keys, dict)
                or snapshot["seal_sha256"] not in seal_keys.values()
                or any(not k.startswith(prefix)
                       or not re.fullmatch(r"_SEALED-[A-Za-z0-9_-]+\.json", k.removeprefix(prefix))
                       or not re.fullmatch(r"[a-f0-9]{64}", v) for k, v in seal_keys.items())):
            raise ValueError("검증된 A 봉인 키와 해시가 필요합니다.")
        result["a_seal_keys"] = seal_keys
    if replay_manifest is not None and step in {"prepare_initial_archive", "prepare_supplement"} and missing_batches:
        result["selected_replay"] = replay_selections(replay_manifest, source, batches, missing_batches)
    if b1_inventory is not None:
        b1_readback = record["b1_readback"]
        if (step != "verify_in_b1" or b1_readback["seal_sha256"] != snapshot["seal_sha256"]
                or not b1_readback["evidence_ref"]
                or utc(b1_readback["observed_at"]) < utc(snapshot["observed_at"])):
            raise ValueError("같은 봉인의 Garage 검증과 그 이후 B1 조회 근거가 필요합니다.")
        b1_events, _, b1_duplicates, b1_sha = inventory(b1_inventory, hour)
        settlement_source = {event_id: fact for event_id, fact in source.items() if fact[0] == "solar"}
        if (any(b1_events.get(event_id) != value for event_id, value in settlement_source.items())
                or b1_duplicates & settlement_source.keys()):
            result["next_step"] = "blocked_b1_readback"
        else:
            result["next_step"] = "b1_recovery_verified"
        result["sha256"]["b1_inventory"] = b1_sha
        result["evidence"]["b1"] = b1_readback["evidence_ref"]
        result["b1_expected_events"] = len(settlement_source)
    return result


def record_object(result):
    content = (json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    digest = hashlib.sha256(content).hexdigest()
    kind = "receipt" if result["next_step"] == "b1_recovery_verified" else "plan"
    return f"{result['recovery_id']}/{kind}-{digest}.json", content


def record_local(directory, key, content):
    path = directory / key
    destination = path.parent
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination) as pending:
        pending.write(content)
        pending.flush()
        try:
            os.link(pending.name, path)
        except FileExistsError:
            if path.read_bytes() != content:
                raise ValueError(f"기존 복구 계획의 본문이 다릅니다: {path}")
    return path


def record_s3(client, key, content):
    from botocore.exceptions import ClientError

    object_key = AWS_PREFIX + key
    try:
        client.put_object(Bucket=AWS_BUCKET, Key=object_key, Body=content,
                          ContentType="application/json", IfNoneMatch="*")
    except ClientError as error:
        if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
            raise
    reply = client.get_object(Bucket=AWS_BUCKET, Key=object_key)
    with reply["Body"] as body:
        if body.read(len(content) + 1) != content:
            raise ValueError(f"기존 S3 복구 기록의 본문이 다릅니다: {object_key}")
    return f"s3://{AWS_BUCKET}/{object_key}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path, help="A 복귀와 Garage 조회 근거 JSON")
    parser.add_argument("raw_b_inventory", type=Path)
    parser.add_argument("garage_inventory", type=Path)
    parser.add_argument("--b1-inventory", type=Path, help="검증한 동일 봉인을 B1에서 다시 읽은 증거")
    parser.add_argument("--replay-manifest", type=Path,
                        help="검증한 raw-b 원본 목록을 사용해 전부 누락된 배치의 Job 입력만 생성")
    parser.add_argument("--record-directory", type=Path, help="로컬 복구 계획 사본을 내용 해시별로 보존")
    parser.add_argument("--record-s3", action="store_true",
                        help="승인된 기존 Job 역할로 AWS 복구 기록 접두어에 조건부 저장")
    args = parser.parse_args()
    try:
        record = json.loads(args.record.read_text(encoding="utf-8"))
        result = reconcile(record, args.raw_b_inventory, args.garage_inventory, args.b1_inventory,
                           replay_manifest=args.replay_manifest)
        key, content = record_object(result)
        if args.record_directory:
            result["local_record"] = str(record_local(args.record_directory, key, content))
        if args.record_s3:
            import boto3
            from botocore.config import Config
            from botocore.exceptions import BotoCoreError, ClientError

            try:
                with boto3.client("s3", region_name="ap-northeast-2", config=Config(
                    ignore_configured_endpoint_urls=True, connect_timeout=5, read_timeout=15,
                )) as client:
                    result["s3_record"] = record_s3(client, key, content)
            except (BotoCoreError, ClientError) as error:
                raise ValueError("AWS 복구 기록 저장이나 재조회가 실패했습니다. 같은 자료로 다시 확인하세요.") from error
    except (OSError, KeyError, TypeError, ValueError, ImportError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 2 if result["next_step"].startswith(("blocked_", "review_")) else 0


if __name__ == "__main__":
    raise SystemExit(main())
