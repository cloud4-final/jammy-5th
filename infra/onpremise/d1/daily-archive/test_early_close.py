"""Check that the early scheduler isolates failures by UTC day."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("run-early-close-and-iceberg.sh")


class EarlyCloseTest(unittest.TestCase):
    def run_schedule(self, receipt, archive_status, spark_status):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            for folder in (".venv/bin", "state", "bin"):
                (root / folder).mkdir(parents=True)
            (root / ".venv/bin/python").symlink_to(sys.executable)
            date = root / "bin/date"
            date.write_text(
                '#!/bin/sh\nif [ "$2" = "-d" ]; then echo 2026-12-25;'
                ' else echo 2026-12-26T00:15:00Z; fi\n'
            )
            date.chmod(0o755)
            (root / "run-daily.sh").write_text(f"exit {archive_status}\n")
            (root / "run_d1_hourly_iceberg.sh").write_text(
                f'printf "%s\\n" "$1" > "$JAMMY_D1_ICEBERG_ROOT/spark-day"\nexit {spark_status}\n'
            )
            if receipt is not None:
                (root / "state/input-readiness.json").write_text(json.dumps(receipt))
            result = subprocess.run(
                ["/bin/sh", SCRIPT],
                env={**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
                     "JAMMY_D1_ARCHIVE_ROOT": str(root), "JAMMY_D1_ICEBERG_ROOT": str(root)},
                text=True, capture_output=True, check=False,
            )
            marker = root / "spark-day"
            return result, marker.read_text().strip() if marker.exists() else None

    def test_fresh_complete_day_runs_after_an_older_day_failed(self):
        result, day = self.run_schedule(
            {"day_utc": "2026-12-25", "checked_at_utc": "2026-12-26T00:15:01Z",
             "verified_hours": 24, "version": "20261225.1"}, archive_status=1, spark_status=0,
        )
        self.assertEqual((result.returncode, day), (1, "2026-12-25"), result.stderr)

    def test_stale_or_missing_receipt_leaves_spark_unscheduled(self):
        stale = {"day_utc": "2026-12-25", "checked_at_utc": "2026-12-26T00:14:59Z",
                 "verified_hours": 24, "version": "20261225.1"}
        for receipt in (stale, None):
            with self.subTest(receipt=receipt):
                result, day = self.run_schedule(receipt, archive_status=2, spark_status=0)
                self.assertEqual((result.returncode, day), (2, None), result.stderr)

    def test_spark_error_is_returned_when_the_archive_succeeds(self):
        result, day = self.run_schedule(
            {"day_utc": "2026-12-25", "checked_at_utc": "2026-12-26T00:15:01Z",
             "verified_hours": 24, "version": "20261225.1"}, archive_status=0, spark_status=7,
        )
        self.assertEqual((result.returncode, day), (7, "2026-12-25"), result.stderr)
