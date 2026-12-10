#!/usr/bin/env python3
import json
import os
import subprocess

OUT = "/var/lib/prometheus/node-exporter/pgbackrest.prom"
TMP = OUT + ".tmp"

lines = [
    "# HELP jammy_pgbackrest_info_ok Whether pgbackrest info succeeded with status code 0 (1=ok, 0=error).",
    "# TYPE jammy_pgbackrest_info_ok gauge",
    "# HELP jammy_pgbackrest_last_success_timestamp_seconds Unix timestamp of last successful pgBackRest backup.",
    "# TYPE jammy_pgbackrest_last_success_timestamp_seconds gauge",
    "# HELP jammy_pgbackrest_last_backup_size_bytes Uncompressed database size of last successful pgBackRest backup.",
    "# TYPE jammy_pgbackrest_last_backup_size_bytes gauge",
    "# HELP jammy_pgbackrest_last_backup_repo_size_bytes Repository size of last successful pgBackRest backup.",
    "# TYPE jammy_pgbackrest_last_backup_repo_size_bytes gauge",
    "# HELP jammy_pgbackrest_backup_unit_failed Whether pgbackrest-backup systemd unit is in failed state (1=failed, 0=ok).",
    "# TYPE jammy_pgbackrest_backup_unit_failed gauge",
]

try:
    raw = subprocess.check_output(["sudo", "-u", "postgres", "pgbackrest", "info", "--output=json"], timeout=30)
    data = json.loads(raw)
except Exception:
    data = []

if not data:
    lines.append("jammy_pgbackrest_info_ok{stanza=\"jammy\"} 0")
else:
    for stanza in data:
        name = stanza.get("name", "jammy")
        ok = 1 if stanza.get("status", {}).get("code") == 0 else 0
        lines.append(f"jammy_pgbackrest_info_ok{{stanza=\"{name}\"}} {ok}")
        latest_all = 0
        by_type = {}
        for b in stanza.get("backup", []):
            if b.get("error"):
                continue
            btype = b.get("type", "unknown")
            stop = int(b.get("timestamp", {}).get("stop", 0))
            info = b.get("info", {})
            size = int(info.get("size", 0))
            rsize = int(info.get("repository", {}).get("size", 0))
            if stop > latest_all:
                latest_all = stop
            if stop >= by_type.get(btype, (0, 0, 0))[0]:
                by_type[btype] = (stop, size, rsize)
        if latest_all > 0:
            lines.append(f"jammy_pgbackrest_last_success_timestamp_seconds{{stanza=\"{name}\",type=\"all\"}} {latest_all}")
        for btype, (stop, size, rsize) in sorted(by_type.items()):
            lines.append(f"jammy_pgbackrest_last_success_timestamp_seconds{{stanza=\"{name}\",type=\"{btype}\"}} {stop}")
            lines.append(f"jammy_pgbackrest_last_backup_size_bytes{{stanza=\"{name}\",type=\"{btype}\"}} {size}")
            lines.append(f"jammy_pgbackrest_last_backup_repo_size_bytes{{stanza=\"{name}\",type=\"{btype}\"}} {rsize}")

for unit in ("pgbackrest-backup@diff.service", "pgbackrest-backup@full.service"):
    res = subprocess.run(["systemctl", "is-failed", unit], capture_output=True, text=True)
    failed = 1 if res.stdout.strip() == "failed" else 0
    lines.append(f"jammy_pgbackrest_backup_unit_failed{{unit=\"{unit}\"}} {failed}")

with open(TMP, "w") as f:
    f.write("\n".join(lines) + "\n")
os.chmod(TMP, 0o644)
os.replace(TMP, OUT)
