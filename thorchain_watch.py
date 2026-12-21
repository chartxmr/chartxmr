# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""THORChain XMR pool watcher (Dec 18 2026).

Reads one public THORNode endpoint, GET {THORNODE_URL}/thorchain/pool/{asset},
and reports whether THORChain's XMR pool is live and deep enough to be
considered as a price source. Dec 19 2026:
a usable pool joins the price as a fifth source (see app.py ThorChain adapter).
Its XMR/BTC price is the pool ratio (RUNE per XMR) divided by the BTC pool
ratio (RUNE per BTC); USD uses the same BTC/USD rate as the other BTC sources.

THORNode pool fields used (all amounts are strings scaled by 1e8):
  status           "Available" once swaps are open
  balance_asset    XMR held by the pool
  balance_rune     RUNE held by the pool
  asset_tor_price  USD price of the asset from THORChain's own TOR index
Runs on the site's server, never on the Pi.
"""
from __future__ import annotations

from typing import Any

SCALE = 100_000_000


def _num(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float("inf"), float("-inf")) else None


def parse_pool(data: Any, min_xmr: float) -> dict[str, Any]:
    """Turn a THORNode pool response into a readiness record. Never raises."""
    if not isinstance(data, dict) or not data.get("asset"):
        return {"live": False, "usable": False, "why": "no XMR pool on THORChain yet"}
    status = str(data.get("status") or "")
    xmr = _num(data.get("balance_asset"))
    rune = _num(data.get("balance_rune"))
    tor = _num(data.get("asset_tor_price"))
    rec: dict[str, Any] = {
        "asset": data.get("asset"),
        "status": status or None,
        "xmr_depth": round(xmr / SCALE, 4) if xmr is not None else None,
        "rune_depth": round(rune / SCALE, 4) if rune is not None else None,
        "price_usd": round(tor / SCALE, 4) if tor and tor > 0 else None,
        "min_xmr": min_xmr,
        "live": status == "Available",
    }
    if status != "Available":
        rec.update(usable=False, why=f"pool status is {status or 'unknown'}, swaps not open")
    elif not rec["price_usd"]:
        rec.update(usable=False, why="pool has no USD price yet")
    elif (rec["xmr_depth"] or 0) < min_xmr:
        rec.update(usable=False, why=f"pool holds {rec['xmr_depth']} XMR, below the {min_xmr:g} XMR minimum")
    else:
        rec.update(usable=True, why="")
    return rec


def btc_per_xmr(xmr_pool: Any, btc_pool: Any) -> float | None:
    """XMR/BTC from the two pools' RUNE ratios. None when either pool is unusable."""
    if not isinstance(xmr_pool, dict) or not isinstance(btc_pool, dict):
        return None
    if str(btc_pool.get("status") or "") != "Available":
        return None
    xa, xr = _num(xmr_pool.get("balance_asset")), _num(xmr_pool.get("balance_rune"))
    ba, br = _num(btc_pool.get("balance_asset")), _num(btc_pool.get("balance_rune"))
    if not (xa and xr and ba and br) or min(xa, xr, ba, br) <= 0:
        return None
    v = (xr / xa) / (br / ba)
    return v if 0 < v < 1 else None


def trading_open(inbound: Any, chains: tuple[str, ...]) -> tuple[bool, str]:
    """(True, "") only when every chain is listed and not halted or paused.

    THORNode keeps a pool's status at "Available" while trading on its chain is
    halted, and its balances then stop following the market. So the price also
    needs GET /thorchain/inbound_addresses to show trading open on both chains
    it uses. Anything missing or unreadable counts as not open.
    """
    if not isinstance(inbound, list):
        return False, "trading status unavailable"
    by = {str(x.get("chain") or "").upper(): x for x in inbound if isinstance(x, dict)}
    for chain in chains:
        row = by.get(chain.upper())
        if row is None:
            return False, f"{chain} is not listed for trading"
        if row.get("halted") is not False or row.get("global_trading_paused") or row.get("chain_trading_paused"):
            return False, f"trading is halted on {chain}"
    return True, ""


async def _get_json(client: Any, url: str) -> tuple[int, Any]:
    # Liquify asks public users to send an x-client-id header (THORChain dev docs).
    r = await client.get(url, headers={"Accept": "application/json", "x-client-id": "chartxmr"})
    if r.status_code != 200:
        return r.status_code, None
    try:
        return 200, r.json()
    except ValueError:
        return 200, None


async def fetch_price(client: Any, base_urls: list[str], asset: str, min_xmr: float) -> dict[str, Any]:
    """Readiness record plus btc_per_xmr when the pool is usable. Never raises.

    Dec 19 2026: each node is first checked with the BTC.BTC pool (always exists). A node that
    answers that is working, so a 400 or 404 for the XMR pool then means "no XMR pool yet"
    (THORNode answers 400 for an asset/chain it does not list). The record names the node used.
    """
    tried: list[str] = []
    for base in [u for u in base_urls if u]:
        base = base.rstrip("/")
        host = base.split("//", 1)[-1].split("/", 1)[0]
        try:
            bcode, btc = await _get_json(client, base + "/thorchain/pool/BTC.BTC")
        except Exception as exc:
            tried.append(f"{host}: {type(exc).__name__}")
            continue
        if bcode != 200 or not isinstance(btc, dict):
            tried.append(f"{host}: HTTP {bcode}")
            continue
        try:
            code, data = await _get_json(client, base + "/thorchain/pool/" + asset)
        except Exception as exc:
            tried.append(f"{host}: {type(exc).__name__}")
            continue
        if code in (400, 404):
            rec = parse_pool(None, min_xmr)
        elif code != 200 or data is None:
            tried.append(f"{host}: XMR pool HTTP {code}")
            continue
        else:
            rec = parse_pool(data, min_xmr)
            if rec["usable"]:
                try:
                    _, inbound = await _get_json(client, base + "/thorchain/inbound_addresses")
                except Exception:
                    inbound = None
                is_open, why = trading_open(inbound, (asset.split(".", 1)[0], "BTC"))
                b = btc_per_xmr(data, btc)
                if not is_open:
                    rec.update(usable=False, why=why)
                elif b is None:
                    rec.update(usable=False, why="BTC pool unavailable, no XMR/BTC price")
                else:
                    rec["btc_per_xmr"] = round(b, 8)
        rec["node"] = host
        return rec
    return {"live": False, "usable": False, "why": "no THORNode answered (" + "; ".join(tried)[:300] + ")" if tried else "THORNODE_URL not set"}


async def fetch_pool(client: Any, base_url: str, asset: str, min_xmr: float) -> dict[str, Any]:
    if not base_url:
        return {"live": False, "usable": False, "why": "THORNODE_URL not set"}
    url = base_url.rstrip("/") + "/thorchain/pool/" + asset
    try:
        r = await client.get(url, headers={"Accept": "application/json"})
    except Exception as exc:
        return {"live": False, "usable": False, "why": f"THORNode unreachable: {type(exc).__name__}"}
    if r.status_code == 404:
        return parse_pool(None, min_xmr)
    if r.status_code != 200:
        return {"live": False, "usable": False, "why": f"THORNode HTTP {r.status_code}"}
    try:
        data = r.json()
    except ValueError:
        return {"live": False, "usable": False, "why": "THORNode sent invalid JSON"}
    return parse_pool(data, min_xmr)
