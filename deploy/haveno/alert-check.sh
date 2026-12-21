#!/usr/bin/env bash
# Read-only: shows the RetoSwap network alert the local daemon currently holds.
# Usage: sudo bash ~/chartxmr/deploy/haveno/alert-check.sh   (nothing to undo)
# The Python part runs as the normal user (where the gRPC library is installed);
# only root can read the daemon's password file, so it is loaded here first.
set -u
here="$(cd "$(dirname "$0")" && pwd)"
u="${SUDO_USER:-$(id -un)}"
as_user() { if [ "$(id -u)" -eq 0 ]; then sudo -u "$u" --preserve-env=HAVENO_GRPC,HAVENO_API_PASSWORD "$@"; else "$@"; fi; }
py=""
for c in /usr/bin/python3 "$(command -v python3)" /opt/chartxmr/venv/bin/python /opt/chartxmr/.venv/bin/python; do
  [ -n "$c" ] && [ -x "$c" ] && as_user "$c" -c 'import grpc' 2>/dev/null && { py="$c"; break; }
done
[ -n "$py" ] || { echo "No Python with grpc found for user $u"; exit 2; }
set -a
. /etc/haveno-reference.env
set +a
as_user "$py" "$here/alert-check.py"
