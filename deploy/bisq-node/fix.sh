#!/bin/bash
# Show why the Bisq node stalled, restart it, and install a watchdog that
# restarts it whenever its offers file goes 20 min without an update.
journalctl -u bisq-statsnode -n 5 --no-pager | cut -c60-200
cat > /usr/local/bin/bisq-watchdog <<'W'
#!/bin/bash
F=$(ls /var/lib/bisq/data/bisq-statsnode/btc_mainnet/db/offers_statistics.json 2>/dev/null) || exit 0
U=$(systemctl show -p ActiveEnterTimestampMonotonic --value bisq-statsnode); NOW=$(awk '{print int($1*1000000)}' /proc/uptime)
[ $(( (NOW-U)/60000000 )) -lt 40 ] && exit 0   # give a fresh start 40 min
if [ $(( $(date +%s) - $(stat -c %Y "$F") )) -gt 1200 ]; then
  logger "bisq-watchdog: offers stale, restarting"
  systemctl restart bisq-statsnode
fi
exit 0
W
chmod +x /usr/local/bin/bisq-watchdog
printf '[Service]\nType=oneshot\nExecStart=/usr/local/bin/bisq-watchdog\n' > /etc/systemd/system/bisq-watchdog.service
printf '[Timer]\nOnBootSec=10min\nOnUnitActiveSec=5min\n[Install]\nWantedBy=timers.target\n' > /etc/systemd/system/bisq-watchdog.timer
systemctl daemon-reload && systemctl enable --now bisq-watchdog.timer >/dev/null 2>&1
systemctl restart bisq-statsnode && echo "Restarted + watchdog on. Bisq back in ~20 min."
