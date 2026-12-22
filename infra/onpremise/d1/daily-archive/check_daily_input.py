"""Verify a D1 daily archive version before it is considered for offline training."""

import argparse
from collections import Counter
from datetime import date, datetime, time, timezone
import json
from pathlib import Path
import re

from pyarrow import parquet

from daily_archive import digest, file_sha, snapshot_path, write_json
from freeze_garage_day import SCHEMA


HOURS = [f"{index:02}" for index in range(24)]


def sha256_string(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def verify_hour(folder, day, hour, entry):
    if entry["hour"] != hour or not all(sha256_string(entry[key]) for key in ("input_id", "snapshot_sha256")):
        raise ValueError(f"invalid snapshot identity for hour {hour}")
    path = snapshot_path(folder, entry)
    if path.is_symlink() or file_sha(path) != entry["snapshot_sha256"]:
        raise ValueError(f"snapshot file did not match hour {hour}")
    table = parquet.ParquetFile(path).read()
    if not table.schema.equals(SCHEMA) or table.num_rows != entry["unique_events"]:
        raise ValueError(f"snapshot schema or count did not match hour {hour}")
    start = datetime.combine(day, time(int(hour)), timezone.utc)
    start_ms = int(start.timestamp()) * 1000
    rows = table.to_pylist()
    if any(row["utc_hour"] != start.strftime("%Y-%m-%dT%H")
           or not row["asset"] or not row["event_id"] or not sha256_string(row["body_sha256"])
           or not isinstance(row["event_time_ms"], int)
           or not start_ms <= row["event_time_ms"] < start_ms + 3_600_000 for row in rows):
        raise ValueError(f"snapshot contains an invalid record for hour {hour}")
    return rows, start_ms


def inspect(folder, *, version=None, assets=(), cadence_seconds=None):
    day = date.fromisoformat(folder.name)
    if version is not None and not sha256_string(version):
        raise ValueError("invalid pinned daily version")
    if bool(assets) != (cadence_seconds is not None):
        raise ValueError("use an explicit asset list together with its expected cadence")
    if cadence_seconds is not None and (cadence_seconds < 1 or 3600 % cadence_seconds):
        raise ValueError("cadence must divide an hour into whole seconds")
    manifest = folder / (f"daily-{version}.json" if version else "daily.json")
    if not manifest.exists():
        observed = []
        checkpoint_assets = set()
        for hour in HOURS:
            receipt_path = folder / f"hour-{hour}.json"
            if receipt_path.exists():
                rows, _ = verify_hour(folder, day, hour, json.loads(receipt_path.read_text()))
                observed.append({"hour": hour, "events": len(rows)})
                checkpoint_assets.update(row["asset"] for row in rows)
        return {"day_utc": str(day), "status": "awaiting_pinned_version" if version else "awaiting_daily_manifest",
                "verified_checkpoint_hours": observed, "checkpoint_assets": sorted(checkpoint_assets),
                "forecast_publish_allowed": False}

    body = json.loads(manifest.read_text())
    if body["schema_version"] != 1 or body["day_utc"] != str(day):
        raise ValueError("daily manifest schema or UTC date did not match")
    entries = body["hours"]
    if ([entry["hour"] for entry in entries] != HOURS or digest(entries) != body["version"]
            or (version is not None and body["version"] != version)):
        raise ValueError("daily manifest hour coverage or pinned version did not match")

    expected_assets = set(assets)
    observed_assets, event_ids, coverage = set(), set(), []
    for entry in entries:
        hour = entry["hour"]
        rows, start_ms = verify_hour(folder, day, hour, entry)
        slots = Counter()
        for row in rows:
            if row["event_id"] in event_ids:
                raise ValueError("event ID is present more than once in the daily input")
            event_ids.add(row["event_id"])
            observed_assets.add(row["asset"])
            if cadence_seconds is not None:
                slot = (row["event_time_ms"] - start_ms) // (cadence_seconds * 1000)
                slots[row["asset"], slot] += 1
        if cadence_seconds is not None:
            expected_slots = 3600 // cadence_seconds
            counts = Counter(asset for asset, _slot in slots)
            for asset in sorted(expected_assets | counts.keys()):
                missing = expected_slots - counts[asset] if asset in expected_assets else 0
                extra = sum(count for (owner, _), count in slots.items() if owner == asset) - counts[asset]
                if missing or extra or asset not in expected_assets:
                    coverage.append({"hour": hour, "asset": asset, "missing_slots": missing,
                                     "extra_events_in_same_slot": extra, "unexpected_asset": asset not in expected_assets})
    if len(event_ids) != body["unique_events"]:
        raise ValueError("daily manifest unique event total did not match")
    status = "ready_for_offline_training" if expected_assets else "asset_cadence_contract_required"
    excluded = sorted({finding["hour"] for finding in coverage})
    training_hours = [hour for hour in HOURS if expected_assets and hour not in excluded]
    if coverage:
        status = "ready_with_excluded_hours" if training_hours else "hold_asset_coverage"
    return {"day_utc": str(day), "status": status, "version": body["version"], "verified_hours": 24,
            "verified_events": len(event_ids), "observed_assets": sorted(observed_assets),
            "coverage_findings": coverage, "training_hours": training_hours, "excluded_hours": excluded,
            "forecast_publish_allowed": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day_folder", type=Path)
    parser.add_argument("--version", help="Expected immutable daily manifest version")
    parser.add_argument("--asset", action="append", default=[], help="Approved input asset, repeat for each asset")
    parser.add_argument("--cadence-seconds", type=int)
    parser.add_argument("--receipt", type=Path, help="Write a readiness receipt alongside the producer state")
    parser.add_argument("--training-files", action="store_true", help="Return only eligible Parquet paths for --version")
    args = parser.parse_args()
    if args.training_files and (not args.version or not args.asset or not args.cadence_seconds):
        parser.error("--training-files requires --version, --asset and --cadence-seconds")
    try:
        result = inspect(args.day_folder, version=args.version, assets=args.asset, cadence_seconds=args.cadence_seconds)
    except (OSError, ValueError, TypeError, KeyError) as error:
        result = {"status": "blocked_invalid_archive", "reason": str(error), "forecast_publish_allowed": False}
    if args.receipt:
        result["checked_at_utc"] = datetime.now(timezone.utc).isoformat()
        if "version" in result:
            write_json(args.day_folder / f"input-readiness-{result['version']}.json", result)
        write_json(args.receipt, result)
    if args.training_files:
        if result["status"] not in {"ready_for_offline_training", "ready_with_excluded_hours"}:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 2
        manifest = json.loads((args.day_folder / f"daily-{args.version}.json").read_text())
        result["training_files"] = [str(snapshot_path(args.day_folder, entry)) for entry in manifest["hours"]
                                    if entry["hour"] in result["training_hours"]]
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 2 if result["status"] == "blocked_invalid_archive" else 0


if __name__ == "__main__":
    raise SystemExit(main())
