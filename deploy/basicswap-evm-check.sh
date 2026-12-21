#!/usr/bin/env bash
# Read-only. Changes nothing. Shows what the Pi has before BasicSwap's
# USDT0 (Stable) and USDC (Arc) update: memory, disk, how BasicSwap is
# installed, its version and which coins it has turned on.
#   bash deploy/basicswap-evm-check.sh
# Prints no keys, passwords or wallet seeds.
set -u
hr(){ printf '\n==> %s\n' "$*"; }

hr "Memory"
free -h

hr "BasicSwap service"
printf 'state: %s\n' "$(systemctl is-active basicswap 2>/dev/null)"
EXEC=$(systemctl show basicswap -p ExecStart --value 2>/dev/null | sed -n 's/.*argv\[\]=\([^;]*\);.*/\1/p' | head -1)
SUSER=$(systemctl show basicswap -p User --value 2>/dev/null)
echo "runs as: ${SUSER:-root}"
echo "command: ${EXEC:-unknown}"
case "$EXEC" in *docker*) echo "NOTE: BasicSwap runs in Docker";; esac

BIN=$(echo "$EXEC" | awk '{print $1}')
DATADIR=$(echo "$EXEC" | grep -o -- '--datadir[= ][^ ]*' | sed 's/--datadir[= ]//')
if [ -z "$DATADIR" ]; then
  H=$(getent passwd "${SUSER:-root}" | cut -d: -f6)
  DATADIR="${H:-$HOME}/coinswaps"
fi
echo "data folder: $DATADIR"

hr "BasicSwap version and install"
journalctl -u basicswap -r --no-pager 2>/dev/null | grep -m1 -o "Starting BasicSwap [0-9.]*" || echo "version not in the log"
PY="$(dirname "$BIN")/python3"
if [ -x "$PY" ]; then
  "$PY" -m pip show basicswap 2>/dev/null | grep -E '^(Version|Location|Editable project location):'
  SRC=$("$PY" -m pip show basicswap 2>/dev/null | sed -n 's/^Editable project location: //p')
  if [ -n "$SRC" ] && [ -d "$SRC/.git" ]; then
    echo "source: git checkout at $SRC"
    git -C "$SRC" log -1 --format='commit: %h %ad %s' --date=short 2>/dev/null
    echo "local edits: $(git -C "$SRC" status --porcelain 2>/dev/null | wc -l) files"
  fi
else
  echo "python next to the command not found ($PY)"
fi

hr "Disk"
df -h "$DATADIR" 2>/dev/null | awk 'NR==2 {print "free: " $4 " (" $5 " used) on " $6}'
for f in basicswap.json db.sqlite; do
  [ -e "$DATADIR/$f" ] && echo "$f: $(du -h "$DATADIR/$f" | cut -f1)"
done
[ -d "$DATADIR/particl" ] && echo "particl folder: $(du -sh "$DATADIR/particl" 2>/dev/null | cut -f1)"

hr "Coins in BasicSwap's settings"
python3 - "$DATADIR/basicswap.json" <<'PY'
import json, sys
try:
    s = json.load(open(sys.argv[1]))
except Exception as e:
    print("can't read settings:", type(e).__name__); sys.exit()
print("use_tor:", s.get("use_tor"))
for name, c in sorted((s.get("chainclients") or {}).items()):
    print(f"  {name}: {c.get('connection_type')}, manage_daemon={c.get('manage_daemon')}, core={c.get('core_version_no', '-')}")
PY

hr "Wallet lock"
curl -fsS -m 20 http://127.0.0.1:12700/json/wallets 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("API not answering"); sys.exit()
items = d.values() if isinstance(d, dict) else d
locked = [w.get("ticker") or w.get("name") for w in items if isinstance(w, dict) and w.get("locked")]
print("locked wallets:", ", ".join(map(str, locked)) or "none")
'
echo
echo "Done. Nothing was changed. Send this whole output."
