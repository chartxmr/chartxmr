#!/usr/bin/env bash
# One-command BasicSwap health check for the Pi.
#   bash deploy/check-basicswap.sh         # look only, changes nothing
#   bash deploy/check-basicswap.sh --fix   # also restart BasicSwap + pusher and re-check
# Prints a plain-English verdict at the end.
set -u
# Private folder for the node's replies (balances, offers), removed on exit.
export BSX_TMP="$(mktemp -d)"; trap 'rm -rf "$BSX_TMP"' EXIT
BASE="${BASICSWAP_BASE:-http://127.0.0.1:12700}"
FIX=0; [ "${1:-}" = "--fix" ] && FIX=1
hr(){ printf '\n==> %s\n' "$*"; }

hr "Disk"
df -h / | awk 'NR==2 {print "Free: " $4 " (" $5 " used)"}'
FREE_KB=$(df -Pk / | awk 'NR==2 {print $4}')

hr "Services"
for s in basicswap basicswap-pusher haveno-reference; do printf '%-18s %s\n' "$s" "$(systemctl is-active "$s" 2>/dev/null)"; done

check_api(){
  hr "BasicSwap API ($BASE)"
  if ! curl -fsS -m 15 "$BASE/json" -o "$BSX_TMP/summary.json" 2>"$BSX_TMP/err"; then
    echo "NOT REACHABLE: $(cat "$BSX_TMP/err")"; API=0; return
  fi
  API=1
  python3 - <<'PY'
import json
try:
    d=json.load(open(__import__('os').environ['BSX_TMP']+'/summary.json'))
    keep={k:v for k,v in d.items() if not isinstance(v,(dict,list))}
    print(", ".join(f"{k}={v}" for k,v in list(keep.items())[:12]))
except Exception as e:
    print("summary unreadable:", e)
PY
  hr "Wallets (sync state)"
  curl -fsS -m 30 "$BASE/json/wallets" -o "$BSX_TMP/wallets.json" 2>/dev/null && python3 - <<'PY'
import json
try:
    d=json.load(open(__import__('os').environ['BSX_TMP']+'/wallets.json'))
    items=d.values() if isinstance(d,dict) else d
    for w in items:
        if not isinstance(w,dict): continue
        name=w.get('ticker') or w.get('name') or '?'
        bits=[f"{k}={w[k]}" for k in ('synced','blocks','known_block_count','bootstrapping','balance','error') if k in w]
        print(f"  {name}: " + ", ".join(bits))
except Exception as e:
    print("wallets unreadable:", e)
PY
  hr "Offers seen by the node"
  curl -fsS -m 30 "$BASE/json/offers" -o "$BSX_TMP/offers.json" 2>/dev/null
  OFFERS=$(python3 - <<'PY'
import json
try:
    d=json.load(open(__import__('os').environ['BSX_TMP']+'/offers.json'))
    offers=d if isinstance(d,list) else d.get('offers',[])
    def c(v): return str(v or '').upper()
    xb=[o for o in offers if isinstance(o,dict) and {('XMR' in c(o.get('coin_from')) or 'MONERO' in c(o.get('coin_from'))),('XMR' in c(o.get('coin_to')) or 'MONERO' in c(o.get('coin_to')))}=={True,False} and any(x in c(o.get('coin_from'))+c(o.get('coin_to')) for x in ('BTC','BITCOIN'))]
    print(f"{len(offers)} {len(xb)}")
except Exception as e:
    print("-1 -1")
PY
)
  TOTAL=${OFFERS% *}; XMRBTC=${OFFERS#* }
  echo "All offers: $TOTAL   XMR/BTC offers: $XMRBTC"
}
check_api

hr "Pusher (last BasicSwap lines)"
journalctl -u basicswap-pusher -n 300 --no-pager 2>/dev/null | grep -iE "basicswap|no XMR/BTC" | tail -6

hr "BasicSwap service log (last lines)"
journalctl -u basicswap -n 12 --no-pager 2>/dev/null | cut -c1-220

if [ "$FIX" = 1 ]; then
  hr "Fixing: restarting BasicSwap, waiting 2 minutes, restarting pusher"
  sudo systemctl restart basicswap && sleep 120 && sudo systemctl restart basicswap-pusher && sleep 45
  check_api
  hr "Pusher after restart"
  journalctl -u basicswap-pusher -n 80 --no-pager | grep -iE "basicswap|no XMR/BTC" | tail -4
fi

hr "Verdict"
if [ "${FREE_KB:-0}" -lt 1048576 ]; then echo "Disk is nearly full (<1 GB). Free space first; BasicSwap can't run reliably like this."
elif [ "$(systemctl is-active basicswap)" != active ]; then echo "BasicSwap service is not running. Run this script with --fix, then send the output."
elif [ "${API:-0}" = 0 ]; then echo "BasicSwap is running but its API doesn't answer. It may still be starting; wait 5 minutes and re-run, or use --fix."
elif [ "${XMRBTC:--1}" = 0 ]; then echo "BasicSwap works but sees 0 XMR/BTC offers. After a restart the network's offers take a while to arrive (often 10-30 min). Re-run later; if still 0, check the wallets above are synced."
elif [ "${XMRBTC:--1}" -gt 0 ] 2>/dev/null; then echo "BasicSwap sees $XMRBTC XMR/BTC offers. If the pusher lines above don't say 'pushed BasicSwap ... HTTP 200', send this output."
else echo "Couldn't read the offers list. Send this whole output."; fi
