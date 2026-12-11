#!/bin/bash
# db-b1 pgBackRest 지표에 node="db-b1"을 붙여 본체 textfile로 씀. 못 받으면 info_ok 0.
set -uo pipefail
OUT=/var/lib/node_exporter/textfile/db-b1-pgbackrest.prom; TMP=$OUT.tmp
if body=$(curl -sf -m 10 http://10.21.11.1:9100/metrics) && grep -q '^jammy_pgbackrest_' <<<"$body"; then
  { grep -E '^# (HELP|TYPE) jammy_pgbackrest_' <<<"$body"; grep '^jammy_pgbackrest_' <<<"$body" | sed -E 's/^(jammy_pgbackrest_[a-z_]+)\{/\1{node="db-b1",/'; } > "$TMP"
else
  printf '# TYPE jammy_pgbackrest_info_ok gauge\njammy_pgbackrest_info_ok{node="db-b1",stanza="jammy-b1"} 0\n' > "$TMP"
fi
chmod 644 "$TMP"; mv -f "$TMP" "$OUT"
