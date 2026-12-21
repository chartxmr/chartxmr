#!/bin/bash
# Pi lockdown (Dec 11 2026). Run on the Pi with: sudo bash deploy/pi-lockdown.sh
# Safe to run more than once. It only touches the three things below and says
# what it did. Nothing the site needs listens for incoming connections: the
# readers only reach out (local nodes on 127.0.0.1, Tor, and the site's HTTPS).
#  1. Turns off the old xmr-aggregator service (the whole app on port 8080). The
#     Pi doesn't need it; the site runs on Vercel. If it was on, anyone on the
#     home network could open it.
#  2. Locks the pusher's key file(s) to their owner only.
#  3. Firewall: blocks all incoming connections except SSH and mDNS (ufw). Outgoing
#     traffic (Tor, Bisq, BasicSwap, Haveno, pushes to the site) is unaffected.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo bash $0"; exit 1; }

echo "== 1. old xmr-aggregator service"
if systemctl list-unit-files xmr-aggregator.service >/dev/null 2>&1 && systemctl list-unit-files | grep -q '^xmr-aggregator.service'; then
  systemctl disable --now xmr-aggregator.service && echo "turned off and disabled"
else
  echo "not installed, nothing to do"
fi

echo "== 2. pusher key file"
# Whatever env files the pusher service actually loads, plus .env files in the
# repo folder of whoever ran sudo (the Pi user isn't always "pi").
home="$(getent passwd "${SUDO_USER:-pi}" | cut -d: -f6)"
files="$(systemctl show -p EnvironmentFiles --value basicswap-pusher 2>/dev/null | awk '{print $1}' || true)"
found=0
for f in $files "$home/chartxmr/.env.pusher" "$home/chartxmr/.env"; do
  if [ -n "$f" ] && [ -f "$f" ]; then chmod 600 "$f" && echo "$f is now owner-only"; found=1; fi
done
[ "$found" = 1 ] || echo "no env file found (the key may be set inside the service itself; see: systemctl cat basicswap-pusher)"

echo "== 3. firewall"
echo "Listening on non-local addresses right now:"
ss -Hltnu | awk '{print $5}' | grep -vE '^(127\.|\[::1\]|::1)' || true
if ! command -v ufw >/dev/null; then echo "installing ufw (can take a few minutes)..."; apt-get -y install ufw; fi
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow OpenSSH >/dev/null
# Keep raspberrypi.local working for other devices on the home network (mDNS).
ufw allow 5353/udp >/dev/null
ufw --force enable >/dev/null
ufw status verbose | sed -n '1,12p'
echo "Done. SSH and raspberrypi.local still work; every other incoming connection is blocked."
