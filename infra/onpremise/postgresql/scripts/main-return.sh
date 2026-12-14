#!/usr/bin/env bash
# db-main 복귀 스크립트 (재해복구 5탭 2차 뒤: db-a1이 주 DB인 상태에서 db-main을 다시 주 DB로)
# WSL에서 실행. 두 단계로 나눠서 따로 실행함
#   main-return.sh rejoin     [--dry-run]  1단계: db-main을 Garage 백업(repo2)으로 다시 만들어 db-a1 뒤에 붙임 (운영 계속)
#   main-return.sh switchover [--dry-run]  2단계: 주 DB를 db-a1 → db-main으로 바꿈 (쓰기 30초 안팎 멈춤)
# 사람 승인: rejoin 전 "main 붙이기", switchover 전 "main으로 복귀"
# 앱은 끄지 않음: 앱 DB 주소가 main,a1,a2 + target_session_attrs=read-write라서 바뀐 주 DB로 스스로 붙음
# DB 비밀번호는 화면에 안 나옴: 다른 서버의 접속 설정 줄을 서버끼리 그대로 옮겨 씀
set -euo pipefail

MODE=${1:-}; DRY=0; [ "${2:-}" = "--dry-run" ] && DRY=1
case "$MODE" in rejoin|switchover) ;; *) echo "사용: $0 rejoin|switchover [--dry-run]"; exit 2;; esac
MAIN_IP=10.11.11.1
A1_IP=10.11.21.1
PGDATA=/var/lib/postgresql/17/main
AUTO=$PGDATA/postgresql.auto.conf
BIN=/usr/lib/postgresql/17/bin
STATE=${LOG_DIR:-$HOME/dr-evidence/main-return}
mkdir -p "$STATE"
LOG="$STATE/$MODE-$(date +%Y%m%d-%H%M%S)$([ $DRY = 1 ] && echo -dry || true).txt"
exec > >(tee -a "$LOG") 2>&1

T0=$(date +%s)
ts() { TZ=Asia/Seoul date '+%H:%M:%S'; }
step() { echo; echo "##### [$(ts) KST, +$(( $(date +%s) - T0 ))초] $*"; }
die() { echo "[멈춤] $*"; echo "기록: $LOG"; exit 1; }
plan() { echo "  (미리보기) 할 일: $*"; }
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10)
pq() { "${SSH[@]}" "$1" 'cd /tmp && sudo -n runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1' <<<"$2"; }
rs() { local h=$1; shift; "${SSH[@]}" "$h" "cd /tmp && $*"; }
approve() { read -r -p "계속하려면 \"$1\" 이라고 입력: " ans </dev/tty; [ "$ans" = "$1" ] || die "입력이 달라서 멈춤"; }
pg_on() { rs "$1" "sudo -n systemctl is-active -q postgresql@17-main" && echo 켜짐 || echo 꺼짐; }
role() { pq "$1" "select pg_is_in_recovery()" 2>/dev/null || echo 접속안됨; }
slot() { pq "$1" "select pg_create_physical_replication_slot('$2') where not exists (select 1 from pg_replication_slots where slot_name='$2')" >/dev/null; }
# 원본 서버의 primary_conninfo 줄(비밀번호 포함)을 받아 host·application_name만 바꿔 대상 서버 auto.conf에 씀. 화면에는 안 나옴
put_conninfo() { # 원본 서버, 대상 서버, 새 host, application_name, slot
  local src=$1 dst=$2 host=$3 app=$4 sl=$5
  "${SSH[@]}" "$src" "sudo -n grep -m1 '^primary_conninfo' $AUTO" | grep -q . || die "$src에서 접속 설정 줄을 못 읽음"
  "${SSH[@]}" "$src" "sudo -n grep -m1 '^primary_conninfo' $AUTO" \
    | sed -E "s/host=[0-9.]+/host=$host/; s/ ?application_name=[A-Za-z0-9_]+//; s/'[[:space:]]*\$/ application_name=$app'/" \
    | "${SSH[@]}" "$dst" "sudo -n sh -c 'sed -i \"/^primary_conninfo/d;/^primary_slot_name/d\" $AUTO; cat >> $AUTO; echo \"primary_slot_name = '\\''$sl'\\''\" >> $AUTO; chown postgres:postgres $AUTO'"
  rs "$dst" "sudo -n grep -q '^primary_conninfo.*host=$host' $AUTO" || die "$dst 접속 설정 쓰기 실패"
}
repoint() { # 대상 서버, 옛 주소, 새 주소 (비밀번호 줄은 그대로 두고 host만 바꿈)
  rs "$1" "sudo -n sed -i -E 's/host=${2//./\\.}( |\x27)/host=$3\1/' $AUTO"
  rs "$1" "sudo -n grep -q '^primary_conninfo.*host=$3' $AUTO" || die "$1 접속 주소가 안 바뀜"
  pq "$1" "select pg_reload_conf()" >/dev/null
}
wait_stream() { # 받는 서버, 기다릴 초
  for i in $(seq 1 $(( $2 / 5 ))); do
    [ "$(pq "$1" "select coalesce((select status from pg_stat_wal_receiver),'-')" 2>/dev/null)" = streaming ] && return 0; sleep 5
  done; return 1
}

echo "db-main 복귀 $MODE $([ $DRY = 1 ] && echo 미리보기 || echo 실제 실행), 시작 $(TZ=Asia/Seoul date '+%F %T KST')"

step "0 검사"
A1ROLE=$(role db-a1); MAINON=$(pg_on db-main 2>/dev/null || echo 접속안됨)
echo "db-a1 역할: $A1ROLE (f=주 DB)"
echo "db-main PostgreSQL: $MAINON, 역할: $( [ "$MAINON" = 켜짐 ] && role db-main || echo -)"
echo "db-a1이 보내는 곳: $(pq db-a1 "select coalesce(string_agg(application_name||' '||state,', ' order by 1),'없음') from pg_stat_replication" 2>/dev/null || echo -)"

# ---------- rejoin ----------
if [ "$MODE" = rejoin ]; then
  if [ $DRY = 1 ]; then
    step "1~5 (미리보기)"
    plan "승인 'main 붙이기'"
    plan "db-main PostgreSQL 멈춘 상태 확인, 폴더를 옆에 복사해 둠"
    plan "Garage(repo2)에서 바뀐 부분만 다시 받음(--delta, 복제본, 최신 타임라인)"
    plan "db-a2의 접속 설정 줄을 옮겨 db-main이 db-a1을 따라가게 함 (슬롯 db_main)"
    plan "db-main 켜고 자동 시작 다시 켬, streaming 확인"
    echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
  fi
  [ "$A1ROLE" = f ] || die "db-a1이 주 DB가 아님. 복귀할 상황 아님"
  step "1 사람 승인"; approve "main 붙이기"

  step "2 db-main 준비"
  rs db-main "sudo -n systemctl stop postgresql@17-main" || true
  [ "$(pg_on db-main)" = 꺼짐 ] || die "db-main PostgreSQL이 안 멈춤"
  STAMP=$(date +%m%d-%H%M)
  rs db-main "sudo -n cp -a $PGDATA /var/lib/postgresql/main.before-return-$STAMP" && echo "db-main 원본 폴더 보관: /var/lib/postgresql/main.before-return-$STAMP"

  step "3 Garage(repo2)에서 다시 받기 (바뀐 부분만)"
  rs db-main "sudo -n runuser -u postgres -- pgbackrest --stanza=jammy --repo=2 --delta --type=standby --target-timeline=latest restore" >/dev/null 2>&1 || die "db-main 복원 실패"
  echo "db-main 복원 끝"

  step "4 db-main을 db-a1 뒤에 붙이기"
  slot db-a1 db_main
  put_conninfo db-a2 db-main "$A1_IP" db_main db_main
  rs db-main "sudo -n systemctl enable postgresql@17-main >/dev/null 2>&1; sudo -n systemctl start postgresql@17-main"
  wait_stream db-main 180 || die "db-main이 db-a1에서 복제를 못 받음"
  echo "db-main: db-a1에서 복제 받는 중"

  step "5 기록"
  echo "db-a1(주) → db-main, db-a2, db-b2 복제 중"
  echo "다음: 점검 시간에 '$0 switchover'"
  echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초, 기록: $LOG"
  exit 0
fi

# ---------- switchover ----------
MAINROLE=$( [ "$MAINON" = 켜짐 ] && role db-main || echo 꺼짐)
if [ $DRY = 1 ]; then
  step "1~6 (미리보기)"
  plan "승인 'main으로 복귀'"
  plan "db-a1 정상 종료, db-main이 마지막 기록까지 받았는지 확인"
  plan "db-main 승격, db-a2·db-b2 주소를 $A1_IP → $MAIN_IP로 (슬롯 db_a2, db_b2)"
  plan "db-a1을 db-main 복제본으로 다시 켜기 (슬롯 db_a1), db-a1의 남은 슬롯 지우기"
  plan "동기 복제(ANY 1 (db_a1, db_a2)) 확인, 앱 연결 확인, 새 전체 백업"
  echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
fi
[ "$A1ROLE" = f ] && [ "$MAINROLE" = t ] || die "db-a1이 주 DB이고 db-main이 복제본인 상태여야 함 (rejoin 먼저)"
wait_stream db-main 10 || die "db-main이 지금 복제를 안 받는 중"
step "1 사람 승인"; approve "main으로 복귀"

step "2 db-a1 정상 종료, db-main 따라왔는지 확인"
rs db-a1 "sudo -n systemctl stop postgresql@17-main" && echo "db-a1 멈춤 ($(ts) KST, 여기부터 쓰기 멈춤)"
END=$(rs db-a1 "sudo -n $BIN/pg_controldata $PGDATA | awk -F': *' '/Latest checkpoint location/{print \$2}'")
echo "db-a1 마지막 기록 위치: $END"
ok=f; for i in $(seq 1 12); do
  ok=$(pq db-main "select pg_last_wal_receive_lsn() > '$END'::pg_lsn"); [ "$ok" = t ] && break; sleep 5
done
[ "$ok" = t ] || die "db-main이 db-a1 마지막 기록을 못 받음. 되돌리기: db-a1을 다시 켬(systemctl start)"
echo "db-main이 끝까지 받음"

step "3 db-main 승격, 복제본 옮기기"
for s in db_a1 db_a2 db_b2; do slot db-main $s; done
[ "$(pq db-main "select pg_promote(true, 60)")" = t ] || die "승격 실패"
[ "$(role db-main)" = f ] || die "승격 뒤에도 복제본 상태"
pq db-main "alter system reset primary_conninfo; alter system reset primary_slot_name; select pg_reload_conf();" >/dev/null
echo "db-main 이제 주 DB ($(ts) KST)"
for h in db-a2 db-b2; do
  repoint "$h" "$A1_IP" "$MAIN_IP"
  wait_stream "$h" 90 && echo "$h → db-main streaming" || echo "경고: $h 90초 안에 안 붙음, 따로 확인"
done

step "4 db-a1을 db-main 뒤에 붙이기"
put_conninfo db-a2 db-a1 "$MAIN_IP" db_a1 db_a1
rs db-a1 "sudo -n -u postgres touch $PGDATA/standby.signal && sudo -n systemctl start postgresql@17-main"
wait_stream db-a1 120 && echo "db-a1: db-main에서 복제 받는 중" || echo "경고: db-a1 안 붙음. 'pgbackrest --delta --type=standby restore'로 다시 만들어야 할 수 있음"
for s in db_main db_a2 db_b2; do pq db-a1 "select pg_drop_replication_slot('$s') from pg_replication_slots where slot_name='$s' and not active" >/dev/null 2>&1 || true; done
echo "db-a1 남은 슬롯: $(pq db-a1 "select coalesce(string_agg(slot_name, ','),'없음') from pg_replication_slots" 2>/dev/null || echo -)"

step "5 확인"
echo "동기 설정: $(pq db-main 'show synchronous_standby_names')"
echo "복제본: $(pq db-main "select string_agg(application_name||' '||state||' '||sync_state,', ' order by 1) from pg_stat_replication")"
n=0; for i in $(seq 1 12); do
  n=$(pq db-main "select count(*) from pg_stat_activity where backend_type='client backend' and usename<>'postgres'"); [ "$n" -gt 0 ] && break; sleep 5
done
echo "db-main에 붙은 앱 연결: $n"

step "6 백업"
rs db-main "sudo -n systemctl start --no-block pgbackrest-backup@full.service" && echo "새 전체 백업 시작 (repo2·repo3)"
echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초, 기록: $LOG"
