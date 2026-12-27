import importlib.util
import os
from pathlib import Path
import socket
import subprocess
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
                    with entrypoint.a_reader_tunnel({"a_db_known_hosts": str(known_hosts)}, dsn) as port:
                        self.assertEqual(os.environ[entrypoint.A_DB_PORT_ENV], str(port))
                        raise RuntimeError("driver failed")
                start, stop = [call.args[0] for call in run.call_args_list]
                self.assertIn("StrictHostKeyChecking=yes", start)
                self.assertIn(f"UserKnownHostsFile={known_hosts}", start)
                self.assertIn(f"127.0.0.1:{port}:127.0.0.1:5432", start)
                self.assertIn("daji@jammy-main", start)
                self.assertEqual(stop[-3:], ["-O", "exit", start[-1]])

    def test_retries_bind_conflicts_and_restores_outer_port(self):
        with TemporaryDirectory() as directory, socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            old_port = occupied.getsockname()[1]
            dsn = Path(directory) / "reader.dsn"
            dsn.touch(mode=0o600)
            known_hosts = Path(directory) / "known_hosts"
            known_hosts.touch()
            def fail_once(args, *, stderr, **_):
                stderr.write(b"Address already in use")
                raise subprocess.CalledProcessError(255, args)

            with patch.object(entrypoint, "loopback_port", side_effect=[old_port, old_port + 1]), \
                 patch.object(entrypoint.subprocess, "run") as run, \
                 patch.dict(os.environ, {entrypoint.A_DB_PORT_ENV: str(old_port)}):
                run.side_effect = lambda args, **kwargs: fail_once(args, **kwargs) if run.call_count == 1 else None
                with entrypoint.a_reader_tunnel({"a_db_known_hosts": str(known_hosts)}, dsn) as port:
                    self.assertEqual(port, old_port + 1)
                    self.assertEqual(os.environ[entrypoint.A_DB_PORT_ENV], str(port))
                self.assertEqual(os.environ[entrypoint.A_DB_PORT_ENV], str(old_port))
                self.assertEqual(run.call_count, 3)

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
