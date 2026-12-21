#!/usr/bin/env bash
# BasicSwap watchdog. Run every 5 minutes by a systemd timer (see install-watchdog.sh).
# It only ever restarts the "basicswap" service. It never touches Bisq, Haveno or the pushers.
# A restart happens only if ALL of these hold:
#   - BasicSwap's local offers API has failed continuously for 15 minutes
#   - the Pi has been up for at least 20 minutes (a reboot gets time to settle first)
#   - the last watchdog restart was at least 45 minutes ago (BasicSwap needs time to start)
#   - fewer than 3 watchdog restarts in the last 24 hours
#   - the disk has at least 1 GB free
# Everything it does is logged: journalctl -t chartxmr-watchdog
set -u
BASE="${BASICSWAP_BASE:-http://127.0.0.1:12700}"
STATE="${WATCHDOG_STATE:-/var/lib/chartxmr-watchdog}"
BAD_AFTER=900; GRACE=2700; MAX_PER_DAY=3; MIN_UPTIME=1200
mkdir -p "$STATE"
log(){ logger -t chartxmr-watchdog "$*"; echo "$*"; }
now=$(date +%s)

if curl -fsS -m 30 "$BASE/json/offers" -o /dev/null 2>/dev/null; then
  if [ -f "$STATE/bad_since" ]; then log "BasicSwap answers again; cleared"; rm -f "$STATE/bad_since"; fi
  exit 0
fi

[ -f "$STATE/bad_since" ] || { echo "$now" > "$STATE/bad_since"; log "BasicSwap API not answering; watching"; exit 0; }
bad_for=$(( now - $(cat "$STATE/bad_since") ))
[ "$bad_for" -ge "$BAD_AFTER" ] || exit 0

up=$(cut -d. -f1 /proc/uptime)
[ "$up" -ge "$MIN_UPTIME" ] || { log "down ${bad_for}s but Pi booted ${up}s ago; waiting"; exit 0; }

last=$(tail -n 1 "$STATE/restarts" 2>/dev/null || echo 0)
[ $(( now - ${last:-0} )) -ge "$GRACE" ] || { log "down ${bad_for}s; last restart too recent; waiting"; exit 0; }

recent=$(awk -v n="$now" 'n-$1 < 86400' "$STATE/restarts" 2>/dev/null | wc -l)
if [ "$recent" -ge "$MAX_PER_DAY" ]; then log "down ${bad_for}s; already restarted $recent times in 24h; not restarting"; exit 0; fi

free_kb=$(df -Pk / | awk 'NR==2 {print $4}')
if [ "${free_kb:-0}" -lt 1048576 ]; then log "down ${bad_for}s; disk under 1 GB free; not restarting"; exit 0; fi

log "BasicSwap API down ${bad_for}s; restarting basicswap (restart $((recent+1)) of $MAX_PER_DAY today)"
echo "$now" >> "$STATE/restarts"
systemctl restart basicswap && log "restart issued" || log "restart command failed"
rm -f "$STATE/bad_since"
