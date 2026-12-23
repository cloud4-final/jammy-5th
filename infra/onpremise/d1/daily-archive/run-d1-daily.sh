#!/bin/sh
set -eu
umask 077

release=$(CDPATH="" cd -- "$(dirname -- "$0")" && pwd)
cd "$release"
python="$release/.venv/bin/python"
state="$release/state"
first_day=$(cat "$release/start-day")

printf '[%s] D1 daily archive\n' "$(/usr/bin/date -u +%FT%TZ)"
archive_status=0
/usr/bin/timeout 45m "$python" "$release/daily_archive.py" "$state" --start-day "$first_day" || archive_status=$?

closed_day=$(/usr/bin/date -u -d yesterday +%F)
if [ "$(/usr/bin/date -u -d "$closed_day" +%s)" -lt "$(/usr/bin/date -u -d "$first_day" +%s)" ]; then
    exit "$archive_status"
fi
verify_status=0
"$python" "$release/check_daily_input.py" "$state/$closed_day" \
    --asset plant-test-01 --asset plant-test-02 --asset plant-test-03 --asset pv-smoke-01 \
    --cadence-seconds 5 --receipt "$state/input-readiness.json" || verify_status=$?

if [ "$archive_status" -ne 0 ]; then
    exit "$archive_status"
fi
exit "$verify_status"
