import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class AwsError(Exception):
    pass


source = Path(__file__).resolve().parents[1] / "lambda" / "public_status" / "handler.py"
spec = importlib.util.spec_from_file_location("public_status_handler", source)
status = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {
    "boto3": SimpleNamespace(client=Mock()),
    "botocore.config": SimpleNamespace(Config=Mock()),
    "botocore.exceptions": SimpleNamespace(BotoCoreError=AwsError, ClientError=AwsError),
}):
    spec.loader.exec_module(status)


class PublicStatusTest(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 22, tzinfo=dt.timezone.utc)
        self.ddb, self.cw, self.s3 = Mock(), Mock(), Mock()
        env = patch.dict(os.environ, {"LEASE_TABLE": "lease", "STATUS_BUCKET": "portal", "STATUS_TENANTS": '["a","b"]'})
        env.start()
        self.addCleanup(env.stop)

    def lease(self, seconds):
        self.ddb.get_item.return_value = {
            "Item": {"holder": {"S": "A"}, "expires_at": {"N": str(int(self.now.timestamp()) + seconds)}},
        }

    def snapshot(self, seconds):
        stamp = status.rfc3339(self.now + dt.timedelta(seconds=seconds))
        return {"Body": io.BytesIO(json.dumps({"as_of": stamp}).encode())}

    def test_missing_lease(self):
        self.ddb.get_item.return_value = {}
        self.assertEqual(status.service_state(self.ddb, self.cw, self.now), "checking")

    def test_failed_lease_read(self):
        self.ddb.get_item.side_effect = AwsError()
        self.assertEqual(status.service_state(self.ddb, self.cw, self.now), "checking")

    def test_expired_lease(self):
        self.lease(0)
        self.assertEqual(status.service_state(self.ddb, self.cw, self.now), "unavailable")
        self.cw.get_metric_statistics.assert_not_called()

    def test_valid_lease_with_heartbeat(self):
        self.lease(30)
        self.cw.get_metric_statistics.return_value = {"Datapoints": [{"Sum": 1}]}
        self.assertEqual(status.service_state(self.ddb, self.cw, self.now), "available")

    def test_valid_lease_without_heartbeat(self):
        self.lease(30)
        self.cw.get_metric_statistics.return_value = {"Datapoints": []}
        self.assertEqual(status.service_state(self.ddb, self.cw, self.now), "degraded")

    def test_all_tenants_fresh_at_boundary(self):
        self.s3.get_object.side_effect = [self.snapshot(-180), self.snapshot(-1)]
        state, as_of = status.data_state(self.s3, "portal", ["a", "b"], self.now)
        self.assertEqual(state, "fresh")
        self.assertEqual(as_of, self.now - dt.timedelta(seconds=180))

    def test_one_stale_tenant(self):
        self.s3.get_object.side_effect = [self.snapshot(-181), self.snapshot(-1)]
        state, as_of = status.data_state(self.s3, "portal", ["a", "b"], self.now)
        self.assertEqual(state, "stale")
        self.assertEqual(as_of, self.now - dt.timedelta(seconds=181))

    def test_missing_tenant(self):
        self.s3.get_object.side_effect = [self.snapshot(-1), AwsError()]
        self.assertEqual(status.data_state(self.s3, "portal", ["a", "b"], self.now), ("checking", None))

    def test_future_timestamp(self):
        self.s3.get_object.side_effect = [self.snapshot(31)]
        self.assertEqual(status.data_state(self.s3, "portal", ["a"], self.now), ("checking", None))

    def test_public_output_allowlist(self):
        self.ddb.get_item.return_value = {}
        self.s3.get_object.side_effect = AwsError()
        clients = {"dynamodb": self.ddb, "cloudwatch": self.cw, "s3": self.s3}
        with patch.object(status.boto3, "client", side_effect=lambda name, **_: clients[name]):
            status.handler({}, None)
        put = self.s3.put_object.call_args.kwargs
        self.assertEqual(put["Key"], "public/status.json")
        self.assertEqual(put["CacheControl"], "public, max-age=30")
        data = json.loads(put["Body"])
        self.assertEqual(set(data), {"data", "service", "last_checked_at"})
        self.assertEqual(data["data"], {"state": "checking", "as_of": None})
        self.assertEqual(data["service"], {"state": "checking"})
