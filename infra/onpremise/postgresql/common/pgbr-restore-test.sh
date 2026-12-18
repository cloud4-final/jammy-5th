#!/bin/bash
# 복원 시험: 저장소 하나(2=Garage, 3=AWS)에서 별도 폴더로 복원 → 5433으로 띄워 확인 → 끄고 삭제
# 운영 DB·WAL 보관은 건드리지 않음. 결과는 node-exporter textfile 지표(jammy_restore_test_*)로 남김
# 사용: pgbr-restore-test.sh 2   (systemd: pgbackrest-restore-test@2.service)
set -uo pipefail
REPO=${1:-2}
case "$REPO" in 2) STORE=garage ;; 3) STORE=aws ;; *) echo "저장소는 2(Garage) 또는 3(AWS)" >&2; exit 2 ;; esac
D=/var/lib/postgresql/restore-test; B=/usr/lib/postgresql/17/bin; PORT=5433
TF_DIR=${TF_DIR:-/var/lib/prometheus/node-exporter}
PROM=$TF_DIR/jammy_restore_test_repo$REPO.prom
PGLOG=/tmp/restore-test-repo$REPO.log
cd /tmp
exec 9>/run/pgbr-restore-test.lock
flock -n 9 || { echo "다른 복원 시험이 실행 중" >&2; exit 3; }

as_pg() { runuser -u postgres -- "$@"; }
q() { as_pg psql -h /tmp -p $PORT -XAtq "$@"; }
stop_rm() { as_pg $B/pg_ctl -D $D -m fast stop >/dev/null 2>&1 || true; rm -rf "$D"; }

prev_ok=$(awk '/^jammy_restore_test_last_success_timestamp_seconds/{print $2}' "$PROM" 2>/dev/null)
prev_ok=${prev_ok:-0}
start=$(date +%s); ok=0; t_restore=0; t_start=0; lag=-1; stage=prepare

write_prom() {
  local now last tmp L
  now=$(date +%s); last=$prev_ok; [ "$ok" = 1 ] && last=$now
  L="repo=\"$REPO\",store=\"$STORE\""
  tmp=$(mktemp "$TF_DIR/.restore-test.XXXXXX") || return
  cat > "$tmp" <<EOF
# HELP jammy_restore_test_success Last restore test result (1 ok, 0 failed)
# TYPE jammy_restore_test_success gauge
jammy_restore_test_success{$L} $ok
# HELP jammy_restore_test_last_run_timestamp_seconds When the last restore test finished
# TYPE jammy_restore_test_last_run_timestamp_seconds gauge
jammy_restore_test_last_run_timestamp_seconds{$L} $now
# HELP jammy_restore_test_last_success_timestamp_seconds When the last successful restore test finished
# TYPE jammy_restore_test_last_success_timestamp_seconds gauge
jammy_restore_test_last_success_timestamp_seconds{$L} $last
# HELP jammy_restore_test_restore_seconds Time to download and write the backup
# TYPE jammy_restore_test_restore_seconds gauge
jammy_restore_test_restore_seconds{$L} $t_restore
# HELP jammy_restore_test_startup_seconds Time from start to DB open (WAL replay included)
# TYPE jammy_restore_test_startup_seconds gauge
jammy_restore_test_startup_seconds{$L} $t_start
# HELP jammy_restore_test_duration_seconds Whole test time
# TYPE jammy_restore_test_duration_seconds gauge
jammy_restore_test_duration_seconds{$L} $((now - start))
# HELP jammy_restore_test_data_lag_seconds Test start minus last metering save in the restored DB (-1 unknown)
# TYPE jammy_restore_test_data_lag_seconds gauge
jammy_restore_test_data_lag_seconds{$L} $lag
EOF
  chmod 644 "$tmp" && mv "$tmp" "$PROM"
}
finish() {
  stop_rm; write_prom
  if [ "$ok" = 1 ]; then
    echo "restore-test OK repo$REPO($STORE) 받기 ${t_restore}s 기동 ${t_start}s 데이터 차이 ${lag}s 전체 $(( $(date +%s) - start ))s"
  else
    echo "restore-test FAILED repo$REPO($STORE) 단계: $stage (로그: $PGLOG)" >&2
  fi
}
trap finish EXIT

stage=restore
stop_rm
as_pg mkdir -m 700 $D || exit 1
t0=$(date +%s)
as_pg pgbackrest --stanza=jammy --repo=$REPO --pg1-path=$D --archive-mode=off --log-level-console=warn \
  --recovery-option="restore_command=pgbackrest --stanza=jammy --repo=$REPO --pg1-path=$D --no-archive-async archive-get %f \"%p\"" restore || exit 1
t_restore=$(( $(date +%s) - t0 ))

stage=startup
as_pg touch $D/postgresql.conf $D/pg_ident.conf
install -o postgres -g postgres -m 640 /etc/postgresql/17/main/pg_hba.conf $D/pg_hba.conf || exit 1
t1=$(date +%s)
as_pg $B/pg_ctl -D $D -l $PGLOG -w -t 900 -o "-p $PORT -c listen_addresses='' -c unix_socket_directories=/tmp -c archive_mode=off -c shared_buffers=256MB" start >/dev/null || exit 1
for i in $(seq 1 180); do [ "$(q -c 'select pg_is_in_recovery()' 2>/dev/null)" = f ] && break; sleep 5; done
[ "$(q -c 'select pg_is_in_recovery()' 2>/dev/null)" = f ] || exit 1
t_start=$(( $(date +%s) - t1 ))

stage=check
last=$(q -d jammy -c "select coalesce(extract(epoch from max(processed_at))::bigint, 0) from jammy.processed_batches") || exit 1
[ "${last:-0}" -gt 0 ] || exit 1
lag=$(( start - last ))
ok=1
