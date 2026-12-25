"""Publish observed operating state while the DR console has no active run."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import subprocess

from dr_watch import assess


REMOTE_PUBLISH = """
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

evidence = Path("/opt/jammy-obs/data/incident-evidence")
operating = evidence / "dr-operating.json"
progress = evidence / "dr-progress.json"
recorded = evidence / "dr-progress.recorded-rehearsal.json"
with NamedTemporaryFile(mode="w", dir=evidence, delete=False) as handle:
    temporary = Path(handle.name)
    try:
        os.fchmod(handle.fileno(), 0o640)
        json.dump(json.load(sys.stdin), handle, ensure_ascii=False)
        handle.flush()
        os.replace(temporary, operating)
    finally:
        temporary.unlink(missing_ok=True)
if sys.argv[-1] == "activate":
    if progress.is_symlink() and os.readlink(progress) == operating.name:
        sys.exit(0)
    if progress.is_symlink() or json.loads(progress.read_text()).get("mode") != "recorded_rehearsal":
        sys.exit("refusing to replace the current DR run")
    recorded.hardlink_to(progress)
    link = evidence / ".dr-progress-operating-link"
    link.symlink_to(operating.name)
    try:
        os.replace(link, progress)
    finally:
        link.unlink(missing_ok=True)
"""


def snapshot(observation, now):
    observed = datetime.fromisoformat(observation["observed_at_utc"])
    age = (now - observed).total_seconds()
    if not 0 <= age < 120:
        raise ValueError("DR observation is stale or has a future timestamp")
    signals = observation["signals"]
    status, _ = assess(signals)
    lease = {"site_a_observed": "A", "site_b_observed": "B"}.get(status)
    consumers = {}
    for point in signals.get("raw_b_pending") or []:
        labels = point["metric"]
        if labels.get("site") == "jammy-b" and labels.get("is_consumer_leader") == "true":
            consumers.setdefault(labels["consumer_name"], set()).add(int(point["value"][1]))
    pending = None
    if set(consumers) == {"archiver", "processor"} and all(len(values) == 1 for values in consumers.values()):
        maximum = max(value for values in consumers.values() for value in values)
        if all(next(iter(values)) >= 0 for values in consumers.values()):
            pending = maximum
    return {
        "mode": "live",
        "trial": "운영 관측 · 활성 복구 회차 없음",
        "observed_at_utc": observed.isoformat(),
        "recovery_verified": False,
        "steps": [],
        "signals": {"lease_active": lease, "raw_b_pending": pending},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch-dir", type=Path, required=True)
    parser.add_argument("--activate", action="store_true", help="Replace the rehearsal with the operating view")
    args = parser.parse_args()
    observation = json.loads((args.watch_dir / "state/status.json").read_text())
    report = snapshot(observation, datetime.now(timezone.utc))
    remote_arg = "activate" if args.activate else "refresh"
    remote_command = shlex.join(["python3", "-c", REMOTE_PUBLISH, remote_arg])
    command = ["ssh", "-F", str(args.watch_dir / "ssh-config"), "-T", "jammy-obs-dr-read", remote_command]
    subprocess.run(command, input=json.dumps(report), text=True, check=True, timeout=15)


if __name__ == "__main__":
    main()
