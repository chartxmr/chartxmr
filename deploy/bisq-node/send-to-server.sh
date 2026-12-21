#!/usr/bin/env bash
# Run on the Pi, from the repo folder, after `git pull`:
#
#   bash deploy/bisq-node/send-to-server.sh SERVER_IP
#
# Copies the Bisq-node setup to the new server, gives it the two upload values
# the Pi pusher already uses (INGEST_URL and the ingest key, nothing else), adds
# the Pi's SSH key so later logins need no password, then runs the setup there.
set -euo pipefail
IP="${1:?usage: bash deploy/bisq-node/send-to-server.sh SERVER_IP}"
cd "$(dirname "$0")/../.."

mkdir -p ~/.ssh && chmod 700 ~/.ssh
[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/id_ed25519
SSH_OPTS=(-o ControlMaster=auto -o "ControlPath=$HOME/.ssh/cx-%r@%h:%p" -o ControlPersist=15m -o StrictHostKeyChecking=accept-new)

pid="$(systemctl show -p MainPID --value basicswap-pusher 2>/dev/null || echo 0)"
[ "${pid:-0}" != 0 ] || { echo "basicswap-pusher is not running on this Pi; start it first."; exit 1; }

echo "Connecting to $IP. Type the server's root password when asked (only once)."
ssh "${SSH_OPTS[@]}" "root@$IP" 'mkdir -p ~/.ssh /root/bisq-node && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && k="$(cat)" && (grep -qxF "$k" ~/.ssh/authorized_keys || echo "$k" >> ~/.ssh/authorized_keys)' < ~/.ssh/id_ed25519.pub
scp -q "${SSH_OPTS[@]}" deploy/bisq-node/setup-bisq-node.sh deploy/bisq-node/bisq_node_reader.py basicswap_pusher.py "root@$IP:/root/bisq-node/"
echo "Copying the upload address and key from the running pusher (may ask for this Pi's password)."
sudo cat "/proc/$pid/environ" | tr '\0' '\n' \
  | grep -E '^(INGEST_URL|XMR_INGEST_URL|BASICSWAP_INGEST_KEY|XMR_INGEST_KEY)=' \
  | ssh "${SSH_OPTS[@]}" "root@$IP" 'umask 077; cat > /root/chartxmr-ingest.env'
echo "Starting the setup on the server (about 20-40 minutes)."
ssh "${SSH_OPTS[@]}" -t "root@$IP" 'bash /root/bisq-node/setup-bisq-node.sh'
