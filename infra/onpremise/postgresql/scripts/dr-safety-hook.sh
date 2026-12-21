#!/usr/bin/env bash
set -euo pipefail
umask 077
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
DR_TAKEOVER_CHECKER=${DR_TAKEOVER_CHECKER:-$script_dir/takeover.py}
: "${DR_HOOK_OUTPUT:?}" "${DR_TEST_ID:?}"
if [ ! -r "$DR_TAKEOVER_CHECKER" ]; then
  echo "DR 점검 도구 파일을 읽을 수 없습니다." >&2
  exit 2
fi
case "${1:-}" in
  before-a-promotion)
    proof=$(mktemp "$DR_HOOK_OUTPUT/promotion-input.XXXXXX")
    cat > "$proof"
    exec python3 "$DR_TAKEOVER_CHECKER" --return-check "$proof" \
      --return-stage before-promotion --staged-a-lease \
      --test-id "$DR_TEST_ID" --out "$DR_HOOK_OUTPUT"
    ;;
  before-failback|after-failback)
    printf '현재 스크립트의 이 단계 점검을 사용합니다 (%s)\n' "$1"
    ;;
  before-takeover)
    : "${DR_TAKEOVER_CONTEXT:?}" "${DR_TAKEOVER_CHART:?}" "${DR_B_PGSERVICE:?}" "${DR_A_FENCE_EVIDENCE:?}"
    exec python3 "$DR_TAKEOVER_CHECKER" --check-only \
      --b-context "$DR_TAKEOVER_CONTEXT" --chart "$DR_TAKEOVER_CHART" \
      --b2-pg-service "$DR_B_PGSERVICE" --grace "${MIN_EXPIRED:-180}" \
      --confirm-a-fenced "$DR_A_FENCE_EVIDENCE" \
      --test-id "$DR_TEST_ID" --out "$DR_HOOK_OUTPUT"
    ;;
  *) exit 2 ;;
esac
