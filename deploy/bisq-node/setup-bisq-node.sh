#!/usr/bin/env bash
# Sets up a read-only Bisq node plus the chartxmr Bisq reader on a fresh
# Ubuntu 24.04 server (Intel/AMD or ARM64, 8 GB RAM recommended, 4 GB minimum). Run as root:
#
#   bash /root/bisq-node/setup-bisq-node.sh
#
# Normally started for you by send-to-server.sh from the Pi. Safe to run again.
#
# What it does:
#   1. installs security updates, Java 21, Python, a firewall (SSH only) and fail2ban
#   2. downloads Bisq's source at a pinned release and builds its stats node
#      (the headless node Bisq's own market-data site uses; no wallet, no trading)
#   3. runs it as bisq-statsnode.service, writing offer/trade JSON files
#   4. runs bisq_node_reader.py as chartxmr-bisq-reader.service in DRY RUN mode:
#      it only logs the price it would send until DRY_RUN=0 is set
set -euo pipefail

BISQ_TAG="v1.10.13"
BISQ_COMMIT="acdcc1dc6f80b473f53e7b3879e64f4b26fcd5ae"   # git rev-parse v1.10.13^{commit} (released 2026-12-09)
SRC=/opt/bisq-src
APP=/opt/chartxmr
DATA_ROOT=/var/lib/bisq
ENV_FILE=/etc/chartxmr-bisq.env
HERE="$(cd "$(dirname "$0")" && pwd)"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run this as root (log in as root, or use: sudo bash $0)"
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64) ;;
  aarch64) echo "Note: ARM server. Bisq supports ARM Linux since v1.10.12 (Tor and JavaFX builds); less tested than Intel/AMD." ;;
  *) die "this server is $ARCH; it needs an Intel/AMD (x86_64) or ARM64 (aarch64) server" ;;
esac
# Size Java memory to the server: 8 GB+ servers get the roomy settings, 4 GB servers smaller ones.
MEM_GB=$(( $(awk '/^MemTotal:/{print $2}' /proc/meminfo) / 1024 / 1024 ))
if [ "$MEM_GB" -ge 6 ]; then NODE_XMX=3g; NODE_MAXMEM=2800; GRADLE_XMX=2g; else NODE_XMX=2g; NODE_MAXMEM=1800; GRADLE_XMX=1536m; fi
[ "$MEM_GB" -ge 3 ] || die "this server has about ${MEM_GB} GB of memory; it needs at least 4 GB"
. /etc/os-release
[ "${ID:-}" = ubuntu ] || echo "Warning: written for Ubuntu 24.04, this is ${PRETTY_NAME:-unknown}."
for f in bisq_node_reader.py basicswap_pusher.py; do
  [ -f "$HERE/$f" ] || die "$HERE/$f is missing (copy it next to this script)"
done

say "1/6 Updates, Java 21, Python, firewall"
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a   # no "restart services?" prompt on Ubuntu
apt-get update -q
apt-get -y -q -o Dpkg::Options::=--force-confold upgrade
apt-get -y -q install openjdk-21-jdk-headless git python3 python3-httpx ufw fail2ban unattended-upgrades
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > /etc/apt/apt.conf.d/20auto-upgrades
ufw allow OpenSSH >/dev/null
ufw --force enable >/dev/null
systemctl enable --now fail2ban >/dev/null
if ! swapon --show | grep -q .; then
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

say "2/6 Service user"
id bisq >/dev/null 2>&1 || useradd --system --create-home --home-dir "$DATA_ROOT" --shell /usr/sbin/nologin bisq

say "3/6 Bisq source $BISQ_TAG"
if [ ! -d "$SRC/.git" ]; then
  git clone -q --branch "$BISQ_TAG" --depth 1 --recurse-submodules --shallow-submodules \
    https://github.com/bisq-network/bisq.git "$SRC"
fi
actual="$(git -C "$SRC" rev-parse HEAD)"
[ "$actual" = "$BISQ_COMMIT" ] || die "Bisq source is at $actual, expected $BISQ_COMMIT ($BISQ_TAG). Not building."
chown -R bisq:bisq "$SRC"

BIN="$SRC/statsnode/build/install/statsnode/bin/statsnode"
if [ ! -x "$BIN" ] || [ "${1:-}" = "--rebuild" ]; then
  say "4/6 Building the Bisq stats node (10-30 minutes; lots of output is normal)"
  sudo -u bisq -H bash -c "cd '$SRC' && GRADLE_OPTS=-Xmx$GRADLE_XMX ./gradlew --no-daemon --console=plain :statsnode:installDist -x test"
fi
[ -x "$BIN" ] || die "build finished but $BIN is missing"

say "5/6 bisq-statsnode.service"
cat > /etc/systemd/system/bisq-statsnode.service <<EOF
[Unit]
Description=Bisq stats node (read-only: no wallet, no trading; writes offer and trade JSON)
After=network-online.target
Wants=network-online.target

[Service]
User=bisq
Group=bisq
Environment=JAVA_OPTS=-Xmx$NODE_XMX
ExecStart=$BIN --appName=bisq-statsnode --userDataDir=$DATA_ROOT --dumpStatistics=true --maxMemory=$NODE_MAXMEM
Restart=always
RestartSec=30
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF

say "6/6 chartxmr-bisq-reader.service (DRY RUN)"
install -d -o root -g bisq -m 750 "$APP"
install -o root -g bisq -m 640 "$HERE/bisq_node_reader.py" "$HERE/basicswap_pusher.py" "$APP/"
if [ ! -f "$ENV_FILE" ]; then
  url=""; key=""
  if [ -f /root/chartxmr-ingest.env ]; then
    url="$(sed -n 's/^\(XMR_\)\{0,1\}INGEST_URL=//p' /root/chartxmr-ingest.env | head -1)"
    key="$(sed -n 's/^\(BASICSWAP\|XMR\)_INGEST_KEY=//p' /root/chartxmr-ingest.env | head -1)"
  fi
  if [ -z "$url" ] || [ -z "$key" ]; then
    echo "The upload address and key were not found (send-to-server.sh copies them from the Pi)."
    read -rp "INGEST_URL [https://www.chartxmr.com]: " url; url="${url:-https://www.chartxmr.com}"
    read -rsp "BASICSWAP_INGEST_KEY (hidden): " key; echo
  fi
  [ -n "$key" ] || die "no ingest key"
  umask 027
  printf 'INGEST_URL=%s\nBASICSWAP_INGEST_KEY=%s\nBISQ_DATA_DIR=%s\nDRY_RUN=1\n' \
    "$url" "$key" "$DATA_ROOT/bisq-statsnode/btc_mainnet/db" > "$ENV_FILE"
  chown root:root "$ENV_FILE"; chmod 600 "$ENV_FILE"  # systemd reads it as root before starting the reader
fi
shred -u /root/chartxmr-ingest.env 2>/dev/null || rm -f /root/chartxmr-ingest.env

cat > /etc/systemd/system/chartxmr-bisq-reader.service <<EOF
[Unit]
Description=chartxmr Bisq reader (reads the local Bisq node's files, sends Bisq's price to the site)
After=bisq-statsnode.service

[Service]
User=bisq
Group=bisq
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/python3 $APP/bisq_node_reader.py
Restart=always
RestartSec=15
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now bisq-statsnode chartxmr-bisq-reader >/dev/null
systemctl restart chartxmr-bisq-reader

mode="$(sed -n 's/^DRY_RUN=//p' "$ENV_FILE")"
cat <<EOF

Done. Both services are running and start again after a reboot.
  Bisq node:   $(systemctl is-active bisq-statsnode)
  Reader:      $(systemctl is-active chartxmr-bisq-reader)   (DRY_RUN=$mode: 1 = only logs, sends nothing)

The Bisq node needs 10-30 minutes on its first start to connect over Tor and
receive the offer book. Watch the reader (Ctrl+C stops watching, not the service):

  journalctl -u chartxmr-bisq-reader -f

When it shows "DRY RUN, would push Bisq ...", check a few of those lines
to check before switching it on.
EOF
