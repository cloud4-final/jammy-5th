"""Read a sealed day from Garage in bounded parallelism and validate a disposable backfill."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import monotonic

import pyarrow as pa
from pyarrow import parquet

from garage_helper import connect, listed_seals, read


@dataclass(frozen=True)
class Hour:
    start: datetime
    files: tuple
    rows: int


def inventory(client, day):
    window = []
    for hour in range(24):
        start = datetime.combine(day, datetime.min.time(), timezone.utc) + timedelta(hours=hour)
        prefix = f"jammy-a/raw/profile=solar/dt={day}/hour={hour:02}/"
        keys = listed_seals(client, prefix)
        if not keys:
            raise ValueError(f"Missing seal for UTC hour {hour}")
        entries, rows = set(), 0
        for key in keys:
            seal = json.loads(read(client, key, 1024**2))
            if min(datetime.fromisoformat(seal[field]) for field in ("watermark", "sealed_at")) < start + timedelta(hours=1):
                raise ValueError(f"Early seal requires closure validation for UTC hour {hour}")
            files = seal["files"]
            if not files or len(set(files)) != len(files) or entries.intersection(files):
                raise ValueError(f"Ambiguous seal for UTC hour {hour}")
            if not all(f.startswith(prefix) and f.endswith(".parquet") for f in files):
                raise ValueError(f"Out-of-hour seal reference for UTC hour {hour}")
            entries.update(files)
            rows += int(seal["rows"])
        window.append(Hour(start, tuple(sorted(entries)), rows))
    return window


def scan_file(client, hour, keys):
    records = []
    for key in keys:
        raw = read(client, key, 8 * 1024**2)
        file = parquet.ParquetFile(pa.BufferReader(raw))
        manifest_key = key.removesuffix(".parquet") + ".manifest.json"
        manifest = json.loads(read(client, manifest_key, 128 * 1024))
        if sha256(raw).hexdigest() != manifest["sha256"] or manifest["rows"] != file.metadata.num_rows:
            raise ValueError("Stored Parquet differs from manifest")
        for batch in file.iter_batches(columns=["event_id", "routing_key", "event_time", "payload"]):
            for row in batch.to_pylist():
                instant = row["event_time"]
                if not hour <= instant < hour + timedelta(hours=1):
                    raise ValueError("Out-of-hour event")
                records.append((row["event_id"], row["routing_key"], instant.isoformat(),
                                sha256(row["payload"]).hexdigest()))
    return records


def register(db, hour, rows):
    added = 0
    with db:
        for row in rows:
            existing = db.execute("SELECT asset, instant, payload FROM event WHERE id=?", (row[0],)).fetchone()
            if existing is not None and existing != row[1:]:
                raise ValueError("Same event ID with conflicting sample")
            added += db.execute("INSERT OR IGNORE INTO event VALUES (?, ?, ?, ?)", row).rowcount
        db.execute("INSERT OR IGNORE INTO hours VALUES (?)", (hour.isoformat(),))
    return added


def run(day, db_path, limit, workers):
    if db_path.exists():
        raise FileExistsError(db_path)
    client = connect()
    window = inventory(client, day)
    total = sum(len(hour.files) for hour in window)
    if total > limit:
        raise ValueError(f"File count {total} exceeds run bound {limit}")
    started = monotonic()
    output = []
    with sqlite3.connect(db_path) as db, ThreadPoolExecutor(max_workers=workers) as pool:
        db.executescript("CREATE TABLE event (id PRIMARY KEY, asset, instant, payload); CREATE TABLE hours (utc PRIMARY KEY)")
        for hour in window:
            chunks = [hour.files[i::workers] for i in range(workers)]
            jobs = [pool.submit(scan_file, client, hour.start, keys) for keys in chunks]
            rows = [r for task in jobs for r in task.result()]
            added = register(db, hour.start, rows)
            repeated = register(db, hour.start, rows)
            assert len(rows) == hour.rows and repeated == 0
            output.append({"utc_hour": hour.start.isoformat(), "files": len(hour.files), "raw_rows": len(rows),
                           "unique_added": added, "identical_repeated_rows": len(rows)-added, "replay_added": repeated})
            print(json.dumps(output[-1]), flush=True)
        count = db.execute("SELECT count(*) FROM hours").fetchone()[0]
        assets = sorted(n for (n,) in db.execute("SELECT count(*) FROM event GROUP BY asset"))
        print(json.dumps({"hours": count, "files": total, "rows": sum(x["raw_rows"] for x in output),
                          "unique": sum(assets), "assets": assets, "replay_added": sum(x["replay_added"] for x in output),
                          "elapsed_seconds": round(monotonic()-started, 2), "published": False}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("db", type=Path)
    parser.add_argument("--max-files", type=int, default=14000)
    parser.add_argument("--workers", type=int, choices=(1, 2, 3, 4), default=4)
    args = parser.parse_args()
    run(args.day, args.db, args.max_files, args.workers)
