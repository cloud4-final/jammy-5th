#!/bin/bash
[ -f /etc/default/jammy-plant-route-failover ] && . /etc/default/jammy-plant-route-failover
VIP=${VIP:-10.99.0.30}; P1=${P1:-192.168.10.30}; P2=${P2:-192.168.20.30}
V10_DEV=${V10_DEV:?}; V20_DEV=${V20_DEV:?}; DRY_RUN=${DRY_RUN:-0}
INTERVAL=5; FAIL_MAX=3; OK_NEED=12; MIN_HOLD=120
log() { logger -t jammy-plant-route-failover "$*"; }
up1() { ping -c1 -W1 -I "$V10_DEV" "$P1" >/dev/null 2>&1; }
up2() { ping -c1 -W1 -I "$V20_DEV" "$P2" >/dev/null 2>&1; }
has1() { ip route show "$VIP" | grep -q "via $P1 dev $V10_DEV"; }
add1() { has1 || ip route add "$VIP" via "$P1" dev "$V10_DEV" metric 100; }
add2() { ip route show "$VIP" | grep -q "via $P2" || ip route add "$VIP" via "$P2" dev "$V20_DEV" metric 200; }
to_p2() { [ "$DRY_RUN" = 1 ] && { log "DRY_RUN: would switch $VIP -> $P2"; return; }
  while has1; do ip route del "$VIP" via "$P1" dev "$V10_DEV" metric 100; done
  log "SWITCH: $VIP -> $P2 ($V20_DEV)"; }
to_p1() { [ "$DRY_RUN" = 1 ] && { log "DRY_RUN: would return $VIP -> $P1"; return; }
  add1; log "RETURN: $VIP -> $P1 ($V10_DEV)"; }
add1; add2
mode=0; fail=0; ok=0; since=0
log "start VIP=$VIP P1=$P1 P2=$P2 V10=$V10_DEV V20=$V20_DEV DRY_RUN=$DRY_RUN"
while true; do
  if up1; then fail=0; ok=$((ok+1)); else ok=0; fail=$((fail+1)); fi
  now=$(date +%s)
  if [ $mode = 0 ] && [ $fail -ge $FAIL_MAX ] && up2; then to_p2; mode=1; since=$now
  elif [ $mode = 1 ] && [ $ok -ge $OK_NEED ] && [ $((now-since)) -ge $MIN_HOLD ]; then to_p1; mode=0
  fi
  sleep $INTERVAL
done
