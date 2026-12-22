#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Read-only: how the own Bisq node's BTC/USD rate would change with offer filters.

Run on the node machine: sudo python3 bisq-rate-check.py [offers_statistics.json]
Prints totals only (no offer IDs). Changes nothing and sends nothing.
"""
import json
import statistics
import sys
from pathlib import Path

DIRS = ("/var/lib/bisq/data/bisq-statsnode/btc_mainnet/db", "/var/lib/bisq/bisq-statsnode/btc_mainnet/db", "/run/bisq-db")
SATS = 100_000_000
FAR, SMALL_BTC = 0.5, 0.005


def book(offers):
    out = {"BUY": [], "SELL": []}
    for o in offers:
        side = str(o.get("primaryMarketDirection") or "").upper()
        if str(o.get("currencyCode") or "").upper() != "USD" or side not in out:
            continue
        price, amount = float(o.get("primaryMarketPrice") or 0) / SATS, float(o.get("primaryMarketAmount") or 0) / SATS
        if price > 0:
            out[side].append((price, amount))
    return out["BUY"], out["SELL"]


def no_far(buys, sells):
    prices = [p for p, _ in buys + sells]
    if len(prices) < 3:
        return buys, sells
    mid = statistics.median(prices)
    b, s = ([x for x in side if abs(x[0] / mid - 1) <= FAR] for side in (buys, sells))
    return (b, s) if len(b) + len(s) >= 3 else (buys, sells)


def no_small(side):
    big = [x for x in side if x[1] >= SMALL_BTC]
    return big if len(big) >= 3 else side


def rate(buys, sells):
    if len(buys) < 3 or len(sells) < 3:
        return None
    return (statistics.median(p for p, _ in buys) + statistics.median(p for p, _ in sells)) / 2


def main():
    paths = [Path(sys.argv[1])] if len(sys.argv) > 1 else [Path(d) / sub / "offers_statistics.json" for d in DIRS for sub in ("", "json")]
    path = next((p for p in paths if p.is_file()), None)
    if path is None:
        sys.exit("offers_statistics.json not found (run with sudo)")
    buys, sells = book([o for o in json.loads(path.read_text(encoding="utf-8")) if isinstance(o, dict)])
    now = rate(buys, sells)
    print("Bisq BTC/USD offers (read only)")
    for name, side in (("Buy ", buys), ("Sell", sells)):
        if side:
            p = sorted(x for x, _ in side)
            print(f"{name} {len(p)} offers, {sum(a < SMALL_BTC for _, a in side)} tiny: low {p[0]:,.0f} mid {statistics.median(p):,.0f} high {p[-1]:,.0f}")
    fb, fs = no_far(buys, sells)
    rows = (("Now", now), ("No far offers", rate(fb, fs)), ("No tiny offers", rate(no_small(buys), no_small(sells))),
            ("Both filters", rate(no_small(fb), no_small(fs))))
    for name, r in rows:
        print(f"{name:15}" + (f"{r:,.0f}" + (f"  {100 * (r / now - 1):+.2f}%" if now else "") if r else "none (under 3 offers on a side)"))


if __name__ == "__main__":
    main()
