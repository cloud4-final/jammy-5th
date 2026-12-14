#!/usr/bin/env bash
# A 복귀 스크립트 (재해복구 2탭 뒤: B가 주 DB인 상태에서 A를 되살리기)
# WSL에서 실행. 두 단계로 나눠서 따로 실행함
#   a-failback.sh rejoin     [--dry-run]  1단계: A를 조용히 시키고, A DB 3대를 B 뒤에 붙임 (B는 계속 운영)
#   a-failback.sh switchover [--dry-run]  2단계: 점검 시간에 주 DB를 db-main으로 되돌림 (몇 분 저장 멈춤)
# 사람 승인: rejoin 전 "A 붙이기", switchover 전 "A로 복귀", lease 전 "lease A"
# DB 비밀번호는 화면에 안 나옴: db-a1의 접속 설정 줄을 서버끼리 그대로 옮겨 씀
set -euo pipefail

MODE=${1:-}; DRY=0; [ "${2:-}" = "--dry-run" ] && DRY=1
case "$MODE" in rejoin|switchover) ;; *) echo "사용: $0 rejoin|switchover [--dry-run]"; exit 2;; esac
A_DBS=(db-main db-a1 db-a2)
B_APPS=(jammy-platform-dispatcher jammy-platform-processor jammy-platform-archiver-b jammy-platform-ingest-b jammy-platform-instruction-api)
B_OFF="jammy-platform-dispatcher jammy-platform-processor jammy-platform-archiver-b"   # 복귀 뒤 0으로 두는 B 앱
PGDATA=/var/lib/postgresql/17/main
AUTO=$PGDATA/postgresql.auto.conf
BIN=/usr/lib/postgresql/17/bin
STATE=${LOG_DIR:-$HOME/dr-evidence/a-failback}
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
ka() { "${SSH[@]}" cp-a1 sudo -n k3s kubectl -n jammy "$@" </dev/null; }
kb() { "${SSH[@]}" cp-b2 sudo -n k3s kubectl -n jammy "$@" </dev/null; }
approve() { read -r -p "계속하려면 \"$1\" 이라고 입력: " ans </dev/tty; [ "$ans" = "$1" ] || die "입력이 달라서 멈춤"; }
pg_on() { rs "$1" "sudo -n systemctl is-active -q postgresql@17-main" && echo 켜짐 || echo 꺼짐; }
# db-a1의 primary_conninfo 줄(비밀번호 포함)을 받아 주소·이름만 바꿔 대상 서버 auto.conf에 씀. 화면에는 안 나옴
put_conninfo() { # 대상, 새 host, application_name, slot, 원본 파일
  local dst=$1 host=$2 app=$3 slot=$4 src=$5
  "${SSH[@]}" db-a1 "sudo -n grep -m1 '^primary_conninfo' $src" \
    | sed -E "s/host=[0-9.]+/host=$host/; s/ ?application_name=[A-Za-z0-9_]+//; s/'[[:space:]]*\$/ application_name=$app'/" \
    | grep -q . || die "db-a1에서 접속 설정 줄을 못 읽음"
  "${SSH[@]}" db-a1 "sudo -n grep -m1 '^primary_conninfo' $src" \
    | sed -E "s/host=[0-9.]+/host=$host/; s/ ?application_name=[A-Za-z0-9_]+//; s/'[[:space:]]*\$/ application_name=$app'/" \
    | "${SSH[@]}" "$dst" "sudo -n sh -c 'sed -i \"/^primary_conninfo/d;/^primary_slot_name/d\" $AUTO; cat >> $AUTO; echo \"primary_slot_name = '\\''$slot'\\''\" >> $AUTO; chown postgres:postgres $AUTO'"
  rs "$dst" "sudo -n grep -c '^primary_conninfo.*host=$host' $AUTO" >/dev/null || die "$dst 접속 설정 쓰기 실패"
}
wait_stream() { # 받는 서버, 기다릴 초
  for i in $(seq 1 $(( $2 / 5 ))); do
    [ "$(pq "$1" "select coalesce((select status from pg_stat_wal_receiver),'-')")" = streaming ] && return 0; sleep 5
  done; return 1
}

echo "A 복귀 $MODE $([ $DRY = 1 ] && echo 미리보기 || echo 실제 실행), 시작 $(TZ=Asia/Seoul date '+%F %T KST')"

step "0 검사"
b2role=$(pq db-b2 "select pg_is_in_recovery()") || die "db-b2 접속 실패"
if [ "$b2role" = t ]; then
  echo "db-b2: 복제본 (지금 주 DB는 A. 복귀할 상황 아님)"
  [ $DRY = 1 ] || die "B가 주 DB가 아니라서 멈춤"
else
  echo "db-b2: 주 DB"
fi
for h in "${A_DBS[@]}"; do echo "$h PostgreSQL: $(pg_on $h 2>/dev/null || echo 접속안됨)"; done
echo "A 앱(원하는 수): $(ka get deploy --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas 2>/dev/null | awk '{printf "%s=%s ", $1, $2}' || echo 접속안됨)"

if [ "$MODE" = rejoin ]; then
  if [ $DRY = 1 ]; then
    step "1~4 (미리보기)"
    plan "승인 'A 붙이기'"
    plan "A 앱 개수를 $STATE/a-replicas.txt에 적고 모두 0으로, db-main·a1·a2 PostgreSQL 멈춤"
    plan "db-main에만 있던 데이터 범위 기록, db-main 폴더를 옆에 복사해 둠, 세 대의 접속 설정 파일 보관"
    plan "AWS(repo3)에서 세 대를 바뀐 부분만 다시 받음(--delta, 복제본으로)"
    plan "db-main은 db-b2를, a1·a2는 db-main을 따라가게 설정, 슬롯 만들기, 켜고 복제 확인"
    echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
  fi
  step "1 사람 승인"; approve "A 붙이기"

  step "2 A 조용히 시키기"
  [ -s "$STATE/a-replicas.txt" ] || ka get deploy --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas > "$STATE/a-replicas.txt"
  echo "A 앱 원래 개수 보관: $STATE/a-replicas.txt"
  ka scale deploy --all --replicas=0 >/dev/null || die "A 앱 0으로 줄이기 실패 (cp-a1 접속 확인)"
  for i in $(seq 1 24); do
    pods=$(ka get pods --no-headers) || die "A Pod 목록 조회 실패 (cp-a1 접속 확인)"
    left=$(grep -cE '^jammy-platform-(dispatcher|processor|ingest|instruction-api)' <<<"$pods" || true)
    [ "$left" = 0 ] && break; sleep 5
  done
  [ "$left" = 0 ] || die "A 앱 Pod가 아직 ${left}개 남음. A DB를 멈추기 전에 확인 필요"
  echo "A 앱 모두 0 (dispatcher·processor·ingest·지시 API Pod 0개 확인)"
  for h in "${A_DBS[@]}"; do rs $h "sudo -n systemctl stop postgresql@17-main" && echo "$h PostgreSQL 멈춤"; done

  step "3 기록과 보관"
  STAMP=$(date +%m%d-%H%M)
  rs db-main "sudo -n $BIN/pg_controldata $PGDATA | grep -E 'TimeLineID|Latest checkpoint location|Time of latest checkpoint'" | sed 's/^/db-main 마지막 상태: /'
  rs db-main "sudo -n cp -a $PGDATA /var/lib/postgresql/main.before-failback-$STAMP" && echo "db-main 원본 폴더 보관: /var/lib/postgresql/main.before-failback-$STAMP"
  for h in "${A_DBS[@]}"; do rs $h "sudo -n cp -p $AUTO /var/lib/postgresql/auto.conf.before-failback-$STAMP"; done
  echo "$STAMP" > "$STATE/stamp.txt"

  step "4 AWS에서 다시 받기 (바뀐 부분만)"
  for h in "${A_DBS[@]}"; do
    rs $h "sudo -n runuser -u postgres -- pgbackrest --stanza=jammy --repo=3 --delta --type=standby --target-timeline=latest restore" >/dev/null 2>&1 || die "$h 복원 실패"
    echo "$h 복원 끝"
  done

  step "5 db-main을 db-b2 뒤에 붙이기"
  SAVED=/var/lib/postgresql/auto.conf.before-failback-$STAMP
  put_conninfo db-main 10.21.22.1 db_main db_main "$SAVED"
  pq db-b2 "select pg_create_physical_replication_slot('db_main') where not exists (select 1 from pg_replication_slots where slot_name='db_main')" >/dev/null
  rs db-main "sudo -n systemctl start postgresql@17-main"
  wait_stream db-main 180 || die "db-main이 db-b2에서 복제를 못 받음"
  echo "db-main: db-b2에서 복제 받는 중"

  step "6 db-a1·a2를 db-main 뒤에 붙이기"
  for s in db_a1 db_a2; do pq db-main "select pg_create_physical_replication_slot('$s') where not exists (select 1 from pg_replication_slots where slot_name='$s')" >/dev/null; done
  put_conninfo db-a1 10.11.11.1 db_a1 db_a1 "$SAVED"
  put_conninfo db-a2 10.11.11.1 db_a2 db_a2 "$SAVED"
  for h in db-a1 db-a2; do rs $h "sudo -n systemctl start postgresql@17-main"; done
  for h in db-a1 db-a2; do wait_stream $h 180 && echo "$h: db-main에서 복제 받는 중" || echo "경고: $h 복제 안 붙음, 따로 확인 필요"; done

  step "7 기록"
  echo "B → db-main → db-a1·a2 순서로 복제 중. B는 계속 주 DB"
  echo "A 앱은 0개 그대로. switchover 때 원래 개수로 켬"
  echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초, 기록: $LOG"
  exit 0
fi

# ---------- switchover ----------
mainrole=$(pq db-main "select pg_is_in_recovery()" 2>/dev/null || echo 접속안됨)
echo "db-main 역할: $mainrole (t=복제본이어야 함)"
echo "db-b2가 보내는 곳: $(pq db-b2 "select coalesce(string_agg(application_name||' '||state,', '),'없음') from pg_stat_replication" 2>/dev/null || echo -)"
if [ $DRY = 1 ]; then
  step "1~8 (미리보기)"
  plan "승인 'A로 복귀'"
  plan "B 앱(${B_APPS[*]}) 개수 보관 후 0으로"
  plan "db-b2 정상 종료, db-main이 마지막 기록까지 받았는지 확인"
  plan "db-main 승격"
  plan "db-b2를 db-main 복제본으로 다시 켜기 (슬롯 db_b2)"
  plan "동기 복제(a1·a2) 확인, A 앱 원래 개수로, B는 dispatcher·processor·archiver-b 0·나머지 원래대로"
  plan "새 전체 백업 시작, 승인 'lease A' → 석현님께 보낼 문구"
  echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
fi
[ "$b2role" = f ] && [ "$mainrole" = t ] || die "db-b2가 주 DB이고 db-main이 복제본인 상태여야 함 (rejoin 먼저)"
[ -s "$STATE/a-replicas.txt" ] || die "A 앱 원래 개수 파일이 없음 ($STATE/a-replicas.txt)"
step "1 사람 승인"; approve "A로 복귀"

step "2 B 쓰기 멈춤"
[ -s "$STATE/b-replicas.txt" ] || kb get deploy "${B_APPS[@]}" --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas > "$STATE/b-replicas.txt"
kb scale deploy "${B_APPS[@]}" --replicas=0 >/dev/null && echo "B 앱 0"
sleep 15

step "3 db-b2 정상 종료, db-main 따라왔는지 확인"
rs db-b2 "sudo -n systemctl stop postgresql@17-main" && echo "db-b2 멈춤"
END=$(rs db-b2 "sudo -n $BIN/pg_controldata $PGDATA | awk -F': *' '/Latest checkpoint location/{print \$2}'")
echo "db-b2 마지막 기록 위치: $END"
ok=f; for i in $(seq 1 12); do
  ok=$(pq db-main "select pg_last_wal_receive_lsn() > '$END'::pg_lsn"); [ "$ok" = t ] && break; sleep 5
done
[ "$ok" = t ] || die "db-main이 db-b2 마지막 기록을 못 받음. 되돌리기: db-b2를 다시 켜고(systemctl start) B 앱 개수 복구"
echo "db-main이 끝까지 받음"

step "4 db-main 승격"
[ "$(pq db-main "select pg_promote(true, 60)")" = t ] || die "승격 실패"
[ "$(pq db-main "select pg_is_in_recovery()")" = f ] || die "승격 뒤에도 복제본 상태"
echo "db-main 이제 주 DB (쓰기 시험은 동기 복제 때문에 하지 않음, 6단계에서 복제본 확인)"

step "5 db-b2를 db-main 뒤에 붙이기"
pq db-main "select pg_create_physical_replication_slot('db_b2') where not exists (select 1 from pg_replication_slots where slot_name='db_b2')" >/dev/null
put_conninfo db-b2 10.11.11.1 db_b2 db_b2 "$AUTO"
rs db-b2 "sudo -n -u postgres touch $PGDATA/standby.signal && sudo -n systemctl start postgresql@17-main"
wait_stream db-b2 120 && echo "db-b2: db-main에서 복제 받는 중" || echo "경고: db-b2 안 붙음. 'pgbackrest --delta --type=standby restore'로 다시 만들어야 할 수 있음"

step "6 동기 복제, 앱"
echo "동기 설정: $(pq db-main 'show synchronous_standby_names')"
echo "복제본: $(pq db-main "select string_agg(application_name||' '||state||' '||sync_state,', ' order by 1) from pg_stat_replication")"
while read -r n r; do ka scale deploy "$n" --replicas="$r" >/dev/null; done < "$STATE/a-replicas.txt" && echo "A 앱 원래 개수로"
while read -r n r; do [[ " $B_OFF " == *" $n "* ]] && r=0; kb scale deploy "$n" --replicas="$r" >/dev/null; done < "$STATE/b-replicas.txt" && echo "B 앱: dispatcher·processor·archiver-b 0, 나머지 원래대로"

step "7 백업"
rs db-main "sudo -n systemctl start --no-block pgbackrest-backup@full.service" && echo "새 전체 백업 시작 (repo2·repo3)"

step "8 사람 승인 (lease)"
approve "lease A"
cat <<MSG

----- 석현님께 보낼 문구 (Slack) -----
지금: A 복귀 완료. db-main 다시 주 DB($(ts) KST), A 앱 원래대로, B dispatcher 0
요청: lease db-primary 주인을 A로 넘겨 주세요
결정: B는 다시 복제본(db-b2), 다음 백업부터 repo2·repo3 정상
--------------------------------------
MSG
echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초, 기록: $LOG"
mv "$STATE/a-replicas.txt" "$STATE/a-replicas.done-$(date +%m%d-%H%M).txt"; mv "$STATE/b-replicas.txt" "$STATE/b-replicas.done-$(date +%m%d-%H%M).txt"
