#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Read Bisq's XMR offer book from the local Bisq node and push it to the site.

The Bisq stats node (bisq-statsnode.service, set up by setup-bisq-node.sh) joins
Bisq's network over Tor and, with --dumpStatistics=true, writes the
open offers and the trade history it receives to JSON files:

  <data dir>/offers_statistics.json   every open offer, rewritten whenever an
                                      offer is added or removed
  <data dir>/trade_statistics.json    every trade, newest first

This reader turns those files into the same record as
the other pushers send (same book rule, same BTC/USD rule, same upload) and posts
it to /api/ingest/bisq: at once when the price changes, otherwise about every 45
seconds. It never reads any other price source.

Safety:
  * DRY_RUN is ON unless DRY_RUN=0 is set: it only logs what it would send.
  * Nothing is sent when the offers file is older than OFFERS_MAX_AGE_MINUTES
    or the node has seen no new Bisq trade for BISQ_MAX_SILENCE_HOURS, so a
    stuck node can never push stale prices.

Environment (see /etc/chartxmr-bisq.env on the server):
  INGEST_URL, BASICSWAP_INGEST_KEY   same values the Pi pusher uses
  BISQ_DATA_DIR                      default /var/lib/bisq/bisq-statsnode/btc_mainnet/db
  DRY_RUN                            default on; set 0 to start sending
  OFFERS_MAX_AGE_MINUTES             default 30
  BISQ_MAX_SILENCE_HOURS             default 12
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import basicswap_pusher as bp  # noqa: E402  same book rule, liquidity summary and upload code as the Pi

import httpx  # noqa: E402

DATA_DIR = Path(os.environ.get("BISQ_DATA_DIR", "/var/lib/bisq/bisq-statsnode/btc_mainnet/db"))
DRY_RUN = bp._enabled("DRY_RUN")
INTERVAL_SECONDS = 30.0  # between tries while something is wrong
CHECK_SECONDS = 5.0  # how often to look whether the node has written a new offer file
OFFERS_MAX_AGE_MINUTES = float(os.environ.get("OFFERS_MAX_AGE_MINUTES", "30"))
MAX_SILENCE_HOURS = float(os.environ.get("BISQ_MAX_SILENCE_HOURS", "12"))
FEED = "bisq-node"  # tells the site this record comes from the site's own node, not markets.bisq.network
SATS = 100_000_000


def data_file(name: str) -> Path | None:
    for folder in (DATA_DIR, DATA_DIR / "json"):
        path = folder / f"{name}.json"
        if path.is_file():
            return path
    return None


def load_offers(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    return [o for o in data if isinstance(o, dict)] if isinstance(data, list) else []


def newest_trade_ms(path: Path) -> int | None:
    """tradeDate (ms) of the newest trade. The file is sorted newest first and can
    be very large, so only its first object is read."""
    with path.open(encoding="utf-8") as fh:
        head = fh.read(65536)
    start = head.find("{")
    if start < 0:
        return None
    try:
        first, _ = json.JSONDecoder().raw_decode(head[start:])
    except ValueError:
        return None
    value = bp.number(first.get("tradeDate")) if isinstance(first, dict) else None
    return int(value) if value else None


def market_book(offers: list[dict[str, Any]], code: str) -> dict[str, list[dict[str, float]]]:
    """Offers of one market in the markets.bisq.network shape: buys/sells with price
    and amount. 'primaryMarket' fields are Bisq's own view of the market:
      XMR: price = BTC per XMR, amount = XMR, direction = buying/selling XMR
      USD: price = USD per BTC, amount = BTC, direction = buying/selling BTC
    (both scaled by 10^8)."""
    book: dict[str, list[dict[str, float]]] = {"buys": [], "sells": []}
    for o in offers:
        if str(o.get("currencyCode") or "").upper() != code:
            continue
        price = bp.number(o.get("primaryMarketPrice"))
        amount = bp.number(o.get("primaryMarketAmount"))
        side = str(o.get("primaryMarketDirection") or "").upper()
        if not price or side not in ("BUY", "SELL"):
            continue
        book["buys" if side == "BUY" else "sells"].append(
            {"price": price / SATS, "amount": (amount / SATS) if amount else None})
    return book


# Offers more than 50% from the middle of the USD book are ignored when at least 3 remain,
# and offers under 0.005 BTC when at least 3 larger ones remain on that side (the size below
# which Eigenwallet makers are ignored too). Tiny offers carry larger markups.
MIN_USD_OFFER_BTC = 0.005
MIN_USD_OFFERS = 3


def btc_usd_mid(book: dict[str, list[dict[str, float]]]) -> float | None:
    """Midpoint of the median buy and median sell, at least 3 offers each side
    (Bisq's fiat book is often crossed, so its best buy and sell can't be used)."""
    buys, sells, _ = bp.without_far_offers([(x["price"], x["amount"]) for x in book["buys"]],
                                           [(x["price"], x["amount"]) for x in book["sells"]])

    def prices(side: list[tuple[float, float | None]]) -> list[float]:
        big = [p for p, a in side if (a or 0) >= MIN_USD_OFFER_BTC]
        return big if len(big) >= MIN_USD_OFFERS else [p for p, _ in side]

    bids, asks = prices(buys), prices(sells)
    if len(bids) < 3 or len(asks) < 3:
        return None
    mid = (statistics.median(bids) + statistics.median(asks)) / 2
    return mid if 1000 < mid < 10_000_000 else None


def iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def build_snapshot() -> tuple[dict[str, Any] | None, str]:
    """(snapshot, '') or (None, why nothing can be sent)."""
    offers_path, trades_path = data_file("offers_statistics"), data_file("trade_statistics")
    if not offers_path or not trades_path:
        return None, f"waiting for the Bisq node's first data in {DATA_DIR} (the first start can take 10-30 minutes)"
    age_min = (time.time() - offers_path.stat().st_mtime) / 60
    if age_min > OFFERS_MAX_AGE_MINUTES:
        return None, f"offer file not updated for {age_min:.0f} min (limit {OFFERS_MAX_AGE_MINUTES:g}); is bisq-statsnode running?"
    newest = newest_trade_ms(trades_path)
    if not newest:
        return None, "no trades in the node's trade file yet"
    silence_h = (time.time() - newest / 1000) / 3600
    if silence_h > MAX_SILENCE_HOURS:
        return None, f"node has seen no new Bisq trade since {iso(newest)} ({silence_h:.0f} h)"

    offers = load_offers(offers_path)
    xmr = market_book(offers, "XMR")
    bp.BISQ_SKIP["why"] = ""
    snapshot = bp.normalize_bisq({"xmr_btc": xmr})
    if snapshot is None:
        return None, f"XMR book skipped: {bp.BISQ_SKIP.get('why') or 'no usable offers'}"
    snapshot["details"].update({
        "endpoint": "own Bisq node",
        "feed": FEED,
        "node_newest_trade": iso(newest),
        "offers_file_age_s": int(age_min * 60),
    })
    usd = btc_usd_mid(market_book(offers, "USD"))
    if usd:
        snapshot["btc_usd_mid"] = usd
    return snapshot, ""


def check_labels() -> None:
    """One-off sanity check printed at start: with correct buy/sell labels the best
    buy sits at or below the best sell."""
    path = data_file("offers_statistics")
    if not path:
        return
    for code in ("XMR", "USD"):
        book = market_book(load_offers(path), code)
        buys = [p for p, _ in bp.without_small_offers([(x["price"], x["amount"]) for x in book["buys"]])] if code == "XMR" else [x["price"] for x in book["buys"]]
        sells = [p for p, _ in bp.without_small_offers([(x["price"], x["amount"]) for x in book["sells"]])] if code == "XMR" else [x["price"] for x in book["sells"]]
        if buys and sells:
            bid, ask = max(buys), min(sells)
            bp.log(f"label check {code}: {len(book['buys'])} buy / {len(book['sells'])} sell offers, "
                   f"best buy {bid:.8g}, best sell {ask:.8g} ({(bid / ask - 1) * 100:+.2f}%)")


def main() -> int:
    if not DRY_RUN and (not bp.INGEST_URL or not bp.INGEST_KEY):
        bp.log("configuration error: INGEST_URL and BASICSWAP_INGEST_KEY must be set (or keep DRY_RUN on)")
        return 2
    endpoint = bp.ingest_endpoint(bp.INGEST_URL or "https://example.invalid", bp.BISQ_INGEST_PATH)
    bp.log(f"Bisq node reader: data={DATA_DIR} -> {endpoint if not DRY_RUN else 'DRY RUN (nothing is sent)'}")
    try:
        check_labels()
    except PermissionError:
        raise
    except Exception as exc:
        # An unclean shutdown can leave offers_statistics.json damaged. This check is only a
        # printout, so a bad file is logged here and the loop below keeps retrying.
        bp.log(f"label check skipped: {type(exc).__name__}: {exc}")
    last_why = ""
    gate = bp.SendGate()
    seen: Any = None
    with httpx.Client(timeout=httpx.Timeout(bp.REQUEST_TIMEOUT), headers={"User-Agent": bp.USER_AGENT}) as client:
        while True:
            started = time.monotonic()
            wait = INTERVAL_SECONDS
            try:
                path = data_file("offers_statistics")
                stamp = path.stat().st_mtime_ns if path else None
                # The same file and no repeat due: nothing to read, so the check costs next to nothing.
                if stamp is not None and stamp == seen and not gate.due(gate.last, time.monotonic()):
                    time.sleep(CHECK_SECONDS)
                    continue
                snapshot, why = build_snapshot()
                if snapshot is None:
                    if why != last_why:
                        bp.log(f"Bisq not sent: {why}")
                    last_why = why
                else:
                    last_why = ""
                    d = snapshot["details"]
                    detail = (f"XMR/BTC mid={snapshot['btc_per_xmr']:.8f} bid={snapshot['bid_btc_per_xmr']:.8f} "
                              f"ask={snapshot['ask_btc_per_xmr']:.8f} offers={d['bid_offer_count']}/{d['ask_offer_count']}"
                              + (f" btc_usd={snapshot['btc_usd_mid']:.2f}" if snapshot.get("btc_usd_mid") else "")
                              + f" newest_trade={d['node_newest_trade']}")
                    value = bp.price_of(snapshot)
                    if not gate.due(value, time.monotonic()):
                        # A change that came too soon after the last one is looked at again on the next check.
                        seen, wait = (stamp if value == gate.last else None), CHECK_SECONDS
                    elif DRY_RUN:
                        bp.log(f"DRY RUN, would push Bisq {detail}")
                    elif bp.post_snapshot(client, endpoint, snapshot, "Bisq (own node)", detail):
                        gate.sent(value, time.monotonic())
                        seen, wait = stamp, CHECK_SECONDS
            except PermissionError as exc:
                # After a reboot Bisq can rewrite its db files owner-only
                # after this reader has started. Exit so systemd (Restart=always)
                # starts the reader again, which re-runs the root chmod step first.
                bp.log(f"Bisq reader error: PermissionError: {exc}; restarting to re-apply read access")
                return 1
            except Exception as exc:
                # A damaged or half-written file is retried every 30 s; the same error is logged once.
                why = f"Bisq reader error: {type(exc).__name__}: {exc}"
                if why != last_why:
                    bp.log(why + " (will keep retrying)")
                last_why = why
            time.sleep(max(1.0, wait - (time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
