#!/usr/bin/env bash
# Build and run a RetoSwap (Haveno) daemon on the Pi so the pusher can read the
# full Haveno offer book from our own RetoSwap client.
#
# What it does (safe to re-run):
#   1. Checks memory/disk and installs Java 21 + build tools if missing.
#   2. Clones/updates github.com/retoaccess1/haveno-reto at its latest release tag
#      and builds it (first build takes a while on a Pi; later runs are quick).
#   3. Creates the `haveno-reference` systemd service: mainnet RetoSwap network,
#      gRPC API on 127.0.0.1 only, random API password, no trading account use.
#   4. Generates the Python gRPC stubs into ~/chartxmr/haveno_grpc and installs
#      grpcio into the pusher's Python.
#   5. Points basicswap-pusher at the daemon (systemd drop-in) and restarts both.
#
# Run as your normal user (not root), ideally inside tmux so a closed terminal
# window does not stop it:
#   sudo apt-get install -y tmux && tmux new -s haveno
#   bash deploy/haveno/setup-haveno.sh
# (reattach later with: tmux attach -t haveno)
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HAVENO_DIR="${HAVENO_DIR:-$HOME/haveno-reto}"
HAVENO_GIT="https://github.com/retoaccess1/haveno-reto.git"
API_PORT="${HAVENO_API_PORT:-3205}"
P2P_PORT="${HAVENO_P2P_PORT:-9999}"
APP_NAME="haveno-reto-XMR_MAINNET_reference"
MAX_MEMORY_MB="${HAVENO_MAX_MEMORY_MB:-1200}"
SECRET_FILE="/etc/haveno-reference.env"
RUN_USER="$(id -un)"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "run as your normal user, not root (sudo is used where needed)"

say "Checking the Pi"
mem_mb=$(awk '/MemTotal/ {printf "%d", $2/1024}' /proc/meminfo)
avail_mb=$(awk '/MemAvailable/ {printf "%d", $2/1024}' /proc/meminfo)
disk_gb=$(df -Pk "$HOME" | awk 'NR==2 {printf "%d", $4/1048576}')
echo "RAM total ${mem_mb} MB, available now ${avail_mb} MB, free disk ${disk_gb} GB"
# A fresh build needs ~4 GB; resuming one that already compiled needs far less.
need_gb=4
[ -d "$HAVENO_DIR/core/build" ] && need_gb=2
[ "$disk_gb" -ge "$need_gb" ] || die "need at least ${need_gb} GB free disk for the build (have ${disk_gb} GB). Never let the disk fill: BasicSwap shares it."
if [ "$avail_mb" -lt 1600 ]; then
  echo "WARNING: under 1.6 GB RAM free. The daemon is capped at ${MAX_MEMORY_MB} MB;"
  echo "         if BasicSwap gets squeezed, lower HAVENO_MAX_MEMORY_MB or add swap."
fi

say "Installing build tools"
sudo apt-get update -qq
sudo apt-get install -y -qq git make curl ca-certificates gnupg >/dev/null

java_major() { java -version 2>&1 | awk -F'[".]' '/version/ {print ($2=="1")?$3:$2; exit}'; }
if ! command -v java >/dev/null || [ "$(java_major)" -lt 21 ]; then
  say "Installing Java 21"
  if apt-cache show openjdk-21-jdk-headless >/dev/null 2>&1; then
    sudo apt-get install -y -qq openjdk-21-jdk-headless >/dev/null
  else
    # Raspberry Pi OS Bookworm only ships Java 17; use Eclipse Temurin's arm64 repo.
    curl -fsSL https://packages.adoptium.net/artifactory/api/gpg/key/public \
      | sudo gpg --dearmor -o /usr/share/keyrings/adoptium.gpg
    codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
    echo "deb [signed-by=/usr/share/keyrings/adoptium.gpg] https://packages.adoptium.net/artifactory/deb $codename main" \
      | sudo tee /etc/apt/sources.list.d/adoptium.list >/dev/null
    sudo apt-get update -qq
    sudo apt-get install -y -qq temurin-21-jdk >/dev/null
  fi
fi
echo "Java: $(java -version 2>&1 | head -1)"

say "Getting RetoSwap source"
if [ -d "$HAVENO_DIR/.git" ]; then
  git -C "$HAVENO_DIR" fetch --tags --quiet
else
  git clone --quiet "$HAVENO_GIT" "$HAVENO_DIR"
fi
# One reviewed release, checked by its commit, so a moved tag or an unexpected release is never built.
tag="${HAVENO_TAG:-v1.15.0-reto}"; want="${HAVENO_COMMIT:-7e73734b942e8962de0c63b2b9cca2d51c8f8664}"
got="$(git -C "$HAVENO_DIR" rev-parse --verify --quiet "$tag^{commit}")" || die "release $tag not found in $HAVENO_GIT"
[ "$got" = "$want" ] || die "$tag points to $got, expected $want; nothing was built"
git -C "$HAVENO_DIR" checkout --quiet "$got"
newest="$(git -C "$HAVENO_DIR" tag --sort=-v:refname | head -1)"
[ "$newest" = "$tag" ] || echo "Note: a newer release exists ($newest). Review it, then update the tag and commit in this script."
echo "Using RetoSwap $tag"

say "Building (skipping RetoSwap's self-tests; daemon only; 10-30 minutes on a Pi)"
cd "$HAVENO_DIR"
if [ ! -x "./haveno-daemon" ] || [ "$(cat .built-tag 2>/dev/null)" != "$tag" ]; then
  # Low-memory build: no test suite, 2 parallel workers, no lingering Gradle
  # daemon. Earlier progress is kept, so a re-run after an interruption resumes.
  export GRADLE_OPTS="-Xmx1g"
  # Only the headless daemon is needed. A full `make` also packs desktop,
  # seednode and inventory into fat zip/tar archives, which filled the SD card.
  find "$HAVENO_DIR" -path '*/build/distributions' -type d -prune -exec rm -rf {} + 2>/dev/null || true
  for m in desktop seednode inventory apitest statsnode; do rm -rf "$HAVENO_DIR/$m/build"; done
  df -h / | awk 'NR==2 {print "Free disk before build: " $4}'
  ./gradlew :daemon:installDist -x test -x checkstyleMain -x checkstyleTest --no-daemon --max-workers=2
  ./gradlew --stop >/dev/null 2>&1 || true
  rm -rf "$HAVENO_DIR"/*/build/libs/*-all.jar "$HAVENO_DIR"/*/build/distributions 2>/dev/null || true
  echo "$tag" > .built-tag
  say "Freeing build leftovers (test reports, Gradle download cache)"
  find "$HAVENO_DIR" -type d \( -path '*/build/test-results' -o -path '*/build/reports' -o -path '*/build/tmp' \) -prune -exec rm -rf {} + 2>/dev/null || true
  rm -rf "$HOME/.gradle/caches" "$HOME/.gradle/daemon" 2>/dev/null || true
  df -h / | awk 'NR==2 {print "Free disk now: " $4}'
fi
[ -x "./haveno-daemon" ] || die "build finished but ./haveno-daemon was not produced; check the output above"

say "Creating API password"
if ! sudo test -f "$SECRET_FILE"; then
  pw="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)"
  sudo install -m 600 /dev/null "$SECRET_FILE"
  printf 'HAVENO_API_PASSWORD=%s\nHAVENO_GRPC=127.0.0.1:%s\n' "$pw" "$API_PORT" | sudo tee "$SECRET_FILE" >/dev/null
  sudo chown "root:$RUN_USER" "$SECRET_FILE"
  sudo chmod 640 "$SECRET_FILE"
fi

# The daemon reads the password from its own settings file, not from its command line, which every user on the machine can see.
CONF="$HOME/.local/share/$APP_NAME/haveno.properties"
mkdir -p "$(dirname "$CONF")"
(umask 077; { grep -v '^apiPassword=' "$CONF" 2>/dev/null || true; sudo sed -n 's/^HAVENO_API_PASSWORD=/apiPassword=/p' "$SECRET_FILE"; } > "$CONF.tmp")
mv "$CONF.tmp" "$CONF"

say "Installing haveno-reference service"
sudo tee /etc/systemd/system/haveno-reference.service >/dev/null <<UNIT
[Unit]
Description=RetoSwap (Haveno) read-only daemon for the XMR reference price
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$HAVENO_DIR
# Read-only use: the pusher only calls GetOffers. The API listens on 127.0.0.1
# (Haveno's default bind address) and is never exposed to the network.
ExecStart=$HAVENO_DIR/haveno-daemon \\
  --baseCurrencyNetwork=XMR_MAINNET \\
  --useLocalhostForP2P=false \\
  --useDevPrivilegeKeys=false \\
  --nodePort=$P2P_PORT \\
  --appName=$APP_NAME \\
  --apiPort=$API_PORT \\
  --passwordRequired=false \\
  --useNativeXmrWallet=false \\
  --ignoreLocalXmrNode=false \\
  --maxMemory=$MAX_MEMORY_MB
Restart=on-failure
RestartSec=30
Nice=10

[Install]
WantedBy=multi-user.target
UNIT

say "Setting up the pusher's gRPC client"
pusher_py="$(systemctl show -p ExecStart --value basicswap-pusher 2>/dev/null | sed -n 's/.*path=\([^ ;]*\).*/\1/p')"
[ -n "$pusher_py" ] || pusher_py="$(command -v python3)"
echo "Pusher Python: $pusher_py"
pip_flags=""
"$pusher_py" -c 'import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 1)' || pip_flags="--break-system-packages"
"$pusher_py" -m pip install --quiet $pip_flags "grpcio>=1.60" "grpcio-tools>=1.60" "protobuf>=4.25"
mkdir -p "$REPO_DIR/haveno_grpc"
"$pusher_py" -m grpc_tools.protoc \
  -I "$HAVENO_DIR/proto/src/main/proto" \
  --python_out="$REPO_DIR/haveno_grpc" \
  --grpc_python_out="$REPO_DIR/haveno_grpc" \
  "$HAVENO_DIR/proto/src/main/proto/grpc.proto" "$HAVENO_DIR/proto/src/main/proto/pb.proto"
echo "Stubs written to $REPO_DIR/haveno_grpc"

say "Pointing basicswap-pusher at the daemon"
sudo mkdir -p /etc/systemd/system/basicswap-pusher.service.d
printf '[Service]\nEnvironmentFile=%s\n' "$SECRET_FILE" \
  | sudo tee /etc/systemd/system/basicswap-pusher.service.d/haveno.conf >/dev/null

sudo systemctl daemon-reload
sudo systemctl enable haveno-reference
sudo systemctl restart haveno-reference
# The sender may run on another machine, or as haveno-pusher (setup-sender.sh).
if systemctl cat basicswap-pusher.service >/dev/null 2>&1; then
  sudo systemctl restart basicswap-pusher
elif systemctl cat haveno-pusher.service >/dev/null 2>&1; then
  sudo systemctl restart haveno-pusher
else
  echo "No price sender on this machine yet: run deploy/haveno/setup-sender.sh"
fi

cat <<DONE

Done. The daemon now joins the RetoSwap network over Tor; the first sync can
take 5-15 minutes. Until it has offers, Haveno shows as "waiting" on the
site and the other venues carry the price.

Watch it:
  journalctl -u haveno-reference -f          # daemon starting / syncing
  journalctl -u basicswap-pusher -f | grep Haveno
    -> look for "pushed Haveno XMR/USD mid=... (N offers) [daemon]"

Undo:
  sudo systemctl disable --now haveno-reference
  sudo rm /etc/systemd/system/basicswap-pusher.service.d/haveno.conf
  sudo systemctl daemon-reload && sudo systemctl restart basicswap-pusher
DONE
