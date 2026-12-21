#!/usr/bin/env bash
# Runs the read-only Bisq node + reader on THIS Pi, with its data on an external drive.
#   sudo bash deploy/bisq-node/setup-on-pi.sh /media/<your-user>/YOURDRIVE
# Needs: Java 21 JDK (installed with Haveno), 8 GB+ free on the drive, Chromium closed.
# Does NOT touch the firewall, updates, Haveno, BasicSwap or the pusher. Reader starts in DRY RUN.
set -euo pipefail
BISQ_TAG="v1.10.13"; BISQ_COMMIT="acdcc1dc6f80b473f53e7b3879e64f4b26fcd5ae"
DIR="${1:?usage: sudo bash deploy/bisq-node/setup-on-pi.sh /path/to/external/drive}"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run with sudo"
[ -d "$DIR" ] || die "$DIR does not exist (is the drive plugged in?)"
free_gb=$(( $(df -Pk "$DIR" | awk 'NR==2{print $4}') / 1024 / 1024 ))
# Space already used by an earlier, interrupted run counts toward the 8 GB.
used_gb=0; [ -d "$DIR/bisq" ] && used_gb=$(( $(du -sk "$DIR/bisq" | awk '{print $1}') / 1024 / 1024 ))
[ $(( free_gb + used_gb )) -ge 8 ] || die "$DIR has ${free_gb} GB free (+${used_gb} GB already used by Bisq); needs 8 GB in total"
[ "$free_gb" -ge 4 ] || die "only ${free_gb} GB free; keep at least 4 GB free for the build"
java -version 2>&1 | grep -q 'version "21' || die "Java 21 not found (java -version)"
command -v javac >/dev/null || die "Java 21 JDK (javac) not found"
pgrep -x chromium >/dev/null && echo "WARNING: Chromium is open. Close it; the Pi needs that memory."
ROOT="$DIR/bisq"; SRC="$ROOT/src"; DATA="$ROOT/data"
mkdir -p "$ROOT"
id bisq >/dev/null 2>&1 || useradd --system --home-dir "$ROOT" --shell /usr/sbin/nologin bisq
mkdir -p "$DATA/bisq-statsnode/btc_mainnet/db"; chown -R bisq:bisq "$ROOT"
if [ ! -d "$SRC/.git" ]; then
  sudo -u bisq git clone -q --branch "$BISQ_TAG" --depth 1 --recurse-submodules --shallow-submodules https://github.com/bisq-network/bisq.git "$SRC"
fi
[ "$(sudo -u bisq git -C "$SRC" rev-parse HEAD)" = "$BISQ_COMMIT" ] || die "Bisq source is not the pinned $BISQ_TAG commit"
BIN="$SRC/statsnode/build/install/statsnode/bin/statsnode"
if [ ! -x "$BIN" ]; then
  echo "Building Bisq's stats node (30-60 minutes on a Pi; lots of output is normal)"
  sudo -u bisq -H env HOME="$ROOT" GRADLE_USER_HOME="$ROOT/.gradle" GRADLE_OPTS=-Xmx1g \
    bash -c "cd '$SRC' && ./gradlew --no-daemon --max-workers=2 --console=plain :statsnode:installDist -x test"
fi
[ -x "$BIN" ] || die "build finished but $BIN is missing"
cat > /etc/systemd/system/bisq-statsnode.service <<UNIT
[Unit]
Description=Bisq stats node (read-only; no wallet)
After=network-online.target
Wants=network-online.target
RequiresMountsFor=$DIR
[Service]
User=bisq
Environment="JAVA_OPTS=-Xmx2000m -XX:+UseSerialGC -XX:MaxMetaspaceSize=256m -Xss512k"
OOMScoreAdjust=900
MemoryHigh=2600M
MemoryMax=2900M
ExecStart=$BIN --appName=bisq-statsnode --userDataDir=$DATA --dumpStatistics=true --useTorSandbox=false --maxMemory=2000
Restart=always
RestartSec=60
Nice=10
[Install]
WantedBy=multi-user.target
UNIT
APP=/opt/chartxmr; install -d -o root -g bisq -m 750 "$APP"
install -o root -g bisq -m 640 "$REPO/deploy/bisq-node/bisq_node_reader.py" "$REPO/basicswap_pusher.py" "$APP/"
ENV_FILE=/etc/chartxmr-bisq.env
if [ ! -f "$ENV_FILE" ]; then
  pid="$(systemctl show -p MainPID --value basicswap-pusher)"; [ "${pid:-0}" != 0 ] || die "basicswap-pusher not running"
  url="$(tr '\0' '\n' < /proc/$pid/environ | sed -n 's/^\(XMR_\)\{0,1\}INGEST_URL=//p' | head -1)"
  key="$(tr '\0' '\n' < /proc/$pid/environ | sed -n 's/^\(BASICSWAP\|XMR\)_INGEST_KEY=//p' | head -1)"
  [ -n "$url" ] && [ -n "$key" ] || die "could not read INGEST_URL / key from the pusher"
  umask 027; printf 'INGEST_URL=%s\nBASICSWAP_INGEST_KEY=%s\nBISQ_DATA_DIR=/run/bisq-db\nDRY_RUN=1\n' "$url" "$key" > "$ENV_FILE"
  chown root:root "$ENV_FILE"; chmod 600 "$ENV_FILE"  # systemd reads it as root; bisq cannot
fi
cat > /etc/systemd/system/chartxmr-bisq-reader.service <<UNIT
[Unit]
Description=chartxmr Bisq reader
After=bisq-statsnode.service
[Service]
DynamicUser=yes
SupplementaryGroups=bisq
BindReadOnlyPaths=$DATA/bisq-statsnode/btc_mainnet/db:/run/bisq-db
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/python3 $APP/bisq_node_reader.py
Restart=always
RestartSec=15
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now bisq-statsnode chartxmr-bisq-reader >/dev/null
systemctl restart chartxmr-bisq-reader
echo; echo "Done. Node: $(systemctl is-active bisq-statsnode)  Reader: $(systemctl is-active chartxmr-bisq-reader) (DRY RUN)"
echo "Watch:  journalctl -u chartxmr-bisq-reader -f    (first data in 10-30 min)"
free -h
