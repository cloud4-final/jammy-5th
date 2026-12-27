#!/usr/bin/env python3
"""Pass A return receipts between the operator and the approved read-only checker."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory


ROOT = Path("/var/lib/jammy-failback/events")
REMOTE = "python3 /usr/local/lib/jammy-recovery/failback-relay.py"
NAME = re.compile(r"a-recovered-switchover-\d{8}-\d{6}\.json")
MAX_EVENT_SIZE = 65536


def read_receipt(root, name):
    if not NAME.fullmatch(name):
        raise ValueError("Invalid failback receipt name")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(root / name, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Failback receipt must be a regular file")
        return stream.read(MAX_EVENT_SIZE + 1)


def publish(root, payload):
    if len(payload) > MAX_EVENT_SIZE:
        raise ValueError("Failback receipt exceeds the size limit")
    event = json.loads(payload)
    name = f"a-recovered-{event['recovery_id']}.json"
    if (not NAME.fullmatch(name) or event["schema_version"] != 1
            or event["event"] != "a_failback_complete" or event["a_ready"] is not True):
        raise ValueError("Invalid A return receipt")
    with NamedTemporaryFile(dir=root, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o640)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, root / name)
        except FileExistsError:
            if read_receipt(root, name) != payload:
                raise ValueError("A different receipt already exists for this recovery")
        finally:
            temporary.unlink()
    return name


def needs_check(directory, now):
    result = directory / "automatic-check.json"
    if not result.is_file():
        return True
    progress = json.loads(result.read_text())
    if progress.get("check_complete"):
        return False
    if not progress.get("scan_complete"):
        return True
    from boundary_recovery import archive_proof_fingerprint, captured_batches

    fingerprint = archive_proof_fingerprint(directory)
    if not fingerprint or fingerprint == progress.get("boundary_proof_sha256"):
        return False
    try:
        event = json.loads((directory / "a-boundary-capture.json").read_text())
        captured_batches(event, now)
    except (OSError, KeyError, TypeError, ValueError):
        return False
    return True


def receive(host, jump, identity_file):
    home = Path.home()
    checker = home / ".local/share/jammy-recovery/current/after-failback.py"
    if not checker.is_file():
        raise ValueError("Operational failback checker is unavailable")
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=7", "-o", "IdentitiesOnly=yes", "-i", identity_file]
    if jump:
        ssh.extend(["-J", jump])
    ssh.append(host)
    names = subprocess.check_output([*ssh, REMOTE, "list"], text=True, timeout=15).splitlines()
    for name in names:
        if not NAME.fullmatch(name):
            raise ValueError("Invalid failback receipt name from relay")
        case = name.removeprefix("a-recovered-").removesuffix(".json")
        if not needs_check(home / "jammy-recovery" / case, datetime.now(timezone.utc)):
            continue
        content = subprocess.check_output([*ssh, REMOTE, "read", name], timeout=15)
        if len(content) > MAX_EVENT_SIZE:
            raise ValueError("Failback receipt exceeds the size limit")
        with TemporaryDirectory(prefix="jammy-failback-") as directory:
            receipt = Path(directory) / name
            receipt.write_bytes(content)
            subprocess.run([sys.executable, str(checker), str(receipt)], check=False, timeout=200)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("publish")
    commands.add_parser("list")
    read = commands.add_parser("read")
    read.add_argument("name")
    receiver = commands.add_parser("receive")
    receiver.add_argument("host")
    receiver.add_argument("--jump")
    receiver.add_argument("--identity-file", required=True)
    args = parser.parse_args()
    if args.action == "publish":
        print(publish(ROOT, sys.stdin.buffer.read(MAX_EVENT_SIZE + 1)))
    elif args.action == "list":
        for path in sorted(ROOT.iterdir()):
            if NAME.fullmatch(path.name) and not path.is_symlink():
                print(path.name)
    elif args.action == "read":
        body = read_receipt(ROOT, args.name)
        if len(body) > MAX_EVENT_SIZE:
            raise ValueError("Failback receipt exceeds the size limit")
        sys.stdout.buffer.write(body)
    else:
        receive(args.host, args.jump, args.identity_file)


if __name__ == "__main__":
    main()
