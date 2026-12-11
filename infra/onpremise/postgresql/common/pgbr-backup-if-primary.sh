#!/bin/bash
# 주 DB일 때만 pgBackRest 백업 (대기 DB면 건너뜀). 사용: pgbr-backup-if-primary.sh full|diff
# repo2(현장 Garage, 암호화) 다음 repo3(AWS, 암호화). 한쪽이 실패해도 다른 쪽은 진행, 실패가 있으면 종료 코드 1.
# 저장소마다 실패하면 2분 쉬고 최대 3번 시도 (매일 03:00 약 80초 인터넷 끊김 대비, 12/11).
set -euo pipefail
TYPE="${1:-}"
case "$TYPE" in full|diff) ;; *) echo "usage: $0 full|diff" >&2; exit 2 ;; esac
IN_RECOVERY=$(psql -XAtqc 'select pg_is_in_recovery()')
if [ "$IN_RECOVERY" != "f" ]; then
  echo "standby (pg_is_in_recovery=$IN_RECOVERY): $TYPE backup skipped"
  exit 0
fi
REPOS="${PGBR_REPOS:-2 3}"  # 찍을 저장소. db-b2는 drop-in으로 3만 (A 현장 Garage가 같이 죽는 상황)
RC=0
for R in $REPOS; do
  OK=0
  for TRY in 1 2 3; do
    echo "primary: $TYPE backup to repo$R (try $TRY)"
    if pgbackrest --stanza=jammy --repo="$R" --type="$TYPE" backup && pgbackrest --stanza=jammy --repo="$R" verify; then
      OK=1
      break
    fi
    if [ "$TRY" -lt 3 ]; then sleep 120; fi
  done
  if [ "$OK" = 1 ]; then
    echo "repo$R ok"
  else
    echo "repo$R FAILED" >&2
    RC=1
  fi
done
exit $RC
