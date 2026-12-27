"""Verify D1 checkpoints with a small day and the saved Garage correction."""

from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import pyarrow as pa
from pyarrow import parquet

from check_daily_input import inspect
from daily_archive import run, run_days, scheduled_days


DAY = date(2026, 12, 16)
SAVED_HOUR = 14


class StoredGarage:
    def __init__(self):
        self.objects = {}
        self.fail_key = None
        self.parquet_reads = []

    def get_paginator(self, _operation):
        return self

    def paginate(self, *, Bucket, Prefix):
        return [{"Contents": [{"Key": key} for key in sorted(self.objects) if key.startswith(Prefix)]}]

    def get_object(self, *, Bucket, Key):
        if Key == self.fail_key:
            raise OSError("injected interrupted Garage read")
        if Key.endswith(".parquet"):
            self.parquet_reads.append(Key)
        data = self.objects[Key]
        return {"Body": BytesIO(data), "ContentLength": len(data)}

    def fake_hour(self, hour):
        start = datetime.combine(DAY, datetime.min.time(), timezone.utc) + timedelta(hours=hour)
        prefix = f"jammy-a/raw/profile=solar/dt={DAY}/hour={hour:02}/"
        blob = pa.BufferOutputStream()
        row = {"event_id": f"synthetic-{hour:02}", "routing_key": "d1-fixture",
               "event_time": start, "primary_value": 1.0, "payload": b"test"}
        parquet.write_table(pa.Table.from_pylist([row]), blob)
        data = blob.getvalue().to_pybytes()
        for lane in ("a1", "a2"):
            owner = f"jammy-platform-ingest-{lane}-fixture"
            key = f"{prefix}{owner}.parquet"
            self.objects[key] = data
            self.objects[key.removesuffix(".parquet") + ".manifest.json"] = json.dumps(
                {"rows": 1, "sha256": sha256(data).hexdigest()}).encode()
            seal = {"sealed_at": (start + timedelta(hours=1, minutes=10)).isoformat(),
                    "watermark": (start + timedelta(hours=1)).isoformat(), "rows": 1, "files": [key]}
            self.objects[f"{prefix}_SEALED-{owner}.json"] = json.dumps(seal).encode()

    def saved_hour(self, path, *, early=False):
        with ZipFile(path) as saved:
            for key in sorted(saved.namelist()):
                if "_SEALED-" not in key:
                    continue
                seal = json.loads(saved.read(key))
                boundary = datetime.combine(DAY, datetime.min.time(), timezone.utc) + timedelta(hours=15)
                is_early = datetime.fromisoformat(seal["watermark"]) < boundary
                if is_early and not early:
                    continue
                # Keep one original Parquet per established owner and all files
                # from the later correction owner. The Parquet and manifest bytes are unchanged.
                files = seal["files"] if seal["rows"] <= 32 else seal["files"][:1]
                rows = 0
                for file in files:
                    self.objects[file] = saved.read(file)
                    manifest = file.removesuffix(".parquet") + ".manifest.json"
                    self.objects[manifest] = saved.read(manifest)
                    rows += json.loads(self.objects[manifest])["rows"]
                self.objects[key] = json.dumps({**seal, "files": files, "rows": rows}).encode()


class DailyArchiveTest(unittest.TestCase):
    def test_new_day_resumes_verified_hours_without_exceeding_download_budget(self):
        client = StoredGarage()
        for hour in range(24):
            client.fake_hour(hour)
        with tempfile.TemporaryDirectory() as tmp, patch("daily_archive.MAX_DAILY_FILES", 24):
            state = Path(tmp)
            first = run(client, state, DAY)
            self.assertEqual(first["status"], "waiting_for_download_budget")
            self.assertEqual(first["completed_hours"], 12)
            self.assertEqual(first["deferred_hours_utc"], list(range(12, 24)))
            self.assertEqual(len(client.parquet_reads), 24)
            self.assertFalse((state / str(DAY) / "daily.json").exists())
            client.parquet_reads.clear()
            last = run(client, state, DAY)
            self.assertEqual((last["status"], last["unique_events"]), ("published", 24))
            self.assertEqual(len(client.parquet_reads), 24)
            self.assertTrue(all(int(key.split("/hour=")[1][:2]) >= 12 for key in client.parquet_reads))

    def test_reviewed_b_supplement_fills_slots_and_preserves_raw_trial(self):
        client = StoredGarage()
        for hour in range(24):
            client.fake_hour(hour)
        start = datetime.combine(DAY, datetime.min.time(), timezone.utc)
        start_ms = int(start.timestamp()) * 1000
        trial = "jammy-flex-live-tenant-test-fixture"
        rows = [
            {"event_id": f"solarsim-fixture-{slot}", "asset": "d1-fixture",
             "utc_hour": f"{DAY}T00", "event_time_ms": start_ms + slot * 5000,
             "power_w": 0, "body_sha256": "3" * 64}
            for slot in range(1, 720)
        ]
        rows.append({**rows[0], "event_id": trial})
        with tempfile.TemporaryDirectory(prefix="jammy-d1-b-recovery-") as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            reviewed = root / "reviewed"
            reviewed.mkdir()
            bundle = reviewed / f"{DAY}-00-b-recovery.json"
            raw = json.dumps({"source_seal_sha256": "a" * 64, "rows": rows}).encode()
            bundle.write_bytes(raw)
            spec = {"seal_sha256": "a" * 64, "rows_sha256": sha256(raw).hexdigest(),
                    "excluded_trial_event": trial, "assets": ["d1-fixture"]}
            plan = reviewed / f"{DAY}.json"
            plan.write_text(json.dumps({"day_utc": str(DAY), "hours": {"00": {"b_recovery": spec}}}))
            result = run(client, state, DAY)
            self.assertEqual((result["status"], result["unique_events"]), ("published", 743))
            archive = state / str(DAY)
            pointer = archive / "hour-00.json"
            receipt = json.loads(pointer.read_text())
            self.assertEqual(receipt["b_recovery"]["excluded_trial_event"], trial)
            self.assertEqual(receipt["b_recovery"]["included_rows"], 719)
            table = parquet.read_table(archive / f"00-{receipt['input_id']}.parquet")
            self.assertNotIn(trial, table["event_id"].to_pylist())
            self.assertEqual(bundle.read_bytes(), raw)
            self.assertEqual(run(client, state, DAY)["status"], "already_published")

            bundle.write_bytes(raw + b"\n")
            with self.assertRaisesRegex(ValueError, "reviewed checksum"):
                run(client, state, DAY)
            self.assertEqual(json.loads(pointer.read_text()), receipt)

    def test_model_input_requires_published_version_and_checks_coverage_and_tampering(self):
        client = StoredGarage()
        for hour in range(24):
            client.fake_hour(hour)
        with tempfile.TemporaryDirectory(prefix="jammy-d1-training-fixture-") as tmp:
            state = Path(tmp)
            day = state / str(DAY)
            self.assertEqual(inspect(day)["status"], "awaiting_daily_manifest")
            result = run(client, state, DAY)
            self.assertEqual(inspect(day)["status"], "asset_cadence_contract_required")
            verified = inspect(day, version=result["version"], assets=["d1-fixture"], cadence_seconds=3600)
            self.assertEqual((verified["status"], verified["verified_events"]), ("ready_for_offline_training", 24))
            self.assertFalse(verified["forecast_publish_allowed"])
            held = inspect(day, assets=["d1-fixture"], cadence_seconds=1800)
            self.assertEqual(held["status"], "hold_asset_coverage")
            self.assertEqual(sum(row["missing_slots"] for row in held["coverage_findings"]), 24)
            snapshot = next(day.glob("00-*.parquet"))
            with snapshot.open("ab") as stream:
                stream.write(b"invalid")
            with self.assertRaisesRegex(ValueError, "snapshot file did not match"):
                inspect(day, version=result["version"])

    def test_schedule_puts_new_day_first_and_keeps_a_bounded_retry_window(self):
        yesterday = date(2026, 12, 22)
        self.assertEqual(scheduled_days(date(2026, 12, 19), yesterday),
                         [date(2026, 12, day) for day in (22, 21, 20)])
        self.assertEqual(scheduled_days(yesterday, yesterday), [yesterday])
        self.assertEqual(scheduled_days(date(2026, 12, 23), yesterday), [])

    def test_published_files_survive_early_conflict_and_other_days_continue(self):
        client = StoredGarage()
        for hour in range(24):
            client.fake_hour(hour)
        later = DAY + timedelta(days=1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run(client, root, DAY)
            folder = root / str(DAY)
            original = {file.name: file.read_bytes() for file in folder.iterdir()}
            for hour in (1, 2):
                start = datetime.combine(DAY, datetime.min.time(), timezone.utc) + timedelta(hours=hour)
                prefix = f"jammy-a/raw/profile=solar/dt={DAY}/hour={hour:02}/"
                row = parquet.read_table(BytesIO(client.objects[prefix + "jammy-platform-ingest-a1-fixture.parquet"])).to_pylist()[0]
                if hour == 2:
                    row["primary_value"] = 9.0
                buffer = pa.BufferOutputStream()
                parquet.write_table(pa.Table.from_pylist([row]), buffer)
                data = buffer.getvalue().to_pybytes()
                owner = "jammy-platform-ingest-a1-early"
                key = prefix + owner + ".parquet"
                client.objects[key] = data
                client.objects[key.removesuffix(".parquet") + ".manifest.json"] = json.dumps(
                    {"rows": 1, "sha256": sha256(data).hexdigest()}).encode()
                client.objects[prefix + "_SEALED-" + owner + ".json"] = json.dumps(
                    {"sealed_at": start.isoformat(), "watermark": start.isoformat(), "rows": 1, "files": [key]}).encode()

            output = StringIO()
            with patch("daily_archive.run", wraps=run) as archive, redirect_stdout(output):
                self.assertEqual(run_days(client, root, [DAY, later]), 2)
            self.assertEqual([call.args[2] for call in archive.call_args_list], [DAY, later])
            failed, continued = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(failed["status"], "failed")
            self.assertIn("02 UTC: an early event conflicts", failed["reason"])
            self.assertEqual(continued["status"], "waiting_for_seals")
            self.assertEqual({file.name: file.read_bytes() for file in folder.iterdir()}, original)

    def test_malformed_seal_in_one_day_does_not_skip_next_day(self):
        later = DAY + timedelta(days=1)
        for field, malformed in (("rows", None), ("watermark", None)):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                client = StoredGarage()
                client.fake_hour(0)
                key = next(key for key in client.objects if "_SEALED-" in key)
                seal = json.loads(client.objects[key])
                if field == "rows":
                    del seal[field]
                else:
                    seal[field] = malformed
                client.objects[key] = json.dumps(seal).encode()

                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(run_days(client, Path(tmp), [DAY, later]), 2)
                first, second = [json.loads(line) for line in output.getvalue().splitlines()]
                self.assertEqual(first["status"], "failed")
                self.assertEqual(first["day_utc"], str(DAY))
                self.assertIn(field if field == "rows" else "argument must be str", first["reason"])
                self.assertEqual(second["status"], "waiting_for_seals")
                self.assertEqual(second["day_utc"], str(later))

    def test_early_copy_and_reviewed_supplement_do_not_hold_unaffected_hours(self):
        client = StoredGarage()
        for hour in range(24):
            client.fake_hour(hour)

        def early_seal(hour, *, new_id=None):
            start = datetime.combine(DAY, datetime.min.time(), timezone.utc) + timedelta(hours=hour)
            prefix = f"jammy-a/raw/profile=solar/dt={DAY}/hour={hour:02}/"
            origin = f"{prefix}jammy-platform-ingest-a1-fixture.parquet"
            owner = "jammy-platform-ingest-a1-early"
            obj = f"{prefix}{owner}.parquet"
            data = client.objects[origin]
            if new_id is not None:
                row = parquet.read_table(BytesIO(data)).to_pylist()[0]
                row.update(event_id=new_id, event_time=start + timedelta(minutes=1), primary_value=2.0)
                buffer = pa.BufferOutputStream()
                parquet.write_table(pa.Table.from_pylist([row]), buffer)
                data = buffer.getvalue().to_pybytes()
            client.objects[obj] = data
            client.objects[obj.removesuffix(".parquet") + ".manifest.json"] = json.dumps(
                {"rows": 1, "sha256": sha256(data).hexdigest()}).encode()
            client.objects[f"{prefix}_SEALED-{owner}.json"] = json.dumps(
                {"sealed_at": start.isoformat(), "watermark": start.isoformat(), "rows": 1, "files": [obj]}).encode()
            return {Path(key).name: {"sha256": sha256(value).hexdigest(), "rows": 1, "early": owner in key}
                    for key, value in client.objects.items() if key.startswith(prefix + "_SEALED-")}

        early_seal(5)
        approved_seals = early_seal(4, new_id="extra")
        with tempfile.TemporaryDirectory(prefix="jammy-d1-early-") as tmp:
            parent = Path(tmp)
            state = parent / "state"
            state.mkdir()
            result = run(client, state, DAY)
            self.assertEqual((result["completed_hours"], result["early_seal_hours_utc"]), (23, [4]))
            self.assertTrue((state / str(DAY) / "hour-05.json").exists())

            (parent / "reviewed").mkdir()
            plan_path = parent / "reviewed" / f"{DAY}.json"
            plan = {"day_utc": str(DAY), "hours": {"04": {"seals": approved_seals, "added_rows": 1,
                                                        "added_event_ids_sha256": "wrong"}}}
            plan_path.write_text(json.dumps(plan))
            self.assertEqual(run(client, state, DAY)["early_seal_hours_utc"], [4])
            plan["hours"]["04"]["added_event_ids_sha256"] = sha256(b"extra\n").hexdigest()
            plan_path.write_text(json.dumps(plan))
            published = run(client, state, DAY)
            self.assertEqual((published["status"], published["unique_events"]), ("published", 25))
            checked = inspect(state / str(DAY), assets=["d1-fixture"], cadence_seconds=3600)
            self.assertEqual(checked["status"], "ready_with_excluded_hours")
            self.assertEqual(checked["excluded_hours"], ["04"])
            self.assertNotIn("04", checked["training_hours"])
            self.assertEqual(run(client, state, DAY)["new_events"], 0)

    @unittest.skipUnless(os.getenv("D1_SAVED_HOUR_FIXTURE"), "requires the stored Garage hour")
    def test_checkpoint_then_real_append_only_correction(self):
        saved = Path(os.environ["D1_SAVED_HOUR_FIXTURE"])
        client = StoredGarage()
        for hour in range(24):
            if hour != SAVED_HOUR:
                client.fake_hour(hour)
        client.saved_hour(saved / "input-before.zip")
        with tempfile.TemporaryDirectory(prefix="jammy-d1-fixture-") as tmp:
            state = Path(tmp)
            folder = state / str(DAY)
            client.fail_key = next(key for key in client.objects if "/hour=01/" in key and key.endswith(".parquet"))
            with self.assertRaisesRegex(OSError, "interrupted"):
                run(client, state, DAY)
            self.assertTrue((folder / "hour-00.json").is_file())
            self.assertFalse((folder / "hour-01.json").exists())
            self.assertFalse((folder / "daily.json").exists())
            client.fail_key = None
            client.parquet_reads.clear()
            resumed = run(client, state, DAY)
            self.assertEqual(resumed["status"], "published")
            self.assertEqual(resumed["completed_hours"], 24)
            self.assertFalse(any("/hour=00/" in key for key in client.parquet_reads))
            original = json.loads((folder / "daily.json").read_bytes())

            client.parquet_reads.clear()
            unchanged = run(client, state, DAY)
            self.assertEqual((unchanged["status"], unchanged["new_events"], client.parquet_reads),
                             ("already_published", 0, []))

            client.saved_hour(saved / "input-after.zip")
            correction = run(client, state, DAY)
            self.assertEqual(correction["status"], "published")
            self.assertEqual(correction["new_events"], 32)
            self.assertTrue(all("/hour=14/" in key for key in client.parquet_reads))
            revised = json.loads((folder / "daily.json").read_bytes())
            self.assertEqual(revised["unique_events"], original["unique_events"] + 32)
            self.assertEqual([i for i, (base, new) in enumerate(zip(original["hours"], revised["hours"]))
                              if base != new], [SAVED_HOUR])
            self.assertTrue((folder / f'daily-{original["version"]}.json').exists())
            self.assertEqual(run(client, state, DAY)["new_events"], 0)

            client.saved_hour(saved / "input-after.zip", early=True)
            held = run(client, state, DAY)
            self.assertEqual(held["early_seal_hours_utc"], [SAVED_HOUR])
            self.assertEqual(json.loads((folder / "daily.json").read_bytes()), revised)

            key = next(key for key in client.objects if "/hour=22/" in key and "_SEALED-" in key)
            del client.objects[key]
            self.assertEqual(run(client, state, DAY)["missing_hours_utc"], [22])
            print(json.dumps({
                "fixture": "23 synthetic hours and a saved A Garage hour",
                "failed_before_hour_commit": 1, "checkpoint_hours_reused": 1,
                "final_hours": resumed["completed_hours"], "unchanged_parquet_reads": 0,
                "added_by_correction": correction["new_events"], "repeat_correction_added": 0,
                "early_seal_held_hour": SAVED_HOUR, "missing_lane_held_hour": 22,
            }, sort_keys=True), flush=True)


if __name__ == "__main__":
    unittest.main()
