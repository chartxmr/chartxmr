#!/bin/bash
# Keep Bisq inside a hard RAM box so it swaps itself instead of freezing the Pi.
set -e
U=/etc/systemd/system/bisq-statsnode.service
systemctl stop bisq-statsnode || true
echo "== why the last boot ended =="
journalctl -b -1 --no-pager 2>/dev/null | grep -iE 'voltage|oom|out of memory|watchdog|thermal|killed process' | tail -4 | cut -c1-150 || true
sed -i '/^OOMScoreAdjust/d; /^MemoryMax/d; /^MemoryHigh/d; /^MemorySwapMax/d' "$U"
sed -i 's|^Environment="\{0,1\}JAVA_OPTS=.*|Environment="JAVA_OPTS=-Xmx2200m -XX:+UseSerialGC -XX:MaxMetaspaceSize=256m -Xss512k"\nOOMScoreAdjust=900\nMemoryHigh=1900M\nMemoryMax=2300M|' "$U"
sed -i 's/--maxMemory=[0-9]*/--maxMemory=2200/' "$U"
FREE=$(df -m --output=avail / | tail -1)
if [ ! -f /swap-bisq ] && [ "$FREE" -gt 6000 ]; then
  fallocate -l 2G /swap-bisq && chmod 600 /swap-bisq && mkswap /swap-bisq >/dev/null && swapon /swap-bisq
  grep -q swap-bisq /etc/fstab || echo '/swap-bisq none swap sw 0 0' >> /etc/fstab
fi
sysctl -qw vm.swappiness=100
grep -q swappiness /etc/sysctl.d/99-bisq.conf 2>/dev/null || echo 'vm.swappiness=100' > /etc/sysctl.d/99-bisq.conf
echo "== now =="; free -m | head -3; df -h / | tail -1
systemctl daemon-reload && systemctl enable --now bisq-statsnode chartxmr-bisq-reader && echo "Restarted. Check uptime in ~20 minutes."
