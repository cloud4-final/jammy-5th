#!/usr/bin/env python3
"""Use the approved tunnels for the versioned iMac recovery installation."""
import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory


SITE = {"A": ("jammy-main", "10.11.10.1"), "B": ("jammy-b2", "10.21.20.1")}
A_DB_DESTINATION = "daji@10.11.11.1"
A_DB_PROXY = "daji@jammy-main"
A_DB_FORWARD = "127.0.0.1:15432:127.0.0.1:5432"


@contextmanager
def a_reader_tunnel(settings, dsn):
    if dsn.stat().st_mode & 0o077:
        raise ValueError("The A database connection file must be owner-only")
    known_hosts = Path(settings["a_db_known_hosts"]).expanduser()
    if not known_hosts.is_absolute() or not known_hosts.is_file():
        raise ValueError("The approved A database host key file is required")

    with TemporaryDirectory(prefix="jammy-recovery-db-", dir="/tmp") as tmp:
        control = str(Path(tmp) / "ssh")
        subprocess.run(
            ["ssh", "-M", "-S", control, "-fnNT", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
             "-o", "ExitOnForwardFailure=yes", "-o", "StrictHostKeyChecking=yes",
             "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", f"UserKnownHostsFile={known_hosts}",
             "-J", A_DB_PROXY, "-L", A_DB_FORWARD, A_DB_DESTINATION],
            check=True, timeout=12, stdin=subprocess.DEVNULL,
        )
        try:
            yield
        finally:
            subprocess.run(["ssh", "-S", control, "-O", "exit", A_DB_DESTINATION],
                           check=False, timeout=8, capture_output=True)


@contextmanager
def tunnel(site, kubectl, secret_dir):
    host, endpoint = SITE[site]
    remote = f"daji@{host}"
    with TemporaryDirectory(prefix=f"jammy-recovery-{site.lower()}-", dir="/tmp") as tmp:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        control = str(Path(tmp) / "ssh")
        subprocess.run(["ssh", "-M", "-S", control, "-fnNT", "-o", "BatchMode=yes",
                        "-o", "ConnectTimeout=6", "-o", "ExitOnForwardFailure=yes",
                        "-o", "StrictHostKeyChecking=yes", "-L", f"127.0.0.1:{port}:{endpoint}:6443", remote],
                       check=True, timeout=12, stdin=subprocess.DEVNULL)
        try:
            yield [str(kubectl), "--kubeconfig", str(secret_dir / f"site-{site}-kubeconfig.yaml"),
                   f"--server=https://127.0.0.1:{port}", f"--tls-server-name={endpoint}"]
        finally:
            subprocess.run(["ssh", "-S", control, "-O", "exit", remote],
                           check=False, timeout=8, capture_output=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "apply", "check-boundary"))
    parser.add_argument("recovery_id")
    parser.add_argument("value", help="A epoch for check or first/rest stage for apply")
    parser.add_argument("approval", nargs="?")
    parser.add_argument("--boundary", action="store_true")
    args = parser.parse_args()
    if args.boundary:
        if args.command != "check":
            parser.error("--boundary requires the read-only check command")
        args.command = "check-boundary"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", args.recovery_id):
        parser.error("Invalid recovery ID")
    if args.command in {"check", "check-boundary"} and (not args.value.isdecimal() or args.approval):
        parser.error("check expects a recovery ID and epoch")
    if args.command == "apply" and (args.value not in {"first", "rest"}
                                    or not re.fullmatch(r"[a-f0-9]{64}", args.approval or "")):
        parser.error("apply expects a recovery ID, first/rest, and plan SHA-256")

    home = Path.home()
    root = home / ".local/share/jammy-recovery"
    settings_file = root / "deployment.json"
    if settings_file.stat().st_mode & 0o077:
        parser.error("Deployment settings must be owner-only")
    settings = json.loads(settings_file.read_text())
    release = Path(__file__).resolve().parent
    directory = home / "jammy-recovery" / args.recovery_id
    runtime = {"JAMMY_RECOVERY_RENDERER": settings["renderer"],
               "JAMMY_RECOVERY_HELM_ROOT": settings["helm_root"], "JAMMY_RECOVERY_REPLAYER_IMAGE": settings["image"]}
    paths = {"JAMMY_RECOVERY_A_DSN": root / "a-reader.dsn",
             "JAMMY_RECOVERY_RAW_INVENTORY": directory / "raw-inventory.csv",
             "JAMMY_RECOVERY_RAW_MANIFEST": directory / "raw-manifest.jsonl"}
    for name, path in paths.items():
        if path.is_file():
            runtime[name] = str(path)
    driver = ["--driver", str(release / "recovery_driver.py")]
    options = ["--epoch", args.value] if args.command == "check" else ["--stage", args.value, "--approve", args.approval]
    if args.command == "check-boundary":
        from datetime import datetime, timezone

        from boundary_recovery import captured_batches
        from recovery_driver import check_a_db, open_a_db

        event_path = Path.home() / "jammy-recovery" / args.recovery_id / "a-boundary-capture.json"
        event = json.loads(event_path.read_text())
        if event["recovery_id"] != args.recovery_id or event["a_lease_epoch"] != int(args.value):
            parser.error("This capture does not match the recovery ID and lease epoch")
        ids = captured_batches(event, datetime.now(timezone.utc))
        os.environ["JAMMY_RECOVERY_A_DSN"] = runtime["JAMMY_RECOVERY_A_DSN"]
        with a_reader_tunnel(settings, paths["JAMMY_RECOVERY_A_DSN"]), open_a_db() as connection:
            if not check_a_db(connection):
                raise ValueError("A is not the primary or the recovery connection is not read-only")
            present = {row[0] for row in connection.execute(
                "SELECT batch_id FROM jammy.processed_batches WHERE consumer = %s AND batch_id = ANY(%s)",
                ("processor", sorted(ids)),
            )}
        missing = sorted(ids - present)
        print(json.dumps({"recovery_id": args.recovery_id, "a_lease_epoch": int(args.value),
                          "status": "boundary_archives_required" if missing else "boundary_no_change",
                          "checked_batches": len(ids), "pending_batches": missing, "production_writes": 0}))
        return 0
    with ExitStack() as stack:
        for site in ("B", "A"):
            command = stack.enter_context(tunnel(site, settings["kubectl"], home / "jammy-handover-secrets"))
            runtime[f"JAMMY_RECOVERY_KUBECTL_{site}"] = json.dumps(command)
        if "JAMMY_RECOVERY_A_DSN" in runtime:
            stack.enter_context(a_reader_tunnel(settings, paths["JAMMY_RECOVERY_A_DSN"]))
        return subprocess.run([sys.executable, str(release / "run-archive-recovery.py"),
                               args.command, args.recovery_id, *options, *driver],
                              env={**os.environ, **runtime}).returncode


if __name__ == "__main__":
    raise SystemExit(main())
