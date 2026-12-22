import datetime as dt
import importlib.util
import os
import sys
import types
import unittest


class ClientError(Exception):
    def __init__(self, status):
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}}


def load():
    stubs = {
        "boto3": types.SimpleNamespace(client=lambda *a, **k: None),
        "botocore": types.ModuleType("botocore"),
        "botocore.config": types.SimpleNamespace(Config=lambda **k: None),
        "botocore.exceptions": types.SimpleNamespace(ClientError=ClientError),
    }
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lambda", "site_stop", "handler.py")
        spec = importlib.util.spec_from_file_location("site_stop", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, module_before in saved.items():
            if module_before is None:
                del sys.modules[name]
            else:
                sys.modules[name] = module_before


handler = load()
NOW = dt.datetime(2026, 12, 22, tzinfo=dt.timezone.utc)


class S3:
    def __init__(self, age=None, error=None):
        self.age, self.error = age, error

    def head_object(self, **kwargs):
        if self.error:
            raise ClientError(self.error)
        return {"LastModified": NOW - dt.timedelta(seconds=self.age)}


class SiteStopTest(unittest.TestCase):
    def test_fresh_up_to_sixty_seconds(self):
        self.assertFalse(handler.stale(S3(age=60), "b", "k", NOW))

    def test_older_than_sixty_seconds_is_stopped(self):
        self.assertTrue(handler.stale(S3(age=61), "b", "k", NOW))

    def test_missing_object_is_stopped(self):
        self.assertTrue(handler.stale(S3(error=404), "b", "k", NOW))

    def test_forbidden_means_missing_without_list_permission(self):
        self.assertTrue(handler.stale(S3(error=403), "b", "k", NOW))

    def test_other_errors_are_not_hidden(self):
        with self.assertRaises(ClientError):
            handler.stale(S3(error=500), "b", "k", NOW)


if __name__ == "__main__":
    unittest.main()
