#!/usr/bin/env bash
# Read-only: show which XMR markets the local Haveno client sees and how tight
# they are. Changes nothing.   bash ~/chartxmr/deploy/haveno-scan.sh
set -euo pipefail
pusher_py="$(systemctl show -p ExecStart --value basicswap-pusher 2>/dev/null | sed -n 's/.*path=\([^ ;]*\).*/\1/p')"
[ -n "$pusher_py" ] || pusher_py="$(command -v python3)"
env_file=/etc/haveno-reference.env
# Load the daemon address and password as environment variables. They are never
# put on a command line, so other programs can't see them in the process list.
if [ -r "$env_file" ]; then reader=(cat "$env_file"); else reader=(sudo cat "$env_file"); fi
while IFS='=' read -r key value; do
  case "$key" in ''|\#*) continue ;; esac
  export "$key=$value"
done < <("${reader[@]}")
exec "$pusher_py" "$HOME/chartxmr/deploy/haveno_scan.py"
