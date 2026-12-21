#!/usr/bin/env bash
# Installs or removes the BasicSwap watchdog on the Pi (run from the repo folder).
#   sudo bash deploy/install-watchdog.sh           # install and start
#   sudo bash deploy/install-watchdog.sh --remove  # undo: stop and delete everything it added
set -eu
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
if [ "${1:-}" = "--remove" ]; then
  systemctl disable --now chartxmr-watchdog.timer 2>/dev/null || true
  rm -f /etc/systemd/system/chartxmr-watchdog.service /etc/systemd/system/chartxmr-watchdog.timer /opt/chartxmr/basicswap-watchdog.sh
  rm -rf /var/lib/chartxmr-watchdog
  systemctl daemon-reload
  echo "Watchdog removed."; exit 0
fi
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p /opt/chartxmr
install -m 755 "$here/basicswap-watchdog.sh" /opt/chartxmr/basicswap-watchdog.sh
cat > /etc/systemd/system/chartxmr-watchdog.service <<'U'
[Unit]
Description=chartxmr BasicSwap watchdog
[Service]
Type=oneshot
ExecStart=/opt/chartxmr/basicswap-watchdog.sh
U
cat > /etc/systemd/system/chartxmr-watchdog.timer <<'U'
[Unit]
Description=Run the chartxmr BasicSwap watchdog every 5 minutes
[Timer]
OnBootSec=10min
OnUnitActiveSec=5min
[Install]
WantedBy=timers.target
U
systemctl daemon-reload
systemctl enable --now chartxmr-watchdog.timer
echo "Watchdog installed. Log: journalctl -t chartxmr-watchdog"
