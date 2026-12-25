"""Materialize verified D1 archives as versioned hourly analytics."""

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

import pyarrow as pa
from pyiceberg.catalog import load_catalog
from pyiceberg.expressions import EqualTo
from pyspark.sql import SparkSession

from compare_daily_snapshots import RESULT_COLUMNS, aggregate_spark, digest, row_hash, select_inputs


SCHEMA = pa.schema([("utc_date", pa.string()), ("utc_hour", pa.string()), ("asset", pa.string()),
                    *[(key, pa.int64()) for key in RESULT_COLUMNS[2:]]])


def publish_day(table, spark, state, day):
    manifests = sorted((state / day).glob("hour-*.json"))
    if not manifests:
        return {"date": day, "status": "no_source"}
    sources = select_inputs(state, [day])
    hours = {json.loads(manifest.read_text())["hour"] for manifest in manifests}
    source_hash = hashlib.sha256(
        json.dumps([(source.name, digest(source)) for source in sources]).encode()
    ).hexdigest()
    if any(item.summary.get("jammy.source-sha256") == source_hash
           for item in table.snapshots() if item.summary is not None):
        # The same day can be corrected more than once, including a return to
        # an older payload. Only the most recent write for this day qualifies.
        latest = next((snap for snap in reversed(table.snapshots())
                       if snap.summary and snap.summary.get("jammy.utc-date") == day), None)
        if latest and latest.summary.get("jammy.source-sha256") == source_hash:
            return {"date": day, "status": "unchanged", "snapshot": latest.snapshot_id}
    input_rows, rows = aggregate_spark(sources, spark)
    if not rows:
        return {"date": day, "status": "empty_source"}
    if any(row[0][:10] != day for row in rows):
        raise ValueError(f"Hourly aggregate escaped its source day: {day}")
    hour_filter = EqualTo("utc_date", day)
    records = [dict(zip(["utc_date", *RESULT_COLUMNS], (day, *row))) for row in rows]
    props = {"jammy.utc-date": day, "jammy.source-sha256": source_hash}
    table.overwrite(pa.Table.from_pylist(records, schema=SCHEMA),
                    overwrite_filter=hour_filter, snapshot_properties=props)
    materialized = table.scan(row_filter=hour_filter).to_arrow().to_pylist()
    roundtrip = sorted(tuple(row[column] for column in RESULT_COLUMNS) for row in materialized)
    if roundtrip != rows:
        raise ValueError(f"Iceberg readback differs from Spark result: {day}")
    return {"date": day, "status": "published", "input_rows": input_rows,
            "available_hours": len(hours), "groups": len(rows), "sha256": row_hash(rows),
            "snapshot": table.current_snapshot().snapshot_id}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("dates", nargs="*", type=date.fromisoformat)
    args = parser.parse_args()
    root = args.catalog.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    catalog = load_catalog("d1", type="sql", uri=f"sqlite:///{root/'catalog.sqlite'}",
                           warehouse=(root / "warehouse").as_uri())
    catalog.create_namespace_if_not_exists("jammy")
    table = catalog.create_table_if_not_exists("jammy.d1_hourly_asset", schema=SCHEMA)
    today = datetime.now(timezone.utc).date()
    days = args.dates or [today - timedelta(days=offset) for offset in range(5, 0, -1)]
    spark = (SparkSession.builder.master("local[2]").appName("jammy-d1-hourly-iceberg")
             .config("spark.ui.enabled", "false").config("spark.driver.memory", "1g")
             .config("spark.sql.shuffle.partitions", "8").getOrCreate())
    spark.sparkContext.setLogLevel("ERROR")
    failed = False
    try:
        for day in days:
            try:
                result = publish_day(table, spark, args.state, day.isoformat())
            except (OSError, ValueError, KeyError, TypeError) as error:
                failed = True
                result = {"date": day.isoformat(), "status": "failed", "reason": str(error)}
            print(json.dumps(result), flush=True)
    finally:
        spark.stop()
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
