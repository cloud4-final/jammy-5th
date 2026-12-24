"""Checkpoint two approved replay stages without repeating an uncertain write."""

from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


SHA256 = re.compile(r"[a-f0-9]{64}")
MAX_JOB_BATCHES = 120


class Blocked(ValueError):
    """Evidence failed a safety check and no further write is allowed."""


class Driver:
    """Local, explicitly selected adapter with JSON stdin/stdout and no shell."""

    def __init__(self, path):
        self.path = Path(path).resolve(strict=True)
        self.files = [self.path]
        if self.path.name == "recovery_driver.py":
            self.files.extend(self.path.with_name(name) for name in (
                "recovery_apply.py", "recovery_b1.py", "recovery_jobs.py", "recovery_seal.py",
                "recovery_storage.py", "recovery_write.py", "plan-archive-recovery.py"))
        self.identity = self.checksum()

    def checksum(self):
        digests = [hashlib.sha256(file.read_bytes()).hexdigest() for file in self.files]
        return digests[0] if len(digests) == 1 else hashlib.sha256("".join(digests).encode()).hexdigest()

    def call(self, operation, request):
        if self.checksum() != self.identity:
            raise Blocked("운영 연동 프로그램이 실행 중 변경됐습니다.")
        try:
            result = subprocess.run([str(self.path), operation], input=json.dumps(request), text=True,
                                    capture_output=True, timeout=300, check=True)
            reply = json.loads(result.stdout)
            if not isinstance(reply, dict):
                raise ValueError()
            return reply
        except (subprocess.SubprocessError, OSError, ValueError) as error:
            raise Blocked(f"{operation}: 응답을 확인할 수 없습니다.") from error


def save(path, state):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            json.dump(state, file, ensure_ascii=False, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
            tmp.replace(path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)


def selected_batches(result):
    replay = result["selected_replay"]
    groups = replay["selections"]
    if any(group["stream"] != "raw-b" or not 1 <= len(group["batches"]) <= MAX_JOB_BATCHES
           for group in groups):
        raise Blocked("raw-b 선택 목록의 스트림 또는 배치 수가 다릅니다.")
    rows = [row for group in groups for row in group["batches"]]
    seq = [row["seq"] for row in rows]
    first, last = result["raw_b_sequence_range"]
    if (not rows or len(rows) != replay["batch_count"] or seq != result["fully_missing_sequences"]
            or seq != sorted(set(seq)) or any(type(n) is not int or not first <= n <= last for n in seq)
            or len({row["batch_id"] for row in rows}) != len(rows)
            or not SHA256.fullmatch(replay["source_manifest_sha256"])
            or any(not row["batch_id"] or not SHA256.fullmatch(row["sha256"])
                   or type(row["events"]) is not int or row["events"] <= 0 for row in rows)):
        raise Blocked("승인 계획의 배치 ID, 순번, 원본 해시 또는 개수가 일치하지 않습니다.")
    return rows


class Recovery:
    def __init__(self, path, plan, digest, driver):
        self.path, self.plan, self.digest, self.driver = path, plan, digest, driver
        self.result = plan["result"]
        self.epoch = self.result["a_lease_epoch"]
        if type(self.epoch) is not int or self.epoch < 1:
            raise Blocked("검증된 A epoch가 필요합니다.")
        self.identity = {"plan_sha256": digest, "a_lease_epoch": self.epoch, "driver_sha256": driver.identity}
        self.state = json.loads(path.read_text()) if path.exists() else {
            "identity": self.identity, "approvals": {}, "completed": {}, "inflight": None,
        }
        if self.state["identity"] != self.identity:
            raise Blocked("실행 기록의 계획, 연동 프로그램 또는 A epoch가 바뀌었습니다.")

    def call(self, operation, **values):
        return self.driver.call(operation, {**values, **self.identity, "plan": self.plan})

    def gate(self):
        facts = self.call("a_ready")
        if (facts.get("holder") != "A" or facts.get("lease_epoch") != self.epoch
                or facts.get("ingest_ready") is not True or facts.get("db_writable") is not True):
            raise Blocked("A lease, epoch, ingest Ready 또는 쓰기 가능 여부가 바뀌었습니다.")

    def dedupe_ok(self, batches, now):
        ack = self.call("dedupe_ok", batches=batches)
        receipt = ack.get("processed_at", {})
        ids = {row["batch_id"] for row in batches}
        if not isinstance(receipt, dict) or set(receipt) != ids or ack.get("consumer") != "processor":
            raise Blocked("A DB에서 모든 선택 배치의 processor 중복 방지 기록을 확인해야 합니다.")
        for item in receipt.values():
            stamp = datetime.fromisoformat(item.replace("Z", "+00:00"))
            if stamp.utcoffset() is None or not now - timedelta(hours=22) <= stamp <= now:
                raise Blocked("A DB 중복 방지 기록이 22시간 범위 밖입니다.")

    def storage(self, group, batches):
        facts = self.call("storage", group=group, batches=batches)
        expected = {row["batch_id"]: row["sha256"] for row in batches}
        observed = facts.get("verified_batches")
        if (type(observed) is not dict or not observed.keys() <= expected.keys()
                or any(expected[key] != item for key, item in observed.items())
                or facts.get("conflicts") != 0 or facts.get("duplicates") != 0):
            raise Blocked("영수증 또는 Garage 파일에 본문 불일치·중복이 있습니다.")
        summary = facts.get("summary_sha256", "")
        if not SHA256.fullmatch(summary):
            raise Blocked("대상 분의 summary_1m count·sum 근거가 없습니다.")
        return observed == expected, bool(observed), summary

    def replay(self, group, batches):
        self.gate()
        complete, partial, before = self.storage(group, batches)
        done = self.state["completed"]
        if group in done:
            if not complete:
                raise Blocked("완료했던 묶음의 저장 또는 영수증을 다시 확인할 수 없습니다.")
            return
        inflight = self.state["inflight"]
        if inflight:
            if inflight["group"] != group or not complete or before != inflight["summary_sha256"]:
                raise Blocked("이전 쓰기 결과가 불확실합니다. 영수증과 Garage부터 확인하고 새 계획을 만드세요.")
        else:
            if complete or partial:
                raise Blocked("계획 이후 대상 배치가 저장됐습니다. 현재 저장본으로 다시 계획하세요.")
            self.dedupe_ok(batches, datetime.now(timezone.utc))
            self.state["inflight"] = {"group": group, "summary_sha256": before}
            save(self.path, self.state)
            self.gate()
            self.call("replay", group=group, batches=batches)
            complete, _, after = self.storage(group, batches)
            if not complete or before != after:
                raise Blocked("Garage 저장 대조 또는 summary_1m 불변 검증에 실패했습니다.")
        done[group] = {"batches": len(batches), "summary_sha256": before}
        self.state["inflight"] = None
        save(self.path, self.state)

    def finish(self):
        self.gate()
        original = self.result["sha256"]["a_seal"]
        result = self.call("inspect_seal")
        if result.get("old_seal_sha256", "") != original:
            raise Blocked("기존 A 봉인 해시가 달라졌습니다.")
        if result.get("status") == "missing":
            self.state["sealing"] = True
            save(self.path, self.state)
            self.gate()
            self.call("seal")
            result = self.call("inspect_seal")
        checksum = result.get("seal_sha256", "")
        if (result.get("status") != "verified" or result.get("old_seal_sha256", "") != original
                or not SHA256.fullmatch(checksum)):
            raise Blocked("복구 결과 봉인이나 기존 봉인 보존을 확인할 수 없습니다.")
        proof = self.call("verify_b1", seal_sha256=checksum, marker_sha256=result.get("marker_sha256", {}))
        if (proof.get("status") != "b1_recovery_verified" or proof.get("seal_sha256") != checksum
                or proof.get("events") != self.result.get("source_profiles", {}).get("solar", {}).get("rows", self.result["source_events"]) or proof.get("duplicates") != 0):
            raise Blocked("B1 읽기 결과가 승인한 입력 범위·봉인과 일치하지 않습니다.")
        self.gate()
        self.call("record_receipt", proof=proof)
        self.state.update(status="b1_recovery_verified", seal_sha256=checksum)
        save(self.path, self.state)

    def check_write_backend(self):
        readiness = self.call("write_ready")
        if readiness.get("status") != "ready":
            missing = ", ".join(readiness.get("missing_configuration", []))
            detail = missing or readiness.get("missing_or_unreadable_ref") or readiness.get("reason")
            suffix = f" ({detail})" if detail else ""
            raise Blocked("운영 재주입·봉인·B1 연동이 모두 준비된 뒤 실행하세요." + suffix)

    def apply(self, stage):
        if stage == "rest" and "first" not in self.state["completed"]:
            raise Blocked("첫 1배치 저장 검증을 끝낸 뒤 rest 승인을 받으세요.")
        if self.state.get("status") == "b1_recovery_verified":
            self.gate()
            return "b1_recovery_verified"
        rows = selected_batches(self.result)
        if not self.state["completed"] and not self.state["inflight"]:
            archived = self.call("b_archive").get("status")
            if archived == "not_needed_b_sealed":
                return archived
            if archived != "verified_incomplete":
                raise Blocked("AWS B 원본이 실제로 미봉인·일부 누락인 상태인지 검증하지 못했습니다.")
        self.check_write_backend()
        self.gate()
        self.state["approvals"].setdefault(stage, datetime.now(timezone.utc).isoformat())
        save(self.path, self.state)

        if stage == "first":
            if "first" not in self.state["completed"] and not self.state["inflight"]:
                self.dedupe_ok(rows, datetime.now(timezone.utc))
                self.gate()
                self.call("record_plan")
            self.replay("first", rows[:1])
            self.state["status"] = "first_verified"
            save(self.path, self.state)
            return "first_verified"

        self.replay("first", rows[:1])
        for offset in range(1, len(rows), MAX_JOB_BATCHES):
            self.replay(f"rest-{1 + (offset - 1) // MAX_JOB_BATCHES}", rows[offset:offset + MAX_JOB_BATCHES])
        if self.state.get("sealing") and self.call("inspect_seal").get("status") != "verified":
            raise Blocked("이전 봉인 요청 결과가 불확실합니다. 봉인 키부터 확인하세요.")
        self.finish()
        return self.state["status"]


def apply(directory, plan, digest, approval, stage, driver):
    if approval != digest:
        raise Blocked("승인 해시가 저장된 계획 SHA-256과 다릅니다.")
    result = plan["result"]
    if result["status"] == "not_needed_b_sealed":
        return "not_needed_b_sealed"
    if (result["status"] not in {"prepare_initial_archive", "prepare_supplement"}
            or result["partially_present_sequences"] or result["conflicting_event_ids"]
            or result["duplicate_event_ids"]):
        raise Blocked("승인 가능한 완전 누락 계획이 필요합니다.")
    with (directory / "apply.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return Recovery(directory / "state.json", plan, digest, driver).apply(stage)
