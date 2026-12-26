#!/usr/bin/env bash
# A 복귀 스크립트 (재해복구 2탭 뒤: B가 주 DB인 상태에서 A를 되살리기)
# WSL에서 실행. 두 단계로 나눠서 따로 실행함
#   a-failback.sh preflight             합동시험 전 실행 환경과 B 조회 경로 확인
#   a-failback.sh rejoin     [--dry-run]  1단계: A를 조용히 시키고, A DB 3대를 B 뒤에 붙임 (B는 계속 운영)
#   a-failback.sh switchover [--dry-run]  2단계: 점검 시간에 주 DB를 db-main으로 되돌림 (몇 분 저장 멈춤)
#   a-failback.sh seal-retry <복귀 ID> [--dry-run]  복귀 뒤 같은 B 보관분의 봉인만 다시 실행
#   a-failback.sh flux-resume [--dry-run] 3단계: 앱 개수·복제 확인 뒤 스크립트가 멈춘 Flux를 다시 켬 (처음에는 사람이 따로 실행)
# Flux: rejoin은 A 앱을 줄이기 전에 A Flux를 멈춤, switchover는 A·B Flux가 멈춰 있는지 확인(안 멈췄으면 멈춤)
# B 마지막 시간 봉인: switchover에서 raw-b processor 0 확인 뒤·lease 전환 전에 시도. 실패하면 "봉인 미완료"로 남기고 복귀는 계속
# 사람 승인: rejoin 전 "A 붙이기", switchover 전 "A로 복귀" (승인 뒤 lease A 전환까지 이어서 진행, 단계 실패 시 멈춤)
# switchover 순서: A 복제 확인 → B 입구 0·raw-b 비우기 → lease A → B 앱 0 → db-b2 종료 → 위치 비교 → db-main 승격 → A 앱 기동 → db-b2 재연결
# lease A부터 db-main 승격까지 A dispatcher·processor는 0개 유지 (A DB가 아직 복제본이라 저장 실패 방지)
# DB 비밀번호는 화면에 안 나옴: db-a1의 접속 설정 줄을 서버끼리 그대로 옮겨 씀
set -euo pipefail

MODE=${1:-}; DRY=0
case "$MODE" in
  seal-retry)
    SEAL_RETRY_ID=${2:-}
    [[ "$SEAL_RETRY_ID" =~ ^switchover-[0-9]{8}-[0-9]{6}$ && "$#" -le 3 &&
       ( "$#" -eq 2 || "${3:-}" = --dry-run ) ]] || { echo "사용: $0 seal-retry <복귀 ID> [--dry-run]"; exit 2; }
    [ "${3:-}" = "--dry-run" ] && DRY=1
    ;;
  preflight|rejoin|switchover|flux-resume) [ "${2:-}" = "--dry-run" ] && DRY=1 ;;
  *) echo "사용: $0 preflight|rejoin|switchover|seal-retry|flux-resume"; exit 2 ;;
esac
A_DBS=(db-main db-a1 db-a2)
B_APPS=(jammy-platform-dispatcher jammy-platform-processor jammy-platform-archiver-b jammy-platform-ingest-b jammy-platform-instruction-api)
B_OFF="jammy-platform-dispatcher jammy-platform-processor jammy-platform-archiver-b"   # 복귀 뒤 0으로 두는 B 앱
B_PUBLISHER=jammy-platform-portal-publisher
PGDATA=/var/lib/postgresql/17/main
AUTO=$PGDATA/postgresql.auto.conf
BIN=/usr/lib/postgresql/17/bin
STATE=${LOG_DIR:-$HOME/dr-evidence/a-failback}
LEASE_CTL=${LEASE_CTL:-$HOME/jammy-5th/infra/aws/scripts/lease_ctl.py}
SAFETY_TOOL=${SAFETY_TOOL:-}
SAFETY_TOOL_REQUIRED=${SAFETY_TOOL_REQUIRED:-0}
FLUX_STATE=${FLUX_STATE:-$HOME/dr-evidence}   # 스크립트가 멈춘 Flux 객체 목록 (b2-promote와 같이 씀)
SEAL_PROFILE=${SEAL_PROFILE:-solar}
SEAL_OWNER=${SEAL_OWNER:-ingest-b}   # 봉인 대상 = 멈춘 B 수신기의 INSTANCE_ID
SEAL_PROOF_PROVIDER=${SEAL_PROOF_PROVIDER:-}
FAILBACK_EVENT_HOST=${FAILBACK_EVENT_HOST:-hsys2@cp-b2}
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
A_REQUIRED=${A_REQUIRED:-"jammy-platform-dispatcher jammy-platform-processor jammy-platform-ingest-a1 jammy-platform-ingest-a2 jammy-platform-instruction-api"}   # flux-resume 때 1개 이상 준비돼야 하는 A 앱
MAX_LAG=${MAX_LAG:-16777216}   # db-main이 db-b2보다 이만큼(바이트) 이상 뒤처지면 복귀 안 함
if [ "$MODE" != preflight ]; then
  mkdir -p "$STATE"
  LOG="$STATE/$MODE-$(date +%Y%m%d-%H%M%S)$([ $DRY = 1 ] && echo -dry || true).txt"
  exec > >(tee -a "$LOG") 2>&1
fi

T0=$(date +%s)
ts() { TZ=Asia/Seoul date '+%H:%M:%S'; }
step() { echo; echo "##### [$(ts) KST, +$(( $(date +%s) - T0 ))초] $*"; }
die() { echo "[멈춤] $*"; echo "기록: $LOG"; exit 1; }
plan() { echo "  (미리보기) 할 일: $*"; }
# Check before Flux, lease, or DB changes in the rehearsal that requires the hook.
if [ "$MODE" = switchover ] && [ "$SAFETY_TOOL_REQUIRED" = 1 ] && [ "$DRY" = 0 ] && [ ! -x "$SAFETY_TOOL" ]; then
  die "합동시험용 안전 점검 도구가 없거나 실행할 수 없음"
fi
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10)
pq() { "${SSH[@]}" "$1" 'cd /tmp && sudo -n runuser -u postgres -- psql -d jammy -X -At -v ON_ERROR_STOP=1' <<<"$2"; }
rs() { local h=$1; shift; "${SSH[@]}" "$h" "cd /tmp && $*"; }
ka() { "${SSH[@]}" cp-a1 sudo -n k3s kubectl -n jammy "$@" </dev/null; }
kb() { "${SSH[@]}" cp-b2 sudo -n k3s kubectl -n jammy "$@" </dev/null; }
kbi() { "${SSH[@]}" cp-b2 "sudo -n k3s kubectl -n jammy $(printf '%q ' "$@")"; }   # 표준입력을 넘김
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
  if [ "$#" = 2 ]; then
    "$SAFETY_TOOL" "$1" <<<"$2" || die "안전 점검 실패 ($1). 여기까지 바뀐 것: 위 기록 참고"
  else
    "$SAFETY_TOOL" "$1" || die "안전 점검 실패 ($1). 여기까지 바뀐 것: 위 기록 참고"
  fi
}
# raw-b 소비자의 대기+미ACK 수 (조회 실패면 ?)
js_pending() { # processor|archiver
  "${SSH[@]}" js-b1 'curl -fsS "http://127.0.0.1:8222/jsz?streams=true&consumers=true"' </dev/null \
    | jq -er --arg c "$1" '
        [.account_details[]?.stream_detail[]? | select(.name=="raw-b")
          | .consumer_detail[]? | select(.name==$c)] | if length != 1 then error("consumer missing or ambiguous")
        else .[0] | [.num_pending, .num_ack_pending] | if all(.[]; type=="number" and .>=0 and floor==.)
          then add else error("consumer counters missing or invalid") end end' 2>/dev/null || echo '?'
}
js_stream_bounds() {
  "${SSH[@]}" js-b1 'curl -s "http://127.0.0.1:8222/jsz?streams=true"' </dev/null \
    | jq -er '[.account_details[]?.stream_detail[]? | select(.name=="raw-b") | .state] |
         if length == 1 and (.[0].first_seq | type) == "number" and (.[0].last_seq | type) == "number"
         then .[0] | "\(.first_seq) \(.last_seq)" else error("raw-b retained range missing") end'
}
preflight() {
  local failed=0 tool bounds archiver processor
  for tool in ssh jq python3 timeout; do
    if ! command -v "$tool" >/dev/null; then
      printf '[확인 필요] 실행 도구 %s\n' "$tool" >&2
      failed=1
    fi
  done
  if [ ! -f "$SAFETY_TOOL" ] || [ ! -x "$SAFETY_TOOL" ]; then
    echo '[확인 필요] SAFETY_TOOL에 실행 가능한 DR 점검 도구 지정' >&2
    failed=1
  fi
  if [ ! -f "$SEAL_PROOF_PROVIDER" ] || [ ! -x "$SEAL_PROOF_PROVIDER" ]; then
    echo '[확인 필요] SEAL_PROOF_PROVIDER에 실행 가능한 raw-b/AWS 검증기 지정' >&2
    failed=1
  fi
  if [ -z "${DR_TEST_ID:-}" ] || [ ! -d "${DR_HOOK_OUTPUT:-}" ] || [ ! -w "${DR_HOOK_OUTPUT:-}" ]; then
    echo '[확인 필요] DR_TEST_ID와 기록 가능한 DR_HOOK_OUTPUT 디렉터리 지정' >&2
    failed=1
  fi
  if ! kb get deploy jammy-platform-ingest-b jammy-platform-archiver-b \
    --request-timeout=8s --no-headers -o custom-columns=NAME:.metadata.name,DESIRED:.spec.replicas,READY:.status.readyReplicas; then
    echo '[확인 필요] 실행기에서 B 수신기·보관기 Deployment 조회' >&2
    failed=1
  fi
  if bounds=$(js_stream_bounds); then
    archiver=$(js_pending archiver)
    processor=$(js_pending processor)
    printf 'raw-b 최초·최종 순번: %s / 대기+미ACK: archiver=%s processor=%s\n' "$bounds" "$archiver" "$processor"
    if [ "$archiver" = '?' ] || [ "$processor" = '?' ]; then
      echo '[확인 필요] raw-b consumer 카운터 조회' >&2
      failed=1
    fi
  else
    echo '[확인 필요] 실행기에서 js-b1의 raw-b 범위 조회' >&2
    failed=1
  fi
  printf '이 명령은 승인·전환·게시를 실행하지 않습니다. 이번 회차의 AWS 원본 대조는 실제 복귀 중 수행합니다.\n'
  return "$failed"
}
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

# ---------- B 마지막 시간 봉인 ----------
# 보관기 설정(이미지·환경·인증)을 그대로 복사한 일회성 Job으로 archiver seal 실행. 성공이면 0
seal_job() { # 시간, 근거 파일
  local hour=$1 ev=$2 profile=${3:-$SEAL_PROFILE} name dep spec i st out
  name="archiver-seal-$(date +%m%d%H%M%S)-$profile"
  if [ "$MODE" = seal-retry ]; then
    name="${name}-${RANDOM}"
    printf 'job %s\n' "$name" >> "$retry_restore_file" || return 1
    retry_job_name=$name
  fi
  kbi create configmap "$name" --from-file=evidence.json=/dev/stdin < "$ev" >/dev/null || return 1
  dep=$(kb get deploy jammy-platform-archiver-b -o json) || return 1
  spec=$(jq --arg n "$name" --arg h "$hour" --arg p "$profile" --arg o "$SEAL_OWNER" --arg mode "$MODE" '
    {apiVersion:"batch/v1", kind:"Job", metadata:{name:$n, namespace:"jammy", labels:{"jammy.dr/seal":"true"}},
     spec:{backoffLimit:0, ttlSecondsAfterFinished:604800, template:(.spec.template
       | .spec.restartPolicy="Never"
       | .spec.volumes=((.spec.volumes // []) + [{name:"seal-evidence", configMap:{name:$n}}])
       | .spec.containers=[.spec.containers[0]
           | .command=["/archiver"]
           | .args=["seal","-profile",$p,"-owner",$o,"-hour",$h,"-evidence","/seal/evidence.json"]
           | del(.livenessProbe, .readinessProbe, .startupProbe)
           | .volumeMounts=((.volumeMounts // []) + [{name:"seal-evidence", mountPath:"/seal", readOnly:true}])])}}
     | if $mode == "seal-retry" then .spec.activeDeadlineSeconds = 240 else . end' <<<"$dep") || return 1
  kbi apply -f - <<<"$spec" >/dev/null || return 1
  echo "봉인 Job: $name"
  st='?'; for i in $(seq 1 60); do
    st=$(kb get job "$name" -o jsonpath='{.status.succeeded}/{.status.failed}' 2>/dev/null) || st='?'
    case "$st" in 1/*|*/1) break;; esac; sleep 5
  done
  out=$(kb logs "job/$name" --tail=20 2>/dev/null) || out=""
  echo "$out" | sed 's/^/  seal: /'
  kb delete configmap "$name" >/dev/null 2>&1 || true
  case "$st" in 1/*) grep -qE '"created":(true|false)' <<<"$out";; *) return 1;; esac
}
# B 수신 종료 뒤 JetStream과 AWS를 읽는 현장 검증기가 회차별 근거를 제공한다.
# 검증이나 봉인 실패는 미완료로 남기고 복귀 자체는 계속한다.
seal_last_hour() {
  local fid=$1 epoch=$2 gone=$3 ap='?' i left pods stream
  if [ -z "$SEAL_PROOF_PROVIDER" ] || [ ! -x "$SEAL_PROOF_PROVIDER" ]; then
    SEAL_RESULT="봉인 미완료: 승인된 읽기 전용 raw-b/AWS 검증기 미설정"
    return 1
  fi
  for i in $(seq 1 24); do ap=$(js_pending archiver); [ "$ap" = 0 ] && break; sleep 5; done
  if [ "$ap" != 0 ]; then SEAL_RESULT="봉인 미완료: B 보관 대기 $ap (2분 안에 안 비워짐)"; return 1; fi
  kb scale deploy jammy-platform-archiver-b --replicas=0 >/dev/null || { SEAL_RESULT="봉인 미완료: archiver-b 끄기 실패"; return 1; }
  left=x; for i in $(seq 1 24); do
    if pods=$(kb get pods --no-headers 2>/dev/null); then
      left=$(grep -c '^jammy-platform-archiver-b-' <<<"$pods" || true)
    else
      left=x
    fi
    [ "$left" = 0 ] && break; sleep 5
  done
  [ "$left" = 0 ] || { SEAL_RESULT="봉인 미완료: archiver-b Pod가 안 사라짐"; return 1; }
  echo "B 보관 대기 0, archiver-b 멈춤"
  stream=$(js_stream_bounds) || { SEAL_RESULT="봉인 미완료: raw-b 범위 조회 실패"; return 1; }
  seal_from_stream "$fid" "$epoch" "$gone" "$stream"
}

seal_sources_closed() {
  local deployments pods
  deployments=$(kb get deploy jammy-platform-ingest-b jammy-platform-archiver-b -o json) &&
    jq -e '[.items[] | select(.spec.replicas == 0) | .metadata.name] | sort ==
           ["jammy-platform-archiver-b", "jammy-platform-ingest-b"]' <<<"$deployments" >/dev/null &&
    pods=$(kb get pods --no-headers) &&
    ! grep -qE '^jammy-platform-(ingest-b|archiver-b)-' <<<"$pods"
}

save_seal_retry() {
  local fid=$1 epoch=$2 gone=$3 stream first last file
  stream=$(js_stream_bounds) || return 1
  read -r first last <<<"$stream"
  file=$(mktemp "$STATE/.seal-retry-$fid.XXXXXXXX") || return 1
  if jq -n --arg id "$fid" --arg epoch "$epoch" --arg gone "$gone" \
      --arg owner "$SEAL_OWNER" --arg profile "$SEAL_PROFILE" --arg first "$first" --arg last "$last" \
      '{id:$id, epoch:$epoch, gone:$gone, owner:$owner, profile:$profile, first:$first, last:$last}' > "$file" &&
     mv "$file" "$STATE/seal-retry-$fid.json"; then
    echo "봉인 재시도 기록: $STATE/seal-retry-$fid.json"
  else
    rm -f "$file"
    return 1
  fi
}

seal_retry_ready() {
  local epoch=$1 stream=$2
  [[ "$L_HOLDER" = A && "$L_EPOCH" = "$((epoch + 1))" && "$L_PAST" =~ ^-[1-9][0-9]*$ ]] &&
    [ "$(js_pending processor)" = 0 ] && [ "$(js_pending archiver)" = 0 ] &&
    [ "$(js_stream_bounds)" = "$stream" ]
}

seal_retry_flux_held() {
  local object kind namespace binding
  for binding in 'kustomization flux-system' 'helmrelease jammy'; do
    read -r kind namespace <<<"$binding"
    object=$(kxb -n "$namespace" get "$kind" jammy-platform -o json) || return 1
    jq -e '.spec.suspend == true and all(.status.conditions[]?;
      (.type != "Reconciling" or .status != "True") and
      (.type != "Ready" or .status != "Unknown"))' <<<"$object" >/dev/null || return 1
  done
}

seal_retry_replicas() {
  local snapshot
  snapshot=$(kb get deploy jammy-platform-ingest-b jammy-platform-archiver-b -o json) || return 1
  jq -er '.items as $apps | select(($apps | length) == 2) |
    select(any($apps[]; .metadata.name == "jammy-platform-archiver-b" and .spec.replicas == 0)) |
    $apps[] | select(.metadata.name == "jammy-platform-ingest-b") | .spec.replicas |
    select(type == "number" and floor == . and . >= 0)' <<<"$snapshot"
}

seal_retry_restore() {
  local status=$1 state current
  trap - EXIT
  trap '' HUP INT TERM
  if [ -n "${retry_job_name:-}" ]; then
    state=$(kb get job "$retry_job_name" --ignore-not-found -o json) || state=unknown
    if [ -n "$state" ] && ! jq -e 'any(.status.conditions[]?;
      (.type == "Complete" or .type == "Failed") and .status == "True")' <<<"$state" >/dev/null 2>&1; then
      echo "[원복 확인 필요] 봉인 작업 종료를 먼저 확인: $retry_restore_file" >&2
      exit 1
    fi
  fi
  if [ "$retry_replicas" != 0 ]; then
    if ! lease_state || [[ "$L_HOLDER" != A || "$L_EPOCH" != "$((retry_epoch + 1))" || ! "$L_PAST" =~ ^-[1-9][0-9]*$ ]]; then
      echo "[원복 확인 필요] lease 상태 변경. 기록: $retry_restore_file" >&2
      exit 1
    fi
    # The scale precondition avoids overwriting an unrelated replica change.
    current=$(seal_retry_replicas) || current=unknown
    if [ "$current" != "$retry_replicas" ]; then
      kb scale deploy jammy-platform-ingest-b --current-replicas=0 --replicas="$retry_replicas" || {
        echo "[원복 필요] ingest-b 목표 $retry_replicas 개. 기록: $retry_restore_file" >&2
        exit 1
      }
    fi
    if ! kb rollout status deploy/jammy-platform-ingest-b --timeout=120s; then
      echo "[원복 확인 필요] ingest-b 목표 $retry_replicas 개. 기록: $retry_restore_file" >&2
      exit 1
    fi
  fi
  mv "$retry_restore_file" "$retry_restore_file.done" || exit 1
  exit "$status"
}

capture_old_a_boundary() {
  local marker newest=0 selected lower epoch result staged receipt
  for marker in "$FLUX_STATE"/b-standby-before-promotion-epoch-*.json; do
    [[ -f "$marker" && "${marker##*/}" =~ ^b-standby-before-promotion-epoch-([1-9][0-9]*)\.json$ ]] || continue
    if (( BASH_REMATCH[1] > newest )); then
      newest=${BASH_REMATCH[1]}
      selected=$marker
    fi
  done
  [ "$newest" -gt 0 ] || return 1
  marker=$(jq -ce --argjson epoch "$newest" 'select(.b_lease_epoch == $epoch and (.replay_lsn | type == "string"))' "$selected") || return 1
  lower=$(jq -er '.replayed_at_utc | select(test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z$"))' <<<"$marker") || return 1
  epoch=$(jq -er '.b_lease_epoch | numbers' <<<"$marker") || return 1
  receipt="$STATE/old-a-boundary-epoch-$epoch.json"
  [ ! -e "$receipt" ] || return 0
  result=$(pq db-main "with recent as materialized (
      select batch_id, processed_at,
        to_jsonb(processed_batches)->'source_event_count' as source_event_count,
        to_jsonb(processed_batches)->'source_events_sha256' as source_events_sha256
      from jammy.processed_batches
      where consumer='processor' and processed_at >= '$lower'::timestamptz
        and processed_at <= '$lower'::timestamptz + interval '15 minutes'
      order by processed_at, batch_id limit 129)
    select json_build_object('a_receipts', coalesce(json_agg(json_build_object(
      'batch_id', batch_id, 'processed_at_utc', processed_at,
      'source_event_count', source_event_count, 'source_events_sha256', source_events_sha256)
      order by processed_at, batch_id), '[]'),
      'captured_at_utc', clock_timestamp())
    from recent having not pg_is_in_recovery() and count(*) <= 128") || return 1
  [ -n "$result" ] || return 1
  staged=$(mktemp "$STATE/.old-a-boundary-XXXXXXXX") || return 1
  if ! jq -ce --argjson b "$marker" \
       '{b_lease_epoch:$b.b_lease_epoch,last_b_replay_at_utc:$b.replayed_at_utc,
         replay_lsn:$b.replay_lsn,captured_at_utc:.captured_at_utc,a_receipts:.a_receipts}' <<<"$result" > "$staged"; then
    rm -f "$staged"
    return 1
  fi
  ln "$staged" "$receipt" || { rm -f "$staged"; return 1; }
  rm -f "$staged"
}

emit_recovery_check() {
  local fid=$1 old_epoch=$2 new_epoch=$3 closure=null range=null profiles=null boundary=null
  local receipt="$STATE/a-recovered-$fid.json" staged status=incomplete
  if [ "$SEAL_PUBLISHED" = 1 ]; then
    status=published
    closure=$(jq -ce . "$STATE/seal-evidence-$fid.json") || return 1
    if [ "$SEAL_PROFILE" = all ]; then
      profiles=$(jq -ce . "$STATE/seal-profiles-$fid.json") || return 1
    fi
  fi
  range=$(jq -ce --arg id "$fid" --arg epoch "$old_epoch" '
      select(.id == $id and .epoch == $epoch) | [(.first|tonumber), (.last|tonumber)]
    ' "$STATE/seal-retry-$fid.json" 2>/dev/null) || range=null
  boundary=$(jq -ce --argjson epoch "$old_epoch" 'select(.b_lease_epoch == $epoch)' \
    "$STATE/old-a-boundary-epoch-$old_epoch.json" 2>/dev/null) || boundary=null
  staged=$(mktemp "$STATE/.a-recovered-$fid.XXXXXXXX") || return 1
  jq -n --arg recovery_id "$fid" --argjson b_lease_epoch "$old_epoch" \
      --argjson a_lease_epoch "$new_epoch" --arg completed_at_utc "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      --arg b_seal_status "$status" --arg hour_utc "$SEAL_WINDOW_UTC" \
      --argjson raw_b_retained_range "$range" --argjson closure "$closure" --argjson profiles "$profiles" --argjson boundary "$boundary" \
      '{schema_version:1, event:"a_failback_complete", recovery_id:$recovery_id,
        a_ready:true, completed_at_utc:$completed_at_utc, a_lease_epoch:$a_lease_epoch,
        b_lease_epoch:$b_lease_epoch, b_seal_status:$b_seal_status,
        raw_b_retained_range:$raw_b_retained_range, b_seal:{hour_utc:$hour_utc,closure:$closure},
        a_boundary_capture:$boundary}
        | if $profiles == null then . else .b_seal.closures_by_profile=$profiles end' \
      > "$staged" || return 1
  mv "$staged" "$receipt" || return 1
  if [ -x "$HOME/.local/share/jammy-recovery/current/check" ]; then
    nohup python3 "$SCRIPT_DIR/../../recovery/after-failback.py" "$receipt" \
        </dev/null >> "$STATE/recovery-check-$fid.txt" 2>&1 &
  else
    timeout 20 ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=7 -- \
      "$FAILBACK_EVENT_HOST" 'python3 /usr/local/lib/jammy-recovery/failback-relay.py publish' \
      < "$receipt" >> "$STATE/recovery-check-$fid.txt" 2>&1 || return 1
  fi
  echo "A 복귀 뒤 재주입 읽기 점검 요청: $receipt"
}

seal_from_stream() {
  local fid=$1 epoch=$2 gone=$3 stream=$4 first last proof answer hour ev
  read -r first last <<<"$stream"
  proof=$(mktemp "$STATE/seal-proof-$fid.XXXXXXXX") || return 1
  if ! timeout 90 "$SEAL_PROOF_PROVIDER" "$fid" "$epoch" "$gone" "$SEAL_OWNER" "$SEAL_PROFILE" "$first" "$last" > "$proof"; then
    SEAL_RESULT="봉인 미완료: raw-b/AWS 원본 근거 수집 실패"
    return 1
  fi
  if ! answer=$(python3 "$SCRIPT_DIR/check-jetstream-seal-proof.py" "$proof" --closeout \
      "$fid" "$epoch" "$gone" "$SEAL_OWNER" "$SEAL_PROFILE" "$first" "$last"); then
    SEAL_RESULT="봉인 미완료: 이번 복귀의 raw-b/AWS 근거 불일치"
    return 1
  fi
  [ "$(js_stream_bounds)" = "$stream" ] || { SEAL_RESULT="봉인 미완료: 대조 중 raw-b 범위 변경"; return 1; }
  # Flux 또는 수동 조작이 확인 중 B 수신기나 보관기를 다시 켰다면 게시하지 않는다.
  if ! seal_sources_closed; then
    SEAL_RESULT="봉인 미완료: 게시 직전 B 수신기·보관기 정지를 재확인하지 못함"
    return 1
  fi
  hour=$(jq -er '.hour' <<<"$answer") || return 1
  ev="$STATE/seal-evidence-$fid.json"
  jq -e '.seal' <<<"$answer" > "$ev" || { SEAL_RESULT="봉인 미완료: 근거 파일 만들기 실패"; return 1; }
  echo "봉인 근거: $ev (시간 $hour UTC, 마지막 순번 $last)"
  if [ "$MODE" = seal-retry ] && ! {
    seal_retry_flux_held && lease_state && seal_retry_ready "$epoch" "$stream";
  }; then
    SEAL_RESULT="봉인 미완료: 게시 직전 lease, B 소비자 또는 raw-b 범위 변경"
    return 1
  fi
  SEAL_WINDOW_UTC=$hour
  if [ "$SEAL_PROFILE" = all ]; then
    local names profile per_profile
    jq -ce '.closures_by_profile' <<<"$answer" > "$STATE/seal-profiles-$fid.json" || return 1
    names=$(jq -er '.closures_by_profile | keys[]' <<<"$answer") || return 1
    while IFS= read -r profile; do
      # Each Job starts only after the prior Job has completed.
      if [ "$(js_stream_bounds)" != "$stream" ] || ! seal_sources_closed; then
        SEAL_RESULT="봉인 미완료: 프로필 게시 전 B 상태 변경"
        return 1
      fi
      if [ "$MODE" = seal-retry ] && ! {
        seal_retry_flux_held && lease_state && seal_retry_ready "$epoch" "$stream";
      }; then
        SEAL_RESULT="봉인 미완료: 프로필 게시 전 원복 조건 변경"
        return 1
      fi
      per_profile="$STATE/seal-evidence-$fid-$profile.json"
      jq -ce --arg p "$profile" '.closures_by_profile[$p]' <<<"$answer" > "$per_profile" || return 1
      if ! seal_job "$hour" "$per_profile" "$profile"; then
        SEAL_RESULT="봉인 미완료: $profile Job 실패, 근거 $per_profile"
        return 1
      fi
    done <<<"$names"
  elif ! seal_job "$hour" "$ev"; then
    SEAL_RESULT="봉인 미완료: archiver seal 실패, 근거 $ev (위 seal 로그 확인)"
    return 1
  fi
  SEAL_PUBLISHED=1
  SEAL_RESULT="봉인 완료 ($hour UTC)"
  return 0
}

if [ "$MODE" = preflight ]; then
  preflight
  exit
fi

if [ "$MODE" = seal-retry ]; then
  retry_file="$STATE/seal-retry-$SEAL_RETRY_ID.json"
  fields=$(jq -er --arg id "$SEAL_RETRY_ID" --arg owner "$SEAL_OWNER" --arg profile "$SEAL_PROFILE" '
      select(.id == $id and .owner == $owner and .profile == $profile)
      | select(.epoch | test("^[1-9][0-9]{0,11}$"))
      | select(.gone | test("^[0-9T:.-]+Z$"))
      | select([.first, .last] | all(test("^[1-9][0-9]*$")))
      | [.epoch, .gone, .first, .last] | @tsv' "$retry_file") || die "같은 회차의 B 수신 종료 기록을 읽을 수 없음: $retry_file"
  read -r retry_epoch retry_gone retry_first retry_last <<<"$fields"
  retry_stream="$retry_first $retry_last"
  [ -x "$SEAL_PROOF_PROVIDER" ] || die "승인된 읽기 전용 raw-b/AWS 검증기 미설정"
  [ -f "$LEASE_CTL" ] && lease_login || die "operator 역할 로그인 또는 lease 도구 확인 실패"
  lease_state && seal_retry_ready "$retry_epoch" "$retry_stream" || die "같은 회차의 A lease, 소비자 잔여 0 및 원본 범위를 확인할 수 없음"
  retry_replicas=$(seal_retry_replicas) || die "B 수신기 개수 또는 B 보관기 정지를 확인할 수 없음"
  if [ "$DRY" = 1 ]; then
    plan "B Flux 적용 종료·정지 확인 후 ingest-b를 잠시 0으로 줄이고 종료 시 $retry_replicas 개로 원복"
    plan "현재 회차의 raw-b/AWS를 새로 대조한 뒤 봉인 Job만 실행 ($SEAL_RETRY_ID, 마지막 순번 $retry_last)"
    exit 0
  fi
  approve "B 봉인 재시도"
  seal_retry_flux_held || die "B Flux를 멈추고 진행 중인 적용이 끝난 뒤 재시도"
  lease_state && seal_retry_ready "$retry_epoch" "$retry_stream" || die "승인 대기 중 A lease·소비자 또는 원본 범위 변경"
  retry_replicas=$(seal_retry_replicas) || die "승인 뒤 B 수신기 개수를 조회할 수 없음"
  retry_restore_file="$STATE/seal-retry-ingest.restore"
  ( umask 077; set -o noclobber; printf '%s %s\n' "$SEAL_RETRY_ID" "$retry_replicas" > "$retry_restore_file" ) ||
    die "이전 B 수신 원복 상태를 먼저 확인: $retry_restore_file"
  trap 'seal_retry_restore "$?"' EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if [ "$retry_replicas" != 0 ]; then
    kb scale deploy jammy-platform-ingest-b --current-replicas="$retry_replicas" --replicas=0 || die "B 수신기 중단 실패"
  fi
  wait_zero kb '^jammy-platform-ingest-b-' 'B 수신기'
  seal_sources_closed && lease_state && seal_retry_ready "$retry_epoch" "$retry_stream" || die "B 수신 중단 중 원본 또는 운영 상태 변경. 봉인 보류"
  SEAL_RESULT="봉인 결과 확인 실패"
  seal_from_stream "$SEAL_RETRY_ID" "$retry_epoch" "$retry_gone" "$retry_stream" || die "$SEAL_RESULT"
  echo "$SEAL_RESULT"
  exit 0
fi

echo "A 복귀 $MODE $([ $DRY = 1 ] && echo 미리보기 || echo 실제 실행), 시작 $(TZ=Asia/Seoul date '+%F %T KST')"

# ---------- flux-resume ----------
if [ "$MODE" = flux-resume ]; then
  step "0 확인"
  m=$(pq db-main "select pg_is_in_recovery()" 2>/dev/null || echo 접속안됨)
  echo "db-main 복제본 여부: $m (f=주 DB여야 함)"
  reps=$(pq db-main "select coalesce(string_agg(application_name||'='||state, ' ' order by 1),'없음') from pg_stat_replication" 2>/dev/null || echo 조회실패)
  echo "db-main 복제본: $reps"
  echo "A 앱(원하는/준비): $(ka get deploy --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas,OK:.status.readyReplicas 2>/dev/null | awk '{printf "%s=%s/%s ", $1, $2, ($3=="<none>"?0:$3)}' || echo 조회실패)"
  echo "B 앱(원하는/준비): $(kb get deploy --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas,OK:.status.readyReplicas 2>/dev/null | awk '{printf "%s=%s/%s ", $1, $2, ($3=="<none>"?0:$3)}' || echo 조회실패)"
  notready=$(ka get deploy --no-headers -o custom-columns=R:.spec.replicas,OK:.status.readyReplicas 2>/dev/null | awk '{ok=($2=="<none>"?0:$2); if ($1!=ok) n++} END{print n+0}' || echo 조회실패)
  # 0/0도 "준비됨"으로 세지 않도록: 필수 앱은 1개 이상 준비, 복귀 때 보관한 개수가 있으면 그 개수와 같아야 함
  acur=$(ka get deploy --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas,OK:.status.readyReplicas 2>/dev/null || echo 조회실패)
  asaved=$(ls -t "$STATE"/a-replicas.done-*.txt "$STATE"/a-replicas.txt 2>/dev/null | head -1 || true)
  abad=$(awk -v req="$A_REQUIRED" 'BEGIN{n=split(req,q," "); for(i=1;i<=n;i++) need[q[i]]=1}
    FILENAME!="-" {want[$1]=$2; next}
    {ok=($3=="<none>"?0:$3); cur[$1]=ok
     if (($1 in need) && ok<1) bad=bad" "$1"=0개"
     if (($1 in want) && (want[$1]!=$2 || ok!=want[$1])) bad=bad" "$1"="$2"/"ok"(보관 "want[$1]")"}
    END{for (k in need) if (!(k in cur)) bad=bad" "k"=없음"; print (bad==""?"없음":bad)}' "${asaved:-/dev/null}" - <<<"$acur")
  echo "A 필수 앱(${A_REQUIRED// /,}) 0개 또는 보관 개수와 다른 앱: $abad (기준 파일: ${asaved:-없음})"
  boff=$(kb get deploy jammy-platform-dispatcher jammy-platform-processor jammy-platform-archiver-b --no-headers -o custom-columns=R:.spec.replicas 2>/dev/null | awk '$1!=0{n++} END{print n+0}' || echo 조회실패)
  publisher_status=$(kb get deploy "$B_PUBLISHER" --ignore-not-found -o jsonpath='{.spec.replicas}:{.status.replicas}' 2>/dev/null) || publisher_status=조회실패
  echo "A 준비 안 된 앱: $notready, B에서 0이 아닌 dispatcher·processor·archiver-b: $boff, publisher: ${publisher_status:-없음}"
  for site in A B; do
    f="$FLUX_STATE/flux-suspended-$site.txt"
    echo "$site Flux: $([ $site = A ] && flux_summary kxa || flux_summary kxb), 스크립트가 멈춘 것: $( [ -s "$f" ] && sort -u "$f" | wc -l || echo 0)개"
  done
  ok=t
  [ "$m" = f ] || ok=f
  for a in db_a1 db_a2 db_b2; do grep -q "$a=streaming" <<<"$reps" || ok=f; done
  [ "$notready" = 0 ] && [ "$boff" = 0 ] && [ "$abad" = 없음 ] || ok=f
  case "$publisher_status" in ""|0:|0:0) ;; *) ok=f ;; esac
  if [ $DRY = 1 ]; then
    plan "위 확인이 모두 맞으면 승인 'Flux 재개' 뒤 목록의 HelmRelease → Kustomization 순서로 다시 켜고, 재개 뒤 새로 적용된 Ready만 인정 (하나라도 실패하면 종료 코드 1) (지금 판정: $([ $ok = t ] && echo 통과 || echo 불통과))"
    echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
  fi
  [ $ok = t ] || die "앱 개수나 복제가 아직 맞지 않음. Flux는 멈춘 그대로"
  step "1 사람 승인"; approve "Flux 재개"
  step "2 Flux 다시 켜기"
  # 멈춰 있던 객체에는 예전 Ready=True가 그대로 남아 있음. 그래서 Ready만 보면 안 됨:
  # 재개 뒤 새 적용 요청(requestedAt)을 넣고, Flux가 그 요청과 새 generation을 처리했다고 기록한 뒤의 Ready만 믿음
  token=$(date -u +%Y-%m-%dT%H:%M:%SZ)-resume
  fail=0
  for site in A B; do
    f="$FLUX_STATE/flux-suspended-$site.txt"; kx=kxa; [ $site = B ] && kx=kxb
    [ -s "$f" ] || { echo "$site: 스크립트가 멈춘 Flux 없음"; continue; }
    mapfile -t objs < <(sort -u "$f" | sort -k1,1)   # helmreleases가 kustomizations보다 앞
    for o in "${objs[@]}"; do
      read -r k ns n <<<"$o"
      if $kx -n "$ns" patch "$k" "$n" --type=merge -p '{"spec":{"suspend":false}}' >/dev/null \
         && $kx -n "$ns" annotate "$k" "$n" --overwrite "reconcile.fluxcd.io/requestedAt=$token" >/dev/null; then
        echo "$site 재개: $k $ns/$n"
      else
        echo "실패: $site $k $ns/$n 재개 안 됨"; fail=1
      fi
    done
    bad=""
    for i in $(seq 1 60); do
      bad=""
      for o in "${objs[@]}"; do
        read -r k ns n <<<"$o"
        st=$($kx -n "$ns" get "$k" "$n" -o json 2>/dev/null | jq -r --arg t "$token" '
          if .spec.suspend == true then "멈춤"
          elif (.status.observedGeneration // -1) != .metadata.generation then "새 설정 처리 전"
          elif (.status.lastHandledReconcileAt // "") != $t then "재개 요청 처리 전"
          elif ([.status.conditions[]? | select(.type=="Ready") | .status][0] // "") != "True" then "Ready 아님"
          else "ok" end' 2>/dev/null || echo "조회 실패")
        [ "$st" = ok ] || bad="$bad $n($st)"
      done
      [ -z "$bad" ] && break; sleep 5
    done
    if [ -z "$bad" ]; then
      echo "$site Flux 모두 Ready (재개 뒤 새로 적용된 것 확인)"; mv "$f" "${f%.txt}.done-$(date +%m%d-%H%M).txt"
    else
      echo "실패: $site Flux 5분 안에 준비 안 됨:$bad. 목록 $f 그대로 둠"; fail=1
    fi
    $kx get kustomizations.kustomize.toolkit.fluxcd.io -A --no-headers -o custom-columns=N:.metadata.name,REV:.status.lastAppliedRevision 2>/dev/null | sed "s/^/  $site Git 반영: /" || true
  done
  step "3 기록"
  echo "Flux: A $(flux_summary kxa), B $(flux_summary kxb)"
  echo "확인 남음: 앱 개수가 Git 값과 같은지 (Flux가 바꾼 앱이 있으면 위 개수와 비교)"
  echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초, 기록: $LOG"
  [ "$fail" = 0 ] || die "Flux 재개가 다 끝나지 않음 (위 '실패' 줄 확인). 고친 뒤 '$0 flux-resume' 다시 실행"
  exit 0
fi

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
    plan "A Flux 멈춤 (지금 $(flux_summary kxa)), 진행 중인 적용이 끝날 때까지 기다림. 못 멈추거나 안 끝나면 A 앱을 줄이지 않고 멈춤"
    plan "A 앱 개수를 $STATE/a-replicas.txt에 적고 모두 0으로, db-main·a1·a2 PostgreSQL 멈춤"
    plan "db-main에만 있던 데이터 범위 기록, db-main 폴더를 옆에 복사해 둠, 세 대의 접속 설정 파일 보관"
    plan "AWS(repo3)에서 세 대를 바뀐 부분만 다시 받음(--delta, 복제본으로)"
    plan "db-main은 db-b2를, a1·a2는 db-main을 따라가게 설정, 슬롯 만들기, 켜고 복제 확인"
    echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
  fi
  step "1 사람 승인"; approve "A 붙이기"

  step "2 A 조용히 시키기"
  # Flux가 켜져 있으면 줄인 A 앱을 Git 값으로 다시 켤 수 있음 → 반드시 먼저 멈춤
  flux_suspend A kxa || die "A Flux 멈춤 실패. A 앱은 그대로 (cp-a1에서 Flux 상태 확인)"
  flux_settle A kxa || die "A Flux 적용이 안 끝남. A 앱은 그대로 (끝난 뒤 다시 실행)"
  echo "A Flux 멈춤: $(flux_summary kxa)"
  [ -s "$STATE/a-replicas.txt" ] || ka get deploy --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas > "$STATE/a-replicas.txt"
  echo "A 앱 원래 개수 보관: $STATE/a-replicas.txt"
  ka scale deploy --all --replicas=0 >/dev/null || die "A 앱 0으로 줄이기 실패 (cp-a1 접속 확인)"
  wait_zero ka "$A_CORE" "A 앱(A DB를 멈추기 전에 확인 필요)"
  echo "A 앱 모두 0 (dispatcher·processor·ingest·지시 API Pod 0개 확인)"
  capture_old_a_boundary || echo "A 전환 경계 근거를 캡처하지 못했습니다. 경계 복구 판정을 보류합니다."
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
echo "Flux: A $(flux_summary kxa), B $(flux_summary kxb) (안 멈춘 게 있으면 승인 뒤 멈춤)"
[ -f "$LEASE_CTL" ] || die "lease_ctl.py 없음: $LEASE_CTL (LEASE_CTL로 경로 지정)"
if lease_login && lease_state; then
  echo "lease: holder=$L_HOLDER epoch=$L_EPOCH 만료 후 ${L_PAST}초 (음수=유효)"
else
  [ $DRY = 1 ] && { echo "lease 조회 실패 (operator 역할 로그인 확인 필요)"; L_HOLDER=?; L_EPOCH=?; } || die "operator 역할 로그인 또는 lease 조회 실패"
fi
if [ $DRY = 1 ]; then
  step "1~8 (미리보기)"
  plan "승인 'A로 복귀' 1번, 이후 자동 진행 (단계 실패 시 멈춤)"
  plan "A·B Flux가 모두 멈췄는지 확인, 안 멈춘 것은 멈춤, 진행 중인 적용이 끝날 때까지 기다림 (못 멈추거나 5분 넘으면 여기서 멈춤)"
  plan "안전 점검 도구 (${SAFETY_TOOL:-아직 연결 안 됨, 건너뜀})"
  plan "B 입구 닫기: ingest-b 0, Pod 0개 확인 (최대 60초)"
  plan "raw-b processor 남은 것 0 확인 (최대 60초). 0이 아니면 lease 전환 안 하고 ingest-b 원래대로"
  plan "B 마지막 시간 봉인 ($SEAL_OWNER, $SEAL_PROFILE): 보관 대기 0 → archiver-b 끄기 → raw-b/AWS 회차별 대조 → archiver seal. 실패하면 '봉인 미완료'로 남기고 계속"
  plan "lease 전환: holder B→A, epoch ${L_EPOCH}→+1, 만료 상태로 전환(A 앱 기동 후 dispatcher 갱신으로 유효화) (A dispatcher·processor 0개 유지, B는 갱신 실패로 fence)"
  plan "B fence 확인 후 B 앱(${B_APPS[*]}) 개수 보관, 0으로, Pod 0개 확인. publisher가 있으면 0으로 줄이고 Pod 0개 확인 (실패 시 경고 후 계속)"
  plan "db-b2 정상 종료, db-main이 종료 체크포인트까지 WAL을 재생했는지 확인"
  plan "승격 직전 A 만료 lease·이번 epoch, A/B 앱 Pod 0개와 B 종료 증거를 다시 확인"
  plan "db-main 승격"
  plan "A 앱 원래 개수로, A dispatcher의 lease 갱신과 jammy-a fence 해제 확인"
  plan "db-b2를 db-main 복제본으로 다시 켜기 (슬롯 db_b2), db-b2에 남은 슬롯 db_main 삭제, B는 dispatcher·processor·archiver-b 0·나머지 원래대로"
  plan "site_lease_state jammy-b 행 holder=false 정리, 새 전체 백업 시작, 안전 점검(after-failback)"
  plan "Flux는 멈춘 그대로 끝남. 확인 뒤 '$0 flux-resume'으로 다시 켬"
  echo; echo "미리보기 끝. 바뀐 것 없음. 기록: $LOG"; exit 0
fi
[ "$b2role" = f ] && [ "$mainrole" = t ] || die "db-b2가 주 DB이고 db-main이 복제본인 상태여야 함 (rejoin 먼저)"
[ -s "$STATE/a-replicas.txt" ] || die "A 앱 원래 개수 파일이 없음 ($STATE/a-replicas.txt)"
[ "$apods" = 0 ] || die "A 앱 Pod가 ${apods}개 켜져 있음. lease A 전에 0개여야 함"
read -r rstate rlag <<<"$REP"
[ "$rstate" = streaming ] && [ "${rlag:-x}" -lt "$MAX_LAG" ] 2>/dev/null || die "db-main이 db-b2를 따라오지 못함 ($REP)"
[ "$L_HOLDER" = B ] || die "B 시작 epoch를 같은 실행에서 확보해야 함. 중간 실패의 자동 재개 대신 현재 DB·lease 상태를 확인"
step "1 사람 승인"; approve "A로 복귀"

step "1b Flux 멈춤 확인"
flux_suspend A kxa || die "A Flux 멈춤 실패 (아무것도 안 바뀜)"
flux_suspend B kxb || die "B Flux 멈춤 실패 (아무것도 안 바뀜)"
flux_settle A kxa || die "A Flux 적용이 안 끝남 (아무것도 안 바뀜)"
flux_settle B kxb || die "B Flux 적용이 안 끝남 (아무것도 안 바뀜)"
echo "Flux: A $(flux_summary kxa), B $(flux_summary kxb)"
safety_check before-failback
SEAL_RESULT="안 함 (lease가 이미 A였음)"
SEAL_PUBLISHED=0
SEAL_WINDOW_UTC=""

step "2 lease A 전환"
if [ "$L_HOLDER" = B ]; then
  lease_state && [ "$L_HOLDER" = B ] || die "승인 사이 lease가 바뀜: holder=$L_HOLDER (아무것도 안 바뀜)"
  b_epoch=$L_EPOCH
  # B 입구 먼저 닫고 남은 계량을 B processor가 다 넣은 뒤 lease 전환 (전환 뒤 B는 fence라 처리 못 함, 12/16 9건 미처리)
  [ -s "$STATE/b-replicas.txt" ] || kb get deploy "${B_APPS[@]}" --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas > "$STATE/b-replicas.txt"
  IB=$(awk '$1=="jammy-platform-ingest-b"{print $2}' "$STATE/b-replicas.txt")
  IA=$(awk '$1=="jammy-platform-archiver-b"{print $2}' "$STATE/b-replicas.txt")
  # 전환 중단 시 되돌리기: B가 주인이고 db-b2에 쓸 수 있으면 ingest-b 복구, 아니면 상태·조치를 남기고 멈춤
  # (set -e라도 여기 조회 실패로 꺼지지 않게 모든 조회에 || 처리)
  b_back() {
    local why=$1 lh=조회실패 bw
    if lease_state 2>/dev/null; then lh=$L_HOLDER; fi
    bw=$(pq db-b2 "select pg_is_in_recovery()::text || ' ' || coalesce((select fenced::text from jammy.site_lease_state where site_id='jammy-b'),'-')" 2>/dev/null) || bw=조회실패
    if [ "$lh" = B ] && [ "$bw" = "false false" ]; then
      kb scale deploy jammy-platform-archiver-b --replicas="${IA:-1}" >/dev/null 2>&1 || why="$why, archiver-b 복구 실패"
      if kb scale deploy jammy-platform-ingest-b --replicas="${IB:-1}" >/dev/null 2>&1; then
        die "$why. lease 전환 중단, ingest-b ${IB:-1}개·archiver-b ${IA:-1}개로 되돌림, B 계속 주인"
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
  GONE=$(date -u +%Y-%m-%dT%H:%M:%S.000Z)
  echo "ingest-b Pod 0개: B로 새 계량 안 들어감 (송신기는 A 입구가 뜰 때까지 재시도)"
  np='?'; for i in $(seq 1 12); do
    np=$(js_pending processor)
    [ "$np" = 0 ] && break; sleep 5
  done
  echo "raw-b processor 남은 것: $np (0이면 B 계량 모두 DB 반영)"
  [ "$np" = 0 ] || b_back "B 계량 반영 확인 안 됨 (남은 것 ${np:-?})"
  failback_id=$(basename "$LOG" .txt)
  save_seal_retry "$failback_id" "$L_EPOCH" "$GONE" || echo "경고: 봉인 재시도 기록 저장 실패"
  # B 마지막 시간 봉인 (lease 전환 전, B 입구·보관기가 멈춘 상태에서). 실패해도 복귀는 계속
  if seal_last_hour "$failback_id" "$L_EPOCH" "$GONE"; then echo "$SEAL_RESULT"; else echo "경고: $SEAL_RESULT (복귀는 계속)"; fi
  lease switch --holder B --to A --epoch "$L_EPOCH" --expired --reason "a-failback $(TZ=Asia/Seoul date '+%F %T KST')" \
    || b_back "lease 전환 실패 또는 시간 초과"
  lease_state && [ "$L_HOLDER" = A ] || b_back "전환 뒤 lease A 확인 안 됨"
fi
a_return_epoch=$L_EPOCH
echo "lease: holder=A epoch=$L_EPOCH (A dispatcher·processor는 db-main 승격 전까지 0개)"
for i in $(seq 1 6); do
  fz=$(pq db-b2 "select coalesce((select fenced::text from jammy.site_lease_state where site_id='jammy-b'),'-')" 2>/dev/null || echo -)
  [ "$fz" = true ] && break; sleep 5
done
echo "B fence: $fz (true면 B 쓰기 멈춤 확인, 아니어도 다음 단계에서 B 앱을 0으로 줄임)"

step "3 B 앱 0"
[ -s "$STATE/b-replicas.txt" ] || kb get deploy "${B_APPS[@]}" --no-headers -o custom-columns=N:.metadata.name,R:.spec.replicas > "$STATE/b-replicas.txt"
kb scale deploy "${B_APPS[@]}" --replicas=0 >/dev/null || die "B 앱 0으로 줄이기 실패 (cp-b2 접속 확인). lease는 A, A 앱은 0이라 새 지시는 SQS에서 대기"
publisher=$(kb get deploy "$B_PUBLISHER" --ignore-not-found -o name) || echo "경고: B portal-publisher 조회 실패. A 복귀 계속"
if [ -n "$publisher" ]; then
  if ! { kb scale "$publisher" --replicas=0 >/dev/null && (wait_zero kb "$B_PUBLISHER-" "B portal-publisher") >/dev/null; }; then
    echo "경고: B portal-publisher를 0으로 줄이지 못함. A 복귀 계속. 복귀 뒤 직접 확인"
  fi
fi
wait_zero kb "$B_CORE" "B 앱"
echo "B 앱 모두 0 (Pod 0개 확인)"

step "4 db-b2 정상 종료, db-main WAL 재생 확인"
b_identity=$(pq db-b2 "select system_identifier::text || ' ' || (('x' || left(pg_walfile_name(pg_current_wal_lsn()), 8))::bit(32)::bigint)::text from pg_control_system()") \
  || die "db-b2 현재 WAL 식별자 조회 실패"
a_identity=$(pq db-main "select system_identifier::text || ' ' || received_tli::text from pg_control_system(), pg_stat_wal_receiver where status='streaming' and sender_host='10.21.22.1' and sender_port=5432 and slot_name='db_main'") \
  || die "db-main WAL 수신자 조회 실패"
[[ "$b_identity" =~ ^[0-9]+[[:blank:]][0-9]+$ && "$a_identity" = "$b_identity" ]] \
  || die "db-main이 db-b2의 현재 WAL 이력을 수신하는지 확인할 수 없음"
read -r b_system b_timeline <<<"$b_identity"
rs db-b2 "sudo -n systemctl stop postgresql@17-main" \
  || die "db-b2 정상 종료 실패. db-main을 승격하지 않음"
echo "db-b2 멈춤"
control=$(rs db-b2 "sudo -n env LC_ALL=C $BIN/pg_controldata $PGDATA") \
  || die "db-b2 제어 파일 조회 실패. db-main을 승격하지 않음"
state=$(awk -F': *' '/^Database cluster state:/{print $2}' <<<"$control")
[ "$state" = "shut down" ] || die "db-b2 정상 종료 상태를 확인할 수 없음: ${state:-미확인}"
b_control_system=$(awk -F': *' '/^Database system identifier:/{print $2}' <<<"$control")
b_control_timeline=$(awk -F': *' '/^Latest checkpoint.s TimeLineID:/{print $2}' <<<"$control")
[[ "$b_control_system" = "$b_system" && "$b_control_timeline" = "$b_timeline" ]] \
  || die "db-b2 종료 체크포인트가 확인한 WAL 이력과 다름"
END=$(awk -F': *' '/^Latest checkpoint location:/{print $2}' <<<"$control")
[[ "$END" =~ ^[[:xdigit:]]{1,8}/[[:xdigit:]]{1,8}$ && "$END" != "0/0" ]] \
  || die "db-b2 종료 체크포인트가 유효하지 않음. db-main을 승격하지 않음"
echo "db-b2 종료 체크포인트: $END"
ok=f
for i in $(seq 1 12); do
  ok=$(pq db-main "select pg_is_in_recovery() and coalesce(pg_last_wal_replay_lsn() >= '$END'::pg_lsn, false)") \
    || die "db-main의 WAL 재생 위치 조회 실패. db-main을 승격하지 않음"
  [ "$ok" = t ] && break
  sleep 5
done
[ "$ok" = t ] || die "db-main이 db-b2 종료 체크포인트까지 재생하지 못함. 되돌리기: db-b2를 다시 켜고 B 앱 개수 복구, lease는 석현님과 B로 되돌림"
echo "db-main이 종료 체크포인트까지 재생 완료"

pre_promotion_boundary() {
  pods=$(ka get pods --no-headers) || die "승격 직전 A Pod 조회 실패"
  ! grep -qE "^($A_CORE)" <<<"$pods" || die "승격 직전에 A 앱 Pod가 남아 있음"
  pods=$(kb get pods --no-headers) || die "승격 직전 B Pod 조회 실패"
  ! grep -qE "^($B_CORE)" <<<"$pods" || die "승격 직전에 B 앱 Pod가 남아 있음"
  rs db-b2 "sudo -n systemctl show postgresql@17-main --property=ActiveState --value" > "$STATE/b-db-state-last.txt" \
    || die "승격 직전 B DB 종료 상태 조회 실패"
  [ "$(cat "$STATE/b-db-state-last.txt")" = inactive ] || die "승격 직전 B DB가 inactive가 아님"
  lease_state && [[ "$L_HOLDER" = A && "$L_EPOCH" = "$((b_epoch + 1))" && "$L_PAST" =~ ^[0-9]+$ ]] \
    || die "만료된 A lease와 이번 B epoch+1이 확인되지 않음"
}

step "4b 승격 직전 상태 확인"
pre_promotion_boundary
if [ -n "$SAFETY_TOOL" ]; then
  a_state=$(pq db-main "select pg_is_in_recovery()::text || ' ' || current_setting('transaction_read_only') || ' ' || coalesce(pg_last_wal_replay_lsn()::text,'-')") \
    || die "승격 직전 A 읽기 전용 상태와 WAL 위치 조회 실패"
  read -r recovery read_only replay_lsn <<<"$a_state"
  [ "$recovery" = true ] && [ "$read_only" = on ] || die "승격 직전 A가 읽기 전용 복제본이 아님"
  # lease show reports whole seconds relative to the local AWS CLI observation.
  # Recheck the live lease after the external guard rather than extending that observation.
  expires_at=$(( $(date +%s) - L_PAST ))
  evidence=$(jq -cn --argjson epoch "$L_EPOCH" --argjson prior "$b_epoch" \
    --argjson expires "$expires_at" --arg replay "$replay_lsn" --arg checkpoint "$END" \
    '{lease:{holder:"A",epoch:$epoch,expires_at:$expires},b_takeover_epoch:$prior,
      a_db:{in_recovery:true,transaction_read_only:true,replay_lsn:$replay},
      b_db:{writes_blocked:true,shutdown_checkpoint_lsn:$checkpoint},
      same_wal_history:true,a_app_pods:{dispatcher:0,processor:0,"instruction-api":0}}') \
    || die "승격 직전 근거 구성 실패"
  safety_check before-a-promotion "$evidence"
  pre_promotion_boundary
else
  safety_check before-a-promotion
fi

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
safety_check after-failback
echo "B 마지막 시간 봉인: $SEAL_RESULT"
echo "Flux: A $(flux_summary kxa), B $(flux_summary kxb) (멈춘 그대로. 앱 개수·복제 확인 뒤 '$0 flux-resume')"
echo "확인 남음: 첫 신규 지시 ACK (commands acked), A 큐 해소, 백업 완료, B 체류 계량 재주입 후 누락·중복 0"
echo "전체 걸린 시간: $(( $(date +%s) - T0 ))초, 기록: $LOG"
mv "$STATE/a-replicas.txt" "$STATE/a-replicas.done-$(date +%m%d-%H%M).txt"; mv "$STATE/b-replicas.txt" "$STATE/b-replicas.done-$(date +%m%d-%H%M).txt"
if [ "$ok" = t ] && lease_state && [ "$L_HOLDER" = A ] &&
   [ "$L_EPOCH" = "$a_return_epoch" ] && [ "$L_PAST" -lt 0 ]; then
  emit_recovery_check "$failback_id" "$b_epoch" "$a_return_epoch" ||
    echo "경고: A 복귀는 완료. 재주입 읽기 점검 연결 실패. $STATE의 완료 기록과 점검 로그 확인"
else
  echo "재주입 읽기 점검 보류: 같은 A epoch의 가동과 lease 갱신을 확인하세요"
fi
