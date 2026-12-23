#!/usr/bin/env bash
# Send RetoSwap (Haveno) prices from a machine that runs only the RetoSwap daemon.
# Run deploy/haveno/setup-haveno.sh first. BasicSwap and Eigenwallet stay on the
# machine that already sends them.
#
# The site address and ingest key are read from a copy of the other machine's
# basicswap-pusher.service in the home folder. The key is never printed, is stored
# readable by root only, and the copy is deleted afterwards. Safe to re-run.
#   bash deploy/haveno/setup-sender.sh
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SOURCE_UNIT="${1:-$HOME/basicswap-pusher.service}"
ENV_FILE="/etc/haveno-pusher.env"
HAVENO_ENV="/etc/haveno-reference.env"
RUN_USER="$(id -un)"
PY="$(command -v python3)"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "run as your normal user, not root (sudo is used where needed)"
sudo test -f "$HAVENO_ENV" || die "RetoSwap is not set up here; run deploy/haveno/setup-haveno.sh first"
[ -d "$REPO_DIR/haveno_grpc" ] || die "haveno_grpc is missing; run deploy/haveno/setup-haveno.sh first"

# Print one Environment= value from a systemd unit ("%%" is a literal "%" there).
unit_value() {
  sed -n "s/^Environment=[\"']\{0,1\}$1=\([^\"']*\)[\"']\{0,1\}[[:space:]]*\$/\1/p" "$2" | tail -1 | sed 's/%%/%/g'
}

if [ -f "$SOURCE_UNIT" ]; then
  say "Saving the site address and key"
  url="$(unit_value INGEST_URL "$SOURCE_UNIT")"
  key="$(unit_value BASICSWAP_INGEST_KEY "$SOURCE_UNIT")"
  [ -n "$url" ] || die "INGEST_URL not found in $SOURCE_UNIT"
  [ -n "$key" ] || die "BASICSWAP_INGEST_KEY not found in $SOURCE_UNIT"
  sudo install -m 600 -o root -g root /dev/null "$ENV_FILE"
  printf 'INGEST_URL=%s\nBASICSWAP_INGEST_KEY=%s\n' "$url" "$key" | sudo tee "$ENV_FILE" >/dev/null
  rm -f "$SOURCE_UNIT"
  echo "Saved (key hidden)"
elif sudo test -s "$ENV_FILE"; then
  say "Using the saved site address and key"
else
  die "$SOURCE_UNIT not found; copy it here from the machine that already sends prices"
fi

say "Checking Python packages"
if ! "$PY" -c 'import httpx' 2>/dev/null; then
  sudo apt-get install -y -qq python3-httpx >/dev/null
fi
(cd "$REPO_DIR" && "$PY" -c 'import httpx, grpc, haveno_book') || die "a Python package is missing; see above"
echo "OK"

say "Installing haveno-pusher service"
sudo tee /etc/systemd/system/haveno-pusher.service >/dev/null <<UNIT
[Unit]
Description=Send RetoSwap (Haveno) prices to the site
After=network-online.target haveno-reference.service
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$REPO_DIR
EnvironmentFile=$ENV_FILE
EnvironmentFile=$HAVENO_ENV
Environment=BASICSWAP_ENABLED=false
Environment=EIGENWALLET_ENABLED=false
Environment=PYTHONUNBUFFERED=1
ExecStart=$PY $REPO_DIR/basicswap_pusher.py
Restart=on-failure
RestartSec=10
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable haveno-pusher
sudo systemctl restart haveno-pusher
sleep 5
systemctl is-active --quiet haveno-pusher || die "haveno-pusher did not start: journalctl -u haveno-pusher -n 20"

cat <<DONE

Done. haveno-pusher is running.

See what it is sending (read-only):
  journalctl -u haveno-pusher -n 10

Undo:
  sudo systemctl disable --now haveno-pusher
DONE
