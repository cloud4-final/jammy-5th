#!/bin/sh
# Start the previous UTC day's analytics as soon as an eligible close is present.
set -eu
umask 077

archive="${JAMMY_D1_ARCHIVE_ROOT:-$HOME/jammy/d1-daily-archive}"
iceberg="${JAMMY_D1_ICEBERG_ROOT:-$HOME/jammy/d1-iceberg}"
stamp=$(date -u +%FT%TZ)
closed_day=$(date -u -d yesterday +%F)
printf '[%s] D1 early close for %s\n' "$stamp" "$closed_day"
archive_status=0
/bin/sh "$archive/run-daily.sh" || archive_status=$?

status=0
"$archive/.venv/bin/python" - "$archive/state/input-readiness.json" "$stamp" "$closed_day" <<'PY' || status=$?
from datetime import datetime
import json
from pathlib import Path
import sys

path, stamp, day = sys.argv[1:]
try:
    checked = json.loads(Path(path).read_text())
except FileNotFoundError:
    checked = {}


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


if (
    checked.get("day_utc") == day
    and instant(checked["checked_at_utc"]) >= instant(stamp)
    and checked.get("verified_hours") == 24
    and checked.get("version")
):
    raise SystemExit(0)
print(json.dumps({"status": "waiting_for_daily_close", "day_utc": day,
                  "archive_status": checked.get("status")}))
raise SystemExit(3)
PY
if [ "$status" = 3 ]; then
    exit "$archive_status"
fi
[ "$status" = 0 ] || exit "$status"
spark_status=0
/bin/sh "$iceberg/run_d1_hourly_iceberg.sh" "$closed_day" || spark_status=$?
if [ "$archive_status" -ne 0 ]; then
    exit "$archive_status"
fi
exit "$spark_status"
