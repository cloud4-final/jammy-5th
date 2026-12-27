#!/usr/bin/env python3
"""Automatically check a verified A return without approving production writes."""

import argparse
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile

from boundary_recovery import archive_proof_fingerprint

ID = re.compile(r"switchover-\d{8}-\d{6}")
HASH = re.compile(r"[a-f0-9]{64}")
WAITING = "waiting_for_verified_inputs"


def write_json(path, record):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(record, stream, ensure_ascii=False, sort_keys=True)
        stream.write("\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def valid_time(value):
    if not isinstance(value, str):
        raise ValueError("Recovery evidence timestamp must be text")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Recovery evidence requires an explicit timezone")
    return instant.astimezone(timezone.utc)


def read_event(path, content):
    event = json.loads(content)
    case = event["recovery_id"]
    old_epoch, new_epoch = event["b_lease_epoch"], event["a_lease_epoch"]
    if (event["schema_version"] != 1 or event["event"] != "a_failback_complete"
            or not ID.fullmatch(case) or path.name != f"a-recovered-{case}.json"
            or type(old_epoch) is not int or type(new_epoch) is not int or not 0 < old_epoch < new_epoch
            or event["a_ready"] is not True):
        raise ValueError("Recovery event does not attest an A return")
    valid_time(event["completed_at_utc"])
    if event["b_seal_status"] not in ("published", "incomplete"):
        raise ValueError("Unexpected B seal status")
    return event


def published_plan(event):
    closure = event["b_seal"]["closure"]
    case = event["recovery_id"]
    epoch = event["b_lease_epoch"]
    hour = valid_time(event["b_seal"]["hour_utc"])
    first, last = closure["first_seq"], closure["final_seq"]
    rows = closure["rows"]
    if (closure["failback_id"] != case or closure["lease_epoch"] != epoch or closure["stream"] != "raw-b"
            or type(first) is not int or type(last) is not int or not 0 < first <= last
            or closure["stream_last_seq"] != last or type(rows) is not int or rows <= 0
            or not HASH.fullmatch(closure["event_ids_sha256"])
            or (hour.minute, hour.second, hour.microsecond) != (0, 0, 0)):
        raise ValueError("B seal proof does not match the recovery event")
    result = {"status": "verify_published_b_archive", "a_lease_epoch": event["a_lease_epoch"],
              "event_ids_sha256": closure["event_ids_sha256"], "rows": rows, "source_batches": last - first + 1}
    profiles = event["b_seal"].get("closures_by_profile")
    if profiles is not None:
        if (not isinstance(profiles, dict) or profiles.get("solar") != closure
                or not set(profiles) <= {"solar", "ess", "datacenter"}):
            raise ValueError("Profile closure set differs from the closed B hour")
        proofs = {}
        for profile, evidence in profiles.items():
            begin, finish = evidence["first_seq"], evidence["final_seq"]
            count, digest = evidence["rows"], evidence["event_ids_sha256"]
            if (any(evidence[k] != closure[k] for k in ("failback_id", "lease_epoch", "ingest_gone_at", "stream", "stream_last_seq"))
                    or type(begin) is not int or type(finish) is not int or not first <= begin <= finish <= last
                    or type(count) is not int or count < 1 or not HASH.fullmatch(digest)):
                raise ValueError("Profile closure is outside the approved raw-b suffix")
            proofs[profile] = {"rows": count, "event_ids_sha256": digest, "sequence_range": [begin, finish]}
        if len(proofs) > 1:
            result["source_profiles"] = proofs
            result["source_events"] = sum(proof["rows"] for proof in proofs.values())
    return {"recovery_id": case, "hour_utc": hour.strftime("%Y-%m-%dT%H"),
            "sequence_range": [first, last], "result": result}


def valid_range(bounds):
    return (isinstance(bounds, list) and len(bounds) == 2
            and all(type(bound) is int for bound in bounds) and 0 < bounds[0] <= bounds[1])


def prepare_plan(event, directory, installation):
    path = directory / "plan.json"
    if path.exists():
        return True
    if event["b_seal_status"] == "published":
        write_json(path, published_plan(event))
        return True

    files = {name: directory / filename for name, filename in (
        ("record", "record.json"), ("raw-b", "raw-inventory.csv"),
        ("garage", "garage-inventory.csv"), ("replay-manifest", "raw-manifest.jsonl"),
    )}
    if not all(file.is_file() for file in files.values()):
        return False
    record = json.loads(files["record"].read_text())
    first, last = record["raw_b_sequence_range"]
    retained = event.get("raw_b_retained_range")
    if (record["recovery_id"] != event["recovery_id"]
            or record["a_recovery"]["lease_epoch"] != event["a_lease_epoch"]
            or not valid_range(retained)
            or not valid_range([first, last])
            or not retained[0] <= first <= last <= retained[1]):
        raise ValueError("Saved inventories do not match the recovery epoch or retained B range")
    hour = valid_time(record["hour_utc"]).strftime("%Y-%m-%dT%H")
    command = [sys.executable, str(installation / "run-archive-recovery.py"),
               "--state-dir", str(directory.parent), "plan", event["recovery_id"],
               "--hour", hour, "--first", str(first), "--last", str(last)]
    for option, file in files.items():
        command.extend([f"--{option}", str(file)])
    subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=60)
    return True


def automatic_check(event, directory, installation):
    checker = installation / "check"
    if not checker.is_file():
        return {"status": "recovery_checker_not_installed"}
    if not prepare_plan(event, directory, installation):
        return {"status": WAITING}
    case, epoch = event["recovery_id"], event["a_lease_epoch"]
    plan = json.loads((directory / "plan.json").read_text())
    expected_epoch = plan["result"].get("a_lease_epoch")
    if plan["recovery_id"] != case or expected_epoch != epoch:
        raise ValueError("Stored plan must be bound to the same recovery ID and A epoch")
    if event["b_seal_status"] == "published":
        expected = published_plan(event)
        if (plan["sequence_range"] != expected["sequence_range"] or plan["hour_utc"] != expected["hour_utc"]
                or plan["result"].get("event_ids_sha256") != expected["result"]["event_ids_sha256"]
                or plan["result"].get("source_profiles") != expected["result"].get("source_profiles")):
            raise ValueError("Stored plan does not match the published B closure")
    else:
        bounds = plan["sequence_range"]
        retained = event.get("raw_b_retained_range")
        if not valid_range(bounds) or not valid_range(retained) or not retained[0] <= bounds[0] <= bounds[1] <= retained[1]:
            raise ValueError("Stored plan is outside the retained B range")
    process = subprocess.run([str(checker), case, str(epoch)], text=True, stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=180)
    if process.returncode not in (0, 2):
        return {"status": "check_failed"}
    try:
        result = json.loads(process.stdout)
    except ValueError:
        return {"status": "check_failed"}
    if result["recovery_id"] != case or result["production_writes"] != 0:
        raise ValueError("The automatic check returned unexpected scope or writes")
    live = result.get("live", {})
    status = live.get("status", result["status"])
    if status == "live_read_verified" and live.get("runtime", {}).get("status") != "ready":
        status = "write_path_not_ready"
    complete = status in ("not_needed_b_sealed", "live_read_verified") and process.returncode == 0
    return {"status": status, "plan_sha256": result["plan_sha256"], "check_complete": complete}


def run(path, state_root, installation):
    content = path.read_bytes()
    event = read_event(path, content)
    case = event["recovery_id"]
    case_dir = state_root / case
    case_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    result_file = case_dir / "automatic-check.json"
    fingerprint = sha256(content).hexdigest()
    with (case_dir / ".automatic-check.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = {}
        if result_file.is_file():
            previous = json.loads(result_file.read_text())
            if previous["event_sha256"] != fingerprint:
                raise ValueError("The recovery event changed after registration")
            if previous.get("check_complete") and (
                not event.get("a_boundary_capture") or previous.get("a_boundary", {}).get("status") == "boundary_no_change"
            ):
                return previous
        if previous.get("b_check_complete"):
            result = {"status": previous["status"], "plan_sha256": previous["plan_sha256"],
                      "check_complete": True}
        else:
            try:
                result = automatic_check(event, case_dir, installation)
            except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as error:
                result = {"status": "check_blocked", "reason": type(error).__name__}
        if event.get("a_boundary_capture"):
            write_json(case_dir / "a-boundary-capture.json", event)
            result["boundary_proof_sha256"] = archive_proof_fingerprint(case_dir)
            try:
                process = subprocess.run(
                    [str(installation / "check"), case, str(event["a_lease_epoch"]), "--boundary"],
                    text=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=45, check=True,
                )
                boundary = json.loads(process.stdout)
                if (boundary["recovery_id"] != case or boundary["production_writes"] != 0
                        or boundary.get("a_lease_epoch") != event["a_lease_epoch"]):
                    raise ValueError("The boundary reader returned an unexpected scope")
                if boundary["status"] not in {"boundary_archives_required", "boundary_no_change",
                                              "boundary_source_digest_required", "boundary_write_approval_required"}:
                    raise ValueError("The boundary reader returned an unknown outcome")
                result["a_boundary"] = boundary
            except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as error:
                result["a_boundary"] = {"status": "boundary_read_blocked", "reason": type(error).__name__}
        elif "a_boundary_capture" in event:
            result["a_boundary"] = {"status": "boundary_capture_unavailable"}
        if "a_boundary" in result:
            result["b_check_complete"] = result.get("check_complete", False)
            boundary_status = result["a_boundary"]["status"]
            result["check_complete"] = result["b_check_complete"] and boundary_status == "boundary_no_change"
            result["scan_complete"] = result["b_check_complete"] and boundary_status != "boundary_read_blocked"
        record = {**result, "recovery_id": case, "a_lease_epoch": event["a_lease_epoch"],
                  "event_sha256": fingerprint, "production_writes": 0}
        write_json(result_file, record)
        return record


def main():
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event", type=Path)
    args = parser.parse_args()
    try:
        result = run(args.event, home / "jammy-recovery", home / ".local/share/jammy-recovery/current")
    except BlockingIOError:
        parser.exit(0, "Recovery check already running\n")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(2, f"Recovery trigger rejected: {type(exc).__name__}\n")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
