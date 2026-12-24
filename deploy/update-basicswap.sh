#!/usr/bin/env bash
# Updates BasicSwap on the Pi to a release tag (default v0.19.6), with a small backup and an undo.
#   sudo bash deploy/update-basicswap.sh           # update
#   sudo bash deploy/update-basicswap.sh --undo    # put the previous version back
# It stops without changing anything if it can't tell how BasicSwap was installed, or if space is short.
# It never touches Bisq, Haveno or the pushers. Restarting BasicSwap also reloads Particl (about 10 minutes).
set -u
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
TAG="${BSX_TAG:-v0.19.6}"
BK=/var/backups/chartxmr-bsx
say(){ printf '%s\n' "$*"; }
stop(){ say "STOPPED: $*"; say "Nothing was changed. Send a photo of this screen."; exit 1; }

EXEC=$(systemctl show basicswap -p ExecStart --value 2>/dev/null | sed -n 's/.*path=\([^ ;]*\).*/\1/p' | head -1)
SUSER=$(systemctl show basicswap -p User --value 2>/dev/null); [ -n "$SUSER" ] || stop "can't read the BasicSwap service user"
ARGS=$(systemctl show basicswap -p ExecStart --value 2>/dev/null | grep -o -- '--datadir[= ][^ ;]*' | head -1 | sed 's/--datadir[= ]//')
DATADIR="${ARGS:-$(getent passwd "$SUSER" | cut -d: -f6)/coinswaps}"
[ -d "$DATADIR" ] || stop "data folder not found: $DATADIR"
VBIN=$(dirname "$EXEC"); PY="$VBIN/python"; [ -x "$PY" ] || PY="$VBIN/python3"
[ -x "$PY" ] || stop "BasicSwap's Python not found next to $EXEC"
cur() { sudo -u "$SUSER" "$PY" -c 'import basicswap;print(basicswap.__version__)' 2>/dev/null; }
SRC=$(sudo -u "$SUSER" "$PY" -c 'import basicswap,os;print(os.path.dirname(os.path.dirname(basicswap.__file__)))' 2>/dev/null)
[ -d "$SRC/.git" ] || stop "BasicSwap is not a git checkout ($SRC); can't tell how to update it"
say "service user: $SUSER"; say "data folder: $DATADIR"; say "code folder: $SRC"; say "version now: $(cur)"

if [ "${1:-}" = "--undo" ]; then
  [ -f "$BK/prev_ref" ] || stop "no saved previous version"
  PREV=$(cat "$BK/prev_ref")
  sudo -u "$SUSER" git -C "$SRC" checkout -q "$PREV" && sudo -u "$SUSER" "$VBIN/pip" install -q -e "$SRC" || stop "undo failed"
  systemctl restart basicswap; say "Put back $PREV (now $(cur)). BasicSwap is reloading; wait 15 minutes."; exit 0
fi

free_kb=$(df -Pk / | awk 'NR==2 {print $4}'); [ "$free_kb" -ge 1048576 ] || stop "less than 1 GB free on the disk"
umask 077; mkdir -p "$BK"; chmod 700 "$BK"; chmod 600 "$BK"/settings-*.tgz 2>/dev/null || true; PREV=$(sudo -u "$SUSER" git -C "$SRC" rev-parse HEAD)
sudo -u "$SUSER" git -C "$SRC" diff --quiet || stop "the code folder has local edits"
echo "$PREV" > "$BK/prev_ref"
{ find "$DATADIR" -maxdepth 1 -type f; [ -f "$DATADIR/particl/particl.conf" ] && echo "$DATADIR/particl/particl.conf"; } | tar czf "$BK/settings-$(date +%Y%m%d-%H%M).tgz" -T - 2>/dev/null
say "backup: $(ls -1t "$BK"/settings-*.tgz | head -1) ($(du -h "$(ls -1t "$BK"/settings-*.tgz | head -1)" | cut -f1))"

# keep the watchdog (if installed) from restarting during the reload
mkdir -p /var/lib/chartxmr-watchdog && date +%s >> /var/lib/chartxmr-watchdog/restarts

sudo -u "$SUSER" git -C "$SRC" fetch -q --tags || stop "can't download from GitHub"
sudo -u "$SUSER" git -C "$SRC" checkout -q "$TAG" || stop "tag $TAG not found"
sudo -u "$SUSER" "$VBIN/pip" install -q -e "$SRC" || { sudo -u "$SUSER" git -C "$SRC" checkout -q "$PREV"; stop "install failed; old version put back"; }
say "version after: $(cur)"
systemctl restart basicswap
say "Updated to $TAG. BasicSwap and Particl are reloading. Do nothing for 15 minutes."
say "To undo: sudo bash deploy/update-basicswap.sh --undo"
