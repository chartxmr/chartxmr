#!/bin/bash
# Quick Bisq node check: errors, offers file age, memory, reader status.
J="journalctl -u bisq-statsnode --since -30min --no-pager"
echo "== listener errors (30 min): $($J | grep -c 'failed to handle a change')"
$J | grep -A5 "failed to handle a change" | head -7 | cut -c60-220
$J | grep -E "DAO skipped|OutOfMemory" | tail -2 | cut -c60-200
echo "== offers file"; ls -la --time-style=+%H:%M /var/lib/bisq/data/bisq-statsnode/btc_mainnet/db/ | grep -E "offers|trade_stat"
echo "== memory"; free -m | head -2
echo "== reader"; journalctl -u chartxmr-bisq-reader -n 2 --no-pager | cut -c60-200
