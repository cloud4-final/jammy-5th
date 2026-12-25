#!/usr/bin/env bash
# B2 승격 반자동 스크립트 (재해복구 2탭: A 거점 전체 장애 → B 인수)
# WSL에서 실행. db-b2, cp-b2는 jammy-b2를 거쳐 접속 (A가 죽어도 접속 가능)
#   미리보기(아무것도 안 바꿈): b2-promote.sh --dry-run
#   실제:                      b2-promote.sh
# 사람 승인 1번("B로 승격") 뒤 lease 인수 → db-b2 승격 → B 앱 기동을 이어서 진행, 단계 실패 시 멈춤
# lease 인수는 lease_ctl.py takeover (operator 역할, MFA). 만료 후 MIN_EXPIRED초가 지나야 진행
# 승인 직후 B Flux를 멈춤(A는 닿을 때만). Flux는 A 복귀가 끝난 뒤 a-failback.sh flux-resume으로 다시 켬
# B 앱은 dispatcher·processor·ingest-b·instruction-api 4개만 기다리고, 보관기(archiver-b)는 실패해도 "보관 미완료"로 남기고 진행
set -euo pipefail

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1
A_DB=("10.11.11.1" "10.11.21.1")   # db-main, db-a1 (B에서 a2로 가는 길은 없어서 뺌, 12/12 확인)
B_API=http://10.21.20.1:30080/v1/instructions
NS=jammy
LEASE_CTL=${LEASE_CTL:-$HOME/jammy-5th/infra/aws/scripts/lease_ctl.py}
SAFETY_TOOL=${SAFETY_TOOL:-}
SAFETY_TOOL_REQUIRED=${SAFETY_TOOL_REQUIRED:-0}
FLUX_STATE=${FLUX_STATE:-$HOME/dr-evidence}   # 스크립트가 멈춘 Flux 객체 목록을 두는 곳 (a-failback과 같이 씀)
MIN_EXPIRED=${MIN_EXPIRED:-180}   # lease 만료 후 이 시간이 지나야 인수 (A ingest 차단 150초보다 뒤)
LOG_DIR=${LOG_DIR:-$HOME/dr-evidence/b2-promote}
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/run-$(date +%Y%m%d-%H%M%S)$([ $DRY = 1 ] && echo -dry || true).txt"
exec > >(tee -a "$LOG") 2>&1

T0=$(date +%s)
ts() { TZ=Asia/Seoul date '+%H:%M:%S'; }
step() { echo; echo "##### [$(ts) KST, +$(( $(date +%s) - T0 ))초] $*"; }
die() { echo "!!! 멈춤: $*"; echo "기록: $LOG"; exit 1; }
plan() { echo "  (미리보기) 할 일: $*"; }
# Check before Flux, lease, or DB changes in the rehearsal that requires the hook.
if [ "$SAFETY_TOOL_REQUIRED" = 1 ] && [ "$DRY" = 0 ] && [ ! -x "$SAFETY_TOOL" ]; then
  die "합동시험용 안전 점검 도구가 없거나 실행할 수 없음"
fi
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10)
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
trim() { sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' <<<"$1"; }
dbq() { "${SSH[@]}" db-b2 'cd /tmp && sudo -n runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1' <<<"$1"; }
kc() { "${SSH[@]}" cp-b2 sudo -n k3s kubectl -n "$NS" "$@"; }
# 네임스페이스를 정하지 않는 kubectl (Flux 객체용). 인자는 원격에서 그대로 쓰이게 따옴표 처리
kxa() { "${SSH[@]}" cp-a1 "sudo -n k3s kubectl $(printf '%q ' "$@")" </dev/null; }
kxb() { "${SSH[@]}" cp-b2 "sudo -n k3s kubectl $(printf '%q ' "$@")" </dev/null; }
FLUX_KINDS="kustomizations.kustomize.toolkit.fluxcd.io helmreleases.helm.toolkit.fluxcd.io"
# 종류 네임스페이스 이름 suspend(true|false) 한 줄씩
flux_list() { # kxa|kxb
  local k out
  for k in $FLUX_KINDS; do
    out=$($1 get "$k" -A --no-headers -o custom-columns=NS:.metadata.namespace,N:.metadata.name,S:.spec.suspend) || return 1
    awk -v k="$k" 'NF{print k, $1, $2, ($3=="true"?"true":"false")}' <<<"$out"
  done
}
flux_summary() { # kxa|kxb → "멈춤 n/전체 m" 또는 조회 실패
  local l; l=$(flux_list "$1" 2>/dev/null) || { echo "조회 실패"; return 0; }
  echo "멈춤 $(grep -c ' true$' <<<"$l" || true)/전체 $(grep -c . <<<"$l" || true)"
}
# 켜져 있는 Flux 객체를 모두 멈추고 목록을 남김. Kustomization 먼저(HelmRelease를 Git 값으로 되돌리지 못하게)
flux_suspend() { # A|B, kxa|kxb
  local site=$1 kx=$2 list k ns n st
  list=$(flux_list "$kx") || return 1
  [ -n "$list" ] || return 1
  mkdir -p "$FLUX_STATE"
  while read -r k ns n st; do
    [ "$st" = true ] && continue
    $kx -n "$ns" patch "$k" "$n" --type=merge -p '{"spec":{"suspend":true}}' >/dev/null || return 1
    echo "$k $ns $n" >> "$FLUX_STATE/flux-suspended-$site.txt"
  done <<<"$list"
  list=$(flux_list "$kx") || return 1
  ! grep -q ' false$' <<<"$list"
}
# 멈춘 뒤에도 이미 시작된 적용(Helm upgrade 등)은 끝까지 감. 그게 끝나야 앱 개수를 바꿔도 되돌려지지 않음
flux_settle() { # A|B, kxa|kxb → 진행 중인 적용이 없을 때까지 최대 300초
  local site=$1 kx=$2 busy i
  for i in $(seq 1 60); do
    busy=$($kx get helmreleases.helm.toolkit.fluxcd.io,kustomizations.kustomize.toolkit.fluxcd.io -A -o json 2>/dev/null \
      | jq -r '.items[] | select(any(.status.conditions[]?; (.type=="Reconciling" and .status=="True") or (.type=="Ready" and .status=="Unknown"))) | "\(.kind)/\(.metadata.namespace)/\(.metadata.name)"' 2>/dev/null) || busy="조회 실패"
    [ -z "$busy" ] && { echo "$site Flux: 진행 중인 적용 없음"; return 0; }
    [ "$i" = 1 ] && echo "$site Flux 적용 진행 중, 끝날 때까지 기다림: $(tr '\n' ' ' <<<"$busy")"
    sleep 5
  done
  echo "$site Flux 적용이 5분 넘게 안 끝남: $(tr '\n' ' ' <<<"$busy")"; return 1
}
safety_check() { # 단계 이름
  if [ -z "$SAFETY_TOOL" ]; then echo "안전 점검 도구: 아직 연결 안 됨, 건너뜀 ($1)"; return 0; fi
  echo "안전 점검 ($1): $SAFETY_TOOL"
  "$SAFETY_TOOL" "$1" || die "안전 점검 실패 ($1). 여기까지 바뀐 것: 위 기록 참고"
}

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
echo "B Flux: $(flux_summary kxb)"
echo "A Flux: $(flux_summary kxa) (A가 죽었으면 조회 실패가 정상)"
[ -f "$LEASE_CTL" ] || die "lease_ctl.py 없음: $LEASE_CTL (LEASE_CTL로 경로 지정)"
lease_login || die "operator 역할 로그인 실패 (jammy-operator 프로필·MFA 확인)"
lease_state || die "lease 조회 실패"
echo "lease: holder=$L_HOLDER epoch=$L_EPOCH 만료 후 ${L_PAST}초"
if [ "$L_HOLDER" = B ]; then
  echo "lease 이미 B (이전 실행에서 인수됨). 인수 단계는 건너뜀"
elif [ "$L_PAST" -lt "$MIN_EXPIRED" ]; then
  msg="lease가 아직 A이고 만료 후 ${MIN_EXPIRED}초가 안 지남 (지금 ${L_PAST}초)"
  [ $DRY = 1 ] && echo "  (미리보기) 실제 실행이면 여기서 멈춤: $msg" || die "$msg"
fi

if [ $DRY = 1 ]; then
  step "1~7 (미리보기)"
  plan "사람 승인: 'B로 승격' 입력"
  plan "B Flux 멈춤(Kustomization·HelmRelease)과 이미 시작된 적용이 끝날 때까지 기다림(최대 5분, 못 멈추거나 안 끝나면 여기서 멈춤), A Flux는 닿으면 멈춤"
  plan "안전 점검 도구 (${SAFETY_TOOL:-아직 연결 안 됨, 건너뜀})"
  plan "lease 인수: holder A→B, epoch ${L_EPOCH}→$((L_EPOCH + 1)) (operator MFA)"
  plan "db-b2 승격(pg_promote), 쓰기 확인, 복제 설정 지우기"
  plan "AWS로 WAL 보내기 검사(pgbackrest check), 새 전체 백업 시작"
  plan "dispatcher·processor·archiver-b 0→1, ingest-b·instruction-api 다시 시작, 앱 4개 준비 기다림 (archiver-b는 실패해도 '보관 미완료'로 진행)"
  plan "B portal-publisher가 있으면 1개로 올리고 준비 확인 (실패 시 경고)"
  plan "지시 API 응답 확인 ($B_API, 서명 없이 401이면 정상)"
  echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
fi

step "1 사람 승인"
read -r -p '정말 B로 넘기려면 "B로 승격" 이라고 입력: ' ans </dev/tty
[ "$(trim "$ans")" = "B로 승격" ] || die "입력이 달라서 멈춤 (아무것도 안 바뀜)"

step "1b Flux 멈춤"
flux_suspend B kxb || die "B Flux 멈춤 실패 (lease·DB는 아직 안 바뀜). cp-b2에서 Flux 객체 상태 확인"
echo "B Flux 멈춤: $(flux_summary kxb)"
flux_settle B kxb || die "B Flux 적용이 안 끝남 (lease·DB는 아직 안 바뀜). 끝난 뒤 다시 실행"
if flux_suspend A kxa 2>/dev/null; then FLUX_A="멈춤"; flux_settle A kxa || FLUX_A="멈춤 (적용 진행 중이었음, rejoin 전에 확인)"; else FLUX_A="못 멈춤 (A 안 닿음, rejoin 때 멈춤)"; fi
echo "A Flux: $FLUX_A"
echo "멈춘 목록: $FLUX_STATE/flux-suspended-{A,B}.txt (A 복귀 뒤 a-failback.sh flux-resume으로 다시 켬)"
safety_check before-takeover

step "2 lease 인수"
if [ "$L_HOLDER" = B ]; then
  echo "lease 이미 B, 건너뜀"
else
  lease_state || die "lease 다시 조회 실패 (아무것도 안 바뀜)"
  [ "$L_HOLDER" = A ] && [ "$L_PAST" -ge "$MIN_EXPIRED" ] || die "승인 사이 lease가 바뀜: holder=$L_HOLDER 만료 후 ${L_PAST}초 (아무것도 안 바뀜)"
  lease takeover --to B --epoch "$L_EPOCH" --reason "b2-promote $(TZ=Asia/Seoul date '+%F %T KST')" || die "lease 인수 거절 (아무것도 안 바뀜)"
  lease_state && [ "$L_HOLDER" = B ] || die "인수 뒤에도 lease가 B가 아님"
fi
echo "lease: holder=B epoch=$L_EPOCH"

step "3 db-b2 승격"
# Preserve the last receive/replay boundary while this database is still a standby.
# Recovery proceeds if evidence collection fails, but that run cannot auto-plan an A repair.
boundary_file="$FLUX_STATE/b-standby-before-promotion-epoch-$L_EPOCH.json"
if [ ! -e "$boundary_file" ]; then
  boundary_capture=$(dbq "select json_build_object(
      'replayed_at_utc', to_char(pg_last_xact_replay_timestamp() at time zone 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'),
      'replay_lsn', pg_last_wal_replay_lsn()::text)
      where pg_is_in_recovery() and pg_last_xact_replay_timestamp() is not null
        and pg_last_wal_receive_lsn()=pg_last_wal_replay_lsn()" 2>/dev/null) || boundary_capture=
  if [ -n "$boundary_capture" ] && staged=$(mktemp "$FLUX_STATE/.b-standby-XXXXXXXX"); then
    if jq -ce --argjson epoch "$L_EPOCH" '. + {b_lease_epoch:$epoch}' <<<"$boundary_capture" > "$staged"; then
      ln "$staged" "$boundary_file" || echo "경계 기록을 이미 보관했거나 기록할 수 없습니다."
    fi
    rm -f "$staged"
  else
    echo "A 전환 경계용 B 재생 시각을 확인하지 못했습니다."
  fi
fi
[ "$(dbq "select pg_promote(true, 60)")" = t ] || die "승격 실패"
[ "$(dbq "select pg_is_in_recovery()")" = f ] || die "승격 뒤에도 복제본 상태"
dbq "select txid_current()" >/dev/null || die "쓰기 확인 실패"
dbq "alter system reset primary_conninfo; alter system reset primary_slot_name; select pg_reload_conf();" >/dev/null
echo "db-b2 이제 주 DB, 쓰기 됨"

step "4 백업"
if "${SSH[@]}" db-b2 'cd /tmp && sudo -n runuser -u postgres -- pgbackrest --stanza=jammy check' >/dev/null 2>&1; then
  echo "AWS로 WAL 보내기 정상"
else
  echo "경고: pgbackrest check 실패. 계속 진행, 나중에 확인 필요"
fi
"${SSH[@]}" db-b2 'sudo -n systemctl start --no-block pgbackrest-backup@full.service' && echo "새 전체 백업 시작 (뒤에서 진행)"

step "5 B 앱"
# 평소 0인 앱: dispatcher(발송), processor(계량 처리, raw-b → DB), archiver-b(Garage 보관)
kc scale deploy/jammy-platform-dispatcher deploy/jammy-platform-processor deploy/jammy-platform-archiver-b --replicas=1
kc rollout restart deploy/jammy-platform-ingest-b deploy/jammy-platform-instruction-api
# 계량 저장·지시에 꼭 필요한 4개만 기다림. 보관기는 늦어도 인수를 막지 않음 (12/19 archiver-b 503으로 멈춘 일)
for d in jammy-platform-dispatcher jammy-platform-processor jammy-platform-ingest-b jammy-platform-instruction-api; do
  kc rollout status deploy/$d --timeout=180s || die "$d 준비 안 됨"
done
if kc rollout status deploy/jammy-platform-archiver-b --timeout=180s; then
  ARCHIVE="정상 (archiver-b 준비됨)"
else
  ARCHIVE="보관 미완료 (archiver-b 준비 안 됨, 계량은 raw-b에 쌓임. 나중에 확인)"
  echo "경고: $ARCHIVE"
fi

if publisher=$(kc get deploy jammy-platform-portal-publisher --ignore-not-found -o name); then
  if [ -z "$publisher" ]; then
    echo "B portal-publisher Deployment 없음, 건너뜀"
  elif kc scale "$publisher" --replicas=1 && kc rollout status "$publisher" --timeout=180s; then
    echo "B portal-publisher 준비됨"
  else
    echo "경고: B portal-publisher 준비 실패. 승격 계속"
  fi
else
  echo "경고: B portal-publisher 조회 실패. 승격 계속"
fi

step "6 지시 API 확인"
code=$("${SSH[@]}" cp-b2 "curl -s -o /dev/null -w '%{http_code}' -m 5 -X POST -H 'Content-Type: application/json' -d '{}' $B_API" || true)
case "$code" in
  401|400) echo "지시 API 응답 $code (서명 없어서 거절, 정상)";;
  *) die "지시 API 응답 이상: ${code:-없음}";;
esac

step "7 기록"
echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초"
echo "lease: holder=B epoch=$L_EPOCH"
echo "B에 없는 데이터: $LAST KST 이후"
echo "보관: $ARCHIVE"
echo "Flux: B $(flux_summary kxb), A $FLUX_A (A 복귀 끝나면 a-failback.sh flux-resume)"
echo "A가 돌아오면: A 앱을 켜기 전에 db-main을 db-b2의 복제본으로 다시 만들 것 (주 DB 두 개 방지)"
echo "기록: $LOG"
