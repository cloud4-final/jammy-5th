"""Manage when the D1 production catalog audit runs."""

import argparse
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

from catalog_audit import check_snapshot


STATE = Path.home() / ".local/state/jammy-d1-catalog-audit"
KST = ZoneInfo("Asia/Seoul")
JOB = "d1-iceberg-catalog-audit"
LEAD = 10
MAX_RUN_SECONDS = 45


def key(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}", value):
        raise argparse.ArgumentTypeError("Use a bounded run or approval ID")
    return value


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None or parsed.microsecond:
        raise argparse.ArgumentTypeError("Use an explicit time zone and whole-second precision")
    return int(parsed.timestamp())


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def now():
    return int(datetime.now(timezone.utc).timestamp())


@contextmanager
def transaction():
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_mode & 0o077:
        raise ValueError("The D1 audit state directory must be private")
    db = sqlite3.connect(STATE / "schedule.sqlite", timeout=5)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
              run_id TEXT PRIMARY KEY, original_at INTEGER NOT NULL, scheduled_at INTEGER NOT NULL,
              deadline INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
              started_at INTEGER, finished_at INTEGER, result TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS moves (
              approval_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
              previous_at INTEGER NOT NULL, requested_at INTEGER NOT NULL, recorded_at INTEGER NOT NULL
            )""")
            yield db
    finally:
        db.close()


def insert_run(db, run_id, at, deadline, *, daily=False):
    query = "INSERT OR IGNORE" if daily else "INSERT"
    db.execute(query + " INTO runs (run_id, original_at, scheduled_at, deadline) VALUES (?, ?, ?, ?)",
               (run_id, at, at, deadline))


def enqueue(run_id, at, deadline):
    current = now()
    if run_id.startswith("daily-") or at % 60 or not current + LEAD <= at <= deadline - MAX_RUN_SECONDS <= current + 86400:
        raise ValueError("Use a non-daily ID and a future minute boundary with time to finish")
    with transaction() as db:
        if db.execute("SELECT 1 FROM runs WHERE state='queued' AND run_id NOT LIKE 'daily-%'").fetchone():
            raise ValueError("An operator-requested audit is already queued")
        insert_run(db, run_id, at, deadline)
    return status(run_id)


def defer(run_id, previous, requested, approval):
    with transaction() as db:
        prior = db.execute("SELECT run_id, previous_at, requested_at FROM moves WHERE approval_id=?", (approval,)).fetchone()
        if prior:
            if tuple(prior) != (run_id, previous, requested):
                raise ValueError("Approval ID has already been used for a different change")
            outcome = "duplicate"
        else:
            current = now()
            if requested % 60 or not current + LEAD <= previous < requested:
                raise ValueError("Deferral must move a future run to a later minute boundary")
            changed = db.execute("""UPDATE runs SET scheduled_at=? WHERE run_id=? AND scheduled_at=?
                AND state='queued' AND deadline >= ?""", (requested, run_id, previous, requested + MAX_RUN_SECONDS))
            if changed.rowcount != 1:
                raise ValueError("Run is no longer queued at the expected time, or would miss its deadline")
            db.execute("INSERT INTO moves VALUES (?, ?, ?, ?, ?)", (approval, run_id, previous, requested, current))
            outcome = "deferred"
    return {"scheduler_ack": outcome, **status(run_id)}


def daily_jobs(db, current):
    local_day = datetime.fromtimestamp(current, KST).date()
    for day in (local_day, local_day + timedelta(days=1)):
        opens = int(datetime.combine(day, time(12, 5), KST).timestamp())
        closes = int(datetime.combine(day, time(14), KST).timestamp())
        if current < closes - MAX_RUN_SECONDS:
            insert_run(db, f"daily-{day}", opens, closes, daily=True)


def tick():
    with transaction() as db:
        current = now()
        daily_jobs(db, current)
        db.execute("UPDATE runs SET state='expired' WHERE state='queued' AND deadline < ?", (current + MAX_RUN_SECONDS,))
        job = db.execute("""SELECT run_id, deadline FROM runs WHERE state='queued' AND scheduled_at<=?
            ORDER BY scheduled_at, run_id LIMIT 1""", (current,)).fetchone()
        if not job:
            return None
        try:
            result = check_snapshot()
            completed = now()
            state = "completed" if completed < job["deadline"] else "late"
        except Exception as error:
            # Commit the failure and leave the current production table untouched.
            result, completed, state = {"error": type(error).__name__, "detail": str(error)[:500]}, now(), "failed"
        db.execute("UPDATE runs SET state=?, started_at=?, finished_at=?, result=? WHERE run_id=?",
                   (state, current, completed, json.dumps(result, sort_keys=True), job["run_id"]))
    return status(job["run_id"])


def status(run_id):
    with transaction() as db:
        job = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        records = db.execute("SELECT * FROM moves WHERE run_id=? ORDER BY recorded_at, approval_id", (run_id,)).fetchall()
    if job is None:
        raise ValueError("No registered D1 audit with this run ID")
    history = [{"approval_id": m["approval_id"], **{field: iso(m[field]) for field in (
        "previous_at", "requested_at", "recorded_at")}} for m in records]
    return {"job": JOB, "run_id": run_id, "state": job["state"], "history": history,
            "result": json.loads(job["result"] or "null"), **{field: iso(job[field]) for field in (
                "original_at", "scheduled_at", "deadline", "started_at", "finished_at") if job[field] is not None}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("tick")
    commands.add_parser("status").add_argument("run_id", type=key)
    queue = commands.add_parser("queue")
    queue.add_argument("run_id", type=key)
    queue.add_argument("at", type=timestamp)
    queue.add_argument("deadline", type=timestamp)
    shift = commands.add_parser("defer")
    shift.add_argument("run_id", type=key)
    shift.add_argument("previous", type=timestamp)
    shift.add_argument("requested", type=timestamp)
    shift.add_argument("approval", type=key)
    args = parser.parse_args()
    try:
        if args.operation == "queue":
            result = enqueue(args.run_id, args.at, args.deadline)
        elif args.operation == "defer":
            result = defer(args.run_id, args.previous, args.requested, args.approval)
        elif args.operation == "status":
            result = status(args.run_id)
        else:
            result = tick()
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    if result is not None:
        print(json.dumps(result, sort_keys=True))
    return int(args.operation == "tick" and bool(result) and result["state"] != "completed")


if __name__ == "__main__":
    raise SystemExit(main())
