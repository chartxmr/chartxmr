#!/usr/bin/env bash
# Set up ChartXMR's read-only Tor v3 .onion Hidden Service on this Pi or a VPS.
#
#   sudo bash deploy/onion/setup-onion.sh          # install / update
#   sudo bash deploy/onion/setup-onion.sh --undo   # remove cleanly
#
# Security design:
#   * Opens ZERO inbound clearnet/router ports (Tor makes outbound rendezvous circuits).
#   * Runs onion_proxy.py bound strictly to 127.0.0.1:8088 as an unprivileged
#     DynamicUser with ProtectHome=true, ProtectSystem=strict, zero secrets,
#     zero SD-card writes, and an exact read-only allowlist (of /api/, only the public price API).
#   * Prints the v3 .onion address so you can set ONION_URL in Vercel to enable
#     automatic Tor Browser `Onion-Location` discovery.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="/opt/chartxmr-onion"
TORRC="/etc/tor/torrc"
HS_DIR="/var/lib/tor/chartxmr-onion"
PORT="${ONION_LISTEN_PORT:-8088}"
UPSTREAM="${UPSTREAM_URL:-https://www.chartxmr.com}"
UNIT="/etc/systemd/system/chartxmr-onion.service"
MARK_BEGIN="# BEGIN chartxmr-onion"
MARK_END="# END chartxmr-onion"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run with sudo: sudo bash $0"

remove_torrc_block() {
  if [ -f "$TORRC" ] && grep -qF "$MARK_BEGIN" "$TORRC"; then
    awk -v b="$MARK_BEGIN" -v e="$MARK_END" '
      $0 == b {skip=1; next}
      $0 == e {skip=0; next}
      !skip {print}
    ' "$TORRC" > "${TORRC}.tmp"
    cat "${TORRC}.tmp" > "$TORRC"
    rm -f "${TORRC}.tmp"
  fi
}

if [ "${1:-}" = "--undo" ]; then
  say "Removing ChartXMR .onion gateway"
  systemctl disable --now chartxmr-onion.service 2>/dev/null || true
  rm -f "$UNIT"
  rm -rf "$APP_DIR"
  remove_torrc_block
  systemctl daemon-reload
  systemctl reload-or-restart tor 2>/dev/null || true
  echo "Removed chartxmr-onion service and torrc entry."
  echo "(Kept $HS_DIR so your .onion key is not lost; delete it manually only if retiring the address permanently.)"
  exit 0
fi

[ -f "$HERE/onion_proxy.py" ] || die "$HERE/onion_proxy.py not found"

say "1/4 Checking Tor and Python httpx"
if ! command -v tor >/dev/null 2>&1 || ! python3 -c "import httpx" >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq tor python3 python3-httpx >/dev/null
fi
systemctl enable --now tor >/dev/null

say "2/4 Installing read-only loopback gateway ($APP_DIR)"
install -d -o root -g root -m 755 "$APP_DIR"
install -o root -g root -m 644 "$HERE/onion_proxy.py" "$APP_DIR/onion_proxy.py"

cat > "$UNIT" <<EOF
[Unit]
Description=ChartXMR read-only Tor .onion loopback gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
DynamicUser=yes
Environment=UPSTREAM_URL=$UPSTREAM
Environment=ONION_LISTEN_HOST=127.0.0.1
Environment=ONION_LISTEN_PORT=$PORT
ExecStart=/usr/bin/python3 $APP_DIR/onion_proxy.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
PrivateDevices=true
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true
MemoryMax=96M
TasksMax=64

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now chartxmr-onion.service >/dev/null
systemctl restart chartxmr-onion.service

say "3/4 Configuring Tor v3 Hidden Service"
remove_torrc_block
cat >> "$TORRC" <<EOF
$MARK_BEGIN
HiddenServiceDir $HS_DIR/
HiddenServiceVersion 3
HiddenServicePort 80 127.0.0.1:$PORT
HiddenServiceEnableIntroDoSDefense 1
HiddenServiceMaxStreams 64
HiddenServiceMaxStreamsCloseCircuit 1
$MARK_END
EOF

systemctl reload-or-restart tor

say "4/4 Waiting for Tor to generate .onion hostname"
ONION_HOST=""
for _ in $(seq 1 30); do
  if [ -s "$HS_DIR/hostname" ]; then
    ONION_HOST="$(tr -d '[:space:]' < "$HS_DIR/hostname")"
    break
  fi
  sleep 1
done
[ -n "$ONION_HOST" ] || die "$HS_DIR/hostname was not created; check: journalctl -u tor -n 30"

sleep 2
STATUS="$(systemctl is-active chartxmr-onion.service || true)"

cat <<EOF

Done! ChartXMR Tor v3 Hidden Service is active ($STATUS):

  Interactive chart:  http://$ONION_HOST/
  No-JS / Safest:     http://$ONION_HOST/lite

Next steps:
  1. Back up $HS_DIR/hs_ed25519_secret_key offline so you keep this .onion address forever.
  2. In Vercel -> Project Settings -> Environment Variables, add:
       ONION_URL=http://$ONION_HOST
     and redeploy. www.chartxmr.com will then automatically send the
     'Onion-Location' header so Tor Browser shows the purple ".onion available" pill!

Undo anytime:
  sudo bash deploy/onion/setup-onion.sh --undo
EOF
