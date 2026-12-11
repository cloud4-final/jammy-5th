#!/bin/bash
set -u
. /etc/default/jammy-gw-failover
GW1=192.168.10.1
GW2=192.168.20.1
TARGETS="1.1.1.1 8.8.8.8"
INTERVAL=5
FAIL_MAX=3
OK_NEED=12
MIN_HOLD=120
TXT=${TEXTFILE_DIR:-/var/lib/node_exporter/textfile_collector}/jammy_gw.prom  # 지표 폴더는 /etc/default 의 TEXTFILE_DIR (12/11)
log() { logger -t jammy-gw-failover "$*"; }
src1() { ip -4 -o addr show dev "$V10_DEV" | awk '{print $4}' | cut -d/ -f1 | head -1; }
up1() {
  local s; s=$(src1); [ -z "$s" ] && return 1
  for t in $TARGETS; do ping -c1 -W1 -I "$s" "$t" >/dev/null 2>&1 && return 0; done
  return 1
}
set_mode() {
  if [ -d "$(dirname $TXT)" ]; then
    printf 'jammy_gw_router2_active %s\njammy_gw_heartbeat_seconds %s\n' "$1" "$(date +%s)" > "$TXT.tmp" && mv "$TXT.tmp" "$TXT"
  fi
}
to2() {
  if [ "$DRY_RUN" = 1 ]; then log "DRY_RUN: would switch default to router2"; return; fi
  ip route replace default via $GW2 dev "$V20_DEV" metric 50 && log "SWITCH: default -> router2 ($GW2)"
}
to1() {
  if [ "$DRY_RUN" = 1 ]; then log "DRY_RUN: would return default to router1"; return; fi
  ip route del default via $GW2 dev "$V20_DEV" metric 50 2>/dev/null; log "RETURN: default -> router1 ($GW1)"
}
ip route del default via $GW2 dev "$V20_DEV" metric 50 2>/dev/null
mode=0; fail=0; ok=0; since=0
log "start V10_DEV=$V10_DEV V20_DEV=$V20_DEV DRY_RUN=$DRY_RUN"
while true; do
  if up1; then fail=0; ok=$((ok+1)); else ok=0; fail=$((fail+1)); fi
  now=$(date +%s)
  if [ $mode = 0 ] && [ $fail -ge $FAIL_MAX ]; then to2; mode=1; since=$now
  elif [ $mode = 1 ] && [ $ok -ge $OK_NEED ] && [ $((now-since)) -ge $MIN_HOLD ]; then to1; mode=0
  fi
  set_mode $mode
  sleep $INTERVAL
done
