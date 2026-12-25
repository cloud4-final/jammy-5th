#!/usr/bin/env python3
"""Record DR signals from the observation hub without triggering a change."""

import argparse
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlencode
from urllib.request import urlopen


LEASE = 'jammy_dispatcher_lease_active{site=~"jammy-a|jammy-b"}'
ROLE = 'pg_replication_is_replica{job="postgres",site=~"jammy-a|jammy-b"}'
BACKLOG = 'jetstream_consumer_num_pending{stream_name="raw-b",consumer_name=~"processor|archiver"}'
ACK_PENDING = 'jetstream_consumer_num_ack_pending{stream_name="raw-b",consumer_name=~"processor|archiver"}'
QUERIES = {"lease": LEASE, "db_role": ROLE, "raw_b_pending": BACKLOG, "raw_b_ack_pending": ACK_PENDING}
EXPECTED_DB = {"db-main": "jammy-a", "db-a1": "jammy-a", "db-a2": "jammy-a", "db-b2": "jammy-b"}


def now():
    return datetime.now(timezone.utc).isoformat()


def sample():
    signals = {}
    for name, metric in QUERIES.items():
        query = f"{metric} and (time() - timestamp({metric}) < 120)"
        url = "http://127.0.0.1:8428/api/v1/query?" + urlencode({"query": query})
        try:
            with urlopen(url, timeout=4) as response:
                payload = json.load(response)
            signals[name] = payload["data"]["result"]
        except (OSError, ValueError, KeyError, TypeError):
            signals[name] = None
    return {"observed_at_utc": now(), "signals": signals}


def assess(signals):
    if any(signals.get(name) is None for name in QUERIES):
        return "needs_attention", "metrics_unavailable"
    leases = {}
    roles = {}
    for point in signals["lease"]:
        labels = point["metric"]
        key = (labels["site"], labels.get("pod") or labels.get("instance"))
        value = point["value"][1]
        if value not in {"0", "1"} or leases.setdefault(key, value) != value:
            return "needs_attention", "conflicting_metrics"
    for point in signals["db_role"]:
        key = point["metric"]["db_node"]
        value = point["value"][1]
        if value not in {"0", "1"} or roles.setdefault(key, value) != value:
            return "needs_attention", "conflicting_metrics"
    if set(roles) != set(EXPECTED_DB) or not leases:
        return "needs_attention", "missing_lease_or_database_role"
    active = [site for (site, _), value in leases.items() if value == "1"]
    writable = {node for node, value in roles.items() if value == "0"}
    if len(active) != 1 or len(writable) != 1:
        return "needs_attention", "unexpected_owner_or_primary_count"
    primary = writable.pop()
    site = active.pop()
    if site != EXPECTED_DB[primary]:
        return "needs_attention", "owner_and_primary_disagree"
    for name in ("raw_b_pending", "raw_b_ack_pending"):
        consumers = {point["metric"]["consumer_name"] for point in signals[name]
                     if point["metric"].get("site") == "jammy-b"}
        if consumers != {"archiver", "processor"}:
            return "needs_attention", "missing_raw_b_consumer_metrics"
    return ("site_a_observed" if site == "jammy-a" else "site_b_observed"), primary


def capture(config, target):
    try:
        result = subprocess.run(
            ["/usr/bin/ssh", "-F", str(config), "-T", target, "python3 - sample"],
            input=Path(__file__).read_bytes(), capture_output=True, timeout=26, check=True,
        )
        current = json.loads(result.stdout)
        status, reason = assess(current["signals"])
        return {**current, "status": status, "reason": reason}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return {"observed_at_utc": now(), "status": "needs_attention",
                "reason": "observation_read_failed", "signals": {}}


def publish(folder, current):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    status_path = folder / "status.json"
    with (folder / "watch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            previous = json.loads(status_path.read_text())
        except FileNotFoundError:
            previous = {}
        keys = ("status", "reason")
        changed = any(current[key] != previous.get(key) for key in keys)
        if changed:
            event = {key: current[key] for key in (*keys, "observed_at_utc")}
            with (folder / "events.jsonl").open("a") as stream:
                stream.write(json.dumps(event) + "\n")
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as stream:
            json.dump(current, stream, indent=2)
            stream.write("\n")
        Path(stream.name).replace(status_path)
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sample")
    watch = commands.add_parser("watch")
    watch.add_argument("--ssh-config", type=Path, required=True)
    watch.add_argument("--target", required=True)
    watch.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "sample":
        print(json.dumps(sample()))
        return
    current = capture(args.ssh_config, args.target)
    if publish(args.state_dir, current) and current["status"] == "needs_attention":
        print(json.dumps({key: current[key] for key in ("observed_at_utc", "status", "reason")}))


if __name__ == "__main__":
    main()
