#!/bin/bash
# Upgrade the Pi's Bisq stats node to a pinned release, keep the no-DAO patch, rebuild, restart.
#   sudo bash deploy/bisq-node/pi-upgrade-bisq.sh
# Bisq v1.10.13 (Dec 9 2026): Tor security release. From Jan 7 2027 00:00 UTC peers close
# connections without a signed sender-address claim, so an older node would lose its peers.
# Bisq is out of the price for ~20-40 min while this runs; the other sources keep working.
# The reader's DRY_RUN setting is left as it is.
set -euo pipefail
TAG="v1.10.13"; COMMIT="acdcc1dc6f80b473f53e7b3879e64f4b26fcd5ae"   # git rev-parse v1.10.13^{commit}
ROOT=/var/lib/bisq; SRC=$ROOT/src
F1=$SRC/core/src/main/java/bisq/core/dao/state/storage/DaoStateStorageService.java
F2=$SRC/core/src/main/java/bisq/core/app/misc/AppSetupWithP2PAndDAO.java
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run with sudo"
[ -d "$SRC/.git" ] || die "no Bisq source at $SRC"
if [ "$(sudo -u bisq git -C "$SRC" rev-parse HEAD)" = "$COMMIT" ] && [ -x "$SRC/statsnode/build/install/statsnode/bin/statsnode" ] && grep -q chartxmr.noDao "$F1"; then
  echo "Already on $TAG with the no-DAO patch. Nothing to do."; exit 0
fi
avail_mb=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
pgrep -x chromium >/dev/null && die "close Chromium first (the build needs the memory)"
echo "Stopping Bisq node + reader (other sources keep running)..."
systemctl stop bisq-watchdog.timer chartxmr-bisq-reader bisq-statsnode 2>/dev/null || true
avail_mb=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
[ "$avail_mb" -ge 1200 ] || { systemctl start bisq-statsnode chartxmr-bisq-reader bisq-watchdog.timer; die "only ${avail_mb} MB free even with Bisq stopped; need 1200 MB to build. Nothing changed."; }
echo "Fetching $TAG..."
sudo -u bisq git -C "$SRC" checkout -q -- "$F1" "$F2"
sudo -u bisq git -C "$SRC" fetch -q --depth 1 origin "refs/tags/$TAG:refs/tags/$TAG"
sudo -u bisq git -C "$SRC" checkout -q "$COMMIT"
sudo -u bisq git -C "$SRC" submodule update -q --init --recursive --depth 1
[ "$(sudo -u bisq git -C "$SRC" rev-parse HEAD)" = "$COMMIT" ] || die "source is not the pinned $TAG commit"
echo "Re-applying the no-DAO patch..."
sudo -u bisq sed -i 's|^\(\s*\)resourceDataStoreService.addService(this);|\1if (!Boolean.getBoolean("chartxmr.noDao")) resourceDataStoreService.addService(this);|' "$F1"
sudo -u bisq sed -i 's|^\(\s*\)daoSetup.onAllServicesInitialized(log::error, log::warn);|\1if (!Boolean.getBoolean("chartxmr.noDao")) daoSetup.onAllServicesInitialized(log::error, log::warn); else log.info("chartxmr: DAO skipped");|' "$F2"
[ "$(grep -c chartxmr.noDao "$F1" "$F2" | awk -F: '{s+=$2}END{print s}')" = 2 ] || die "patch did not apply to $TAG (Bisq still stopped; run: sudo systemctl start bisq-statsnode)"
echo "Building (15-40 min on a Pi; lots of output is normal)..."
sudo -u bisq -H env HOME="$ROOT" GRADLE_USER_HOME="$ROOT/.gradle" GRADLE_OPTS=-Xmx1g \
  bash -c "cd '$SRC' && ./gradlew --no-daemon --max-workers=2 --console=plain :statsnode:installDist -x test" | tail -3
[ -x "$SRC/statsnode/build/install/statsnode/bin/statsnode" ] || die "build failed (Bisq still stopped)"
systemctl start bisq-statsnode chartxmr-bisq-reader bisq-watchdog.timer
echo "Done: Bisq node on $TAG ($COMMIT), no-DAO patch kept. Give it 10-20 minutes to reconnect."
