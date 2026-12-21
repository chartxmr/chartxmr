#!/bin/bash
U=/etc/systemd/system/bisq-statsnode.service
grep -q -- '--useTorSandbox=false' "$U" || sed -i 's/--dumpStatistics=true/--dumpStatistics=true --useTorSandbox=false/' "$U"
grep -o -- '--useTorSandbox=false' "$U" && systemctl daemon-reload && systemctl restart bisq-statsnode && echo "Restarted. Check in ~15 minutes."
