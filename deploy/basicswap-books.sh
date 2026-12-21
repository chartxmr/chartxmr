#!/usr/bin/env bash
# Read-only. Counts BasicSwap's active offers by coin pair and shows each XMR
# book's best buy and best sell, priced per 1 XMR in the other coin.
#   bash deploy/basicswap-books.sh
set -u
curl -fsS -m 30 http://127.0.0.1:12700/json/offers | python3 -c '
import json, sys, collections
try:
    offers = json.load(sys.stdin)
except Exception:
    print("BasicSwap API not answering yet. Wait a few minutes and run this again."); sys.exit()
if isinstance(offers, dict):
    offers = offers.get("offers") or []
offers = [o for o in offers if isinstance(o, dict) and not o.get("is_expired") and not o.get("is_revoked")]
def num(v):
    try: return float(v)
    except Exception: return None
pairs = collections.Counter((o.get("coin_from"), o.get("coin_to")) for o in offers)
print(f"{len(offers)} offers")
for (a, b), n in sorted(pairs.items(), key=lambda x: -x[1]):
    print(f"  {n:4d}  {a} -> {b}")
for coin in ("Bitcoin", "USDT0 (Stable)", "USDC (Arc)"):
    buys, sells = [], []
    for o in offers:
        a, b, r = o.get("coin_from"), o.get("coin_to"), num(o.get("rate"))
        amt = num(o.get("amount_from")) if a == "Monero" else num(o.get("amount_to"))
        if not r or r <= 0: continue
        if a == "Monero" and b == coin: sells.append((r, amt))
        elif a == coin and b == "Monero": buys.append((1 / r, amt))
    print(f"\nXMR <-> {coin}: {len(buys)} buy, {len(sells)} sell")
    for side, rows in (("buy ", sorted(buys, reverse=True)[:4]), ("sell", sorted(sells)[:4])):
        for p, amt in rows:
            size = "?" if amt is None else f"{amt:g}"
            print(f"  {side} {p:.8g} per XMR  ({size} XMR)")
'
