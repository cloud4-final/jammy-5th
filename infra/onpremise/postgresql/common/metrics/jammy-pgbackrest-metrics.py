#!/usr/bin/env python3
import json
import os
import subprocess

OUT = "/var/lib/prometheus/node-exporter/pgbackrest.prom"
TMP = OUT + ".tmp"
# stanza 이름을 붙여야 [stanza] 칸의 저장소(예: repo3)까지 읽음. B1은 drop-in으로 jammy-b1
STANZA = os.environ.get("PGBR_STANZA", "jammy")

lines = [
    "# HELP jammy_pgbackrest_info_ok Whether pgbackrest info succeeded with status code 0 (1=ok, 0=error).",
    "# TYPE jammy_pgbackrest_info_ok gauge",
    "# HELP jammy_pgbackrest_last_success_timestamp_seconds Unix timestamp of last successful pgBackRest backup.",
    "# TYPE jammy_pgbackrest_last_success_timestamp_seconds gauge",
    "# HELP jammy_pgbackrest_last_backup_size_bytes Uncompressed database size of last successful pgBackRest backup.",
    "# TYPE jammy_pgbackrest_last_backup_size_bytes gauge",
    "# HELP jammy_pgbackrest_last_backup_repo_size_bytes Repository size of last successful pgBackRest backup.",
    "# TYPE jammy_pgbackrest_last_backup_repo_size_bytes gauge",
    "# HELP jammy_pgbackrest_repo_ok Whether each pgBackRest repository reports status ok (1=ok, 0=error).",
    "# TYPE jammy_pgbackrest_repo_ok gauge",
    "# HELP jammy_pgbackrest_repo_last_success_timestamp_seconds Unix timestamp of last successful backup in each repository.",
    "# TYPE jammy_pgbackrest_repo_last_success_timestamp_seconds gauge",
    "# HELP jammy_pgbackrest_backup_unit_failed Whether pgbackrest-backup systemd unit is in failed state (1=failed, 0=ok).",
    "# TYPE jammy_pgbackrest_backup_unit_failed gauge",
]

try:
    raw = subprocess.check_output(["sudo", "-u", "postgres", "pgbackrest", f"--stanza={STANZA}", "info", "--output=json"], timeout=60)
    data = json.loads(raw)
except Exception:
    data = []

if not data:
    lines.append(f"jammy_pgbackrest_info_ok{{stanza=\"{STANZA}\"}} 0")
else:
    for stanza in data:
        name = stanza.get("name", "jammy")
        ok = 1 if stanza.get("status", {}).get("code") == 0 else 0
        lines.append(f"jammy_pgbackrest_info_ok{{stanza=\"{name}\"}} {ok}")
        for r in stanza.get("repo", []):
            rok = 1 if r.get("status", {}).get("code") == 0 else 0
            lines.append(f"jammy_pgbackrest_repo_ok{{stanza=\"{name}\",repo=\"{r.get('key')}\"}} {rok}")
        latest_all = 0
        by_type = {}
        by_repo = {}
        for b in stanza.get("backup", []):
            if b.get("error"):
                continue
            btype = b.get("type", "unknown")
            stop = int(b.get("timestamp", {}).get("stop", 0))
            info = b.get("info", {})
            size = int(info.get("size", 0))
            rsize = int(info.get("repository", {}).get("size", 0))
            rkey = b.get("database", {}).get("repo-key")
            if rkey is not None and stop > by_repo.get(rkey, 0):
                by_repo[rkey] = stop
            if stop > latest_all:
                latest_all = stop
            if stop >= by_type.get(btype, (0, 0, 0))[0]:
                by_type[btype] = (stop, size, rsize)
        if latest_all > 0:
            lines.append(f"jammy_pgbackrest_last_success_timestamp_seconds{{stanza=\"{name}\",type=\"all\"}} {latest_all}")
        for rkey, stop in sorted(by_repo.items()):
            lines.append(f"jammy_pgbackrest_repo_last_success_timestamp_seconds{{stanza=\"{name}\",repo=\"{rkey}\"}} {stop}")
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
