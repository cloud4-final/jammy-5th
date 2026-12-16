#!/usr/bin/env python3
"""시험용 상태 확인 (#167) — 조회 전용. 허브·edge·경보·EventBridge 규칙·lease를 한 화면에 표시."""
import argparse
import sys
import time
from datetime import datetime, timedelta, timezone

REGION = "ap-northeast-2"
PROFILE = "default"  # admin. 환경 변수에 operator 임시 자격 증명이 있어도 섞이지 않게 명시

KST = timezone(timedelta(hours=9))

INSTANCES = ["jammy-hub", "jammy-edge-a", "jammy-edge-c"]  # Name 태그 (hub.tf, edge.tf)
ALARMS = [
    "jammy-hub-status-check",
    "jammy-edge-a-status-check",
    "jammy-edge-c-status-check",
    "jammy-lease-expired",
    "jammy-lease-watch-broken",  # 감시 Lambda가 멈추면 lease-expired는 조용하므로 함께 본다
]
RULES = ["jammy-hub-state-change", "jammy-edge-state-change", "jammy-lease-watch"]
LEASE_TABLE = "jammy-lease"
LEASE_ID = "db-primary"


# ---- 순수 함수 (테스트 대상) ----

def kst(dt):
    """aware datetime → KST 'YYYY-MM-DD HH:MM:SS'."""
    return dt.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")


def kst_from_epoch(sec):
    return kst(datetime.fromtimestamp(int(sec), tz=timezone.utc))


def remaining(expires_at, now):
    """만료까지 남은 초 (지났으면 음수)."""
    return int(expires_at) - int(now)


def fmt_remaining(left):
    return f"남은 {left}초" if left > 0 else f"만료됨 ({-left}초 지남)"


def line(now, label, text):
    """한 줄: [KST 시각] 이름  내용."""
    return f"[{datetime.fromtimestamp(now, tz=KST):%H:%M:%S}] {label:<26} {text}"


def fail_text(e):
    # AWS 오류는 코드+메시지만 (자격 증명 값은 오류에 담기지 않음)
    resp = getattr(e, "response", None)
    err = resp.get("Error", {}) if isinstance(resp, dict) else {}
    if err:
        return f"조회 실패: {err.get('Code')} {err.get('Message', '')}".rstrip()
    return f"조회 실패: {type(e).__name__} {e}".rstrip()


def fmt_instance(inst, status):
    """inst: describe_instances 항목, status: describe_instance_status 항목(없으면 None)."""
    state = inst["State"]["Name"]
    if status is None:
        return f"{state:<9} {inst['InstanceId']} 검사 정보 없음"
    sys_s = status["SystemStatus"]["Status"]
    ins_s = status["InstanceStatus"]["Status"]
    return f"{state:<9} {inst['InstanceId']} 시스템={sys_s} 인스턴스={ins_s}"


def fmt_alarm(alarm):
    return f"{alarm['StateValue']:<17} 변경 {kst(alarm['StateUpdatedTimestamp'])} KST"


def fmt_rule(rule):
    return rule["State"]


def fmt_lease(item, now):
    """item: DynamoDB 저수준 get_item의 Item."""
    exp = int(item["expires_at"]["N"])
    holder = item.get("holder", {}).get("S", "?")
    epoch = item.get("epoch", {}).get("N", "?")
    return (f"holder={holder} epoch={epoch} expires_at={kst_from_epoch(exp)} KST "
            f"{fmt_remaining(remaining(exp, now))}")


def pick_instance(insts):
    """같은 Name이 여럿이면(교체 직후 terminated 잔존) 살아 있는 쪽 우선."""
    alive = [i for i in insts if i["State"]["Name"] != "terminated"]
    pool = alive or insts
    return max(pool, key=lambda i: i["LaunchTime"]) if pool else None


# ---- AWS 조회 (항목마다 실패를 따로 처리) ----

def section(fetch):
    try:
        return fetch()
    except Exception as e:  # 한 API 실패가 나머지 출력을 막지 않게
        return e


def ec2_lines(ec2, now):
    out = []
    r = section(lambda: ec2.describe_instances(
        Filters=[{"Name": "tag:Name", "Values": INSTANCES}]))
    if isinstance(r, Exception):
        return [line(now, n, fail_text(r)) for n in INSTANCES]
    by_name = {n: [] for n in INSTANCES}
    for res in r["Reservations"]:
        for i in res["Instances"]:
            name = next((t["Value"] for t in i.get("Tags", []) if t["Key"] == "Name"), None)
            if name in by_name:
                by_name[name].append(i)
    picked = {n: pick_instance(v) for n, v in by_name.items()}
    ids = [i["InstanceId"] for i in picked.values() if i]
    st = section(lambda: ec2.describe_instance_status(InstanceIds=ids, IncludeAllInstances=True)) if ids else {}
    statuses = {} if isinstance(st, Exception) else {s["InstanceId"]: s for s in st.get("InstanceStatuses", [])}
    for n in INSTANCES:
        i = picked[n]
        if i is None:
            out.append(line(now, n, "조회 실패: 인스턴스 없음"))
        elif isinstance(st, Exception):
            out.append(line(now, n, f"{i['State']['Name']} {i['InstanceId']} 상태 검사 {fail_text(st)}"))
        else:
            out.append(line(now, n, fmt_instance(i, statuses.get(i["InstanceId"]))))
    return out


def alarm_lines(cw, now):
    r = section(lambda: cw.describe_alarms(AlarmNames=ALARMS, AlarmTypes=["MetricAlarm", "CompositeAlarm"]))
    if isinstance(r, Exception):
        return [line(now, a, fail_text(r)) for a in ALARMS]
    found = {a["AlarmName"]: a for a in r.get("MetricAlarms", []) + r.get("CompositeAlarms", [])}
    return [line(now, a, fmt_alarm(found[a]) if a in found else "조회 실패: 경보 없음") for a in ALARMS]


def rule_lines(events, now):
    out = []
    for name in RULES:
        r = section(lambda: events.describe_rule(Name=name))
        out.append(line(now, name, fail_text(r) if isinstance(r, Exception) else fmt_rule(r)))
    return out


def lease_lines(ddb, now):
    label = f"lease {LEASE_ID}"
    r = section(lambda: ddb.get_item(TableName=LEASE_TABLE, Key={"lease_id": {"S": LEASE_ID}},
                                     ConsistentRead=True))
    if isinstance(r, Exception):
        return [line(now, label, fail_text(r))]
    item = r.get("Item")
    if not item:
        return [line(now, label, "조회 실패: 아이템 없음")]
    try:
        return [line(now, label, fmt_lease(item, now))]
    except (KeyError, ValueError) as e:
        return [line(now, label, f"조회 실패: 형식 이상 {e}")]


def snapshot(clients):
    now = time.time()
    lines = [f"=== jammy 상태 {datetime.fromtimestamp(now, tz=KST):%Y-%m-%d %H:%M:%S} KST ==="]
    for title, fn, key in [("EC2", ec2_lines, "ec2"), ("경보", alarm_lines, "cloudwatch"),
                           ("EventBridge 규칙", rule_lines, "events"), ("lease", lease_lines, "dynamodb")]:
        lines.append(f"-- {title}")
        lines += fn(clients[key], now)
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description="jammy 상태 확인 (조회 전용)")
    p.add_argument("--watch", type=int, metavar="N", help="N초마다 반복 (Ctrl+C 종료)")
    args = p.parse_args()
    if args.watch is not None and args.watch < 1:
        p.error("--watch는 1 이상")

    import boto3  # 테스트에서 boto3 없이 순수 함수만 불러오도록 여기서 import
    s = boto3.Session(profile_name=PROFILE, region_name=REGION)
    clients = {k: s.client(k) for k in ["ec2", "cloudwatch", "events", "dynamodb"]}

    try:
        while True:
            t0 = time.time()
            print(snapshot(clients), flush=True)
            if args.watch is None:
                return
            print()
            time.sleep(max(0, args.watch - (time.time() - t0)))  # 주기 유지
    except KeyboardInterrupt:
        print("\n종료")
        sys.exit(0)


if __name__ == "__main__":
    main()
