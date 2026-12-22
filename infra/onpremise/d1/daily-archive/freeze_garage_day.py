"""Freeze one day's verified Garage archive as private, normalized hourly Parquet."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

import pyarrow as pa
from pyarrow import parquet

from check_garage_day import inventory
from garage_helper import connect, read

SCHEMA = pa.schema([
    ("utc_hour", pa.string()), ("event_id", pa.string()), ("asset", pa.string()),
    ("event_time_ms", pa.int64()), ("body_sha256", pa.string()), ("power_w", pa.int64())
])


def decode_files(client, hour, keys):
    rows, objects = [], []
    for key in keys:
        data = read(client, key, 8 * 1024**2)
        manifest_bytes = read(client, key.removesuffix(".parquet") + ".manifest.json", 128 * 1024)
        manifest = json.loads(manifest_bytes)
        checksum = sha256(data).hexdigest()
        table = parquet.ParquetFile(pa.BufferReader(data))
        if checksum != manifest["sha256"] or table.metadata.num_rows != manifest["rows"]:
            raise ValueError("Parquet differs from manifest")
        objects.append((key, checksum, sha256(manifest_bytes).hexdigest()))
        for items in table.iter_batches(columns=["event_id", "routing_key", "event_time", "primary_value", "payload"]):
            for row in items.to_pylist():
                instant = row["event_time"]
                if not hour <= instant < hour + timedelta(hours=1):
                    raise ValueError("Event time outside source partition")
                rows.append({
                    "utc_hour": hour.strftime("%Y-%m-%dT%H"), "event_id": row["event_id"],
                    "asset": row["routing_key"], "event_time_ms": round(instant.timestamp() * 1000),
                    "body_sha256": sha256(row["payload"]).hexdigest(), "power_w": round(row["primary_value"] * 1000),
                })
    return rows, objects


def main(day, destination):
    start = monotonic()
    destination.mkdir(mode=0o700)
    client = connect()
    hours = inventory(client, day)
    object_count = sum(len(hour.files) for hour in hours)
    if len(hours) != 24 or object_count > 14000:
        raise ValueError("Archive exceeds the approved workload bound")
    result, all_objects = [], []
    workers = 4
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for hour in hours:
            tasks = [pool.submit(decode_files, client, hour.start, hour.files[i::workers]) for i in range(workers)]
            hourly = [job.result() for job in tasks]
            rows = [row for part, _ in hourly for row in part]
            if len(rows) != hour.rows:
                raise ValueError("Seal row count differs from verified files")
            path = destination / f"hour-{hour.start:%H}.parquet"
            parquet.write_table(pa.Table.from_pylist(rows, schema=SCHEMA), path, compression="snappy")
            result.append({"file": path.name, "rows": len(rows), "sha256": sha256(path.read_bytes()).hexdigest()})
            all_objects.extend(x for _, objects in hourly for x in objects)
    identities = json.dumps(sorted(all_objects), separators=(",", ":")).encode()
    print(json.dumps({"day_utc": str(day), "source_files": object_count, "source_objects_sha256": sha256(identities).hexdigest(),
                      "rows": sum(x["rows"] for x in result), "snapshots": result,
                      "prepare_seconds_with_garage_reads": round(monotonic()-start, 3)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    main(args.day, args.destination)
