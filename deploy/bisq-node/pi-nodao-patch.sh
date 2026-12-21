#!/bin/bash
# EXPERIMENT (Dec 5 2026): run the Bisq statsnode WITHOUT the DAO (~1.5 GB of BSQ
# block data it never needs for offers). Two guarded lines in Bisq's source, only
# active with -Dchartxmr.noDao=true. Rebuilds (~15 min, close Chromium first),
# then starts in DRY RUN. Undo: sudo bash deploy/bisq-node/pi-nodao-patch.sh --undo
set -e
ROOT=/var/lib/bisq; SRC=$ROOT/src; U=/etc/systemd/system/bisq-statsnode.service
F1=$SRC/core/src/main/java/bisq/core/dao/state/storage/DaoStateStorageService.java
F2=$SRC/core/src/main/java/bisq/core/app/misc/AppSetupWithP2PAndDAO.java
systemctl disable --now bisq-statsnode chartxmr-bisq-reader bisq-watchdog.timer 2>/dev/null || true
if [ "${1:-}" = "--undo" ]; then sudo -u bisq git -C "$SRC" checkout -- "$F1" "$F2"; echo "Source restored (still disabled)."; exit 0; fi
grep -q chartxmr.noDao "$F1" || sudo -u bisq sed -i 's|^\(\s*\)resourceDataStoreService.addService(this);|\1if (!Boolean.getBoolean("chartxmr.noDao")) resourceDataStoreService.addService(this);|' "$F1"
grep -q chartxmr.noDao "$F2" || sudo -u bisq sed -i 's|^\(\s*\)daoSetup.onAllServicesInitialized(log::error, log::warn);|\1if (!Boolean.getBoolean("chartxmr.noDao")) daoSetup.onAllServicesInitialized(log::error, log::warn); else log.info("chartxmr: DAO skipped");|' "$F2"
[ "$(grep -c chartxmr.noDao "$F1" "$F2" | awk -F: '{s+=$2}END{print s}')" = 2 ] || { echo "PATCH FAILED - nothing changed in the service"; exit 1; }
echo "Patched. Building (about 15 min)..."
sudo -u bisq -H env HOME="$ROOT" GRADLE_USER_HOME="$ROOT/.gradle" GRADLE_OPTS=-Xmx1g \
  bash -c "cd '$SRC' && ./gradlew --no-daemon --max-workers=2 --console=plain :statsnode:installDist -x test" | tail -3
sed -i 's|^Environment="JAVA_OPTS=.*|Environment="JAVA_OPTS=-Xmx1100m -XX:+UseSerialGC -XX:MaxMetaspaceSize=256m -Xss512k -Dchartxmr.noDao=true"|; s/^MemoryHigh=.*/MemoryHigh=1400M/; s/^MemoryMax=.*/MemoryMax=1700M/; s/--maxMemory=[0-9]*/--maxMemory=1100/' "$U"
sed -i 's/^DRY_RUN=.*/DRY_RUN=1/' /etc/chartxmr-bisq.env
systemctl daemon-reload && systemctl enable --now bisq-statsnode chartxmr-bisq-reader bisq-watchdog.timer
echo "Started in DRY RUN (heap 1.1 GB, box 1.7 GB). Check in ~20 min."
