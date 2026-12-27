"""Publish a verified UTC day from the existing Garage reader to D1 local storage."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import tempfile

from botocore.exceptions import BotoCoreError, ClientError
import pyarrow as pa
from pyarrow import parquet

from freeze_garage_day import SCHEMA, decode_files
from garage_helper import connect, listed_seals, read, sealed_entries


MAX_DAILY_FILES = 14000
WORKERS = 2


class MissingSeal(ValueError):
    """An archive hour does not have both ordinary lane seals yet."""


class HourConflict(ValueError):
    """An hour conflicts with the verified archive."""


class EarlySeal(ValueError):
    """An A seal requires the separate owner-closure checks before use."""


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def file_sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


@contextmanager
def atomic_output(path):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
        temporary = Path(file.name)
    try:
        yield temporary
        with temporary.open("rb") as file:
            os.fsync(file.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path, content):
    with atomic_output(path) as temporary:
        temporary.write_text(json.dumps(content, sort_keys=True, indent=2) + "\n")


def hour_source(client, start):
    prefix = f"jammy-a/raw/profile=solar/dt={start:%Y-%m-%d}/hour={start:%H}/"
    keys = listed_seals(client, prefix)
    lanes = {match[1] for key in keys if (match := re.search(r"ingest-(a[12])-", Path(key).name))}
    if lanes != {"a1", "a2"}:
        raise MissingSeal(f"missing A lane seal for {start.isoformat()}")

    early = set()

    def load(key, limit):
        body = read(client, key, limit)
        seal = json.loads(body)
        boundary = start + timedelta(hours=1)
        if any(datetime.fromisoformat(seal[field]) < boundary for field in ("sealed_at", "watermark")):
            early.add(key)
        return body

    seals, owners = sealed_entries(load, keys, prefix)
    if {seals[key]["lane"] for key in seals.keys() - early} != {"a1", "a2"}:
        raise EarlySeal(f"ordinary A lane seals are required for {start.isoformat()}")
    return seals, owners, digest(seals), early


def hour_rows(client, pool, start, seals, owners):
    by_seal = {key: [] for key in seals}
    for key, owner in sorted(owners.items()):
        by_seal[owner].append(key)
    unique, sources = {}, []
    for owner, keys in by_seal.items():
        partitions = [keys[part::WORKERS] for part in range(WORKERS)]
        jobs = [pool.submit(decode_files, client, start, keys) for keys in partitions if keys]
        physical = 0
        for job in jobs:
            rows, objects = job.result()
            physical += len(rows)
            sources.extend(objects)
            for row in rows:
                event = row["event_id"]
                if not event or unique.setdefault(event, row) != row:
                    raise ValueError(f"empty or conflicting event ID in {start.isoformat()}")
        if physical != seals[owner]["rows"]:
            raise ValueError(f"seal row count differs in {start.isoformat()}")
    return unique, sorted(sources)


def snapshot_path(folder, receipt):
    return folder / f'{receipt["hour"]}-{receipt["input_id"]}.parquet'


def verified_snapshot(folder, receipt):
    path = snapshot_path(folder, receipt)
    if file_sha(path) != receipt["snapshot_sha256"]:
        raise ValueError(f"local Parquet checksum differs for hour {receipt['hour']}")
    return path


def approved_early_rows(normal, early_rows, contract, observed_seals):
    if any(normal[key] != early_rows[key] for key in normal.keys() & early_rows.keys()):
        raise HourConflict("an early event conflicts with the normal seal")
    added_ids = sorted(early_rows.keys() - normal.keys())
    if not added_ids:
        return {"rule": "identical_early_copy", "added_rows": 0}
    checksum = sha256("".join(f"{key}\n" for key in added_ids).encode()).hexdigest()
    if (not contract or contract["seals"] != observed_seals
            or contract["added_rows"] != len(added_ids)
            or contract["added_event_ids_sha256"] != checksum):
        raise EarlySeal("additional early rows do not match a reviewed seal inventory and event set")
    return {"rule": "reviewed_early_supplement", "added_rows": len(added_ids),
            "added_event_ids_sha256": checksum}


def reviewed_b_supplement(path, spec, start):
    raw = path.read_bytes()
    checksum = sha256(raw).hexdigest()
    if checksum != spec["rows_sha256"]:
        raise HourConflict("B recovery rows do not match the reviewed checksum")
    bundle = json.loads(raw)
    seal = bundle["source_seal_sha256"]
    if seal != spec["seal_sha256"] or not re.fullmatch(r"[0-9a-f]{64}", seal):
        raise HourConflict("B recovery source seal does not match the review")
    hour = start.strftime("%Y-%m-%dT%H")
    start_ms = int(start.timestamp()) * 1000
    rows, slots = {}, {}
    for row in bundle["rows"]:
        if (set(row) != set(SCHEMA.names) or row["utc_hour"] != hour
                or type(row["event_time_ms"]) is not int or not start_ms <= row["event_time_ms"] < start_ms + 3600000
                or type(row["power_w"]) is not int or not re.fullmatch(r"[0-9a-f]{64}", row["body_sha256"])):
            raise HourConflict("B recovery row is outside the reviewed schema or hour")
        event = row["event_id"]
        if not isinstance(event, str) or not event or event in rows:
            raise HourConflict("empty or duplicate event ID in B recovery rows")
        rows[event] = row
        slot = (row["asset"], (row["event_time_ms"] - start_ms) // 5000)
        slots.setdefault(slot, []).append(event)

    excluded = spec["excluded_trial_event"]
    if not excluded.startswith("jammy-flex-live-tenant-test-") or excluded not in rows:
        raise HourConflict("reviewed B trial event is absent or invalid")
    trial = rows[excluded]
    slot = (trial["asset"], (trial["event_time_ms"] - start_ms) // 5000)
    others = set(slots[slot]) - {excluded}
    if len(others) != 1 or not next(iter(others)).startswith("solarsim-"):
        raise HourConflict("B trial event does not share its slot with one operational sample")
    del rows[excluded]
    return rows, {
        "source_seal_sha256": seal, "rows_sha256": checksum, "excluded_trial_event": excluded,
        "included_rows": len(rows),
    }


def merge_reviewed_b(unique, supplement, start, assets):
    if any(unique[key] != supplement[key] for key in unique.keys() & supplement.keys()):
        raise HourConflict("a B recovery event conflicts with an A event")
    merged = unique | supplement
    start_ms = int(start.timestamp()) * 1000
    observed = {(row["asset"], (row["event_time_ms"] - start_ms) // 5000) for row in merged.values()}
    expected = {(asset, slot) for asset in assets for slot in range(720)}
    if observed != expected or len(merged) != len(expected):
        raise HourConflict("A and B recovery rows do not cover each reviewed five-second slot exactly once")
    return merged


def commit_hour(client, pool, folder, start, source, contract=None, recovery_path=None):
    hour = start.strftime("%H")
    pointer = folder / f"hour-{hour}.json"
    previous = json.loads(pointer.read_text()) if pointer.exists() else None
    seals, owners, a_seal_id, early = source
    spec = (contract or {}).get("b_recovery")
    recovery_proof = {}
    seal_id = a_seal_id
    if spec is not None:
        supplement, evidence = reviewed_b_supplement(recovery_path, spec, start)
        recovery_proof["b_recovery"] = {**evidence, "assets": spec["assets"]}
        seal_id = digest({"a_seal_id": a_seal_id, **recovery_proof})
    if previous and previous["seal_id"] == seal_id:
        verified_snapshot(folder, previous)
        return previous, 0
    early_proof = {}
    if early:
        def load_group(keys):
            return hour_rows(client, pool, start, {key: seals[key] for key in keys},
                             {key: owner for key, owner in owners.items() if owner in keys})

        normal, normal_files = load_group(seals.keys() - early)
        delayed, delayed_files = load_group(early)
        inventory = {Path(key).name: {"sha256": seal["sha256"], "rows": seal["rows"], "early": key in early}
                     for key, seal in seals.items()}
        early_proof = {"early_seals": {key: seals[key] for key in sorted(early)},
                       "early_rule": approved_early_rows(normal, delayed, contract, inventory)}
        unique, objects = normal | delayed, sorted(normal_files + delayed_files)
    else:
        unique, objects = hour_rows(client, pool, start, seals, owners)
    if spec is not None:
        unique = merge_reviewed_b(unique, supplement, start, spec["assets"])
    source_files = {key: (checksum, manifest) for key, checksum, manifest in objects}
    previous_id, old_count = None, 0
    if previous:
        previous_id = previous["input_id"]
        previous_path = verified_snapshot(folder, previous)
        original = parquet.read_table(previous_path).to_pylist()
        if any(unique.get(row["event_id"]) != row for row in original):
            raise ValueError(f"new seal would change or remove an original event in hour {hour}")
        if any(source_files.get(key) != (checksum, manifest) for key, checksum, manifest in previous["objects"]):
            raise ValueError(f"new seal would replace an immutable object in hour {hour}")
        old_count = len(original)

    if hour_source(client, start)[2] != a_seal_id:
        raise ValueError(f"source seal changed while reading hour {hour}")
    input_id = digest({"utc_hour": start.isoformat(), "seals": seals, "objects": objects, **recovery_proof})
    receipt = {
        "hour": hour, "input_id": input_id, "previous_id": previous_id, "seal_id": seal_id,
        "unique_events": len(unique), "objects": [list(item) for item in objects], **early_proof, **recovery_proof,
    }
    path = snapshot_path(folder, receipt)
    rows = [unique[key] for key in sorted(unique)]
    with atomic_output(path) as temporary:
        parquet.write_table(pa.Table.from_pylist(rows, schema=SCHEMA), temporary, compression="snappy")
        receipt["snapshot_sha256"] = file_sha(temporary)
        if path.exists() and file_sha(path) != receipt["snapshot_sha256"]:
            raise ValueError(f"immutable snapshot changed for hour {hour}")
    write_json(folder / f"{hour}-{input_id}.json", receipt)
    write_json(pointer, receipt)
    return receipt, len(unique) - old_count


def run(client, root, day):
    folder = root / day.isoformat()
    folder.mkdir(exist_ok=True, mode=0o700)
    midnight = datetime.combine(day, datetime.min.time(), timezone.utc)
    reviewed = root.parent / "reviewed" / f"{day.isoformat()}.json"
    contracts = {}
    if reviewed.exists():
        plan = json.loads(reviewed.read_text())
        if plan["day_utc"] != str(day):
            raise ValueError("reviewed early seal plan has a different UTC day")
        contracts = plan["hours"]
    manifest = folder / "daily.json"
    if not manifest.exists():
        return collect_day(client, folder, day, midnight, contracts, reviewed.parent)

    # Existing readers may keep using the published manifest while a revision is built.
    with tempfile.TemporaryDirectory(dir=folder, prefix=".candidate-") as candidate:
        staging = Path(candidate)
        for archived in folder.iterdir():
            if archived.is_file() and archived.suffix in {".json", ".parquet"}:
                os.link(archived, staging / archived.name)

        result = collect_day(client, staging, day, midnight, contracts, reviewed.parent, revision=True)
        if result["status"] != "published":
            return result

        def publication_order(path):
            if path.name == "daily.json":
                return 2
            return int(path.name.startswith("hour-"))

        for entry in sorted(staging.iterdir(), key=publication_order):
            destination = folder / entry.name
            if not destination.exists() or not entry.samefile(destination):
                entry.replace(destination)
        directory = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return result


def collect_day(client, folder, day, midnight, contracts, reviewed, *, revision=False):
    sources, missing, held, deferred = [], [], [], []
    budget = MAX_DAILY_FILES
    for hour in range(24):
        start = midnight + timedelta(hours=hour)
        tag = start.strftime("%H")
        try:
            source = hour_source(client, start)
        except MissingSeal:
            missing.append(hour)
        except EarlySeal:
            held.append(hour)
        else:
            pointer = folder / f"hour-{tag}.json"
            prior = json.loads(pointer.read_text()) if pointer.exists() else {}
            contract = contracts.get(tag, {})
            # commit_hour verifies the local snapshot and skips Garage data
            # downloads when the ordinary source seal matches the checkpoint.
            to_read = 0 if not contract.get("b_recovery") and prior.get("seal_id") == source[2] else len(source[1])
            if to_read > MAX_DAILY_FILES:
                raise ValueError(f"{hour:02} UTC exceeds the validated Garage file limit")
            if to_read > budget:
                deferred.append(hour)
                continue
            budget -= to_read
            sources.append((start, source))
    if revision and deferred:
        raise ValueError("daily revision exceeds the validated Garage file limit")

    added, receipts = 0, []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for start, source in sources:
            try:
                hour = start.strftime("%H")
                recovery_path = reviewed / f"{day}-{hour}-b-recovery.json"
                receipt, count = commit_hour(client, pool, folder, start, source, contracts.get(hour), recovery_path)
            except HourConflict as error:
                raise HourConflict(f"{start:%H} UTC: {error}") from error
            except EarlySeal:
                held.append(start.hour)
                continue
            added += count
            receipts.append(receipt)
    result = {
        "day_utc": str(day), "completed_hours": len(receipts), "missing_hours_utc": missing,
        "early_seal_hours_utc": sorted(held), "new_events": added,
    }
    if deferred:
        return {**result, "deferred_hours_utc": deferred, "status": "waiting_for_download_budget"}
    if missing or held:
        return {**result, "status": "waiting_for_seals"}

    public = [{key: receipt[key] for key in ("hour", "input_id", "unique_events", "snapshot_sha256")}
              for receipt in receipts]
    version = digest(public)
    manifest = folder / "daily.json"
    if manifest.exists() and json.loads(manifest.read_text())["version"] == version:
        return {**result, "status": "already_published", "version": version}
    seen = set()
    for receipt in receipts:
        events = parquet.read_table(snapshot_path(folder, receipt), columns=["event_id"])[0].to_pylist()
        if seen.intersection(events):
            raise ValueError("event ID exists in more than one UTC hour")
        seen.update(events)
    snapshot = {"schema_version": 1, "day_utc": str(day), "version": version, "unique_events": len(seen), "hours": public}
    write_json(folder / f"daily-{version}.json", snapshot)
    write_json(manifest, snapshot)
    return {**result, "status": "published", "version": version, "unique_events": len(seen)}


def scheduled_days(first_day, yesterday):
    # A held older archive must not stop a new day from being published.
    return [yesterday - timedelta(days=delta) for delta in range(3)
            if yesterday - timedelta(days=delta) >= first_day]


def run_days(client, root, days):
    failed = False
    for day in days:
        try:
            result = run(client, root, day)
        except (ValueError, KeyError, TypeError, OSError, BotoCoreError, ClientError) as error:
            failed = True
            result = {"status": "failed", "day_utc": str(day), "reason": str(error)}
        print(json.dumps(result, sort_keys=True), flush=True)
    return 2 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--day", type=date.fromisoformat, help="Process an explicitly approved UTC date")
    choice.add_argument("--start-day", type=date.fromisoformat, help="First UTC date for the recurring job")
    args = parser.parse_args()
    args.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    with (args.state / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        days = [args.day] if args.day else scheduled_days(args.start_day, yesterday)
        if not days or days[0] > yesterday:
            print(json.dumps({"status": "waiting_for_closed_utc_day", "day_utc": str(args.day or args.start_day)}))
            return
        return run_days(connect(), args.state, days)


if __name__ == "__main__":
    raise SystemExit(main())
