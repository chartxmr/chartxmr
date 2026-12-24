#!/bin/bash
# Gives Bisq enough memory (about 2.3 GB with Tor) that Linux doesn't throttle it into swap:
# heap 2000m (it uses ~1.7 GB), box 2600M soft / 2900M hard.
U=/etc/systemd/system/bisq-statsnode.service
sed -i 's/-Xmx[0-9]*m/-Xmx2000m/; s/^MemoryHigh=.*/MemoryHigh=2600M/; s/^MemoryMax=.*/MemoryMax=2900M/; s/--maxMemory=[0-9]*/--maxMemory=2000/' "$U"
grep -o -- '-Xmx[0-9]*m\|MemoryHigh=.*\|MemoryMax=.*' "$U"
systemctl daemon-reload && systemctl restart bisq-statsnode && echo "Restarted. Bisq back in ~20 min."
