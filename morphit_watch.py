# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Morphit XMR order reader (Dec 19 2026).

Morphit (github.com/Agorise/morphit) is a federated, non-custodial P2P marketplace whose
order book lives on a public chain; every instance serves the same book at
GET {MORPHIT_URL}/v1/orderbook?asset=XMR&limit=100 -> {"items": [OrderRecord, ...], ...}.

Each order has side (buy/sell), fiat_currency, status and price_model:
  {"kind": "fixed", "price": N}     the maker's own price per XMR  -> usable
  {"kind": "spread", "percent": N}  "market +/- N%", where "market" comes from Kraken /
                                    CoinGecko on Morphit's side -> NOT used (exchange data).
Only live, fixed-price XMR orders priced in USD (XMR/USD) or BTC (XMR/BTC) count, and the
source is used only with at least MORPHIT_MIN_OFFERS of them. Price = median of those
prices. Off unless MORPHIT_ENABLED=1. Runs on the site's server, never on the Pi.
"""
from __future__ import annotations

import statistics
from typing import Any


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return x if x == x and x not in (float("inf"), float("-inf")) and x > 0 else None


def fixed_prices(items: Any) -> dict[str, list[float]]:
    """{"USD": [...], "BTC": [...]} of live fixed-price XMR orders. Never raises."""
    out: dict[str, list[float]] = {"USD": [], "BTC": []}
    if not isinstance(items, list):
        return out
    for o in items:
        if not isinstance(o, dict) or str(o.get("asset") or "").upper() != "XMR":
            continue
        if (o.get("status") or "live") != "live":
            continue
        pm = o.get("price_model")
        if not isinstance(pm, dict) or pm.get("kind") != "fixed":
            continue
        cur = str(o.get("fiat_currency") or "").upper()
        p = _num(pm.get("price"))
        if cur in out and p:
            out[cur].append(p)
    return out


def summarize(items: Any, min_offers: int) -> dict[str, Any]:
    by = fixed_prices(items)
    n_all = len(items) if isinstance(items, list) else 0
    rec: dict[str, Any] = {"xmr_orders_seen": n_all, "fixed_usd": len(by["USD"]), "fixed_btc": len(by["BTC"]), "min_offers": min_offers}
    usd = statistics.median(by["USD"]) if len(by["USD"]) >= min_offers else None
    btc = statistics.median(by["BTC"]) if len(by["BTC"]) >= min_offers else None
    if btc is not None and not (0 < btc < 1):
        btc = None
    rec.update(usd=usd, btc_per_xmr=btc, usable=bool(usd or btc))
    if not rec["usable"]:
        rec["why"] = f"fewer than {min_offers} fixed-price XMR offers in USD or BTC"
    return rec


async def fetch(client: Any, base_urls: list[str], min_offers: int) -> dict[str, Any]:
    last: dict[str, Any] = {"usable": False, "why": "MORPHIT_URL not set"}
    for base in [u for u in base_urls if u]:
        try:
            r = await client.get(base.rstrip("/") + "/v1/orderbook", params={"asset": "XMR", "limit": "100"}, headers={"Accept": "application/json"})
        except Exception as exc:
            last = {"usable": False, "why": f"Morphit unreachable: {type(exc).__name__}"}
            continue
        if r.status_code != 200:
            last = {"usable": False, "why": f"Morphit HTTP {r.status_code}"}
            continue
        try:
            data = r.json()
        except ValueError:
            last = {"usable": False, "why": "Morphit sent invalid JSON"}
            continue
        return summarize((data or {}).get("items") if isinstance(data, dict) else None, min_offers)
    return last
