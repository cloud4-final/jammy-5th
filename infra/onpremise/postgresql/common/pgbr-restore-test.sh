#!/bin/bash
# 복원 시험: 별도 폴더에 복원 → 5433으로 띄워 확인 → 끄고 삭제 (운영 DB·S3 WAL 안 건드림)
set -euo pipefail
D=/var/lib/postgresql/restore-test; B=/usr/lib/postgresql/17/bin
as_pg() { runuser -u postgres -- "$@"; }
cleanup() { as_pg $B/pg_ctl -D $D -m fast stop >/dev/null 2>&1 || true; rm -rf $D; }
trap cleanup EXIT
cleanup
as_pg mkdir -m 700 $D
as_pg pgbackrest --stanza=jammy --pg1-path=$D --archive-mode=off restore
as_pg touch $D/postgresql.conf $D/pg_ident.conf
install -o postgres -g postgres -m 640 /etc/postgresql/17/main/pg_hba.conf $D/pg_hba.conf
as_pg $B/pg_ctl -D $D -l /tmp/restore-test.log -w -t 300 -o "-p 5433 -c listen_addresses='' -c unix_socket_directories=/tmp -c archive_mode=off -c shared_buffers=256MB" start
for i in $(seq 1 60); do [ "$(as_pg psql -h /tmp -p 5433 -Atc 'select pg_is_in_recovery()')" = f ] && break; sleep 5; done
as_pg psql -h /tmp -p 5433 -d jammy -Atc "select 'restore-test OK', count(*), max(at) from ops_restore_check"
