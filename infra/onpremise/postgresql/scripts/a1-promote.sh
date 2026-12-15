#!/usr/bin/env bash
# db-a1 승격 반자동 스크립트 (재해복구 5탭 2차: db-main 장애 → 같은 A 거점의 db-a1을 주 DB로)
# WSL에서 실행
#   미리보기(아무것도 안 바꿈): a1-promote.sh --dry-run
#   실제:                      a1-promote.sh
# 사람 승인: "a1로 승격" 입력(승격 전). db-a2가 db-a1보다 앞서 있으면 "a1 그대로" 입력이 한 번 더 필요
# 앱 설정은 안 바꿈: 앱 DB 주소가 main,a1,a2 + target_session_attrs=read-write라서 쓰기 가능한 db-a1로 스스로 붙음 (12/13 확인)
# 동기 복제는 승격 뒤 꺼진 상태(비동기)로 둠: db-a2 하나만 동기로 두면 db-a2가 멈출 때 모든 쓰기가 멈추기 때문
set -euo pipefail

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1
MAIN_IP=10.11.11.1
A1_IP=10.11.21.1
FOLLOWERS=(db-a2 db-b2)            # db-a1을 따라가게 바꿀 복제본
PGDATA=/var/lib/postgresql/17/main
AUTO=$PGDATA/postgresql.auto.conf
LOG_DIR=${LOG_DIR:-$HOME/dr-evidence/a1-promote}
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/run-$(date +%Y%m%d-%H%M%S)$([ $DRY = 1 ] && echo -dry || true).txt"
exec > >(tee -a "$LOG") 2>&1

T0=$(date +%s)
ts() { TZ=Asia/Seoul date '+%H:%M:%S'; }
step() { echo; echo "##### [$(ts) KST, +$(( $(date +%s) - T0 ))초] $*"; }
die() { echo "[멈춤] $*"; echo "기록: $LOG"; exit 1; }
plan() { echo "  (미리보기) 할 일: $*"; }
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10)
pq() { "${SSH[@]}" "$1" 'cd /tmp && sudo -n runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1' <<<"$2"; }
rs() { local h=$1; shift; "${SSH[@]}" "$h" "cd /tmp && $*"; }
ka() { "${SSH[@]}" cp-a1 sudo -n k3s kubectl -n jammy "$@" </dev/null; }
approve() { read -r -p "계속하려면 \"$1\" 이라고 입력: " ans </dev/tty; [ "$ans" = "$1" ] || die "입력이 달라서 멈춤"; }
wait_stream() { # 받는 서버, 기다릴 초
  for i in $(seq 1 $(( $2 / 5 ))); do
    [ "$(pq "$1" "select coalesce((select status from pg_stat_wal_receiver),'-')" 2>/dev/null)" = streaming ] && return 0; sleep 5
  done; return 1
}

echo "db-a1 승격 $([ $DRY = 1 ] && echo 미리보기 || echo 실제 실행), 시작 $(TZ=Asia/Seoul date '+%F %T KST')"

step "0 검사"
if rs db-a1 "timeout 3 bash -c '</dev/tcp/$MAIN_IP/5432'" 2>/dev/null; then
  echo "db-main 5432 닿음"
  [ $DRY = 1 ] && echo "  (미리보기) 실제 실행이면 여기서 멈춤: db-main이 살아 있으면 주 DB가 두 개가 됨" || die "db-main이 살아 있음. 승격하지 않음"
else
  echo "db-main 5432 안 닿음"
fi
[ "$(pq db-a1 "select pg_is_in_recovery()")" = t ] || die "db-a1이 복제본이 아님 (이미 주 DB?)"
echo "db-a1 역할: 복제본"
# 승격 뒤 앱이 붙으려면 db-a1 접속 허용 목록에 앱 쓰기 계정 줄이 있어야 함 (12/15 누락으로 9분 저장 멈춤)
HBA_APP=$(pq db-a1 "select count(*) from pg_hba_file_rules where error is null and 'jammy_writer'=any(user_name) and 'jammy'=any(database) and type like 'host%'")
[ "${HBA_APP:-0}" -gt 0 ] || die "db-a1 pg_hba에 앱 쓰기 계정(jammy_writer) 허용 줄이 없음. 승격하면 앱이 못 붙음"
echo "db-a1 앱 허용 줄: ${HBA_APP}개"
for i in $(seq 1 12); do
  [ "$(pq db-a1 "select pg_last_wal_receive_lsn() is null or pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn()")" = t ] && break
  echo "db-a1이 받은 WAL을 아직 반영 중, 5초 기다림"; sleep 5
done
A1_LSN=$(pq db-a1 "select coalesce(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn())")
A2_LSN=$(pq db-a2 "select coalesce(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn())" 2>/dev/null || echo "")
echo "받은 위치: db-a1 $A1_LSN / db-a2 ${A2_LSN:-접속안됨}"
A2_AHEAD=f
[ -n "$A2_LSN" ] && A2_AHEAD=$(pq db-a1 "select '$A2_LSN'::pg_lsn > '$A1_LSN'::pg_lsn")
LAST=$(pq db-a1 "select coalesce(to_char(pg_last_xact_replay_timestamp() at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI:SS'),'-')")
echo "db-a1이 마지막으로 반영한 거래: $LAST KST"
for r in 2 3; do echo "repo$r: $(rs db-a1 "sudo -n runuser -u postgres -- pgbackrest --stanza=jammy --repo=$r info" 2>&1 | grep -m1 -E 'status|ERROR' | xargs || echo 확인실패)"; done
echo "db-main 접속: $("${SSH[@]}" db-main true 2>/dev/null && echo 됨 || echo 안됨)"
echo "A 앱 DB 연결(지금): $(pq db-main "select count(*) from pg_stat_activity where backend_type='client backend' and usename<>'postgres'" 2>/dev/null || echo 'db-main 안 닿음')"

if [ $DRY = 1 ]; then
  step "1~7 (미리보기)"
  [ "$A2_AHEAD" = t ] && plan "db-a2가 더 앞섬: 'a1 그대로' 입력 받기 (안 하면 멈춤)"
  plan "사람 승인: 'a1로 승격' 입력"
  plan "db-main 막기: 접속되면 PostgreSQL 멈추고 자동 시작 끄기. 안 되면 사람이 '막음 확인' 입력"
  plan "db-a1 승격(pg_promote), 쓰기 확인, 복제 설정 지우기"
  plan "db-a1에 슬롯 db_a2, db_b2 만들기"
  plan "${FOLLOWERS[*]}의 접속 주소를 $MAIN_IP → $A1_IP로 바꾸고 다시 읽기, streaming 확인"
  plan "pgbackrest check, 새 전체 백업 시작"
  plan "앱이 db-a1에 붙었는지 연결 수 확인 (안 붙으면 앱 재시작 여부 물어봄)"
  echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
fi

step "1 사람 승인"
if [ "$A2_AHEAD" = t ]; then
  echo "주의: db-a2가 db-a1보다 앞서 있음. db-a1로 승격하면 그 차이만큼 데이터가 빠질 수 있음"
  approve "a1 그대로"
fi
approve "a1로 승격"

step "2 db-main 막기 (주 DB 두 개 방지)"
if "${SSH[@]}" db-main true 2>/dev/null; then
  rs db-main "sudo -n systemctl stop postgresql@17-main; sudo -n systemctl disable postgresql@17-main" >/dev/null 2>&1 || true
  rs db-main "sudo -n systemctl is-active -q postgresql@17-main" && die "db-main PostgreSQL이 안 멈춤"
  echo "db-main PostgreSQL 멈춤, 자동 시작 끔"
else
  echo "db-main 접속 안 됨. 다시 켜지면 PostgreSQL이 주 DB로 떠서 앱이 그쪽으로 갈 수 있음"
  echo "db-main VM이 꺼져 있는지, 켜기 전에 PostgreSQL 자동 시작을 끌 것"
  approve "막음 확인"
fi

step "3 db-a1 승격"
[ "$(pq db-a1 "select pg_promote(true, 60)")" = t ] || die "승격 실패"
[ "$(pq db-a1 "select pg_is_in_recovery()")" = f ] || die "승격 뒤에도 복제본 상태"
pq db-a1 "select txid_current()" >/dev/null || die "쓰기 확인 실패"
pq db-a1 "alter system reset primary_conninfo; alter system reset primary_slot_name; select pg_reload_conf();" >/dev/null
echo "db-a1 이제 주 DB, 쓰기 됨 ($(ts) KST)"
echo "동기 설정: '$(pq db-a1 'show synchronous_standby_names')' (빈칸이면 비동기)"

step "4 복제본 옮기기"
for s in db_a2 db_b2; do pq db-a1 "select pg_create_physical_replication_slot('$s') where not exists (select 1 from pg_replication_slots where slot_name='$s')" >/dev/null; done
echo "db-a1 슬롯: $(pq db-a1 "select string_agg(slot_name, ',') from pg_replication_slots")"
for h in "${FOLLOWERS[@]}"; do
  if ! "${SSH[@]}" "$h" true 2>/dev/null; then echo "$h 접속 안 됨, 건너뜀 (나중에 다시 실행)"; continue; fi
  rs "$h" "sudo -n sed -i -E 's/host=${MAIN_IP//./\\.}( |\x27)/host=$A1_IP\1/' $AUTO" || die "$h 접속 주소 바꾸기 실패"
  rs "$h" "sudo -n grep -q '^primary_conninfo.*host=$A1_IP' $AUTO" || die "$h 접속 주소가 안 바뀜"
  slot=${h/-/_}
  rs "$h" "sudo -n grep -q '^primary_slot_name' $AUTO || printf \"primary_slot_name = '%s'\\n\" $slot | sudo -n tee -a $AUTO >/dev/null"
  pq "$h" "select pg_reload_conf()" >/dev/null
  if wait_stream "$h" 90; then echo "$h → db-a1 streaming"; else echo "경고: $h가 90초 안에 붙지 않음. 나중에 확인"; fi
done
echo "db-a1 복제 상태: $(pq db-a1 "select string_agg(application_name||'='||state||'/'||sync_state, ' ') from pg_stat_replication")"

step "5 백업"
if rs db-a1 "sudo -n runuser -u postgres -- pgbackrest --stanza=jammy check" >/dev/null 2>&1; then
  echo "WAL 보내기 정상 (repo2, repo3)"
else
  echo "경고: pgbackrest check 실패. 계속 진행, 나중에 확인 필요"
fi
if rs db-a1 "systemctl cat pgbackrest-backup@full.service" >/dev/null 2>&1; then
  rs db-a1 "sudo -n systemctl start --no-block pgbackrest-backup@full.service" && echo "새 전체 백업 시작 (뒤에서 진행)"
else
  echo "경고: db-a1에 백업 서비스가 없음. 전체 백업은 따로 실행 필요"
fi

step "6 앱 연결 확인"
n=0
for i in $(seq 1 12); do
  n=$(pq db-a1 "select count(*) from pg_stat_activity where backend_type='client backend' and usename<>'postgres'")
  [ "$n" -gt 0 ] && break; sleep 5
done
echo "db-a1에 붙은 앱 연결: $n"
if [ "$n" -eq 0 ]; then
  echo "60초 동안 앱이 안 붙음"
  read -r -p '앱을 다시 시작하려면 "앱 재시작" 입력 (그냥 엔터면 건너뜀): ' ans </dev/tty
  if [ "$ans" = "앱 재시작" ]; then ka rollout restart deploy; echo "A 앱 다시 시작 요청함"; fi
fi
echo "A 앱 상태: $(ka get deploy --no-headers 2>/dev/null | awk '{printf "%s=%s ", $1, $2}')"

step "7 기록"
echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초"
echo "db-a1 마지막 반영 거래(승격 전): $LAST KST"
echo "지금: db-a1 주 DB, 동기 복제 꺼짐(비동기)"
echo "db-main 되살릴 때: PostgreSQL을 켜기 전에 db-a1의 복제본으로 다시 만들 것 (주 DB 두 개 방지)"
echo "기록: $LOG"
