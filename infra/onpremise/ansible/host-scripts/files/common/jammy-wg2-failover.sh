#!/bin/bash
set -u
. /etc/default/jammy-wg2-failover
INTERVAL=5
FAIL_MAX=3
OK_NEED=12
MIN_HOLD=120
PRIO=5000
TXT=${TEXTFILE_DIR:-/var/lib/node_exporter/textfile_collector}/jammy_wg2.prom  # 지표 폴더는 /etc/default 의 TEXTFILE_DIR (12/11)
log() { logger -t jammy-wg2-failover "$*"; }
up() {
  for p in $PEERS; do ping -c1 -W1 "$p" >/dev/null 2>&1 && return 0; done
  return 1
}
has_rule() { ip rule show priority $PRIO | grep -q "to $REMOTE lookup main"; }
set_mode() {
  if [ -d "$(dirname $TXT)" ]; then
    printf 'jammy_wg2_tailscale_active %s\njammy_wg2_heartbeat_seconds %s\n' "$1" "$(date +%s)" > "$TXT.tmp" && mv "$TXT.tmp" "$TXT"
  fi
}
to_ts() {
  if [ "$DRY_RUN" = 1 ]; then log "DRY_RUN: would remove rule $PRIO (to $REMOTE -> Tailscale)"; return; fi
  while has_rule; do ip rule del to "$REMOTE" lookup main priority $PRIO; done
  log "SWITCH: rule $PRIO removed, $REMOTE -> Tailscale"
}
to_wg2() {
  if [ "$DRY_RUN" = 1 ]; then log "DRY_RUN: would add rule $PRIO (to $REMOTE -> wg2)"; return; fi
  has_rule || ip rule add to "$REMOTE" lookup main priority $PRIO
  log "RETURN: rule $PRIO added, $REMOTE -> wg2"
}
mode=0; fail=0; ok=0; since=0
log "start REMOTE=$REMOTE PEERS=$PEERS DRY_RUN=$DRY_RUN"
while true; do
  if up; then fail=0; ok=$((ok+1)); else ok=0; fail=$((fail+1)); fi
  now=$(date +%s)
  if [ $mode = 0 ] && [ $fail -ge $FAIL_MAX ]; then to_ts; mode=1; since=$now
  elif [ $mode = 1 ] && [ $ok -ge $OK_NEED ] && [ $((now-since)) -ge $MIN_HOLD ]; then to_wg2; mode=0
  elif [ $mode = 1 ] && [ "$DRY_RUN" != 1 ] && [ $ok = 0 ] && has_rule; then ip rule del to "$REMOTE" lookup main priority $PRIO; log "re-removed rule $PRIO (wg2 restarted while down)"
  elif [ $mode = 0 ] && [ "$DRY_RUN" != 1 ] && [ $ok -ge 1 ] && ! has_rule; then ip rule add to "$REMOTE" lookup main priority $PRIO; log "restored missing rule $PRIO"
  fi
  set_mode $mode
  sleep $INTERVAL
done
