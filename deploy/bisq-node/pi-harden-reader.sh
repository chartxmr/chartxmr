#!/bin/bash
# Security (Dec 5 2026): Bisq's Tor runs without its sandbox on the Pi, and the
# reader's ingest key sat in a file the bisq user could read. Now: key file is
# root-only (systemd reads it before starting the reader), and the reader runs
# as its own throwaway user, so a compromised Bisq/Tor cannot read the key.
# Bisq resets appDataDir (/var/lib/bisq/data/bisq-statsnode) to 0700 on every
# 24h restart (CommonSetup.restrictAppDataDirToOwner), so systemd bind-mounts
# only the db folder read-only at /run/bisq-db before dropping privileges.
# Auto-reverts if the reader can't read Bisq's files afterwards.
set -e
E=/etc/chartxmr-bisq.env; R=/etc/systemd/system/chartxmr-bisq-reader.service
DB=/var/lib/bisq/data/bisq-statsnode/btc_mainnet/db
cp "$R" /root/chartxmr-bisq-reader.service.bak
cp "$E" /root/chartxmr-bisq.env.bak; chmod 600 /root/chartxmr-bisq.env.bak
chown root:root "$E"; chmod 600 "$E"
sed -i 's/^User=bisq$/DynamicUser=yes\nSupplementaryGroups=bisq/' "$R"
grep -q '^BindReadOnlyPaths=' "$R" || sed -i "/^SupplementaryGroups=bisq$/a BindReadOnlyPaths=$DB:/run/bisq-db" "$R"
sed -i 's|^BISQ_DATA_DIR=.*|BISQ_DATA_DIR=/run/bisq-db|' "$E"
grep -q '^DynamicUser=yes' "$R" && grep -q '^BindReadOnlyPaths=' "$R" || { echo "unit not changed"; exit 1; }
systemctl daemon-reload && systemctl restart chartxmr-bisq-reader && sleep 40
if journalctl -u chartxmr-bisq-reader -n 3 --no-pager | grep -q "pushed Bisq\|DRY RUN"; then
  echo "OK: reader runs as its own user with read-only bind mount; key file is root-only."; journalctl -u chartxmr-bisq-reader -n 1 --no-pager | cut -c60-170
else
  echo "Reader failed; reverting."; cp /root/chartxmr-bisq-reader.service.bak "$R"; cp /root/chartxmr-bisq.env.bak "$E"
  systemctl daemon-reload && systemctl restart chartxmr-bisq-reader; journalctl -u chartxmr-bisq-reader -n 3 --no-pager | cut -c60-200
fi
