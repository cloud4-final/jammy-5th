#!/usr/bin/env bash
# A 복귀 스크립트 (재해복구 2탭 뒤: B가 주 DB인 상태에서 A를 되살리기)
# WSL에서 실행. 두 단계로 나눠서 따로 실행함
#   a-failback.sh rejoin     [--dry-run]  1단계: A를 조용히 시키고, A DB 3대를 B 뒤에 붙임 (B는 계속 운영)
#   a-failback.sh switchover [--dry-run]  2단계: 점검 시간에 주 DB를 db-main으로 되돌림 (몇 분 저장 멈춤)
# 사람 승인: rejoin 전 "A 붙이기", switchover 전 "A로 복귀" (승인 뒤 lease A 전환까지 이어서 진행, 단계 실패 시 멈춤)
# switchover 순서: A 복제 확인 → B 입구 0·raw-b 비우기 → lease A → B 앱 0 → db-b2 종료 → 위치 비교 → db-main 승격 → A 앱 기동 → db-b2 재연결
# lease A부터 db-main 승격까지 A dispatcher·processor는 0개 유지 (A DB가 아직 복제본이라 저장 실패 방지)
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
LEASE_CTL=${LEASE_CTL:-$HOME/jammy-5th/infra/aws/scripts/lease_ctl.py}
MAX_LAG=${MAX_LAG:-16777216}   # db-main이 db-b2보다 이만큼(바이트) 이상 뒤처지면 복귀 안 함
mkdir -p "$STATE"
LOG="$STATE/$MODE-$(date +%Y%m%d-%H%M%S)$([ $DRY = 1 ] && echo -dry || true).txt"
exec > >(tee -a "$LOG") 2>&1

T0=$(date +%s)
ts() { TZ=Asia/Seoul date '+%H:%M:%S'; }
step() { echo; echo "##### [$(ts) KST, +$(( $(date +%s) - T0 ))초] $*"; }
die() { echo "[멈춤] $*"; echo "기록: $LOG"; exit 1; }
plan() { echo "  (미리보기) 할 일: $*"; }
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10)
pq() { "${SSH[@]}" "$1" 'cd /tmp && sudo -n runuser -u postgres -- psql -d jammy -X -At -v ON_ERROR_STOP=1' <<<"$2"; }
rs() { local h=$1; shift; "${SSH[@]}" "$h" "cd /tmp && $*"; }
ka() { "${SSH[@]}" cp-a1 sudo -n k3s kubectl -n jammy "$@" </dev/null; }
kb() { "${SSH[@]}" cp-b2 sudo -n k3s kubectl -n jammy "$@" </dev/null; }
trim() { sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' <<<"$1"; }
approve() { read -r -p "계속하려면 \"$1\" 이라고 입력: " ans </dev/tty; [ "$(trim "$ans")" = "$1" ] || die "입력이 달라서 멈춤"; }
# 지정한 클러스터(ka/kb)에서 이름이 맞는 Pod가 0개가 될 때까지 최대 2분 기다림
wait_zero() { # ka|kb, Pod 이름 정규식, 설명
  local pods left=x
  for i in $(seq 1 24); do
    pods=$($1 get pods --no-headers) || die "$3 Pod 목록 조회 실패"
    left=$(grep -cE "^($2)" <<<"$pods" || true)
    [ "$left" = 0 ] && return 0; sleep 5
  done
  die "$3 Pod가 아직 ${left}개 남음"
}
A_CORE='jammy-platform-(dispatcher|processor|ingest|instruction-api)'
B_CORE='jammy-platform-(dispatcher|processor|archiver-b|ingest-b|instruction-api)'
lease() { python3 "$LEASE_CTL" "$@"; }
# operator 역할 임시 자격 증명을 한 번만 받아 둠 (MFA 한 번). 화면·기록에 출력하지 않음
lease_login() {
  [ -n "${AWS_SESSION_TOKEN:-}" ] && return 0
  local env
  env=$(python3 -c 'import boto3
c = boto3.Session(profile_name="jammy-operator").get_credentials().get_frozen_credentials()
print(f"export AWS_ACCESS_KEY_ID={c.access_key} AWS_SECRET_ACCESS_KEY={c.secret_key} AWS_SESSION_TOKEN={c.token}")') || return 1
  eval "$env"
}
# lease show 결과에서 holder, epoch, 만료 후 지난 초(유효하면 음수)를 읽음
lease_state() {
  local out; out=$(lease show) || return 1
  L_HOLDER=$(sed -n 's/^holder=\([AB]\) .*/\1/p' <<<"$out")
  L_EPOCH=$(sed -n 's/^holder=[AB] epoch=\([0-9]*\) .*/\1/p' <<<"$out")
  if grep -q '만료 (' <<<"$out"; then L_PAST=$(sed -n 's/.*만료 (\([0-9]*\)초 지남).*/\1/p' <<<"$out")
  else L_PAST=-$(sed -n 's/.*남은 \([0-9]*\)초.*/\1/p' <<<"$out"); fi
  [ -n "$L_HOLDER" ] && [ -n "$L_EPOCH" ] && [ -n "$L_PAST" ]
}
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
  wait_zero ka "$A_CORE" "A 앱(A DB를 멈추기 전에 확인 필요)"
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
REP=$(pq db-b2 "select coalesce(max(state||' '||pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)::bigint),'없음') from pg_stat_replication where application_name='db_main'" 2>/dev/null || echo 접속안됨)
echo "db-main 복제 상태(상태 뒤처진바이트): $REP"
if pods=$(ka get pods --no-headers 2>/dev/null); then apods=$(grep -cE "^($A_CORE)" <<<"$pods" || true); else apods=조회실패; fi
echo "A dispatcher·processor·ingest·지시 API Pod: ${apods}개 (0이어야 함)"
[ -f "$LEASE_CTL" ] || die "lease_ctl.py 없음: $LEASE_CTL (LEASE_CTL로 경로 지정)"
if lease_login && lease_state; then
  echo "lease: holder=$L_HOLDER epoch=$L_EPOCH 만료 후 ${L_PAST}초 (음수=유효)"
else
  [ $DRY = 1 ] && { echo "lease 조회 실패 (operator 역할 로그인 확인 필요)"; L_HOLDER=?; L_EPOCH=?; } || die "operator 역할 로그인 또는 lease 조회 실패"
fi
if [ $DRY = 1 ]; then
  step "1~8 (미리보기)"
  plan "승인 'A로 복귀' 1번, 이후 자동 진행 (단계 실패 시 멈춤)"
  plan "B 입구 닫기: ingest-b 0, Pod 0개 확인 (최대 60초)"
  plan "raw-b processor 남은 것 0 확인 (최대 60초). 0이 아니면 lease 전환 안 하고 ingest-b 원래대로"
  plan "lease 전환: holder B→A, epoch $L_EPOCH→+1, 만료 상태로 전환(A 앱 기동 후 dispatcher 갱신으로 유효화) (A dispatcher·processor 0개 유지, B는 갱신 실패로 fence)"
  plan "B fence 확인 후 B 앱(${B_APPS[*]}) 개수 보관, 0으로, Pod 0개 확인"
  plan "db-b2 정상 종료, db-main이 마지막 기록까지 받았는지 확인"
  plan "db-main 승격"
  plan "A 앱 원래 개수로, A dispatcher의 lease 갱신과 jammy-a fence 해제 확인"
  plan "db-b2를 db-main 복제본으로 다시 켜기 (슬롯 db_b2), db-b2에 남은 슬롯 db_main 삭제, B는 dispatcher·processor·archiver-b 0·나머지 원래대로"
  plan "site_lease_state jammy-b 행 holder=false 정리, 새 전체 백업 시작"
  echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
fi
[ "$b2role" = f ] && [ "$mainrole" = t ] || die "db-b2가 주 DB이고 db-main이 복제본인 상태여야 함 (rejoin 먼저)"
[ -s "$STATE/a-replicas.txt" ] || die "A 앱 원래 개수 파일이 없음 ($STATE/a-replicas.txt)"
[ "$apods" = 0 ] || die "A 앱 Pod가 ${apods}개 켜져 있음. lease A 전에 0개여야 함"
read -r rstate rlag <<<"$REP"
[ "$rstate" = streaming ] && [ "${rlag:-x}" -lt "$MAX_LAG" ] 2>/dev/null || die "db-main이 db-b2를 따라오지 못함 ($REP)"
[ "$L_HOLDER" = A ] && echo "lease 이미 A (이전 실행에서 전환됨). 전환 단계는 건너뜀"
step "1 사람 승인"; approve "A로 복귀"

step "2 lease A 전환"
if [ "$L_HOLDER" = B ]; then
  lease_state && [ "$L_HOLDER" = B ] || die "승인 사이 lease가 바뀜: holder=$L_HOLDER (아무것도 안 바뀜)"
  # B 입구 먼저 닫고 남은 계량을 B processor가 다 넣은 뒤 lease 전환 (전환 뒤 B는 fence라 처리 못 함, 12/16 9건 미처리)
  [ -s "$STATE/b-replicas.txt" ] || kb get deploy "${B_APPS[@]}" --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas > "$STATE/b-replicas.txt"
  IB=$(awk '$1=="jammy-platform-ingest-b"{print $2}' "$STATE/b-replicas.txt")
  # 전환 중단 시 되돌리기: B가 주인이고 db-b2에 쓸 수 있으면 ingest-b 복구, 아니면 상태·조치를 남기고 멈춤
  # (set -e라도 여기 조회 실패로 꺼지지 않게 모든 조회에 || 처리)
  b_back() {
    local why=$1 lh=조회실패 bw
    if lease_state 2>/dev/null; then lh=$L_HOLDER; fi
    bw=$(pq db-b2 "select pg_is_in_recovery()::text || ' ' || coalesce((select fenced::text from jammy.site_lease_state where site_id='jammy-b'),'-')" 2>/dev/null) || bw=조회실패
    if [ "$lh" = B ] && [ "$bw" = "false false" ]; then
      if kb scale deploy jammy-platform-ingest-b --replicas="${IB:-1}" >/dev/null 2>&1; then
        die "$why. lease 전환 중단, ingest-b 원래대로 ${IB:-1}개, B 계속 주인"
      fi
      why="$why, ingest-b 복구 명령도 실패"
    fi
    echo "현재 상태: lease=$lh, db-b2 복제본·fenced=$bw, ingest-b 0개"
    echo "조치: lease holder=B, db-b2 'false false' 확인 뒤 cp-b2에서 kubectl -n jammy scale deploy jammy-platform-ingest-b --replicas=${IB:-1}"
    die "$why. B 쓰기 가능 확인 안 됨, ingest-b 0 유지, 사람 판단 필요"
  }
  kb scale deploy jammy-platform-ingest-b --replicas=0 >/dev/null || die "ingest-b 0으로 줄이기 실패 (아무것도 안 바뀜)"
  # 줄이기 요청 뒤에도 종료 중인 Pod가 받은 요청을 raw-b에 넣을 수 있음 → Pod가 실제로 사라진 뒤 큐 판정
  ip='?'; for i in $(seq 1 12); do
    if out=$(kb get pods --no-headers 2>/dev/null); then ip=$(grep -c '^jammy-platform-ingest-b-' <<<"$out" || true); else ip='?'; fi
    [ "$ip" = 0 ] && break; sleep 5
  done
  [ "$ip" = 0 ] || b_back "ingest-b Pod 종료 확인 안 됨 (남은 Pod $ip)"
  echo "ingest-b Pod 0개: B로 새 계량 안 들어감 (송신기는 A 입구가 뜰 때까지 재시도)"
  np='?'; for i in $(seq 1 12); do
    np=$("${SSH[@]}" js-b1 'curl -s "http://127.0.0.1:8222/jsz?streams=true&consumers=true"' </dev/null | jq -r '[.account_details[]?.stream_detail[]? | select(.name=="raw-b") | .consumer_detail[]? | select(.name=="processor") | (.num_pending+.num_ack_pending)][0] // "?"' 2>/dev/null) || np='?'
    [ "$np" = 0 ] && break; sleep 5
  done
  echo "raw-b processor 남은 것: $np (0이면 B 계량 모두 DB 반영)"
  [ "$np" = 0 ] || b_back "B 계량 반영 확인 안 됨 (남은 것 ${np:-?})"
  lease switch --holder B --to A --epoch "$L_EPOCH" --expired --reason "a-failback $(TZ=Asia/Seoul date '+%F %T KST')" \
    || b_back "lease 전환 실패 또는 시간 초과"
  lease_state && [ "$L_HOLDER" = A ] || b_back "전환 뒤 lease A 확인 안 됨"
fi
echo "lease: holder=A epoch=$L_EPOCH (A dispatcher·processor는 db-main 승격 전까지 0개)"
for i in $(seq 1 6); do
  fz=$(pq db-b2 "select coalesce((select fenced::text from jammy.site_lease_state where site_id='jammy-b'),'-')" 2>/dev/null || echo -)
  [ "$fz" = true ] && break; sleep 5
done
echo "B fence: $fz (true면 B 쓰기 멈춤 확인, 아니어도 다음 단계에서 B 앱을 0으로 줄임)"

step "3 B 앱 0"
[ -s "$STATE/b-replicas.txt" ] || kb get deploy "${B_APPS[@]}" --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas > "$STATE/b-replicas.txt"
kb scale deploy "${B_APPS[@]}" --replicas=0 >/dev/null || die "B 앱 0으로 줄이기 실패 (cp-b2 접속 확인). lease는 A, A 앱은 0이라 새 지시는 SQS에서 대기"
wait_zero kb "$B_CORE" "B 앱"
echo "B 앱 모두 0 (Pod 0개 확인)"

step "4 db-b2 정상 종료, db-main 따라왔는지 확인"
rs db-b2 "sudo -n systemctl stop postgresql@17-main" && echo "db-b2 멈춤"
END=$(rs db-b2 "sudo -n $BIN/pg_controldata $PGDATA | awk -F': *' '/Latest checkpoint location/{print \$2}'")
echo "db-b2 마지막 기록 위치: $END"
ok=f; for i in $(seq 1 12); do
  ok=$(pq db-main "select pg_last_wal_receive_lsn() > '$END'::pg_lsn"); [ "$ok" = t ] && break; sleep 5
done
[ "$ok" = t ] || die "db-main이 db-b2 마지막 기록을 못 받음. 되돌리기: db-b2를 다시 켜고 B 앱 개수 복구, lease는 석현님과 B로 되돌림"
echo "db-main이 끝까지 받음"

step "5 db-main 승격"
[ "$(pq db-main "select pg_promote(true, 60)")" = t ] || die "승격 실패"
[ "$(pq db-main "select pg_is_in_recovery()")" = f ] || die "승격 뒤에도 복제본 상태"
echo "db-main 이제 주 DB"

step "6 A 앱 기동"
while read -r n r; do ka scale deploy "$n" --replicas="$r" >/dev/null || die "A 앱 $n 켜기 실패"; done < "$STATE/a-replicas.txt"
echo "A 앱 원래 개수로"
ok=f; for i in $(seq 1 24); do
  lease_state && [ "$L_HOLDER" = A ] && [ "$L_PAST" -lt 0 ] \
    && [ "$(pq db-main "select coalesce((select fenced::text from jammy.site_lease_state where site_id='jammy-a'),'-')")" = false ] && { ok=t; break; }
  sleep 5
done
[ "$ok" = t ] && echo "A dispatcher lease 갱신 중, jammy-a fence 해제 (epoch $L_EPOCH)" || echo "경고: 2분 안에 A lease 갱신·fence 해제 확인 안 됨. dispatcher 로그 확인 필요"

step "7 db-b2를 db-main 뒤에 붙이기, B 앱 정리"
pq db-main "select pg_create_physical_replication_slot('db_b2') where not exists (select 1 from pg_replication_slots where slot_name='db_b2')" >/dev/null
put_conninfo db-b2 10.11.11.1 db_b2 db_b2 "$AUTO"
rs db-b2 "sudo -n -u postgres touch $PGDATA/standby.signal && sudo -n systemctl start postgresql@17-main"
wait_stream db-b2 120 && echo "db-b2: db-main에서 복제 받는 중" || echo "경고: db-b2 안 붙음. 'pgbackrest --delta --type=standby restore'로 다시 만들어야 할 수 있음"
pq db-b2 "select pg_drop_replication_slot('db_main') from pg_replication_slots where slot_name='db_main' and not active" >/dev/null 2>&1 \
  && echo "db-b2 남은 슬롯: $(pq db-b2 "select coalesce(string_agg(slot_name,','),'없음') from pg_replication_slots")" \
  || echo "경고: db-b2 슬롯 db_main 삭제 실패, 따로 확인 필요 (남겨 두면 WAL이 쌓임)"
echo "동기 설정: $(pq db-main 'show synchronous_standby_names')"
echo "복제본: $(pq db-main "select string_agg(application_name||' '||state||' '||sync_state,', ' order by 1) from pg_stat_replication")"
while read -r n r; do [[ " $B_OFF " == *" $n "* ]] && r=0; kb scale deploy "$n" --replicas="$r" >/dev/null || echo "경고: B 앱 $n 개수 복구 실패"; done < "$STATE/b-replicas.txt"
echo "B 앱: dispatcher·processor·archiver-b 0, 나머지 원래대로"
n=$(pq db-main "with u as (update jammy.site_lease_state set holder=false, fenced=true where site_id='jammy-b' and holder returning 1) select count(*) from u") || n=실패
echo "site_lease_state jammy-b 정리(holder=false): ${n}행"
echo "site_lease_state: $(pq db-main "select string_agg(site_id||' holder='||holder||' epoch='||epoch||' fenced='||fenced,', ' order by 1) from jammy.site_lease_state")"

step "8 백업, 기록"
rs db-main "sudo -n systemctl start --no-block pgbackrest-backup@full.service" && echo "새 전체 백업 시작 (repo2·repo3)"
echo "확인 남음: 첫 신규 지시 ACK (commands acked), A 큐 해소, 백업 완료, B 체류 계량 재주입 후 누락·중복 0"
echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초, 기록: $LOG"
mv "$STATE/a-replicas.txt" "$STATE/a-replicas.done-$(date +%m%d-%H%M).txt"; mv "$STATE/b-replicas.txt" "$STATE/b-replicas.done-$(date +%m%d-%H%M).txt"
