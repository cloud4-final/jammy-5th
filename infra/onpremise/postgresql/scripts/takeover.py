#!/usr/bin/env python3
"""B2 반자동 인수: 사전 점검 → lease 인수 → db-b2 승격 → B dispatcher 기동 → 사후 확인.

기본은 dry-run(명령만 출력, 아무것도 실행하지 않음).
  --standby-only  장애 전 B dispatcher 설정과 Helm 기동 차이만 확인한다.
  --check-only  읽기 전용 사전 점검만 실제로 실행
  --return-check <JSON>  로컬 상태 파일로 A 승격 전 또는 재주입 전 조건 판정
  --execute     전체 실행. 바꾸는 단계마다 'yes' 입력을 받는다.

비밀값은 받지 않는다. DB 접속은 libpq 환경(PGSERVICE 등), AWS는 프로필·역할, kube는 context 이름만 쓴다.
Python 3.9 표준 라이브러리만 사용한다.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

EXIT_OK, EXIT_PRECHECK, EXIT_ABORT, EXIT_STEP, EXIT_POST = 0, 3, 4, 5, 6


class Stop(Exception):
    def __init__(self, code, step, reason, rollback=None):
        super().__init__(reason)
        self.code, self.step, self.reason, self.rollback = code, step, reason, rollback or []


def now():
    return datetime.now(timezone.utc)


def iso(t):
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Run:
    """명령 실행과 증거 기록."""

    def __init__(self, args, out_dir):
        self.a = args
        self.mode = "dry-run"
        if args.standby_only:
            self.mode = "standby-only"
        elif args.check_only:
            self.mode = "check-only"
        elif args.return_check:
            self.mode = "return-check"
        elif args.execute:
            self.mode = "execute"
        self.out = out_dir
        self.events = []
        self.print_only = False
        self.step, self.rollback = "precheck", []
        self.log = (out_dir / "events.jsonl").open("a") if out_dir else None
        self.env = dict(os.environ)
        if args.b2_pg_service:
            self.env["PGSERVICE"] = args.b2_pg_service

    def event(self, step, name, **data):
        rec = {"ts": iso(now()), "test_id": self.a.test_id, "mode": self.mode, "step": step, "event": name, **data}
        if self.a.return_check:
            rec["return_stage"] = self.a.return_stage
        self.events.append(rec)
        if self.log:
            self.log.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.log.flush()
        return rec

    def fail_code(self):
        return EXIT_PRECHECK if self.step == "precheck" else EXIT_STEP

    def begin(self, step, rollback):
        self.step, self.rollback = step, rollback

    def say(self, msg=""):
        print(msg, flush=True)

    def cmd(self, argv, *, mutating=False, timeout=30, check=True, private_output=False):
        shown = " ".join(shlex.quote(x) for x in argv)
        if self.mode == "dry-run" or self.print_only or (mutating and self.mode != "execute"):
            self.say(f"    [{'바꿈' if mutating else '읽기'}·미실행] {shown}")
            return None
        self.say(f"    $ {shown}")
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=self.env)
        except FileNotFoundError:
            raise Stop(EXIT_PRECHECK, self.step, f"명령을 찾을 수 없음: {argv[0]}", self.rollback)
        except subprocess.TimeoutExpired:
            if check:
                raise Stop(self.fail_code(), self.step, f"{timeout}초 안에 끝나지 않음: {shown}", self.rollback)
            return None
        if p.returncode != 0 and check:
            err = [] if private_output else (p.stderr or p.stdout).strip().splitlines()
            raise Stop(self.fail_code(), self.step,
                       f"명령 실패(rc={p.returncode}): {shown}" + (f" :: {err[-1]}" if err else ""), self.rollback)
        return p.stdout if p.returncode == 0 else None

    # --- 도구별 래퍼 -------------------------------------------------------
    def kubectl(self, ctx, *rest, **kw):
        return self.cmd(["kubectl", "--context", ctx, *rest], **kw)

    def psql(self, sql, **kw):
        return self.cmd(["psql", "-X", "-At", "-F", "|", "-v", "ON_ERROR_STOP=1", "-c", sql], **kw)

    def aws(self, *rest, **kw):
        base = ["aws", "--region", self.a.aws_region, "--output", "json"]
        if self.a.aws_profile:
            base += ["--profile", self.a.aws_profile]
        return self.cmd(base + list(rest), **kw)

    def lease_ctl(self, *rest, **kw):
        if not self.a.lease_ctl:
            if self.mode == "execute":
                raise Stop(EXIT_PRECHECK, "lease", "--lease-ctl(인프라 저장소 lease_ctl.py 실행 명령)이 없음")
            return self.cmd(["<lease_ctl.py>"] + list(rest), mutating=True)
        return self.cmd(shlex.split(self.a.lease_ctl) + list(rest), **kw)

    def confirm(self, step, what, rollback):
        if self.mode != "execute":
            return
        self.say(f"\n  ▶ {what}")
        for r in rollback:
            self.say(f"    되돌리기: {r}")
        self.say("    계속하려면 yes 입력: ")
        try:
            ans = input().strip()
        except EOFError:
            ans = ""
        self.event(step, "confirm", answer=ans)
        if ans != "yes":
            raise Stop(EXIT_ABORT, step, f"운영자가 중단함(입력: {ans!r})", rollback)


# --- 조회 --------------------------------------------------------------------

def dispatcher_name(a):
    return f"{a.release}-dispatcher"


def get_lease(r):
    key = json.dumps({r.a.lease_key_name: {"S": r.a.lease_key}})
    out = r.aws("dynamodb", "get-item", "--table-name", r.a.lease_table, "--key", key, "--consistent-read")
    if out is None:
        return None
    item = (json.loads(out or "{}") or {}).get("Item") or {}
    if not item:
        raise Stop(EXIT_PRECHECK, "lease", "lease 항목이 없음(lease_ctl.py init 전이거나 키가 다름)")
    return {"holder": item.get("holder", {}).get("S"),
            "epoch": int(item.get("epoch", {}).get("N", "0")),
            "expires_at": int(item.get("expires_at", {}).get("N", "0"))}


def deploy_json(r, ctx):
    out = r.kubectl(ctx, "-n", r.a.namespace, "get", "deploy", dispatcher_name(r.a), "-o", "json")
    return None if out is None else json.loads(out)


def env_of(dep):
    env = {}
    for c in dep["spec"]["template"]["spec"].get("containers", []):
        for e in c.get("env", []) or []:
            env[e["name"]] = e.get("value") if "value" in e else "<valueFrom>"
    return env


def helm_command(a):
    return ["helm", "--kube-context", a.b_context, "--namespace", a.namespace]


def helm_upgrade(a):
    return helm_command(a) + [
        "upgrade", a.release, a.chart or "<검토한 B 차트 경로>", "--reuse-values",
        "--set", f"dispatcher.replicas={a.replicas}", "--server-side=false", "--no-hooks",
        "--wait=watcher", "--timeout", f"{a.ready_timeout}s",
    ]


def deployed_revision(r):
    out = r.cmd(helm_command(r.a) + ["status", r.a.release, "-o", "json"], private_output=True)
    if out is None:
        return None
    release = json.loads(out)
    revision = release.get("version")
    if release.get("info", {}).get("status") != "deployed" or not isinstance(revision, int) or revision < 1:
        raise Stop(r.fail_code(), r.step, "B Helm release가 deployed 상태가 아님", r.rollback)
    return revision


def is_replica_only_change(current, proposed, name, replicas):
    """Compare the stored and proposed manifests for the pinned chart."""
    def documents(manifest):
        return Counter(doc.strip() for doc in re.split(r"(?m)^---[ \t]*$", manifest) if doc.strip())

    previous = documents(current)
    deployment = [doc for doc in previous if "\nkind: Deployment\n" in doc
                  and f"\nmetadata:\n  name: {name}\n" in doc]
    if len(deployment) != 1 or previous[deployment[0]] != 1:
        return False
    old = deployment[0]
    new, changed = re.subn(r"(?m)^(spec:\n  replicas: )0$", rf"\g<1>{replicas}", old)
    if changed != 1:
        return False
    del previous[old]
    previous[new] += 1
    return previous == documents(proposed)


def precheck_helm(r):
    a = r.a
    revision = deployed_revision(r)
    current = r.cmd(helm_command(a) + ["get", "manifest", a.release], private_output=True)
    proposed = r.cmd(helm_upgrade(a) + ["--dry-run=server", "--hide-secret", "-o", "json"],
                     timeout=a.ready_timeout + 10, private_output=True)
    if current is None or proposed is None:
        return
    release = json.loads(proposed)
    if release.get("version") != revision + 1:
        raise Stop(EXIT_PRECHECK, "precheck", "B Helm dry-run 기준 revision이 달라짐")
    if not is_replica_only_change(current, release.get("manifest", ""), dispatcher_name(a), a.replicas):
        raise Stop(EXIT_PRECHECK, "precheck", "Helm 렌더에 B dispatcher replicas 0 → 1 외 변경이 있음")
    r.standby_revision = revision
    r.event("precheck", "helm_replica_only", standby_revision=revision, replicas=a.replicas)


def b2_status(r):
    out = r.psql("SELECT pg_is_in_recovery(), pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn(), "
                 "COALESCE(pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn()), -1), "
                 "COALESCE(extract(epoch FROM now() - pg_last_xact_replay_timestamp()), -1), "
                 "(SELECT COALESCE(max(status), 'none') FROM pg_stat_wal_receiver)")
    if out is None:
        return None
    f = out.strip().splitlines()[0].split("|")
    return {"in_recovery": f[0] == "t", "receive_lsn": f[1] or None, "replay_lsn": f[2] or None,
            "gap_bytes": float(f[3]), "replay_age_s": float(f[4]), "receiver": f[5]}


def lease_rows(r):
    out = r.psql("SELECT site_id, holder, epoch, fenced, "
                 "extract(epoch FROM now() - renewed_at) FROM jammy.site_lease_state ORDER BY site_id")
    if out is None:
        return None
    rows = {}
    for line in out.strip().splitlines():
        s, h, e, f, age = line.split("|")
        rows[s] = {"holder": h == "t", "epoch": int(e), "fenced": f == "t", "age_s": round(float(age), 1)}
    return rows


# --- 단계 --------------------------------------------------------------------

def check_b_standby(r):
    a, step = r.a, "precheck"

    ctxs = r.cmd(["kubectl", "config", "get-contexts", "-o", "name"])
    if ctxs is not None and a.b_context not in ctxs.split():
        raise Stop(EXIT_PRECHECK, step, f"kube context '{a.b_context}'가 없음")
    dep = deploy_json(r, a.b_context)
    if dep is not None:
        env = env_of(dep)
        site = dep["spec"]["template"]["metadata"].get("labels", {}).get("jammy.io/site")
        metadata = dep.get("metadata", {})
        annotations = metadata.get("annotations", {})
        volumes = dep["spec"]["template"]["spec"].get("volumes", [])
        checks = [
            (site == a.b_site_id, f"Pod 라벨 jammy.io/site={site!r}, 기대 {a.b_site_id!r} → B 클러스터가 아님"),
            (env.get("LEASE_HOLDER") == a.b_holder, f"LEASE_HOLDER={env.get('LEASE_HOLDER')!r}, 기대 {a.b_holder!r}"),
            (env.get("LEASE_MODE") == "dynamodb", f"LEASE_MODE={env.get('LEASE_MODE')!r}, 기대 'dynamodb'"),
            (env.get("LEASE_AUTO_ACQUIRE") == "false", f"LEASE_AUTO_ACQUIRE={env.get('LEASE_AUTO_ACQUIRE')!r}, 기대 'false'"),
            (bool(env.get("PLANT_GATEWAY_URL")), "PLANT_GATEWAY_URL이 비어 있음 → B dispatcher가 설비로 못 보냄"),
            ((dep["spec"].get("replicas") or 0) == 0, f"B dispatcher replicas={dep['spec'].get('replicas')} (대기 상태 0이어야 함)"),
            (annotations.get("meta.helm.sh/release-name") == a.release
             and annotations.get("meta.helm.sh/release-namespace") == a.namespace
             and metadata.get("labels", {}).get("app.kubernetes.io/managed-by") == "Helm",
             "B dispatcher의 Helm 소유권이 일치하지 않음"),
            (bool(env.get("AWS_CONFIG_FILE")) and any(v.get("name") == "dispatcher-aws-cert"
               and v.get("secret", {}).get("secretName") for v in volumes),
             "B dispatcher의 Roles Anywhere 설정과 인증서 Secret 참조를 대기 리비전에 먼저 반영해야 함"),
            (bool(env.get("SQS_QUEUE_URL")), "B dispatcher에 SQS_QUEUE_URL이 없음"),
        ]
        if a.expected_plant_gateway_url:
            gateway = env.get("PLANT_GATEWAY_URL") or ""
            checks.append((gateway.rstrip("/") == a.expected_plant_gateway_url.rstrip("/"),
                           "PLANT_GATEWAY_URL이 합의한 B 설비 게이트웨이와 일치하지 않음"))
        for ok, why in checks:
            if not ok:
                raise Stop(EXIT_PRECHECK, step, why)
        r.event(step, "b_cluster_ok", context=a.b_context, site=site)
    precheck_helm(r)


def precheck(r):
    a, step = r.a, "precheck"
    r.say("\n[1/5] 사전 점검 (읽기 전용)")
    r.event(step, "t_precheck_start")
    check_b_standby(r)

    # (2) lease: A가 들고 있고 만료+유예가 지났는가
    lease = get_lease(r)
    if lease is not None:
        left = lease["expires_at"] + a.grace - int(time.time())
        r.event(step, "lease_seen", **lease)
        if lease["holder"] == a.b_holder:
            raise Stop(EXIT_PRECHECK, step, f"lease가 이미 {a.b_holder}(epoch {lease['epoch']}) → 인수할 것이 없음")
        if lease["holder"] != a.a_holder:
            raise Stop(EXIT_PRECHECK, step, f"lease holder가 예상 밖: {lease['holder']!r}")
        if left > 0:
            raise Stop(EXIT_PRECHECK, step, f"A lease가 아직 유효(만료+{a.grace}초까지 {left}초 남음) → A 장애로 판정하지 않음")
        r.lease_before = lease

    # (3) A가 멈췄는가: A 클러스터가 보이면 dispatcher Ready 0이어야 함
    if a.a_context:
        dep_a = None
        try:
            out = r.kubectl(a.a_context, "-n", a.namespace, "get", "deploy", dispatcher_name(a), "-o", "json",
                            timeout=10, check=False)
            dep_a = json.loads(out) if out else None
        except Stop:
            dep_a = None
        if r.mode != "dry-run":
            if dep_a is None:
                r.event(step, "a_cluster_unreachable")
                r.say("    A 클러스터 조회 불가 → A 정지의 증거는 아님. 운영자 확인(--confirm-a-fenced)으로 판단")
            elif (dep_a.get("status", {}).get("readyReplicas") or 0) > 0:
                raise Stop(EXIT_PRECHECK, step, f"A dispatcher Ready {dep_a['status']['readyReplicas']}개 → A가 아직 살아 있음")
            else:
                r.event(step, "a_dispatcher_ready_0")

    # (4) B2: 아직 standby이고 받은 WAL을 다 적용했는가
    st = b2_status(r)
    if st is not None:
        for _ in range(max(1, a.replay_wait // 2)):
            if st["gap_bytes"] <= a.max_replay_gap:
                break
            time.sleep(2)
            st = b2_status(r)
        r.event(step, "b2_status", **st)
        if not st["in_recovery"]:
            raise Stop(EXIT_PRECHECK, step, "db-b2가 이미 primary(pg_is_in_recovery=false) → 이중 primary 위험, 중단")
        if st["receive_lsn"] is None:
            raise Stop(EXIT_PRECHECK, step, "db-b2가 WAL을 받은 기록이 없음(receive LSN 없음)")
        if st["gap_bytes"] > a.max_replay_gap:
            raise Stop(EXIT_PRECHECK, step, f"받은 WAL 중 미적용 {int(st['gap_bytes'])}바이트 > 허용 {a.max_replay_gap}")
        rows = lease_rows(r) or {}
        ra = rows.get(a.a_site_id)
        r.event(step, "a_lease_state_on_b2", row=ra)
        if ra and ra["holder"] and ra["age_s"] <= a.fence_seconds:
            raise Stop(EXIT_PRECHECK, step, f"B2에 복제된 A lease 갱신이 {ra['age_s']}초 전 → A가 최근까지 살아 있었음")

    # (5) 사람 확인: A 쓰기·설비 전송 중단 증거
    if r.mode == "execute" and not a.confirm_a_fenced:
        raise Stop(EXIT_PRECHECK, step, "--confirm-a-fenced \"<증거>\"가 없음. A writeFence가 꺼져 있어 lease만으로 A 쓰기 중단을 보장하지 못함")
    if a.confirm_a_fenced:
        r.event(step, "a_fenced_confirmed", evidence=a.confirm_a_fenced)
    r.event(step, "t_fenced")
    r.say("    사전 점검 통과" if r.mode != "dry-run" else "    (dry-run: 위 명령으로 점검)")


def take_lease(r):
    a, step = r.a, "lease"
    r.say("\n[2/5] lease 인수 (AWS operator 역할·MFA 필요)")
    epoch = getattr(r, "lease_before", {}).get("epoch")
    rollback = [f"{a.lease_ctl or 'lease_ctl.py'} switch --holder {a.b_holder} --to {a.a_holder} --epoch <새 epoch>  (A 복귀 시)"]
    r.begin(step, rollback)
    r.confirm(step, f"lease를 {a.a_holder} → {a.b_holder}로 넘김 (현재 epoch {epoch})", rollback)
    r.lease_ctl("show")
    r.lease_ctl("takeover", "--to", a.b_holder, "--epoch", str(epoch if epoch is not None else "<show의 epoch>"),
                "--reason", a.reason, mutating=True, timeout=60)
    if r.mode == "execute":
        after = get_lease(r)
        if after["holder"] != a.b_holder or after["epoch"] != epoch + 1:
            raise Stop(EXIT_STEP, step, f"인수 뒤 lease가 기대와 다름: {after} (기대 holder {a.b_holder}, epoch {epoch + 1})", rollback)
        r.lease_after = after
        r.event(step, "t_lease_b", **after)
    return rollback


def promote(r, prior):
    a, step = r.a, "promote"
    r.say("\n[3/5] db-b2 승격")
    rollback = ["승격은 되돌릴 수 없음. A 쪽은 B2 기준으로 재동기화(pg_rewind·재구축) — 현서님 원복 절차"] + prior
    r.begin(step, rollback)
    r.confirm(step, "db-b2를 primary로 승격(pg_promote)", rollback)
    r.psql(f"SELECT pg_promote(true, {a.promote_wait})", mutating=True, timeout=a.promote_wait + 10)
    if r.mode == "execute":
        st = b2_status(r)
        ro = (r.psql("SHOW transaction_read_only") or "").strip()
        if st["in_recovery"] or ro != "off":
            raise Stop(EXIT_STEP, step, f"승격 확인 실패(in_recovery={st['in_recovery']}, read_only={ro})", rollback)
        r.event(step, "t_promoted", **st)
    return rollback


def start_dispatcher(r, prior):
    a, step = r.a, "dispatcher"
    r.say("\n[4/5] B dispatcher Helm 기동")
    name = dispatcher_name(a)
    revision = getattr(r, "standby_revision", "<사전 점검의 대기 리비전>")
    rollback = [shlex.join(helm_command(a) + [
        "rollback", a.release, str(revision), "--server-side=false", "--no-hooks",
        "--wait=watcher", "--timeout", f"{a.ready_timeout}s",
    ])] + prior
    r.begin(step, rollback)
    r.confirm(step, f"B {name} replicas 0 → {a.replicas} (Helm)", rollback)
    current_revision = deployed_revision(r)
    if current_revision is not None and current_revision != revision:
        raise Stop(EXIT_STEP, step, "사전 점검 이후 B Helm 리비전 변경. 배포 상태를 다시 대조해야 함", prior)
    r.cmd(helm_upgrade(a), mutating=True, timeout=a.ready_timeout + 15, private_output=True)
    r.kubectl(a.b_context, "-n", a.namespace, "rollout", "status", f"deploy/{name}",
              f"--timeout={a.ready_timeout}s", timeout=a.ready_timeout + 10)
    if r.mode == "execute":
        r.event(step, "t_dispatcher_ready", replicas=a.replicas, helm_revision=deployed_revision(r))
    return rollback


def postcheck(r, prior):
    a, step = r.a, "post"
    r.say("\n[5/5] 사후 확인")
    r.begin(step, prior)
    lease = get_lease(r)
    want = getattr(r, "lease_after", {}).get("epoch")
    if r.mode == "execute":
        if lease["holder"] != a.b_holder or lease["epoch"] != want:
            raise Stop(EXIT_POST, step, f"lease가 바뀜: {lease}", prior)
    row = None
    deadline = time.time() + a.post_wait
    while True:
        rows = lease_rows(r)
        if rows is None:
            break
        row = rows.get(a.b_site_id)
        if row and row["holder"] and not row["fenced"] and row["epoch"] == want and row["age_s"] <= a.fence_seconds:
            break
        if time.time() >= deadline:
            raise Stop(EXIT_POST, step, f"{a.post_wait}초 안에 B dispatcher가 lease 상태를 쓰지 않음: {row}", prior)
        time.sleep(2)
    if r.mode == "execute":
        r.event(step, "b_lease_state", row=row)
    counts = r.psql(f"SELECT status, count(*) FROM jammy.commands WHERE epoch = {int(want) if want else 0} GROUP BY status")
    if a.sqs_queue_url:
        q = r.aws("sqs", "get-queue-attributes", "--queue-url", a.sqs_queue_url, "--attribute-names",
                  "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible")
        if q:
            r.event(step, "sqs_depth", **json.loads(q).get("Attributes", {}))
    if r.mode == "execute":
        r.event(step, "commands_new_epoch", rows=(counts or "").strip().splitlines())
        r.event(step, "t_postcheck")
    r.say("    다음은 사람 확인: SQS 보관분 첫 설비 ACK 시각(t_first_ack), 전환 후 새 AWS 지시 ACK(t_live_ack)")


def wal_position(lsn):
    """PostgreSQL pg_lsn의 두 32비트 16진수 부분을 바이트 위치로 읽는다."""
    if not isinstance(lsn, str) or not re.fullmatch(r"[0-9A-Fa-f]{1,8}/[0-9A-Fa-f]{1,8}", lsn):
        raise ValueError("invalid PostgreSQL LSN")
    high, low = lsn.split("/")
    return int(high, 16) << 32 | int(low, 16)


def check_before_promotion(r, snapshot, step):
    a_db = snapshot["a_db"]
    b_db = snapshot.get("b_db")
    app_pods = snapshot.get("a_app_pods")
    app_names = ("dispatcher", "processor", "instruction-api")
    if not a_db["in_recovery"] or not a_db["transaction_read_only"]:
        raise Stop(EXIT_PRECHECK, step, "승격 전 A DB의 읽기 전용 standby 상태를 확인해야 함")
    if not isinstance(app_pods, dict) or any(
        type(app_pods.get(app)) is not int or app_pods[app] < 0 for app in app_names
    ):
        raise Stop(EXIT_PRECHECK, step, "A dispatcher·processor·instruction-api의 Pod 수가 필요함")
    active = [app for app in app_names if app_pods[app] > 0]
    if active:
        r.event(step, "a_apps_before_promote", apps=active)
        raise Stop(EXIT_PRECHECK, step, f"A DB 승격 전에 A 앱 Pod가 남아 있음: {', '.join(active)}")
    if not isinstance(b_db, dict) or b_db.get("writes_blocked") is not True:
        raise Stop(EXIT_PRECHECK, step, "B DB 쓰기 차단이 확인되지 않음")
    if snapshot.get("same_wal_history") is not True:
        raise Stop(EXIT_PRECHECK, step, "A와 B의 WAL 이력이 같은지 확인되지 않음")

    uses_checkpoint = "shutdown_checkpoint_lsn" in b_db
    if uses_checkpoint and "final_lsn" in b_db:
        raise Stop(EXIT_PRECHECK, step, "B 최종 WAL과 종료 체크포인트 중 하나만 지정해야 함")
    lsn_key = "shutdown_checkpoint_lsn" if uses_checkpoint else "final_lsn"
    b_boundary, a_replay_lsn = b_db.get(lsn_key), a_db.get("replay_lsn")
    try:
        b_position, a_position = wal_position(b_boundary), wal_position(a_replay_lsn)
    except ValueError as error:
        raise Stop(EXIT_PRECHECK, step, "B 최종 WAL과 A WAL 재생 위치가 유효한 pg_lsn이어야 함") from error
    if b_position == 0 or a_position == 0:
        raise Stop(EXIT_PRECHECK, step, "WAL 위치 0/0으로는 복제 반영 상태를 확인할 수 없음")
    gap = b_position - a_position
    r.event(step, "return_wal_positions", **{f"b_{lsn_key}": b_boundary},
            a_replay_lsn=a_replay_lsn, gap_bytes=gap)
    if gap > 0:
        raise Stop(EXIT_PRECHECK, step, f"A에 아직 {gap}바이트 WAL이 미반영됨")
    if gap < 0 and not uses_checkpoint:
        raise Stop(EXIT_PRECHECK, step, "A의 WAL 재생 위치가 B 최종 위치보다 앞섬. 같은 회차의 증거를 다시 확인")
    r.event(step, "promotion_precheck_passed")
    r.say("A 승격 전 로컬 판정 통과 · 실제 승격은 합의한 현장 절차에서 진행")


def check_return(r):
    step = "return-check"
    try:
        snapshot = json.loads(Path(r.a.return_check).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise Stop(EXIT_PRECHECK, step, "복귀 상태 JSON을 읽을 수 없음") from error
    if not isinstance(snapshot, dict):
        raise Stop(EXIT_PRECHECK, step, "복귀 상태 JSON은 객체여야 함")

    lease = snapshot.get("lease")
    database = snapshot.get("a_db")
    if not isinstance(lease, dict) or not isinstance(database, dict):
        raise Stop(EXIT_PRECHECK, step, "lease와 a_db 상태가 필요함")

    holder = lease.get("holder")
    epoch = lease.get("epoch")
    expires_at = lease.get("expires_at")
    takeover_epoch = snapshot.get("b_takeover_epoch")
    in_recovery = database.get("in_recovery")
    read_only = database.get("transaction_read_only")
    if not isinstance(holder, str) or not holder:
        raise Stop(EXIT_PRECHECK, step, "lease holder가 필요함")
    if any(type(value) is not int or value <= 0 for value in (epoch, expires_at, takeover_epoch)):
        raise Stop(EXIT_PRECHECK, step, "현재 epoch, B 인수 epoch, lease 만료 시각은 양의 정수여야 함")
    if type(in_recovery) is not bool or type(read_only) is not bool:
        raise Stop(EXIT_PRECHECK, step, "A DB in_recovery와 transaction_read_only의 true/false 값이 필요함")

    checked_at = int(now().timestamp())
    r.event(step, "return_snapshot", holder=holder, epoch=epoch, b_takeover_epoch=takeover_epoch,
            expires_at=expires_at, checked_at=checked_at, in_recovery=in_recovery, transaction_read_only=read_only)
    if holder != r.a.a_holder:
        raise Stop(EXIT_PRECHECK, step, f"lease holder가 {r.a.a_holder}가 아님")
    if r.a.staged_a_lease:
        if expires_at > checked_at:
            raise Stop(EXIT_PRECHECK, step, "승격 전에 A로 넘긴 lease는 아직 만료 상태여야 함")
        if epoch != takeover_epoch + 1:
            raise Stop(EXIT_PRECHECK, step, "승격 전 A epoch는 이번 B 인수 epoch에 1을 더한 값이어야 함")
        r.event(step, "staged_a_lease_observed", epoch=epoch)
    else:
        if expires_at <= checked_at:
            raise Stop(EXIT_PRECHECK, step, "A lease 만료")
        if epoch <= takeover_epoch:
            raise Stop(EXIT_PRECHECK, step, "현재 epoch가 B 인수 epoch보다 커야 함")
    if r.a.return_stage == "before-promotion":
        check_before_promotion(r, snapshot, step)
        return
    if in_recovery:
        raise Stop(EXIT_PRECHECK, step, "A DB가 아직 복구 중(standby)")
    if read_only:
        raise Stop(EXIT_PRECHECK, step, "A DB 세션이 아직 읽기 전용")
    r.event(step, "replay_ready")
    r.say("복귀 상태 판정 통과 · 같은 시험 회차의 실제 상태를 확인한 뒤 단건 재주입")


# --- 요약 --------------------------------------------------------------------

def summarize(r, stop=None):
    ev = {e["event"]: e["ts"] for e in r.events if e["event"].startswith("t_")}
    t = {k: datetime.fromisoformat(v.replace("Z", "+00:00")) for k, v in ev.items()}
    if r.a.t_fail:
        t["t_fail"] = datetime.fromisoformat(r.a.t_fail.replace("Z", "+00:00"))
        ev["t_fail"] = r.a.t_fail

    def d(x, y):
        return round((t[y] - t[x]).total_seconds(), 1) if x in t and y in t else None

    s = {"test_id": r.a.test_id, "mode": r.mode, "result": "ok" if stop is None else "stopped",
         "stopped_at": stop.step if stop else None, "reason": stop.reason if stop else None,
         "times": ev,
         "seconds": {"precheck": d("t_precheck_start", "t_fenced"), "lease": d("t_fenced", "t_lease_b"),
                     "promote": d("t_lease_b", "t_promoted"), "dispatcher_ready": d("t_promoted", "t_dispatcher_ready"),
                     "script_total": d("t_precheck_start", "t_postcheck"),
                     "fail_to_dispatcher_ready": d("t_fail", "t_dispatcher_ready")},
         "lease_before": getattr(r, "lease_before", None), "lease_after": getattr(r, "lease_after", None),
         "standby_helm_revision": getattr(r, "standby_revision", None),
         "rollback": stop.rollback if stop else []}
    if r.a.return_check:
        s["return_stage"] = r.a.return_stage
    if r.out:
        (r.out / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=2) + "\n")
        title = "A 복귀 상태 점검" if r.a.return_check else "B2 인수"
        lines = [f"# {title} {s['test_id']} ({s['mode']})", "", f"- 결과: {s['result']}"
                 + (f" · 멈춘 단계 `{s['stopped_at']}` · {s['reason']}" if stop else "")]
        if not r.a.return_check:
            lines += ["", "| 구간 | 초 |", "| --- | --- |"]
            lines += [f"| {k} | {v if v is not None else '—'} |" for k, v in s["seconds"].items()]
        if s["rollback"]:
            lines += ["", "되돌리기:"] + [f"- {x}" for x in s["rollback"]]
        if not r.a.return_check:
            lines += ["", "RTO = t_first_ack − t_fail (첫 설비 ACK는 사람이 확인해 결과표에 기입)"]
        (r.out / "summary.md").write_text("\n".join(lines) + "\n")
    return s


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    m = p.add_mutually_exclusive_group()
    m.add_argument("--standby-only", action="store_true", help="A가 정상일 때 B 대기 설정과 Helm 기동 차이만 확인")
    m.add_argument("--check-only", action="store_true", help="읽기 전용 사전 점검만 실행")
    m.add_argument("--return-check", metavar="JSON", help="A 복귀 상태를 담은 로컬 JSON 파일 읽기")
    m.add_argument("--execute", action="store_true", help="실제 실행(단계마다 yes 확인)")
    p.add_argument("--return-stage", choices=["before-promotion", "before-replay"],
                   help="--return-check의 판정 단계(기본 before-replay)")
    p.add_argument("--staged-a-lease", action="store_true",
                   help="before-promotion에서 #200의 만료 상태 A 인수 기록을 검증")
    p.add_argument("--test-id", required=True)
    p.add_argument("--b-context", help="B 클러스터 kube context 이름(--return-check에는 불필요)")
    p.add_argument("--a-context", help="A 클러스터 context(보이면 A dispatcher Ready 0 확인)")
    p.add_argument("--namespace", default="jammy")
    p.add_argument("--release", default="jammy-platform")
    p.add_argument("--chart", help="B 대기 리비전과 대조한 로컬 jammy-platform 차트 디렉터리")
    p.add_argument("--expected-plant-gateway-url", help="B dispatcher에 설정되어 있어야 할 설비 게이트웨이 URL")
    p.add_argument("--a-site-id", default="jammy-a")
    p.add_argument("--b-site-id", default="jammy-b")
    p.add_argument("--a-holder", default="A")
    p.add_argument("--b-holder", default="B")
    p.add_argument("--lease-table", default="jammy-lease")
    p.add_argument("--lease-key-name", default="lease_id")
    p.add_argument("--lease-key", default="db-primary")
    p.add_argument("--aws-region", default="ap-northeast-2")
    p.add_argument("--aws-profile", help="AWS operator 프로필 이름(키 원문 아님)")
    p.add_argument("--lease-ctl", default=os.environ.get("LEASE_CTL"),
                   help="lease_ctl.py 실행 명령, 예: 'python3 ~/infra/aws/scripts/lease_ctl.py'")
    p.add_argument("--b2-pg-service", help="db-b2 관리 접속의 PGSERVICE 이름(~/.pg_service.conf)")
    p.add_argument("--sqs-queue-url", help="기록용 SQS 큐 깊이 조회(선택)")
    p.add_argument("--grace", type=int, default=5, help="lease 만료 뒤 기다릴 초(lease_ctl과 같게 5)")
    p.add_argument("--fence-seconds", type=int, default=10)
    p.add_argument("--max-replay-gap", type=int, default=0, help="받은 WAL 중 미적용 허용 바이트")
    p.add_argument("--replay-wait", type=int, default=10)
    p.add_argument("--promote-wait", type=int, default=60)
    p.add_argument("--replicas", type=int, choices=[1], default=1, help="리허설 B dispatcher replicas (1)")
    p.add_argument("--ready-timeout", type=int, default=120)
    p.add_argument("--post-wait", type=int, default=60)
    p.add_argument("--confirm-a-fenced", help="A 쓰기·설비 전송 중단을 확인한 증거(사람 입력)")
    p.add_argument("--reason", default="B2 takeover drill")
    p.add_argument("--t-fail", help="장애 주입 시각(ISO8601). RTO 계산용")
    p.add_argument("--out", default="results")
    a = p.parse_args(argv)
    if not a.return_check and not a.b_context:
        p.error("--b-context가 필요합니다(--return-check 제외)")
    if a.return_stage and not a.return_check:
        p.error("--return-stage에는 --return-check가 필요합니다")
    if a.staged_a_lease and not (a.return_check and a.return_stage == "before-promotion"):
        p.error("--staged-a-lease에는 --return-check와 --return-stage before-promotion이 필요합니다")
    if a.return_check and not a.return_stage:
        a.return_stage = "before-replay"
    if a.standby_only or a.check_only or a.execute:
        if not a.chart or not (Path(a.chart) / "Chart.yaml").is_file():
            p.error("--standby-only, --check-only, --execute에는 Chart.yaml이 있는 로컬 --chart 디렉터리가 필요합니다")
        a.chart = str(Path(a.chart).resolve())
    return a


def main(argv=None):
    a = parse(argv)
    out = None
    if a.standby_only or a.check_only or a.return_check or a.execute:
        out = Path(a.out) / a.test_id
        out.mkdir(parents=True, exist_ok=True)
    r = Run(a, out)
    title = "A 복귀 상태 점검" if a.return_check else "B2 인수"
    r.say(f"{title} · {a.test_id} · 모드 {r.mode}" + ("  (명령만 출력, 실행 안 함)" if r.mode == "dry-run" else ""))
    stop, prior = None, []
    try:
        if a.return_check:
            check_return(r)
        elif a.standby_only:
            check_b_standby(r)
            r.say("\nB 대기 설정과 dispatcher 복제본 0 → 1 변경 미리보기 확인")
        else:
            precheck(r)
            if a.check_only:
                r.say("\n--check-only: 사전 점검까지만 실행했다. 아래 단계는 출력만 한다.")
                r.print_only = True
            prior = take_lease(r)
            prior = promote(r, prior)
            prior = start_dispatcher(r, prior)
            postcheck(r, prior)
    except Stop as e:
        stop = e
        r.event(e.step, "stopped", reason=e.reason)
        r.say(f"\n✖ 중단 [{e.step}] {e.reason}")
        for x in e.rollback:
            r.say(f"  되돌리기: {x}")
    s = summarize(r, stop)
    if out:
        r.say(f"\n기록: {out}/events.jsonl, summary.json, summary.md")
    return stop.code if stop else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
