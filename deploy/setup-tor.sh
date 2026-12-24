#!/usr/bin/env bash
# Route the pusher's PUBLIC price requests (Bisq, Eigenwallet) through Tor so
# those operators never see this machine's IP address. Uploads to the site and the local
# BasicSwap/Haveno connections are unchanged.
#
# Run on the Pi:   bash ~/chartxmr/deploy/setup-tor.sh
# Undo:            bash ~/chartxmr/deploy/setup-tor.sh --undo
set -euo pipefail
say(){ printf '\n==> %s\n' "$*"; }
DROPIN=/etc/systemd/system/basicswap-pusher.service.d/tor.conf

if [ "${1:-}" = "--undo" ]; then
  say "Removing the Tor setting from the pusher"
  sudo rm -f "$DROPIN"
  sudo systemctl daemon-reload
  sudo systemctl restart basicswap-pusher
  echo "Done. Bisq and Eigenwallet requests go direct again. (Tor itself is still installed.)"
  exit 0
fi

say "Installing Tor"
sudo apt-get update -qq
sudo apt-get install -y -qq tor
sudo systemctl enable --now tor

say "Waiting for Tor to connect (can take up to a minute)"
ok=""
for i in $(seq 1 30); do
  if curl -s --max-time 15 --socks5-hostname 127.0.0.1:9050 https://check.torproject.org/api/ip | grep -q '"IsTor":true'; then ok=1; break; fi
  sleep 4
done
if [ -z "$ok" ]; then
  echo "Tor did not connect. Nothing was changed for the pusher. Try again in a few minutes."
  exit 1
fi
echo "Tor is working."

say "Adding SOCKS support to the pusher's Python"
pusher_py="$(systemctl show -p ExecStart --value basicswap-pusher 2>/dev/null | sed -n 's/.*path=\([^ ;]*\).*/\1/p')"
[ -n "$pusher_py" ] || pusher_py="$(command -v python3)"
echo "Pusher Python: $pusher_py"
pip_flags=""
"$pusher_py" -c 'import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 1)' || pip_flags="--break-system-packages"
"$pusher_py" -m pip install --quiet $pip_flags "socksio>=1.0"

say "Pointing the pusher's public requests at Tor"
sudo mkdir -p "$(dirname "$DROPIN")"
printf '[Service]\nEnvironment=PUBLIC_FETCH_PROXY=socks5://127.0.0.1:9050\n' | sudo tee "$DROPIN" >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart basicswap-pusher

say "Checking the pusher (about 45 seconds)"
sleep 45
journalctl -u basicswap-pusher -n 25 --no-pager | grep -E "go through|proxy setup failed|Bisq|Eigenwallet" | tail -8
echo
echo "Look for: 'public price requests (Bisq, Eigenwallet) go through socks5://127.0.0.1:9050'"
echo "and Bisq / Eigenwallet lines ending in HTTP 200. If you see 'proxy setup failed', run this script again."
