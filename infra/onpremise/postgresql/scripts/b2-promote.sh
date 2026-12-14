#!/usr/bin/env bash
# B2 승격 반자동 스크립트 (재해복구 2탭: A 거점 전체 장애 → B 인수)
# WSL에서 실행. db-b2, cp-b2는 jammy-b2를 거쳐 접속 (A가 죽어도 접속 가능)
#   미리보기(아무것도 안 바꿈): b2-promote.sh --dry-run
#   실제:                      b2-promote.sh
# 사람 승인 2번: "B로 승격" 입력(승격 전), "lease B" 입력(lease 넘기기 전)
# lease는 석현님이 손으로 넘김 (자동 전환은 나중에)
set -euo pipefail

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1
A_DB=("10.11.11.1" "10.11.21.1")   # db-main, db-a1 (B에서 a2로 가는 길은 없어서 뺌, 12/12 확인)
B_API=http://10.21.20.1:30080/v1/instructions
NS=jammy
LOG_DIR=${LOG_DIR:-$HOME/dr-evidence/b2-promote}
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/run-$(date +%Y%m%d-%H%M%S)$([ $DRY = 1 ] && echo -dry || true).txt"
exec > >(tee -a "$LOG") 2>&1

T0=$(date +%s)
ts() { TZ=Asia/Seoul date '+%H:%M:%S'; }
step() { echo; echo "##### [$(ts) KST, +$(( $(date +%s) - T0 ))초] $*"; }
die() { echo "!!! 멈춤: $*"; echo "기록: $LOG"; exit 1; }
plan() { echo "  (미리보기) 할 일: $*"; }
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10)
dbq() { "${SSH[@]}" db-b2 'cd /tmp && sudo -n runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1' <<<"$1"; }
kc() { "${SSH[@]}" cp-b2 sudo -n k3s kubectl -n "$NS" "$@"; }

echo "B2 승격 $([ $DRY = 1 ] && echo 미리보기 || echo 실제 실행), 시작 $(TZ=Asia/Seoul date '+%F %T KST')"

step "0 검사"
alive=$("${SSH[@]}" db-b2 "for h in ${A_DB[*]}; do timeout 3 bash -c \"</dev/tcp/\$h/5432\" 2>/dev/null && echo \$h; done" || true)
if [ -n "$alive" ]; then
  echo "A DB 닿음: $(echo $alive)"
  [ $DRY = 1 ] && echo "  (미리보기) 실제 실행이면 여기서 멈춤: A가 살아 있으면 주 DB가 두 개가 됨" || die "A DB가 살아 있음. 승격하지 않음"
else
  echo "A DB(main, a1) 모두 안 닿음"
fi
role=$(dbq "select pg_is_in_recovery()") || die "db-b2 접속 실패"
[ "$role" = t ] || die "db-b2가 이미 주 DB임 (pg_is_in_recovery=$role)"
echo "db-b2 역할: 복제본"
for i in $(seq 1 12); do
  pos=$(dbq "select pg_last_wal_receive_lsn() is null or pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn()")
  [ "$pos" = t ] && break
  echo "받은 WAL을 아직 반영 중, 5초 기다림"; sleep 5
done
LAST=$(dbq "select coalesce(to_char(pg_last_xact_replay_timestamp() at time zone 'Asia/Seoul','YYYY-MM-DD HH24:MI:SS'),'-')")
echo "마지막으로 반영한 거래: $LAST KST (이 뒤 A에서 생긴 데이터는 B에 없음)"
r3=$("${SSH[@]}" db-b2 'cd /tmp && sudo -n runuser -u postgres -- pgbackrest --stanza=jammy --repo=3 info' | grep -m1 'status' | xargs || true)
echo "AWS(repo3): ${r3:-확인 실패}"
kc get deploy jammy-platform-instruction-api >/dev/null || die "cp-b2 쿠버네티스 접속 실패"
echo "B 쿠버네티스: $(kc get nodes --no-headers | awk '{print $1"="$2}' | xargs)"

if [ $DRY = 1 ]; then
  step "1~7 (미리보기)"
  plan "사람 승인: 'B로 승격' 입력"
  plan "db-b2 승격(pg_promote), 쓰기 확인, 복제 설정 지우기"
  plan "AWS로 WAL 보내기 검사(pgbackrest check), 새 전체 백업 시작"
  plan "dispatcher 0→1, ingest-b·instruction-api 다시 시작, 준비될 때까지 기다림"
  plan "지시 API 응답 확인 ($B_API, 서명 없이 401이면 정상)"
  plan "사람 승인: 'lease B' 입력 → 석현님께 보낼 문구 출력"
  echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
fi

step "1 사람 승인"
read -r -p '정말 B로 넘기려면 "B로 승격" 이라고 입력: ' ans </dev/tty
[ "$ans" = "B로 승격" ] || die "입력이 달라서 멈춤 (아무것도 안 바뀜)"

step "2 db-b2 승격"
[ "$(dbq "select pg_promote(true, 60)")" = t ] || die "승격 실패"
[ "$(dbq "select pg_is_in_recovery()")" = f ] || die "승격 뒤에도 복제본 상태"
dbq "select txid_current()" >/dev/null || die "쓰기 확인 실패"
dbq "alter system reset primary_conninfo; alter system reset primary_slot_name; select pg_reload_conf();" >/dev/null
echo "db-b2 이제 주 DB, 쓰기 됨"

step "3 백업"
if "${SSH[@]}" db-b2 'cd /tmp && sudo -n runuser -u postgres -- pgbackrest --stanza=jammy check' >/dev/null 2>&1; then
  echo "AWS로 WAL 보내기 정상"
else
  echo "경고: pgbackrest check 실패. 계속 진행, 나중에 확인 필요"
fi
"${SSH[@]}" db-b2 'sudo -n systemctl start --no-block pgbackrest-backup@full.service' && echo "새 전체 백업 시작 (뒤에서 진행)"

step "4 B 앱"
kc scale deploy/jammy-platform-dispatcher --replicas=1
kc rollout restart deploy/jammy-platform-ingest-b deploy/jammy-platform-instruction-api
for d in jammy-platform-dispatcher jammy-platform-ingest-b jammy-platform-instruction-api; do
  kc rollout status deploy/$d --timeout=180s || die "$d 준비 안 됨"
done

step "5 지시 API 확인"
code=$("${SSH[@]}" cp-b2 "curl -s -o /dev/null -w '%{http_code}' -m 5 -X POST -H 'Content-Type: application/json' -d '{}' $B_API" || true)
case "$code" in
  401|400) echo "지시 API 응답 $code (서명 없어서 거절, 정상)";;
  *) die "지시 API 응답 이상: ${code:-없음}";;
esac

step "6 사람 승인 (lease)"
read -r -p 'lease를 B로 넘길 준비가 됐으면 "lease B" 라고 입력: ' ans </dev/tty
[ "$ans" = "lease B" ] || die "lease 단계 멈춤. B는 이미 주 DB이니 석현님과 따로 진행 필요"
cat <<MSG

----- 석현님께 보낼 문구 (Slack) -----
지금: A 전체 장애로 B 인수 진행 중. db-b2 승격 완료($(ts) KST), B 앱(dispatcher, ingest-b, 지시 API) 준비 완료
요청: lease db-primary 주인을 B로 넘겨 주세요
결정: B에 없는 데이터는 $LAST KST 이후분 (A 복구 뒤 확인)
--------------------------------------
MSG

step "7 기록"
echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초"
echo "B에 없는 데이터: $LAST KST 이후"
echo "A가 돌아오면: A 앱을 켜기 전에 db-main을 db-b2의 복제본으로 다시 만들 것 (주 DB 두 개 방지)"
echo "기록: $LOG"
