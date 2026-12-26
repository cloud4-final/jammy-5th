"""Inspect the D1 production Iceberg snapshot without publishing data."""

from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from urllib.parse import unquote, urlparse


TABLE = "jammy.d1_hourly_asset"
ROOT = Path.home() / "jammy/d1-iceberg/catalog"
MAX_GROUPS = 100_000


def check_snapshot():
    from pyiceberg.table import StaticTable

    with closing(sqlite3.connect((ROOT / "catalog.sqlite").as_uri() + "?mode=ro", uri=True)) as catalog:
        locations = catalog.execute("""SELECT metadata_location FROM iceberg_tables
            WHERE table_namespace=? AND table_name=?""", TABLE.split(".")).fetchmany(2)
    if len(locations) != 1:
        raise ValueError("The D1 table must have exactly one catalog entry")
    location = urlparse(locations[0][0])
    path = Path(unquote(location.path)).resolve()
    if location.scheme != "file" or location.netloc or not path.is_relative_to((ROOT / "warehouse").resolve()):
        raise ValueError("The catalog metadata must be stored in the local warehouse")

    table = StaticTable.from_metadata(path.as_uri())
    snapshot = table.current_snapshot()
    if snapshot is None:
        raise ValueError("The catalog does not have a current snapshot")
    fields = ("utc_date", "utc_hour", "asset", "events", "sum_power_w", "min_power_w", "max_power_w")
    scan = table.scan(snapshot_id=snapshot.snapshot_id, selected_fields=fields, limit=MAX_GROUPS + 1)
    keys = set()
    groups_by_day = Counter()
    checked = []
    for batch in scan.to_arrow_batch_reader():
        for row in batch.to_pylist():
            day, hour, asset, count, total, minimum, maximum = (row[field] for field in fields)
            key = (hour, asset)
            if (day != hour[:10] or key in keys or not asset or count < 1
                or minimum > maximum or not minimum * count <= total <= maximum * count):
                raise ValueError("The Iceberg snapshot contains an invalid or duplicate hourly group")
            keys.add(key)
            groups_by_day[day] += 1
            checked.append((day, hour, asset, count, total, minimum, maximum))
    if not 0 < len(checked) <= MAX_GROUPS:
        raise ValueError("The audit snapshot is empty or exceeds the group limit")
    content = json.dumps(sorted(checked), separators=(",", ":")).encode()
    return {"table": TABLE, "snapshot_id": snapshot.snapshot_id, "groups": len(checked),
            "groups_by_day": dict(sorted(groups_by_day.items())), "groups_sha256": sha256(content).hexdigest()}
