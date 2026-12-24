from datetime import datetime, timedelta, timezone
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
from pathlib import Path
import unittest

import pyarrow as pa
import pyarrow.parquet as pq


SPEC = spec_from_file_location("seal_provider", Path(__file__).with_name("collect-b-seal-proof.py"))
provider = module_from_spec(SPEC)
SPEC.loader.exec_module(provider)
HOUR = datetime(2026, 12, 22, 6, tzinfo=timezone.utc)
PREFIX = "jammy-meter/jammy-b/raw/profile=solar/dt=2026-12-22/hour=06/"
OWNER = "ingest-b"
PARQUET_KEY = PREFIX + OWNER + "-2158-2158.parquet"
MANIFEST_KEY = PARQUET_KEY[:-8] + ".manifest.json"


class Archive:
    def __init__(self, objects):
        self.objects = objects

    def list_objects_v2(self, *, Bucket, Prefix):
        return {
            "ResponseMetadata": {"HTTPStatusCode": 200},
            "Contents": [
                {"Key": key, "ETag": hashlib.sha256(data).hexdigest(), "Size": len(data)}
                for key, data in self.objects.items() if key.startswith(Prefix)
            ],
        }

    def get_object(self, *, Bucket, Key, IfMatch):
        data = self.objects[Key]
        if IfMatch != hashlib.sha256(data).hexdigest():
            raise ValueError("object changed")
        return {"Body": io.BytesIO(data), "ContentLength": len(data)}


def archive(event_times=None, **changes):
    event_times = event_times or [HOUR + timedelta(seconds=10), HOUR + timedelta(seconds=15)]
    table = pa.table({
        "event_id": ["event-1", "event-2"],
        "event_time": pa.array(event_times, type=pa.timestamp("us", tz="UTC")),
        "ingest_id": [OWNER, OWNER],
    })
    output = io.BytesIO()
    pq.write_table(table, output)
    payload = output.getvalue()
    manifest = {
        "source": "jetstream", "stream": "raw-b", "partition_name": None,
        "first_seq": 2158, "last_seq": 2158, "rows": 2,
        "min_event_time": min(event_times).isoformat(), "max_event_time": max(event_times).isoformat(),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    manifest.update(changes)
    return Archive({PARQUET_KEY: payload, MANIFEST_KEY: json.dumps(manifest).encode()})


class SealProviderTest(unittest.TestCase):
    def verify(self, source, ids=None):
        return provider.aws_scope(source, PREFIX, OWNER, HOUR, 2158, 2158, ids or {"event-1", "event-2"})

    def test_jetstream_manifest_may_omit_db_partition_value(self):
        self.assertEqual(self.verify(archive())["verified_parquet_rows"], 2)

    def test_wrong_partition_and_sequence_are_rejected(self):
        for changes in ({"partition_name": "2026-12-22T05"}, {"last_seq": 2159}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "name/hour"):
                self.verify(archive(**changes))

    def test_wrong_row_count_and_parquet_hash_are_rejected(self):
        for changes in ({"rows": 3}, {"sha256": "0" * 64}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "hash or row count"):
                self.verify(archive(**changes))

    def test_out_of_hour_row_and_wrong_manifest_time_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "unexpected owner, hour or event ID"):
            self.verify(archive(event_times=[HOUR, HOUR + timedelta(hours=1)]))
        with self.assertRaisesRegex(ValueError, "event time range"):
            self.verify(archive(max_event_time=HOUR.isoformat()))

    def test_unmatched_original_id_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unexpected owner, hour or event ID"):
            self.verify(archive(), {"event-1", "event-3"})

    def test_ess_can_skip_a_sequence_when_original_events_and_payloads_match(self):
        prefix = PREFIX.replace("profile=solar", "profile=ess")
        key = prefix + OWNER + "-2158-2160.parquet"
        body = b"ESS reading"
        instant = HOUR + timedelta(seconds=1)
        table = pa.table({
            "event_id": ["ess-a", "ess-b"], "event_time": [instant, instant],
            "ingest_id": [OWNER, OWNER], "profile": ["ess", "ess"], "payload": [body, body],
        })
        output = io.BytesIO()
        pq.write_table(table, output)
        data = output.getvalue()
        manifest = {"source": "jetstream", "stream": "raw-b", "partition_name": None,
                    "first_seq": 2158, "last_seq": 2160, "sequence_ranges": [[2158, 2158], [2160, 2160]],
                    "rows": 2, "min_event_time": instant.isoformat(), "max_event_time": instant.isoformat(),
                    "sha256": hashlib.sha256(data).hexdigest()}
        backend = Archive({key: data, key[:-8] + ".manifest.json": json.dumps(manifest).encode()})
        facts = {name: (instant, hashlib.sha256(body).hexdigest()) for name in ("ess-a", "ess-b")}
        proof = provider.aws_scope(backend, prefix, OWNER, HOUR, 2158, 2160, facts,
                                   wanted_positions={2158, 2160}, profile="ess")
        self.assertEqual(proof["sequence_positions"], 2)
        self.assertFalse(proof["contiguous_sequences"])
        with self.assertRaisesRegex(ValueError, "range, event set"):
            provider.aws_scope(backend, prefix, OWNER, HOUR, 2158, 2160, facts,
                               wanted_positions={2158, 2159, 2160}, profile="ess")

    def test_mixed_source_receives_all_profiles_even_when_final_batch_lacks_ess(self):
        index = {"stream": "raw-b", "first_seq": 1, "last_seq": 3,
                 "observed_at_utc": HOUR.isoformat(), "messages": []}
        for seq in (1, 2, 3):
            types = ("solar", "ess", "datacenter") if seq == 1 else ("solar", "datacenter")
            index["messages"].append({"seq": seq, "events": [
                {"event_id": f"{kind}-{seq}", "profile": kind, "owner": OWNER,
                 "event_time": HOUR.isoformat(), "payload_sha256": "a" * 64} for kind in types
            ]})
        _, profiles = provider.profiled_scope(index, 1, 3, HOUR, OWNER)
        self.assertEqual(profiles["ess"][0], {1})
        self.assertEqual(profiles["datacenter"][0], {1, 2, 3})


if __name__ == "__main__":
    unittest.main()
