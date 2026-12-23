import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "recovery_entrypoint", Path(__file__).with_name("recovery-entrypoint.py")
)
entrypoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entrypoint)


class ReaderTunnelTest(unittest.TestCase):
    def test_uses_pinned_forward_and_closes_on_failure(self):
        with TemporaryDirectory() as directory:
            dsn = Path(directory) / "reader.dsn"
            dsn.touch(mode=0o600)
            known_hosts = Path(directory) / "known_hosts"
            known_hosts.touch()
            with patch.object(entrypoint.subprocess, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "driver failed"):
                    with entrypoint.a_reader_tunnel({"a_db_known_hosts": str(known_hosts)}, dsn):
                        raise RuntimeError("driver failed")
                start, stop = [call.args[0] for call in run.call_args_list]
                self.assertIn("StrictHostKeyChecking=yes", start)
                self.assertIn(f"UserKnownHostsFile={known_hosts}", start)
                self.assertIn("127.0.0.1:15432:127.0.0.1:5432", start)
                self.assertIn("daji@jammy-main", start)
                self.assertEqual(stop[-3:], ["-O", "exit", start[-1]])

    def test_rejects_insecure_dsn_before_connecting(self):
        with TemporaryDirectory() as directory:
            dsn = Path(directory) / "reader.dsn"
            dsn.touch()
            dsn.chmod(0o644)
            with patch.object(entrypoint.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "owner-only"):
                    with entrypoint.a_reader_tunnel({}, dsn):
                        self.fail("opened a tunnel with an insecure DSN file")
                run.assert_not_called()
