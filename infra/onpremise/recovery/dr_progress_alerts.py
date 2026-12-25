#!/usr/bin/env python3
"""Route newly confirmed live recovery steps through the hub's Alertmanager."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import subprocess


PROGRESS = "http://127.0.0.1:18087/ops/dr-progress"
ALERTS = "http://127.0.0.1:9093/api/v2/alerts"
STEPS = {
    "b_lease_acquired": ("B 운영권 인수 확인", "jammy-b"),
    "b_db_primary": ("B 주 DB 확인", "jammy-b"),
    "b_metering_during_a_outage": ("B 계량 저장 확인", "jammy-b"),
    "new_b_commands": ("B 신규 지시 ACK 확인", "jammy-b"),
    "a_db_primary": ("A 주 DB 복귀 확인", "jammy-a"),
    "first_restored_a_device_ack": ("A 복귀 뒤 첫 설비 ACK 확인", "jammy-a"),
    "b_to_a_replay": ("B 원본 복구 대조 확인", "jammy-a"),
    "b1_settlement_readback": ("B1 정산 및 재실행 확인", "jammy-b"),
}
FRESHNESS = timedelta(minutes=5)


def valid_time(value, now):
    if not isinstance(value, str):
        return False
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return stamp.tzinfo is not None and timedelta(0) <= now - stamp <= FRESHNESS


def alerts_for(progress, now):
    trial = progress.get("trial")
    if (
        progress.get("mode") != "live"
        or not isinstance(trial, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", trial)
        or not valid_time(progress.get("observed_at_utc"), now)
    ):
        return []
    alerts = {}
    for step in progress["steps"]:
        key = step.get("step")
        if key not in STEPS or step.get("state") != "confirmed" or not valid_time(step.get("at"), now):
            continue
        title, site = STEPS[key]
        alerts[key] = {
            "labels": {
                "alertname": "JammyDR-" + key,
                "area": "recovery",
                "severity": "info",
                "site": site,
                "trial": trial,
            },
            "annotations": {
                "summary": title,
                "description": f"{trial} 회차의 운영 근거로 확인했습니다. 운영자 콘솔의 재해복구 센터에서 확인할 수 있습니다.",
            },
            "startsAt": step["at"],
            "endsAt": (now + timedelta(minutes=3)).isoformat(),
        }
    return list(alerts.values())


def relay(progress, state_path, now, submit):
    candidates = alerts_for(progress, now)
    with sqlite3.connect(state_path, timeout=10) as database:
        database.execute(
            "CREATE TABLE IF NOT EXISTS delivered (trial TEXT, alert TEXT, PRIMARY KEY(trial, alert))"
        )
        database.execute("BEGIN IMMEDIATE")
        pending = []
        for candidate in candidates:
            labels = candidate["labels"]
            key = (labels["trial"], labels["alertname"])
            cursor = database.execute("INSERT OR IGNORE INTO delivered VALUES (?, ?)", key)
            if cursor.rowcount:
                pending.append(candidate)
        if pending:
            submit(pending)
        return len(pending)


def command(config, target, remote, data=None):
    result = subprocess.run(
        ["/usr/bin/ssh", "-F", str(config), "-T", target, remote],
        input=data, capture_output=True, text=True, check=True, timeout=14,
    )
    return result.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-config", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    progress = json.loads(command(args.ssh_config, args.target, f"curl -fsS --max-time 5 {PROGRESS}"))

    def submit(messages):
        command(args.ssh_config, args.target,
                f"curl -fsS --max-time 5 -H 'Content-Type: application/json' --data-binary @- {ALERTS}",
                json.dumps(messages))

    sent = relay(progress, args.state_dir / "progress-alerts.sqlite", datetime.now(timezone.utc), submit)
    print(json.dumps({"mode": progress.get("mode"), "trial": progress.get("trial"), "accepted": sent}))


if __name__ == "__main__":
    main()
