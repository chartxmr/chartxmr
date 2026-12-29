#!/bin/bash
# Bisq v1.10.13 and later leave its db folder and files owner-only, so the reader gets "Permission denied".
# The reader (its own throwaway user in group bisq) needs group read. This adds a
# step that runs before every reader start, so it also heals itself if Bisq
# tightens the permissions again later. '+' starts it outside the reader's own
# user, and runuser makes it the bisq user, which can only change its own files.
#   sudo bash deploy/bisq-node/pi-fix-reader-perms.sh
set -e
R=/etc/systemd/system/chartxmr-bisq-reader.service
DB=/var/lib/bisq/data/bisq-statsnode/btc_mainnet/db
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
[ -d "$DB" ] || { echo "no Bisq db folder at $DB"; exit 1; }
echo "Before:"; ls -ld "$DB"; ls -l "$DB"/offers_statistics.json 2>/dev/null || true
# '-' as well, so a temp*.tmp file Bisq deletes while chmod walks the
# folder ("No such file or directory") no longer fails the reader's start.
sed -i '/^ExecStartPre=.*\/bin\/chmod -R g+rX /d' "$R"
sed -i "/^\[Service\]/a ExecStartPre=-+/usr/sbin/runuser -u bisq -- /bin/chmod -R g+rX $DB" "$R"
systemctl daemon-reload && systemctl restart chartxmr-bisq-reader && sleep 20
echo "After:"; ls -ld "$DB"; ls -l "$DB"/offers_statistics.json 2>/dev/null || true
systemctl is-active chartxmr-bisq-reader
journalctl -u chartxmr-bisq-reader -n 4 --no-pager | cut -c60-200
