#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Push zero-auth XMR venue prices from the Raspberry Pi to a remote dashboard.

Venues polled every cycle (each isolated so one slow venue cannot skip another):
  BasicSwap     local node offers -> /api/ingest/basicswap
  Eigenwallet   public maker registry -> /api/ingest/eigenwallet
  Haveno        local RetoSwap client (full book) -> /api/ingest/haveno
  Bisq          public offers/depth -> /api/ingest/bisq

Required environment:
  INGEST_URL              Cloud endpoint, or base URL where /api/ingest/basicswap lives
  BASICSWAP_INGEST_KEY    Shared secret configured on the cloud backend

Optional environment:
  BASICSWAP_URL           Local BasicSwap offers endpoint (default http://127.0.0.1:12700/json/offers)
  BASICSWAP_ENABLED       Set to 0/false to skip BasicSwap, e.g. on a machine that only runs RetoSwap (default true)
  EIGENWALLET_URL         Eigenwallet maker registry (default https://api.eigenwallet.org/api/list)
  EIGENWALLET_ENABLED     Set to 0/false to skip the Eigenwallet poll (default true)
  EIGENWALLET_DIRECT      Set to 0/false to read only the public list, not the makers themselves (default true; needs Tor)
  HAVENO_ENABLED          Set to 0/false to skip Haveno (default true)
  HAVENO_GRPC / HAVENO_API_PASSWORD  Local RetoSwap client (set by deploy/haveno/setup-haveno.sh)
  BISQ_URL                Bisq public offers (default https://markets.bisq.network/api/offers?market=xmr_btc)
  BISQ_ENABLED            Off by default: Bisq comes from the own Bisq node only (server ignores other Bisq pushes)
  POLL_INTERVAL_SECONDS   Seconds between polls (default 60)

Requires Python 3 and httpx, plus Tor and python3-cryptography to ask Eigenwallet's makers directly. The cloud converts each normalized BTC/XMR price to
USD with a BTC/USD rate from decentralized offers (Haveno's implied rate and the
site's own Bisq node, each a 10-minute median, never older than 30 minutes) and
stores the snapshot in Supabase. Single offers and maker IDs are never sent.
"""
from __future__ import annotations

import math
import os
import re
import socket
import statistics
import time
from datetime import datetime, timezone
from typing import Any

import httpx

DEFAULT_BASICSWAP_URL = "http://127.0.0.1:12700/json/offers"
DEFAULT_EIGENWALLET_URL = "https://api.eigenwallet.org/api/list"
DEFAULT_BISQ_URL = "https://markets.bisq.network/api/offers?market=xmr_btc"
BASICSWAP_INGEST_PATH = "/api/ingest/basicswap"
EIGENWALLET_INGEST_PATH = "/api/ingest/eigenwallet"
HAVENO_INGEST_PATH = "/api/ingest/haveno"
BISQ_INGEST_PATH = "/api/ingest/bisq"
# Every path this pusher knows how to append to a bare base URL, so an
# INGEST_URL that already ends in an ingest endpoint is trimmed exactly once.
INGEST_PATHS = (
    BASICSWAP_INGEST_PATH,
    EIGENWALLET_INGEST_PATH,
    HAVENO_INGEST_PATH,
    BISQ_INGEST_PATH,
    "/api/basicswap/ingest",
    "/api/eigenwallet/ingest",
    "/api/haveno/ingest",
    "/api/bisq/ingest",
)
REQUEST_TIMEOUT = 10.0
# After a restart or under heavy disk load BasicSwap can take longer than a minute to answer. The wait stays well inside the 10-minute cutoff for the
# other sources.
LOCAL_BASICSWAP_TIMEOUT = 90.0
BASICSWAP_EVERY_SECONDS = max(30.0, float(os.environ.get("BASICSWAP_EVERY_SECONDS", "60")))


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _enabled(name: str) -> bool:
    return _env(name, "true").lower() not in {"0", "false", "no", "off"}


INGEST_URL = _env("INGEST_URL") or _env("XMR_INGEST_URL")
INGEST_KEY = _env("BASICSWAP_INGEST_KEY") or _env("XMR_INGEST_KEY")
HAVENO_INGEST_KEY = _env("HAVENO_INGEST_KEY")  # optional; used only for the Haveno address
BASICSWAP_URL = _env("BASICSWAP_URL", DEFAULT_BASICSWAP_URL) or DEFAULT_BASICSWAP_URL
BASICSWAP_ENABLED = _enabled("BASICSWAP_ENABLED")
EIGENWALLET_URL = _env("EIGENWALLET_URL", DEFAULT_EIGENWALLET_URL) or DEFAULT_EIGENWALLET_URL
EIGENWALLET_ENABLED = _enabled("EIGENWALLET_ENABLED")
# Makers found and asked directly, as Eigenwallet's own app does (eigenwallet_makers.py). The public list stays as the fallback.
EIGENWALLET_DIRECT = _enabled("EIGENWALLET_DIRECT")
EIGENWALLET_READER: Any = None
HAVENO_ENABLED = _enabled("HAVENO_ENABLED")
# Local RetoSwap daemon (deploy/haveno/setup-haveno.sh). When set, the full Haveno offer book is read from it.
HAVENO_GRPC = _env("HAVENO_GRPC", "")
HAVENO_API_PASSWORD = _env("HAVENO_API_PASSWORD", "")
BISQ_URL = _env("BISQ_URL", DEFAULT_BISQ_URL) or DEFAULT_BISQ_URL
# Every request identifies itself, so a venue operator who sees this traffic can tell what it is. Set SITE_URL when the domain changes.
SITE_URL = (_env("SITE_URL", "https://www.chartxmr.com") or "https://www.chartxmr.com").rstrip("/")
USER_AGENT = f"XMRReferenceChart/1.0 (+{SITE_URL}/terms; read-only public price reference)"
# Optional: send the public price requests (Bisq, Eigenwallet) through a proxy such as local Tor (socks5://127.0.0.1:9050) so those operators never see
# this machine's IP address. Uploads to the site and local BasicSwap/Haveno stay direct. No fallback to a direct connection: if the proxy is down, those
# two sources are skipped.
PUBLIC_FETCH_PROXY = os.environ.get("PUBLIC_FETCH_PROXY", "").strip()
# Haveno's dollar price = median of the midpoints of its dollar markets: bank/cash USD plus the dollar stablecoins. The bank/cash USD book alone is thin
# and can sit several percent from the market.
HAVENO_DOLLAR_CODES = tuple(c.strip() for c in os.environ.get(
    "HAVENO_DOLLAR_CODES", "USDT-ERC20,USDT-TRC20,USDC-ERC20,DAI-ERC20").split(",") if c.strip())
# Other fiat currencies read from Haveno's book. A currency is sent only when its book has >=2 offers per side (after the usual filters) and its best
# buy and best sell are within FIAT_MAX_SPREAD of the midpoint. The site offers USD and BTC only.
FIAT_CODES = tuple(c.strip().upper() for c in os.environ.get(
    "FIAT_CODES", "EUR,GBP,CAD,AUD,CHF,JPY").split(",") if c.strip())
FIAT_MAX_SPREAD = 0.05
PUBLIC_CLIENT: "httpx.Client | None" = None


class _BlockedClient:
    def get(self, *args, **kwargs):
        raise RuntimeError("public proxy unavailable; not connecting directly")
# Bisq comes only from the site's own Bisq node (deploy/bisq-node). The public markets.bisq.network poll is off and the server ignores Bisq pushes that
# are not from the node.
BISQ_ENABLED = _env("BISQ_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
try:
    POLL_INTERVAL_SECONDS = max(5.0, float(_env("POLL_INTERVAL_SECONDS", "60")))
except ValueError:
    POLL_INTERVAL_SECONDS = 60.0


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"{stamp} {message}", flush=True)


def number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def coin_text(value: Any) -> str:
    return str(value or "").strip().lower()


def is_xmr(value: Any) -> bool:
    text = coin_text(value)
    return text in {"xmr", "monero"}


def is_btc(value: Any) -> bool:
    # Exact names only: a substring match would also accept "Bitcoin Cash" and
    # mix XMR/BCH offers into the XMR/BTC price.
    return coin_text(value) in {"btc", "xbt", "bitcoin"}


def offers_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Accept BasicSwap's JSON list and tolerate common wrapper shapes."""
    if isinstance(payload, list):
        return [offer for offer in payload if isinstance(offer, dict)]
    if isinstance(payload, dict):
        for key in ("offers", "data", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return [offer for offer in value if isinstance(offer, dict)]
            if isinstance(value, dict):
                return [offer for offer in value.values() if isinstance(offer, dict)]
        if "coin_from" in payload or "coin_to" in payload:
            return [payload]
    return []


def offer_price(offer: dict[str, Any]) -> tuple[float | None, str | None]:
    """Return (BTC per XMR, side) for one BasicSwap offer.

    BasicSwap's rate is quoted as coin_to per one coin_from. Offers where the
    maker sends XMR are asks; offers where the maker sends BTC are bids.
    """
    from_coin = offer.get("coin_from") or offer.get("coinFrom") or offer.get("from_coin")
    to_coin = offer.get("coin_to") or offer.get("coinTo") or offer.get("to_coin")

    rate = number(
        offer.get("rate")
        or offer.get("price")
        or offer.get("offer_price")
        or offer.get("price_btc")
    )
    if rate is not None:
        if is_xmr(from_coin) and is_btc(to_coin):
            return rate, "sell"
        if is_btc(from_coin) and is_xmr(to_coin):
            return 1.0 / rate, "buy"
        pair_text = " ".join(
            str(offer.get(key, ""))
            for key in ("coin", "currency", "ticker", "pair", "offer_type", "type")
        ).upper()
        if "XMR" in pair_text and "BTC" in pair_text:
            return (rate, "sell") if pair_text.find("XMR") < pair_text.find("BTC") else (1.0 / rate, "buy")

    amount_from = number(offer.get("amount_from") or offer.get("amt_from") or offer.get("amountFrom"))
    amount_to = number(offer.get("amount_to") or offer.get("amt_to") or offer.get("amountTo"))
    if amount_from is not None and amount_to is not None:
        if is_xmr(from_coin) and is_btc(to_coin):
            return amount_to / amount_from, "sell"
        if is_btc(from_coin) and is_xmr(to_coin):
            return amount_from / amount_to, "buy"
    return None, None


def book_liquidity(levels: list[tuple[str, float, float]], mid: float | None, basis: str) -> dict[str, Any] | None:
    """Summarize XMR on each side of a venue's book.

    levels: (side, btc_per_xmr, xmr_amount) with side "buy" (bid) or "sell" (ask).
    Returns total XMR per side, XMR priced within 5% of ``mid``, offer counts and
    the largest single offer. Offers without a usable amount are skipped.
    """
    out = {"ask_xmr": 0.0, "bid_xmr": 0.0, "ask_xmr_5pct": 0.0, "bid_xmr_5pct": 0.0,
           "ask_offers": 0, "bid_offers": 0, "largest_xmr": 0.0, "largest_ask_xmr": 0.0}
    for side, price, amount in levels:
        if not price or not amount or amount <= 0 or price <= 0:
            continue
        key = "ask" if side == "sell" else "bid" if side == "buy" else None
        if key is None:
            continue
        out[key + "_xmr"] += amount
        out[key + "_offers"] += 1
        out["largest_xmr"] = max(out["largest_xmr"], amount)
        if key == "ask":  # largest single sell offer (the most XMR one buyer can take in one trade)
            out["largest_ask_xmr"] = max(out["largest_ask_xmr"], amount)
        if mid and abs(price / mid - 1) <= 0.05:
            out[key + "_xmr_5pct"] += amount
    if not (out["ask_offers"] or out["bid_offers"]):
        return None
    out = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in out.items()}
    if mid and mid > 0:
        out.update(depth_buckets(levels, mid))
    out["basis"] = basis
    return out


# XMR in each BUCKET_STEP_PCT slice of distance from this book's middle, out to BUCKET_COUNT slices, per side. Index 0 holds offers 0-0.25% from the
# middle, index 1 0.25-0.5%, and so on; offers further out are not counted here. bid_over_buckets and ask_over_buckets hold buys above the middle and
# sells below it, so an overlapping offer keeps its real place. Also each side's best price as an offset from the middle (offers >=
# MIN_OFFER_XMR when at least two exist on that side, else all). Totals only; the one highest buy and lowest sell are sent by top_offers(). No price math.
BUCKET_STEP_PCT = 0.25
BUCKET_COUNT = 48


def depth_buckets(levels: list[tuple[str, float, float]], mid: float) -> dict[str, Any]:
    bid = [0.0] * BUCKET_COUNT
    ask = [0.0] * BUCKET_COUNT
    bid_over = [0.0] * BUCKET_COUNT
    ask_over = [0.0] * BUCKET_COUNT
    best: dict[str, list[float]] = {"buy": [], "sell": []}
    big: dict[str, list[float]] = {"buy": [], "sell": []}
    for side, price, amount in levels:
        if side not in ("buy", "sell") or not price or price <= 0 or not amount or amount <= 0:
            continue
        off = price / mid - 1
        i = int(abs(off) * 100 / BUCKET_STEP_PCT)
        if i < BUCKET_COUNT:
            if side == "buy":
                (bid_over if off > 0 else bid)[i] += amount
            else:
                (ask_over if off < 0 else ask)[i] += amount
        best[side].append(off)
        if amount >= MIN_OFFER_XMR:
            big[side].append(off)
    out: dict[str, Any] = {"bucket_step_pct": BUCKET_STEP_PCT,
                           "bid_buckets": [round(v, 4) for v in bid],
                           "ask_buckets": [round(v, 4) for v in ask]}
    for key, row in (("bid_over_buckets", bid_over), ("ask_over_buckets", ask_over)):
        if any(row):
            out[key] = [round(v, 4) for v in row]
    for side, key, pick in (("buy", "best_bid_off", max), ("sell", "best_ask_off", min)):
        pool = big[side] if len(big[side]) >= 2 else best[side]
        if pool:
            out[key] = round(pick(pool), 6)
    return out


# The highest buy and the lowest sell offer of a source, sent on their own next to the totals: only price and XMR amount, nothing about who posted it.
# BTC and US dollar offers only (stablecoins and other currencies are left out), TOP_MIN_XMR or more, and within TOP_NEAR of the source's own price.
TOP_MIN_XMR = 1.0
TOP_NEAR = 0.05


def top_offers(markets: dict[str, tuple[list[tuple[str, float, float | None]], float | None]]) -> dict[str, dict[str, list[float]]]:
    """{"BTC": {"buy": [price, XMR], "sell": [price, XMR]}, ...} from {currency: (levels, the source's own price in it)}. Display only, no price math."""
    out: dict[str, dict[str, list[float]]] = {}
    for code, (levels, own) in markets.items():
        if not own or own <= 0:
            continue
        for side in ("buy", "sell"):
            good = [(p, a) for s, p, a in levels if s == side and p and a and a >= TOP_MIN_XMR and abs(p / own - 1) <= TOP_NEAR]
            if good:  # at the same price, the larger one
                p, a = max(good) if side == "buy" else min(good, key=lambda o: (o[0], -o[1]))
                out.setdefault(code, {})[side] = [round(p, 8), round(a, 4)]
    return out


def with_top(liq: dict[str, Any] | None, markets: dict[str, tuple[list[tuple[str, float, float | None]], float | None]]) -> dict[str, Any] | None:
    top = top_offers(markets) if liq else None
    return {**liq, "top": top} if liq and top else liq


def merge_depth(combined: dict[str, Any], liq: dict[str, Any]) -> None:
    """Add one book's buckets into a combined summary (same middle-relative slices)."""
    for k in ("bid_buckets", "ask_buckets", "bid_over_buckets", "ask_over_buckets"):
        v = liq.get(k)
        if isinstance(v, list) and len(v) == BUCKET_COUNT:
            cur = combined.get(k) or [0.0] * BUCKET_COUNT
            combined[k] = [round(a + b, 4) for a, b in zip(cur, v)]
            combined["bucket_step_pct"] = BUCKET_STEP_PCT
    for k, pick in (("best_bid_off", max), ("best_ask_off", min)):
        if isinstance(liq.get(k), (int, float)):
            combined[k] = pick(combined[k], liq[k]) if isinstance(combined.get(k), (int, float)) else liq[k]


# Book rule shared by BasicSwap and Bisq: offers smaller than MIN_OFFER_XMR are ignored when at least two larger offers remain on that side, so a tiny
# leftover offer nobody will take can't set or cross the price. Then the midpoint of the best buy and best sell is used, accepting a best buy up to
# MAX_BOOK_CROSS above the best sell (offers on these books never match automatically). A one-sided book, or a larger overlap, is skipped.
MIN_OFFER_XMR = float(os.environ.get("MIN_OFFER_XMR", "0.5"))
# With only one offer of MIN_OFFER_XMR or more on a side, a throwaway offer could still set the price. An offer under TINY_OFFER_XMR never counts while
# a larger one is on its side.
TINY_OFFER_XMR = 0.1
MAX_BOOK_CROSS = 0.05
# A book whose best buy and best sell are more than MAX_BOOK_WIDTH apart (relative to their midpoint) gives no meaningful middle, so it is left out. One
# limit for every book that sets a source price (BasicSwap, Bisq, each Haveno dollar market and Haveno XMR/BTC). A 10%-wide book's middle can be off by
# at most 5%, the same as the site's 5% outlier check. Other-currency rates keep their stricter FIAT_MAX_SPREAD.
MAX_BOOK_WIDTH = 0.10


def too_wide(bid: float, ask: float) -> bool:
    mid = (bid + ask) / 2
    return not mid > 0 or (ask - bid) / mid > MAX_BOOK_WIDTH


def without_small_offers(offers: list[tuple[float, float | None]]) -> list[tuple[float, float | None]]:
    big = [(p, a) for p, a in offers if a is not None and a >= MIN_OFFER_XMR]
    if len(big) >= 2:
        return big
    return [(p, a) for p, a in offers if a is not None and a >= TINY_OFFER_XMR] or offers


# A single absurd offer (say, a buy at 1.0 BTC per XMR) can cross a whole book and block it. Offers more than FAR_OFFER_LIMIT away from the median of
# all offers on the book are ignored, when at least 3 offers remain.
FAR_OFFER_LIMIT = 0.5


def without_far_offers(buys, sells):
    prices = sorted(p for p, _ in buys + sells)
    if len(prices) < 3:
        return buys, sells, 0
    n = len(prices)
    med = prices[n // 2] if n % 2 else (prices[n // 2 - 1] + prices[n // 2]) / 2
    near = lambda p: abs(p / med - 1) <= FAR_OFFER_LIMIT
    kb, ks = [o for o in buys if near(o[0])], [o for o in sells if near(o[0])]
    if len(kb) + len(ks) < 3:
        return buys, sells, 0
    return kb, ks, (len(buys) + len(sells)) - (len(kb) + len(ks))


def book_rule(buys: list[tuple[float, float | None]], sells: list[tuple[float, float | None]]) -> tuple[float | None, float | None, float | None, str]:
    """(mid, best_bid, best_ask, why_skipped) from (price, xmr_amount) offers."""
    buys, sells, far = without_far_offers(buys, sells)
    kb, ks = without_small_offers(buys), without_small_offers(sells)
    ignored = (len(buys) - len(kb)) + (len(sells) - len(ks))
    note = f"; {ignored} small offers ignored" if ignored else ""
    if far:
        note += f"; {far} offers >{FAR_OFFER_LIMIT:.0%} from the book median ignored"
    if not kb or not ks:
        return None, None, None, f"one-sided book: {len(kb)} buy, {len(ks)} sell offers{note}"
    bid, ask = max(p for p, _ in kb), min(p for p, _ in ks)
    if bid > ask * (1 + MAX_BOOK_CROSS):
        return None, bid, ask, (f"crossed book: best buy {bid:.8f} is {(bid / ask - 1) * 100:.2f}% above "
                                f"best sell {ask:.8f} ({len(kb)} buy, {len(ks)} sell{note})")
    mid = (bid + ask) / 2
    if too_wide(bid, ask):
        return None, bid, ask, (f"wide book: best buy {bid:.8f} and best sell {ask:.8f} are "
                                f"{(ask - bid) / mid * 100:.2f}% apart ({len(kb)} buy, {len(ks)} sell{note})")
    return mid, bid, ask, ""


# When BasicSwap's book is too wide or has no buy offers left after the filters, its price falls back to the average of its two lowest sell offers
# (after the same far and small-offer filters), the rule Eigenwallet always uses. A crossed book is still left out.
SELL_ONLY_BASIS = "sell_only"


def sell_only_price(buys, sells) -> tuple[float, float] | None:
    """(average of the two lowest sell offers, lowest sell offer), or None."""
    _, far_sells, _ = without_far_offers(buys, sells)
    prices = sorted(p for p, _ in without_small_offers(far_sells) if p > 0)
    return ((prices[0] + prices[1]) / 2, prices[0]) if len(prices) >= 2 else None


# BasicSwap's stablecoin books (BasicSwap 0.19.4+: XMR/USDT0 on Stable, XMR/USDC on Arc) count like Haveno's dollar markets. Each stablecoin counts as
# $1. A book counts only with at least 2 buy and 2 sell offers left after the far and small-offer filters, not over MAX_BOOK_CROSS and no more than MAX_BOOK_WIDTH
# wide; its price is the midpoint. The server combines these with the XMR/BTC reading (converted to USD) by the Haveno rule: drop any book more than 15%
# from their median, then the median.
BASICSWAP_DOLLAR_COINS = {"USDT0 (Stable)": "USDT0_STABLE", "USDC (Arc)": "USDC_ARC"}
DOLLAR_BOOK_MIN_PER_SIDE = 2


def dollar_book_offers(offers: list[dict[str, Any]], coin: str) -> tuple[list, list]:
    """(buys, sells) as (USD per XMR, XMR amount) for one stablecoin book."""
    buys, sells = [], []
    for offer in offers:
        if offer.get("is_expired") is True or offer.get("is_revoked") is True:
            continue
        a, b = offer.get("coin_from"), offer.get("coin_to")
        rate = number(offer.get("rate"))
        if not rate or rate <= 0:
            continue
        if is_xmr(a) and b == coin:
            sells.append((rate, number(offer.get("amount_from"))))
        elif a == coin and is_xmr(b):
            buys.append((1.0 / rate, number(offer.get("amount_to"))))
    return buys, sells


def dollar_book(buys, sells) -> dict[str, Any] | None:
    """Midpoint of one stablecoin book, or None when it doesn't qualify."""
    buys, sells, _ = without_far_offers(buys, sells)
    kb, ks = without_small_offers(buys), without_small_offers(sells)
    if len(kb) < DOLLAR_BOOK_MIN_PER_SIDE or len(ks) < DOLLAR_BOOK_MIN_PER_SIDE:
        return None
    mid, bid, ask, why = book_rule(buys, sells)
    if mid is None or not (10 < mid < 100000):
        return None
    levels = [("buy", p, a or 0) for p, a in buys] + [("sell", p, a or 0) for p, a in sells]
    return {"mid": mid, "bid": bid, "ask": ask, "bid_count": len(kb), "ask_count": len(ks),
            "liquidity": book_liquidity(levels, mid, "offer amounts (local node)")}


def dollar_books(offers: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Qualifying BasicSwap stablecoin books, keyed by BasicSwap's coin name."""
    out = {}
    for name in BASICSWAP_DOLLAR_COINS:
        book = dollar_book(*dollar_book_offers(offers, name))
        if book:
            out[name] = book
    return out


def merge_liquidity(parts: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    combined: dict[str, Any] = {}
    depth: dict[str, Any] = {}
    for liq in parts:
        for k, v in (liq or {}).items():
            if k in ("best_bid_off", "best_ask_off", "bucket_step_pct"):
                continue
            if isinstance(v, (int, float)):
                combined[k] = max(combined.get(k, 0), v) if k in ("largest_xmr", "largest_ask_xmr") else combined.get(k, 0) + v
        merge_depth(depth, liq or {})
    combined.update(depth)
    if not combined:
        return None
    combined = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in combined.items()}
    combined["basis"] = "offer amounts (local node)"
    return combined


def with_dollar_books(snapshot: dict[str, Any] | None, books: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Attach qualifying stablecoin books to BasicSwap's snapshot.

    The XMR/BTC fields are left exactly as they are. With no XMR/BTC reading,
    the snapshot becomes XMR/USD from the stablecoin books alone (no BTC price).
    """
    if not books:
        return snapshot
    slim = {n: {k: round(b[k], 6) if isinstance(b[k], float) else b[k]
                for k in ("mid", "bid", "ask", "bid_count", "ask_count")} for n, b in books.items()}
    if snapshot is None:
        mids = [b["mid"] for b in books.values()]
        center = statistics.median(mids)
        kept = [m for m in mids if abs(m / center - 1) <= 0.15]
        if not kept:
            return None
        count = sum(b["bid_count"] + b["ask_count"] for b in books.values())
        return {"source": "BasicSwap", "pair": "XMR/USD", "usd_price": statistics.median(kept),
                "dollar_books": slim, "matched_offers": count, "parsed_price_count": count,
                "liquidity": merge_liquidity([b["liquidity"] for b in books.values()])}
    out = dict(snapshot)
    out["dollar_books"] = slim
    out["liquidity"] = merge_liquidity([snapshot.get("liquidity")] + [b["liquidity"] for b in books.values()])
    top = (snapshot.get("liquidity") or {}).get("top")  # the XMR/BTC book's; stablecoin offers are not shown there
    if top and out["liquidity"]:
        out["liquidity"]["top"] = top
    return out


def normalize(payload: Any) -> tuple[dict[str, Any] | None, int, int]:
    offers = offers_from_payload(payload)
    rates: list[float] = []
    sides: list[str] = []
    xmr_amounts: list[float | None] = []
    matched = 0

    for offer in offers:
        if offer.get("is_expired") is True or offer.get("is_revoked") is True:
            continue
        from_coin = offer.get("coin_from") or offer.get("coinFrom") or offer.get("from_coin")
        to_coin = offer.get("coin_to") or offer.get("coinTo") or offer.get("to_coin")
        if not ((is_xmr(from_coin) and is_btc(to_coin)) or (is_btc(from_coin) and is_xmr(to_coin))):
            continue
        matched += 1
        rate, side = offer_price(offer)
        if rate is None or not (0 < rate < 100):
            continue
        rates.append(rate)
        sides.append(side or "unknown")
        # XMR size of the offer: what the maker sends if selling XMR, what they
        # want to receive if buying XMR.
        amt_from = number(offer.get("amount_from") or offer.get("amt_from") or offer.get("amountFrom"))
        amt_to = number(offer.get("amount_to") or offer.get("amt_to") or offer.get("amountTo"))
        xmr_amounts.append(amt_from if is_xmr(from_coin) else amt_to)

    if not rates:
        return None, matched, 0

    buys = [(r, a) for r, sd, a in zip(rates, sides, xmr_amounts) if sd == "buy"]
    sells = [(r, a) for r, sd, a in zip(rates, sides, xmr_amounts) if sd == "sell"]
    mid, bid, ask, why = book_rule(buys, sells)
    basis = "orderbook_midpoint"
    if mid is None and (why.startswith("wide book") or why.startswith("one-sided book")):
        fallback = sell_only_price(buys, sells)
        if fallback is not None:
            (mid, ask), bid, basis = fallback, None, SELL_ONLY_BASIS
            BASICSWAP_SKIP["why"] = f"{why}; using the two lowest sell offers"
    if mid is None:
        BASICSWAP_SKIP["why"] = why
        return None, matched, len(rates)
    if not (0 < mid < 100):
        return None, matched, len(rates)
    far_buys, far_sells, _ = without_far_offers(buys, sells)
    liq_levels = [("buy", r, a or 0) for r, a in far_buys] + [("sell", r, a or 0) for r, a in far_sells]

    return (
        {
            "source": "BasicSwap",
            "pair": "XMR/BTC",
            "btc_per_xmr": mid,
            "bid_btc_per_xmr": bid,
            "ask_btc_per_xmr": ask,
            "price_basis": basis,
            "matched_offers": matched,
            "parsed_price_count": len(rates),
            "liquidity": with_top(book_liquidity(liq_levels, mid, "offer amounts (local node)"), {"BTC": (liq_levels, mid)}),
        },
        matched,
        len(rates),
    )


def makers_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Accept the Eigenwallet registry's JSON list and tolerate wrapper shapes."""
    if isinstance(payload, list):
        return [maker for maker in payload if isinstance(maker, dict)]
    if isinstance(payload, dict):
        for key in ("makers", "items", "providers", "peers", "data", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return [maker for maker in value if isinstance(maker, dict)]
            if isinstance(value, dict):
                found = makers_from_payload(value)
                if found:
                    return found
    return []


def is_mainnet_maker(maker: dict[str, Any]) -> bool:
    if maker.get("testnet") is True:
        return False
    return coin_text(maker.get("network")) not in {"testnet", "stagenet"}


# A maker counts only if Eigenwallet's own app can trade with it. A maximum swap of 0 means no XMR available to sell (the app shows it as out of
# liquidity). A version below 5.0.0 is one the app treats as incompatible (src-gui VERSION_FLOOR_HARD "5.0.0-0"). A maker with no maxSwapAmount or no
# version field is kept (unknown, not zero).
EIGENWALLET_MIN_MAJOR_VERSION = 5


def eigenwallet_maker_usable(maker: dict[str, Any]) -> bool:
    raw_max = maker.get("maxSwapAmount", maker.get("max_amount"))
    if raw_max is not None:
        max_sats = number(raw_max)
        if max_sats is None or max_sats <= 0:
            return False
    version = str(maker.get("version") or "").strip().lstrip("vV")
    major = version.split(".", 1)[0]
    if major.isdigit() and int(major) < EIGENWALLET_MIN_MAJOR_VERSION:
        return False
    return True


def maker_price_btc(maker: dict[str, Any]) -> float | None:
    """Return BTC per XMR for one registry maker.

    The public Eigenwallet registry quotes ``price`` in satoshis per XMR, so the
    value is divided by 1e8. An explicit BTC-per-XMR field wins when present.
    """
    explicit = number(maker.get("price_btc_per_xmr"))
    if explicit is not None:
        return explicit
    raw = maker.get("price", maker.get("rate", maker.get("exchangeRate")))
    if isinstance(raw, dict):
        raw = raw.get("price", raw.get("rate", raw.get("value")))
    sats = number(raw)
    if sats is None:
        return None
    if coin_text(maker.get("price_unit")) in {"btc/xmr", "btc per xmr", "btc_per_xmr"}:
        return sats
    return sats / 100000000.0


def normalize_eigenwallet(payload: Any) -> tuple[dict[str, Any] | None, int, int]:
    makers = makers_from_payload(payload)
    mainnet = [maker for maker in makers if is_mainnet_maker(maker) and eigenwallet_maker_usable(maker)]
    prices: list[float] = []
    levels: list[tuple[str, float, float]] = []
    sized: list[tuple[float, float]] = []

    for maker in mainnet:
        price = maker_price_btc(maker)
        if price is None or not (0 < price < 100):
            continue
        max_sats_v = number(maker.get("maxSwapAmount") or maker.get("max_amount"))
        sized.append((price, max_sats_v or 0))
        prices.append(price)
        # maxSwapAmount is the BTC (satoshis) a maker will accept for XMR; makers
        # only sell XMR, so this is ask-side capacity. It is a stated limit, not
        # proven reserves.
        max_sats = number(maker.get("maxSwapAmount") or maker.get("max_amount"))
        if max_sats:
            levels.append(("sell", price, (max_sats / 1e8) / price))

    if not prices:
        return None, len(mainnet), 0

    # Drop mistyped/spoofed outliers >50% from the maker median when >=3 remain.
    kept_sized = list(sized)
    kept_levels = list(levels)
    if len(prices) >= 3:
        med = statistics.median(prices)
        near_sized = [(p, cap) for p, cap in sized if abs(p / med - 1) <= FAR_OFFER_LIMIT]
        if len(near_sized) >= 3:
            kept_sized = near_sized
            kept_levels = [(s, p, a) for s, p, a in levels if abs(p / med - 1) <= FAR_OFFER_LIMIT]

    # Sell-only list: the lowest asks are where buyers actually get filled.
    # Average the two lowest, ignoring "dust" makers that would only swap
    # < 0.005 BTC (cheap to spoof) when at least two real-size makers exist.
    kept_prices = [p for p, _ in kept_sized]
    real = [p for p, cap in kept_sized if cap >= 500_000]
    pool = real if len(real) >= 2 else kept_prices
    lows = sorted(pool)[:2]
    ask_price = sum(lows) / len(lows)
    if not (0 < ask_price < 100):
        return None, len(mainnet), len(prices)
    liquidity = with_top(book_liquidity(kept_levels, ask_price, "maker max swap size (stated)"), {"BTC": (kept_levels, ask_price)})

    return (
        {
            "source": "Eigenwallet",
            "pair": "XMR/BTC",
            "btc_per_xmr": ask_price,
            "maker_count": len(prices),
            "mainnet_makers": len(mainnet),
            "liquidity": liquidity,
            "parsed_price_count": len(prices),
        },
        len(mainnet),
        len(prices),
    )


def ingest_endpoint(url: str, path: str = BASICSWAP_INGEST_PATH) -> str:
    url = url.rstrip("/")
    for known in INGEST_PATHS:
        if url.endswith(known):
            return url[: -len(known)] + path
    return url + path


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _secure_endpoint(url: str) -> str:
    """Send the ingest key only over HTTPS (plain http stays allowed for local or .onion)."""
    parts = httpx.URL(url)
    host = (parts.host or "").lower()
    if parts.scheme == "http" and host not in _LOCAL_HOSTS and not host.endswith(".onion"):
        return str(parts.copy_with(scheme="https"))
    return url


def _same_site(a: httpx.URL, b: httpx.URL) -> bool:
    ha, hb = (a.host or "").lower(), (b.host or "").lower()
    strip = lambda h: h[4:] if h.startswith("www.") else h
    return strip(ha) == strip(hb)


def _post_ingest(client: httpx.Client, endpoint: str, snapshot: Any, headers: dict) -> httpx.Response:
    # Redirects are followed by hand: only to HTTPS on the same site (www. or not),
    # at most 3 times. httpx's own redirect handling drops Authorization on a
    # cross-site hop but keeps X-API-Key, which would hand the key to another host.
    url = httpx.URL(_secure_endpoint(endpoint))
    for _ in range(4):
        response = client.post(url, json=snapshot, headers=headers, follow_redirects=False)
        if response.status_code not in (301, 302, 303, 307, 308) or "location" not in response.headers:
            return response
        nxt = url.join(response.headers["location"])
        if nxt.scheme != "https" or not _same_site(url, nxt):
            raise RuntimeError(f"refused redirect to {nxt.scheme}://{nxt.host} (ingest key not sent)")
        url = nxt
    raise RuntimeError("too many redirects")


def post_snapshot(client: httpx.Client, endpoint: str, snapshot: Any, label: str, detail: str) -> bool:
    key = HAVENO_INGEST_KEY if endpoint.endswith(HAVENO_INGEST_PATH) and HAVENO_INGEST_KEY else INGEST_KEY
    headers = {"Authorization": f"Bearer {key}", "X-API-Key": key}
    try:
        response = _post_ingest(client, endpoint, snapshot, headers)
    except Exception as exc:
        log(f"{label} ingest error: {type(exc).__name__}: {exc}; retrying")
        return False

    if response.status_code >= 400:
        body = " ".join(response.text.split())[:160]
        log(f"{label} ingest HTTP {response.status_code}: {body or response.reason_phrase}; retrying")
        return False

    log(f"pushed {label} {detail} HTTP {response.status_code}")
    return True


class SendGate:
    """Decides when a reading from a local node is worth sending.

    A changed price goes out at once (at least MIN_GAP apart); an unchanged one is repeated
    every HEARTBEAT seconds so the site knows the source is still live. Over time this sends
    no more than one reading per REFILL seconds, plus up to BURST saved up from quiet spells.
    """

    MIN_GAP = 10.0
    HEARTBEAT = 45.0
    REFILL = 30.0
    BURST = 20.0

    def __init__(self) -> None:
        self.last: Any = None
        self.sent_at: float | None = None
        self.saved = self.BURST
        self.counted_at: float | None = None

    def _count(self, now: float) -> None:
        if self.counted_at is not None:
            self.saved = min(self.BURST, self.saved + (now - self.counted_at) / self.REFILL)
        self.counted_at = now

    def due(self, value: Any, now: float) -> bool:
        self._count(now)
        if self.sent_at is None or now - self.sent_at >= self.HEARTBEAT:
            return True
        return value != self.last and now - self.sent_at >= self.MIN_GAP and self.saved >= 1

    def sent(self, value: Any, now: float) -> None:
        self._count(now)
        self.last, self.sent_at, self.saved = value, now, max(0.0, self.saved - 1)


def price_of(snapshots: Any) -> tuple:
    """The prices in a reading, rounded to what the site shows. Used to tell whether it changed."""
    items = snapshots if isinstance(snapshots, list) else [snapshots]
    return tuple((s.get("pair"), round(s.get("usd_price") or 0, 2), round(s.get("btc_per_xmr") or 0, 7)) for s in items)


HAVENO_GATE = SendGate()
HAVENO_EVERY_SECONDS = 10.0  # local daemon on the same machine, so reading it often costs nobody else anything
HAVENO_RETRY_SECONDS = 30.0

BASICSWAP_SKIP = {"why": ""}
BISQ_SKIP = {"why": ""}

def fetch_basicswap_offers(client: httpx.Client) -> Any:
    """Fetch active XMR/BTC offers from local BasicSwap.

    Unfiltered GET /json/offers pulls up to 1,000 offers across all coins
    (including expired/revoked offers) and runs per-offer SQLite tracking
    queries on every row, which can stall >10-30s during SMSG message expiry.
    Filtered POST /json/offers queries only active XMR<->BTC offers (~50 rows,
    ~0.15s) and avoids PAGE_LIMIT truncation; falls back to GET if POST is
    unsupported or rejected.
    """
    if BASICSWAP_URL.rstrip("/").endswith("/json/offers"):
        combined: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        post_ok = True
        for c_from, c_to in (("XMR", "BTC"), ("BTC", "XMR")):
            resp = client.post(
                BASICSWAP_URL,
                json={"active": "active", "coin_from": c_from, "coin_to": c_to},
                headers={"Accept": "application/json"},
                timeout=LOCAL_BASICSWAP_TIMEOUT,
            )
            if resp.status_code >= 400:
                post_ok = False
                break
            data = resp.json()
            if isinstance(data, dict) and data.get("error"):
                post_ok = False
                break
            for item in offers_from_payload(data):
                oid = str(item.get("offer_id") or "")
                if oid and oid in seen_ids:
                    continue
                if oid:
                    seen_ids.add(oid)
                combined.append(item)
        if post_ok:
            return combined
    response = client.get(BASICSWAP_URL, timeout=LOCAL_BASICSWAP_TIMEOUT)
    response.raise_for_status()
    data = response.json()
    # BasicSwap reports its own trouble (a busy or locked node) as {"error": ...} in an answer marked OK. That is a failed read, not an empty book.
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"BasicSwap answered with an error: {str(data['error'])[:160]}")
    return data


BASICSWAP_DOLLAR_ENABLED = _enabled("BASICSWAP_DOLLAR_BOOKS")
DOLLAR_BOOKS_EVERY_SECONDS = float(os.environ.get("BASICSWAP_DOLLAR_EVERY_SECONDS", "300"))
DOLLAR_BOOKS_TIMEOUT = 8.0
DOLLAR_CACHE: dict[str, Any] = {"at": 0.0, "good_at": 0.0, "offers": [], "off": False}
DOLLAR_BOOKS_MAX_AGE = 900.0  # never use stablecoin offers older than 15 minutes


def fetch_basicswap_dollar_offers(client: httpx.Client) -> list[dict[str, Any]]:
    """Active XMR<->stablecoin offers, asked at most every 5 minutes (cached).

    Kept light so the local BasicSwap API stays free for the XMR/BTC reading:
    capped answers, a short timeout, and any error returns the last good list
    (or []), never touching XMR/BTC. If BasicSwap ignores the coin filter
    (answers with other coins), these books are turned off until restart,
    because an unfiltered offers query is slow on the Pi.
    """
    if DOLLAR_CACHE["off"] or not BASICSWAP_DOLLAR_ENABLED:
        return []
    if not BASICSWAP_URL.rstrip("/").endswith("/json/offers"):
        return []
    now = time.time()
    if now - DOLLAR_CACHE["good_at"] > DOLLAR_BOOKS_MAX_AGE:
        DOLLAR_CACHE["offers"] = []
    if now - DOLLAR_CACHE["at"] < DOLLAR_BOOKS_EVERY_SECONDS:
        return DOLLAR_CACHE["offers"]
    DOLLAR_CACHE["at"] = now
    out: list[dict[str, Any]] = []
    failed = False
    try:
        for name, ticker in BASICSWAP_DOLLAR_COINS.items():
            for c_from, c_to in (("XMR", ticker), (ticker, "XMR")):
                resp = client.post(BASICSWAP_URL,
                                   json={"active": "active", "coin_from": c_from, "coin_to": c_to, "limit": 500},
                                   headers={"Accept": "application/json"}, timeout=DOLLAR_BOOKS_TIMEOUT)
                data = resp.json() if resp.status_code < 400 else None
                if data is None or (isinstance(data, dict) and data.get("error")):
                    failed = True
                    continue
                rows = offers_from_payload(data)
                if any({r.get("coin_from"), r.get("coin_to")} - {"Monero", name} for r in rows):
                    DOLLAR_CACHE.update(off=True, offers=[])
                    log("BasicSwap ignored the stablecoin filter; stablecoin books off until restart")
                    return []
                out.extend(rows)
    except Exception as exc:
        log(f"BasicSwap stablecoin offers error: {type(exc).__name__}: {exc}; using XMR/BTC only")
        return DOLLAR_CACHE["offers"]
    if failed and len(out) < len(DOLLAR_CACHE["offers"]):
        return DOLLAR_CACHE["offers"]  # a failed question never empties the last good list (it is dropped after 15 minutes)
    DOLLAR_CACHE.update(offers=out, good_at=now)
    return out


def no_offers_kind(why: str) -> str:
    w = (why or "").lower()
    for prefix, kind in (("crossed", "crossed"), ("one-sided", "one_sided"), ("wide", "wide")):
        if w.startswith(prefix):
            return kind
    return "empty"


def post_no_offers_note(client: httpx.Client, endpoint: str, matched: int, parsed: int) -> None:
    """BasicSwap answered, but its book gives no
    usable price. Say so, so Status can tell "no usable offers" from "can't reach it".
    Carries no price; the site never counts it as a reading."""
    note = {"note": "no_offers", "kind": no_offers_kind(BASICSWAP_SKIP.get("why") or ""),
            "matched_offers": int(matched or 0), "parsed_price_count": int(parsed or 0)}
    post_snapshot(client, endpoint, note, "no-offers note (BasicSwap)", f"kind={note['kind']}")


def push_once(client: httpx.Client, endpoint: str) -> None:
    try:
        payload = fetch_basicswap_offers(client)
    except Exception as exc:
        log(f"local BasicSwap error: {type(exc).__name__}: {exc}; retrying")
        return

    BASICSWAP_SKIP["why"] = ""
    snapshot, matched, parsed = normalize(payload)
    books = dollar_books(fetch_basicswap_dollar_offers(client))
    snapshot = with_dollar_books(snapshot, books)
    if snapshot is not None:
        with_other_markets(basicswap_other_markets, client, snapshot)
    if snapshot is not None and snapshot.get("pair") == "XMR/USD":
        parts = ", ".join("%s %.2f" % (n, b["mid"]) for n, b in snapshot["dollar_books"].items())
        why = BASICSWAP_SKIP.get("why") or "no usable offers"
        post_snapshot(client, endpoint, snapshot, "BasicSwap",
                      f"XMR/USD from stablecoin books={snapshot['usd_price']:.2f} ({parts}); XMR/BTC: {why}")
        return
    if snapshot is None:
        log(f"no XMR/BTC prices (matched offers={matched}, parsed={parsed}, offers={len(offers_from_payload(payload))}); "
            f"{BASICSWAP_SKIP.get('why') or 'no usable offers'}; skipped")
        post_no_offers_note(client, endpoint, matched, parsed)
        return

    post_snapshot(
        client,
        endpoint,
        snapshot,
        "BasicSwap",
        f"XMR/BTC {'sell-only low2' if snapshot.get('price_basis') == SELL_ONLY_BASIS else 'mid'}={snapshot['btc_per_xmr']:.8f} "
        f"bid={snapshot['bid_btc_per_xmr'] or 0:.8f} "
        f"ask={snapshot['ask_btc_per_xmr'] or 0:.8f} "
        f"offers={matched}/{parsed}"
        + "".join(f" {n}={b['mid']:.2f}" for n, b in (snapshot.get("dollar_books") or {}).items()),
    )


def start_eigenwallet_reader() -> None:
    """Start asking makers directly. Without Tor or the cryptography package the public list is used alone."""
    global EIGENWALLET_READER
    try:
        import eigenwallet_makers

        socket.create_connection(eigenwallet_makers.tor_port(), timeout=5).close()
        EIGENWALLET_READER = eigenwallet_makers.Reader(log)
        EIGENWALLET_READER.start()
        log("Eigenwallet: makers are asked directly, through Tor")
    except Exception as exc:
        EIGENWALLET_READER = None
        log(f"Eigenwallet: makers can't be asked directly here ({type(exc).__name__}: {exc}); using the public list")


def push_eigenwallet_once(client: httpx.Client, endpoint: str) -> None:
    payload: Any = []
    try:
        response = (PUBLIC_CLIENT or client).get(EIGENWALLET_URL, headers={"Accept": "application/json"})
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        log(f"Eigenwallet registry error: {type(exc).__name__}: {exc}; retrying")
        if not EIGENWALLET_READER:
            return

    snapshot, mainnet, parsed, how = None, 0, 0, "list"
    if EIGENWALLET_READER:
        # Listed makers are asked too, so the list can only add to what is found. Their own answers are used; the list's figures only when no maker answers.
        EIGENWALLET_READER.also(makers_from_payload(payload))
        snapshot, mainnet, parsed = normalize_eigenwallet(EIGENWALLET_READER.makers())
        how = "direct"
    if snapshot is None:
        snapshot, mainnet, parsed = normalize_eigenwallet(payload)
        how = "list"
    if snapshot is None:
        log(
            "no mainnet XMR/BTC maker prices "
            f"(makers={len(makers_from_payload(payload))}, mainnet={mainnet}, parsed={parsed}); skipped"
        )
        return

    post_snapshot(
        client,
        endpoint,
        snapshot,
        "Eigenwallet",
        f"XMR/BTC low2={snapshot['btc_per_xmr']:.8f} makers={parsed}/{mainnet} ({how})",
    )


# ---- Market depth in every currency. It changes no source's own price; the site uses the totals for Market depth and for how much each source counts. ----
# The price uses only BTC and dollar offers. Market depth counts open offers in every currency, each placed by how far its price is from the source's own:
#   dollars and dollar stablecoins   as they are
#   other government currencies      converted with the European Central Bank's daily reference rates (no exchange data)
#   BTC                              from that book's own middle; if it has none, with this site's own BTC/USD rate
#   anything else (LTC, ETH ...)     from the middle of that coin's own offers, so it needs at least one buyer and one seller within the usual book rule
# Whatever goes wrong here, the reading is sent exactly as before.
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
ECB_EVERY, ECB_RETRY, ECB_MAX_AGE = 6 * 3600.0, 900.0, 10 * 86400.0
ECB: dict[str, Any] = {"next": 0.0, "at": 0.0, "usd": {}}
SITE_RATE: dict[str, Any] = {"next": 0.0, "at": 0.0, "rate": None}
SITE_RATE_EVERY, SITE_RATE_MAX_AGE = 300.0, 1800.0
DEPTH_LOG: dict[str, float] = {}
DEPTH_LOG_EVERY = 3600.0
DOLLAR_PREFIXES = ("USDT", "USDC", "DAI")


def parse_ecb(text: str) -> dict[str, float]:
    """{currency: US dollars per unit} from the ECB's daily file, which quotes units per euro."""
    per_eur = {c: float(v) for c, v in re.findall(r"currency=['\"]([A-Z]{3})['\"]\s+rate=['\"]([0-9.]+)['\"]", text)}
    usd = per_eur.get("USD") or 0
    if not 0.5 < usd < 2.5:
        return {}
    return {"EUR": usd, **{c: usd / v for c, v in per_eur.items() if v > 0 and c != "USD"}}


def fiat_usd_rates(client: httpx.Client) -> dict[str, float]:
    """The ECB's rates, asked for every 6 hours. The last good answer is kept for up to 10 days (weekends and holidays have no new one)."""
    now = time.time()
    if now >= ECB["next"]:
        ECB["next"] = now + ECB_RETRY
        try:
            resp = (PUBLIC_CLIENT or client).get(ECB_URL)
            resp.raise_for_status()
            rates = parse_ecb(resp.text)
            if rates:
                ECB.update(next=now + ECB_EVERY, at=now, usd=rates)
        except Exception as exc:
            log(f"ECB rates unavailable ({type(exc).__name__}); keeping the last ones")
    return ECB["usd"] if now - ECB["at"] <= ECB_MAX_AGE else {}


def site_btc_usd(client: httpx.Client) -> float | None:
    """This site's own BTC/USD rate, from its public price API. Asked only when a book can't be placed without it, at most every 5 minutes."""
    now = time.time()
    if now >= SITE_RATE["next"]:
        SITE_RATE["next"] = now + SITE_RATE_EVERY
        try:
            resp = client.get(f"{SITE_URL}/api/v1/price?accept_terms=yes")
            resp.raise_for_status()
            data = resp.json()
            usd, btc = number(data.get("usd")), number(data.get("btc"))
            if usd and btc and 1000 < usd / btc < 10_000_000:
                SITE_RATE.update(at=now, rate=usd / btc)
        except Exception as exc:
            log(f"site BTC/USD rate unavailable ({type(exc).__name__})")
    return SITE_RATE["rate"] if now - SITE_RATE["at"] <= SITE_RATE_MAX_AGE else None


def own_middle(levels: list[tuple[str, float, float]]) -> float | None:
    """The middle of one market's own offers by the usual book rule, or None."""
    return book_rule([(p, a) for s, p, a in levels if s == "buy"], [(p, a) for s, p, a in levels if s == "sell"])[0]


def add_depth(liq: dict[str, Any], markets: dict[str, tuple[list[tuple[str, float, float]], float | None]], label: str) -> None:
    """Count more markets in a source's depth slices. markets: {currency: (levels, the source's own price in that currency, or None if unknown)}.

    Only the slices change: the source's price, offer counts and best offers stay as they are. About once an hour one line says what each market added."""
    seen = []
    for code, (levels, own) in sorted(markets.items()):
        total = sum(a for _, _, a in levels)
        if not levels:
            continue
        if not own or own <= 0:
            seen.append(f"{code} {len(levels)} offers {total:.0f} XMR (not placed)")
            continue
        slices = depth_buckets(levels, own)
        near = sum(sum(v[:int(5 / BUCKET_STEP_PCT)]) for k, v in slices.items() if k.endswith("_buckets"))
        merge_depth(liq, {k: v for k, v in slices.items() if k.endswith("_buckets")})
        seen.append(f"{code} {len(levels)} offers {total:.0f} XMR ({near:.0f} within 5%)")
    if seen and time.monotonic() - DEPTH_LOG.get(label, -DEPTH_LOG_EVERY) >= DEPTH_LOG_EVERY:
        DEPTH_LOG[label] = time.monotonic()
        log(f"{label} depth, other currencies: " + "; ".join(seen))


def haveno_other_markets(client: httpx.Client, offers_by_currency: dict[str, list[dict[str, Any]]], snapshots: list[dict[str, Any]]) -> None:
    """Add every RetoSwap market that normalize_haveno_book left out to the depth slices."""
    import haveno_book

    liq = next((s["liquidity"] for s in snapshots if s.get("liquidity")), None)
    usd = next((s["usd_price"] for s in snapshots if s["pair"] == "XMR/USD"), None)
    if not liq or not usd:
        return
    counted = set(next(s["details"]["dollar_markets"] for s in snapshots if s["pair"] == "XMR/USD"))
    if any(s["pair"] == "XMR/BTC" for s in snapshots):
        counted.add("BTC")
    inverted = haveno_book.coins_inverted(offers_by_currency)
    fiat = fiat_usd_rates(client)
    markets: dict[str, tuple[list[tuple[str, float, float]], float | None]] = {}
    for code, offers in offers_by_currency.items():
        if code in counted or not offers:
            continue
        if code == "BTC":
            rate = site_btc_usd(client)
            markets[code] = haveno_book.offer_levels(offers, "BTC"), usd / rate if rate else None
        elif code == "USD" or code.startswith(DOLLAR_PREFIXES):
            markets[code] = haveno_book.offer_levels(offers, "USD"), usd
        elif code in fiat:
            markets[code] = haveno_book.raw_levels(offers), usd / fiat[code]
        else:
            # Government currencies the ECB doesn't list are quoted per XMR; coins follow this daemon's own way round.
            coin = len(code) != 3 or code in COIN_CODES
            if coin and inverted is None:
                markets[code] = haveno_book.raw_levels(offers), None
                continue
            levels = haveno_book.raw_levels(offers, invert=bool(coin and inverted))
            markets[code] = levels, own_middle(levels)
    add_depth(liq, markets, "RetoSwap")


# Three-letter coins RetoSwap can list; every other three-letter code is a government currency or a metal, quoted per XMR.
COIN_CODES = {"ETH", "LTC", "BCH", "XRP", "ADA", "SOL", "TRX", "ZEC", "DCR", "ETC", "BNB", "DOT", "XNO", "WOW", "ZEN", "FIL"}
OTHER_OFFERS: dict[str, Any] = {"at": 0.0, "good_at": 0.0, "offers": []}


def fetch_basicswap_other_offers(client: httpx.Client) -> list[dict[str, Any]]:
    """Every active offer that buys or sells XMR on BasicSwap, against any coin. Asked at most every 5 minutes; an error keeps the last list for 15."""
    if not BASICSWAP_URL.rstrip("/").endswith("/json/offers"):
        return []
    now = time.time()
    if now - OTHER_OFFERS["at"] >= DOLLAR_BOOKS_EVERY_SECONDS:
        OTHER_OFFERS["at"] = now
        try:
            out: dict[str, dict[str, Any]] = {}
            for side in ("coin_from", "coin_to"):
                resp = client.post(BASICSWAP_URL, json={"active": "active", side: "XMR", "limit": 500},
                                   headers={"Accept": "application/json"}, timeout=DOLLAR_BOOKS_TIMEOUT)
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, dict) and data.get("error"):
                    raise RuntimeError("BasicSwap answered with an error")
                for row in offers_from_payload(data):
                    out[str(row.get("offer_id") or len(out))] = row
            OTHER_OFFERS.update(offers=list(out.values()), good_at=now)
        except Exception as exc:
            log(f"BasicSwap other-coin offers unavailable ({type(exc).__name__}); depth keeps the last ones")
    return OTHER_OFFERS["offers"] if now - OTHER_OFFERS["good_at"] <= DOLLAR_BOOKS_MAX_AGE else []


def basicswap_other_markets(client: httpx.Client, snapshot: dict[str, Any]) -> None:
    """Add every BasicSwap market that isn't in the reading yet to the depth slices."""
    liq = snapshot.get("liquidity")
    if not liq:
        return
    rows: dict[str, list[tuple[str, float, float]]] = {}
    for offer in fetch_basicswap_other_offers(client):
        if offer.get("is_expired") is True or offer.get("is_revoked") is True:
            continue
        a, b, rate = offer.get("coin_from"), offer.get("coin_to"), number(offer.get("rate"))
        if not rate or rate <= 0 or is_xmr(a) == is_xmr(b):
            continue
        coin = str(b if is_xmr(a) else a)
        amount = number(offer.get("amount_from") if is_xmr(a) else offer.get("amount_to"))
        if amount:
            rows.setdefault(coin, []).append(("sell", rate, amount) if is_xmr(a) else ("buy", 1.0 / rate, amount))
    counted = set(snapshot.get("dollar_books") or {})
    markets: dict[str, tuple[list[tuple[str, float, float]], float | None]] = {}
    for coin, levels in rows.items():
        if coin in counted or (is_btc(coin) and snapshot.get("pair") == "XMR/BTC"):
            continue
        rate = site_btc_usd(client) if is_btc(coin) or coin in BASICSWAP_DOLLAR_COINS else None
        usd = snapshot.get("usd_price") or (snapshot["btc_per_xmr"] * rate if rate and snapshot.get("btc_per_xmr") else None)
        if coin in BASICSWAP_DOLLAR_COINS:
            markets[coin] = levels, usd
        elif is_btc(coin):
            markets[coin] = levels, usd / rate if usd and rate else None
        else:
            markets[coin] = levels, own_middle(levels)
    add_depth(liq, markets, "BasicSwap")


def with_other_markets(add, *args: Any) -> None:
    try:
        add(*args)
    except Exception as exc:
        log(f"depth in other currencies skipped: {type(exc).__name__}: {str(exc)[:120]}")


def fiat_mids(offers_by_currency: dict[str, list[dict[str, Any]]]) -> dict[str, float]:
    """{"fiat_EUR": midpoint, ...} for fiat books tight enough to convert with."""
    import haveno_book

    out: dict[str, float] = {}
    for code in FIAT_CODES:
        levels = haveno_book.offer_levels(offers_by_currency.get(code) or [], code)
        book = haveno_book.book_midpoint(levels)
        if not book or book["bid_count"] < 2 or book["ask_count"] < 2 or not book["mid"] > 0:
            continue
        if abs(book["ask"] - book["bid"]) / book["mid"] > FIAT_MAX_SPREAD:
            continue
        out[f"fiat_{code}"] = book["mid"]
    return out


def normalize_haveno_book(offers_by_currency: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Snapshots (XMR/USD first, then XMR/BTC) from a local daemon's full book.

    Each market needs a two-sided book. Dollar price is the median across
    qualifying dollar markets (USD + stablecoins with >=2 offers per side, best
    buy and best sell within MAX_BOOK_WIDTH, within 15% of the median).
    Liquidity sums XMR across every valid two-sided
    Haveno market (kept dollar markets + XMR/BTC), each market's 5% band
    measured against its own midpoint; crossed books are skipped.
    """
    import haveno_book

    snapshots: list[dict[str, Any]] = []
    combined: dict[str, Any] = {}

    def _add_liq(liq: dict[str, Any] | None) -> None:
        for k, v in (liq or {}).items():
            if k in ("best_bid_off", "best_ask_off", "bucket_step_pct"):
                continue
            if isinstance(v, (int, float)):
                combined[k] = max(combined.get(k, 0), v) if k in ("largest_xmr", "largest_ask_xmr") else combined.get(k, 0) + v
        merge_depth(combined, liq or {})

    dollar_codes = ("USD",) + tuple(c for c in HAVENO_DOLLAR_CODES if c != "USD")
    dollar_books: dict[str, tuple[dict[str, Any], list[tuple[str, float, float]]]] = {}
    for code in dollar_codes:
        levels = haveno_book.offer_levels(offers_by_currency.get(code) or [], code)
        book = haveno_book.book_midpoint(levels)
        # At least 2 offers on each side, so one lone offer can't set a market's midpoint, and no wider than MAX_BOOK_WIDTH.
        if (book and 10 < book["mid"] < 100000 and book["bid_count"] >= 2 and book["ask_count"] >= 2
                and not too_wide(book["bid"], book["ask"])):
            dollar_books[code] = (book, levels)

    kept_codes: list[str] = []
    dollar_price: float | None = None
    if dollar_books:
        center = statistics.median(b["mid"] for b, _ in dollar_books.values())
        kept_codes = [c for c, (b, _) in dollar_books.items() if abs(b["mid"] / center - 1) <= 0.15]
        if kept_codes:
            dollar_price = statistics.median(dollar_books[c][0]["mid"] for c in kept_codes)

    if dollar_price is not None:
        dollar_bids = sum(dollar_books[c][0]["bid_count"] for c in kept_codes)
        dollar_asks = sum(dollar_books[c][0]["ask_count"] for c in kept_codes)
        dollar_counts = dollar_bids + dollar_asks
        for c in kept_codes:
            b_c, lv_c = dollar_books[c]
            _add_liq(book_liquidity(lv_c, dollar_price, "offer amounts (local Haveno daemon)"))
        rep_book = dollar_books["USD"][0] if "USD" in kept_codes else max(
            (dollar_books[c][0] for c in kept_codes),
            key=lambda b: b["bid_count"] + b["ask_count"],
        )
        snapshots.append({
            "source": "Haveno",
            "pair": "XMR/USD",
            "usd_price": dollar_price,
            "matched_offers": dollar_counts,
            "parsed_price_count": dollar_counts,
            "details": {
                "basis": "median of Haveno dollar-market midpoints",
                "endpoint": "local haveno-daemon",
                "market_pair": "XMR_USD",
                "bid": rep_book["bid"],
                "ask": rep_book["ask"],
                "bid_offer_count": dollar_bids,
                "ask_offer_count": dollar_asks,
                "dollar_markets": {c: round(dollar_books[c][0]["mid"], 2) for c in kept_codes},
                **fiat_mids(offers_by_currency),
            },
        })

    btc_levels = haveno_book.offer_levels(offers_by_currency.get("BTC") or [], "BTC")
    btc_book = haveno_book.book_midpoint(btc_levels)
    # Same minimum as the dollar markets: at least 2 offers per side, because this midpoint also sets the BTC/USD rate that converts every BTC-priced source
    # to USD. Same MAX_BOOK_WIDTH as every other source book.
    if (btc_book and 0 < btc_book["mid"] < 1 and btc_book["bid_count"] >= 2 and btc_book["ask_count"] >= 2
            and not too_wide(btc_book["bid"], btc_book["ask"])):
        _add_liq(book_liquidity(btc_levels, btc_book["mid"], "offer amounts (local Haveno daemon)"))
        btc_count = btc_book["bid_count"] + btc_book["ask_count"]
        snapshots.append({
            "source": "Haveno",
            "pair": "XMR/BTC",
            "btc_per_xmr": btc_book["mid"],
            "matched_offers": btc_count,
            "parsed_price_count": btc_count,
            "details": {
                "basis": "daemon_orderbook_midpoint",
                "endpoint": "local haveno-daemon",
                "market_pair": "XMR_BTC",
                "bid": btc_book["bid"],
                "ask": btc_book["ask"],
                "bid_offer_count": btc_book["bid_count"],
                "ask_offer_count": btc_book["ask_count"],
            },
        })

    if combined:
        combined = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in combined.items()}
        combined["basis"] = "offer amounts (local Haveno daemon)"
        btc_mid = next((s["btc_per_xmr"] for s in snapshots if s["pair"] == "XMR/BTC"), None)
        combined = with_top(combined, {"USD": (haveno_book.offer_levels(offers_by_currency.get("USD") or [], "USD"), dollar_price),
                                       "BTC": (btc_levels, btc_mid)})
        for snap in snapshots:
            snap["liquidity"] = combined
    return snapshots


def push_haveno_daemon_once(client: httpx.Client, endpoint: str) -> bool:
    """Try the local daemon. Returns True when a reading was sent, or was unchanged and not due yet."""
    if not (HAVENO_GRPC and HAVENO_API_PASSWORD):
        return False
    all_codes = ("USD", "BTC") + tuple(c for c in HAVENO_DOLLAR_CODES + FIAT_CODES if c not in ("USD", "BTC"))
    try:
        import haveno_book

        offers = haveno_book.fetch_offers_by_currency(HAVENO_GRPC, HAVENO_API_PASSWORD, all_codes, timeout=15.0)
    except Exception as exc:
        log(f"Haveno daemon unavailable ({type(exc).__name__}: {str(exc)[:120]}); Haveno skipped this cycle")
        return False
    snapshots = normalize_haveno_book(offers)
    if not snapshots:
        log("Haveno daemon returned no two-sided USD or BTC book yet (still syncing?); Haveno skipped this cycle")
        return False
    value = price_of(snapshots)
    if not HAVENO_GATE.due(value, time.monotonic()):
        return True
    with_other_markets(haveno_other_markets, client, offers, snapshots)
    summary = " | ".join(
        (f"XMR/USD mid={s['usd_price']:.2f}" if s["pair"] == "XMR/USD" else f"XMR/BTC mid={s['btc_per_xmr']:.8f}")
        + f" ({s['matched_offers']} offers)"
        for s in snapshots
    )
    ok = post_snapshot(client, endpoint, snapshots, "Haveno", summary + " [daemon]")
    if ok:
        HAVENO_GATE.sent(value, time.monotonic())
    return ok


HAVENO_ALERT_EVERY = 60.0
HAVENO_ALERT_STATE: dict[str, Any] = {"at": None, "last": None}


def push_haveno_alert_once(client: httpx.Client, endpoint: str) -> None:
    """Read the RetoSwap network alert from the local daemon about
    once a minute and tell the site whether trading is halted, so Haveno shows
    "paused" by itself. Carries no price and never raises. The alert text is only
    used to set the flag; it is not sent to the site.
    """
    if not (HAVENO_GRPC and HAVENO_API_PASSWORD):
        return
    now = time.monotonic()
    if HAVENO_ALERT_STATE["at"] is not None and now - float(HAVENO_ALERT_STATE["at"]) < HAVENO_ALERT_EVERY:
        return
    HAVENO_ALERT_STATE["at"] = now
    try:
        import haveno_book

        alert = haveno_book.fetch_alert(HAVENO_GRPC, HAVENO_API_PASSWORD, timeout=10.0)
    except Exception as exc:
        log(f"Haveno alert unavailable ({type(exc).__name__}); skipped")
        return
    halted = haveno_book.alert_means_halt(alert.get("message"))
    version = str(alert.get("version") or "")[:40] if alert.get("is_update_info") else ""
    state = (halted, version)
    if state != HAVENO_ALERT_STATE["last"]:
        log(f"Haveno network alert: halted={halted}" + (f", update info version {version}" if version else ""))
        HAVENO_ALERT_STATE["last"] = state
    post_snapshot(client, endpoint, {"note": "network_status", "halted": halted, "update_version": version},
                  "network note (Haveno)", f"halted={halted}")


def push_haveno_once(client: httpx.Client, endpoint: str) -> bool:
    """Haveno is read only from our own local RetoSwap client.

    The third-party haveno.markets ticker is no longer used. Without a running local client,
    Haveno is skipped and the site shows it as waiting.
    """
    try:
        if push_haveno_daemon_once(client, endpoint):
            return True
    finally:
        push_haveno_alert_once(client, endpoint)
    if not (HAVENO_GRPC and HAVENO_API_PASSWORD):
        log("Haveno skipped: local RetoSwap client not configured (run deploy/haveno/setup-haveno.sh)")
    return False

def normalize_bisq(payload: Any) -> dict[str, Any] | None:
    """Return an XMR/BTC midpoint snapshot from Bisq's public offers/depth book.

    SOURCE_POLICY: only a two-sided book with at most MAX_BOOK_CROSS overlap is a price. The midpoint is
    (best bid + best ask) / 2 where the best bid is the highest buy and the best
    ask the lowest sell.
    """
    book = payload.get("xmr_btc") if isinstance(payload, dict) else None
    if isinstance(book, dict) and not book.get("buys") and isinstance(book.get("xmr_btc"), dict):
        book = book["xmr_btc"]
    if not isinstance(book, dict):
        return None

    def prices(items: Any) -> list[float]:
        out: list[float] = []
        if isinstance(items, dict):
            items = list(items.values())
        for item in items if isinstance(items, list) else []:
            price = number(item.get("price") if isinstance(item, dict) else item)
            if price:
                out.append(price)
        return out

    def offers(items: Any) -> list[tuple[float, float | None]]:
        out: list[tuple[float, float | None]] = []
        if isinstance(items, dict):
            items = list(items.values())
        for item in items if isinstance(items, list) else []:
            price = number(item.get("price") if isinstance(item, dict) else item)
            if price:
                out.append((price, number(item.get("amount")) if isinstance(item, dict) else None))
        return out

    buy_offers = offers(book.get("buys") or book.get("bids"))
    sell_offers = offers(book.get("sells") or book.get("asks"))
    bids = [p for p, _ in buy_offers]
    asks = [p for p, _ in sell_offers]
    mid, bid, ask, why = book_rule(buy_offers, sell_offers)
    if mid is None:
        BISQ_SKIP["why"] = why
        return None

    far_buys, far_sells, _ = without_far_offers(buy_offers, sell_offers)
    liq_levels = [("buy", p, a) for p, a in far_buys if a] + [("sell", p, a) for p, a in far_sells if a]
    liquidity = with_top(book_liquidity(liq_levels, (bid + ask) / 2, "offer amounts (public book)"), {"BTC": (liq_levels, (bid + ask) / 2)})
    return {
        "source": "Bisq",
        "pair": "XMR/BTC",
        "btc_per_xmr": (bid + ask) / 2,
        "bid_btc_per_xmr": bid,
        "ask_btc_per_xmr": ask,
        "matched_offers": len(bids) + len(asks),
        "parsed_price_count": len(bids) + len(asks),
        "details": {
            "basis": "orderbook_midpoint",
            "endpoint": BISQ_URL,
            "bid_offer_count": len(bids),
            "ask_offer_count": len(asks),
        },
        "liquidity": liquidity,
    }


# Bisq's public data service (markets.bisq.network) can stop updating while still answering requests. Its BTC/USD market normally trades every hour or
# so, so if its newest BTC/USD trade is older than BISQ_MAX_SILENCE_HOURS the whole feed is treated as frozen and Bisq is not sent. Checked at most
# every 10 minutes.
BISQ_MAX_SILENCE_HOURS = float(os.environ.get("BISQ_MAX_SILENCE_HOURS", "12"))
BISQ_HEARTBEAT = {"checked": 0.0, "newest": None, "ok": False}


def bisq_feed_frozen(client: httpx.Client) -> str:
    """'' when Bisq's public data looks current, else a short reason."""
    now = time.time()
    if now - BISQ_HEARTBEAT["checked"] >= 600:
        BISQ_HEARTBEAT["checked"] = now  # at most one attempt per 10 minutes, success or not
        try:
            url = BISQ_URL.split("/api/")[0] + "/api/trades?market=btc_usd&limit=1"
            r = (PUBLIC_CLIENT or client).get(url, headers={"Accept": "application/json"})
            r.raise_for_status()
            trades = r.json()
            stamps = [number(t.get("trade_date")) for t in trades if isinstance(t, dict)] if isinstance(trades, list) else []
            stamps = [x for x in stamps if x]
            BISQ_HEARTBEAT["newest"] = max(stamps) / 1000 if stamps else None
            BISQ_HEARTBEAT["ok"] = True
        except Exception as exc:  # can't tell: don't block Bisq on a failed check
            log(f"Bisq freshness check failed ({type(exc).__name__}); not blocking")
            BISQ_HEARTBEAT["ok"] = False
    if not BISQ_HEARTBEAT["ok"]:
        return ""
    newest = BISQ_HEARTBEAT["newest"]
    if newest is None:
        return "Bisq public data has no recent trades"
    age_h = (now - newest) / 3600
    if age_h > BISQ_MAX_SILENCE_HOURS:
        when = datetime.fromtimestamp(newest, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return f"Bisq public data not updating (newest BTC/USD trade {when}, {age_h:.0f} h ago)"
    return ""


BISQ_FROZEN_LOG = {"at": 0.0}


def push_bisq_once(client: httpx.Client, endpoint: str) -> None:
    frozen = bisq_feed_frozen(client)
    if frozen:
        # The own Bisq node (chartxmr-bisq-reader) covers Bisq while the public
        # feed is frozen, so say so once an hour instead of every cycle.
        now = time.time()
        if now - BISQ_FROZEN_LOG["at"] >= 3600:
            BISQ_FROZEN_LOG["at"] = now
            log(f"{frozen}; public Bisq feed skipped (repeats hourly; the own Bisq node is separate)")
        return
    BISQ_FROZEN_LOG["at"] = 0.0
    try:
        response = (PUBLIC_CLIENT or client).get(BISQ_URL, headers={"Accept": "application/json"})
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        log(f"Bisq order book error: {type(exc).__name__}: {exc}; retrying")
        return

    BISQ_SKIP["why"] = ""
    snapshot = normalize_bisq(payload)
    if snapshot is None:
        log(f"Bisq book skipped: {BISQ_SKIP.get('why') or 'no usable offers'}")
        return

    # Bisq's public BTC/USD book, used only to convert BTC prices to USD. Optional: the XMR push goes out anyway.
    btc_usd = bisq_btc_usd_mid(client)
    if btc_usd:
        snapshot["btc_usd_mid"] = btc_usd

    post_snapshot(
        client,
        endpoint,
        snapshot,
        "Bisq",
        f"XMR/BTC {'sell-only low2' if snapshot.get('price_basis') == SELL_ONLY_BASIS else 'mid'}={snapshot['btc_per_xmr']:.8f} "
        f"bid={snapshot['bid_btc_per_xmr']:.8f} ask={snapshot['ask_btc_per_xmr']:.8f} "
        f"offers={snapshot['details']['bid_offer_count']}/{snapshot['details']['ask_offer_count']}"
        + (f" btc_usd={btc_usd:.2f}" if btc_usd else ""),
    )


def bisq_btc_usd_mid(client: httpx.Client) -> float | None:
    """Midpoint of Bisq's public BTC/USD offer book, or None.

    Bisq's fiat book can be crossed (offers for different payment methods
    sit side by side), so its best bid and ask can't be used. Use the
    midpoint of the MEDIAN buy and MEDIAN sell price, with at least 3 offers
    on each side."""
    url = BISQ_URL.split("?")[0]
    try:
        response = (PUBLIC_CLIENT or client).get(url, params={"market": "btc_usd"}, headers={"Accept": "application/json"})
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        log(f"Bisq BTC/USD book error: {type(exc).__name__}: {str(exc)[:120]}")
        return None
    book = data.get("btc_usd") if isinstance(data, dict) else None
    if not isinstance(book, dict):
        return None

    def prices(items: Any) -> list[float]:
        if isinstance(items, dict):
            items = list(items.values())
        out = []
        for item in items if isinstance(items, list) else []:
            p = number(item.get("price") if isinstance(item, dict) else item)
            if p:
                out.append(p)
        return out

    bids = prices(book.get("buys") or book.get("bids"))
    asks = prices(book.get("sells") or book.get("asks"))
    if len(bids) < 3 or len(asks) < 3:
        return None
    mid = (statistics.median(bids) + statistics.median(asks)) / 2
    return mid if 1000 < mid < 10_000_000 else None


def main() -> int:
    if not INGEST_URL or not INGEST_KEY:
        log("configuration error: INGEST_URL and BASICSWAP_INGEST_KEY must be set")
        return 2

    basicswap_endpoint = ingest_endpoint(INGEST_URL, BASICSWAP_INGEST_PATH)
    eigenwallet_endpoint = ingest_endpoint(INGEST_URL, EIGENWALLET_INGEST_PATH)
    haveno_endpoint = ingest_endpoint(INGEST_URL, HAVENO_INGEST_PATH)
    bisq_endpoint = ingest_endpoint(INGEST_URL, BISQ_INGEST_PATH)
    log(
        f"starting pusher: local={BASICSWAP_URL if BASICSWAP_ENABLED else 'disabled'} -> {basicswap_endpoint}; "
        f"eigenwallet={EIGENWALLET_URL if EIGENWALLET_ENABLED else 'disabled'} -> {eigenwallet_endpoint}; "
        f"haveno={('local client ' + HAVENO_GRPC) if HAVENO_ENABLED and HAVENO_GRPC else ('not configured' if HAVENO_ENABLED else 'disabled')} -> {haveno_endpoint}; "
        f"bisq={BISQ_URL if BISQ_ENABLED else 'disabled'} -> {bisq_endpoint}; "
        f"interval={POLL_INTERVAL_SECONDS:g}s"
    )
    timeout = httpx.Timeout(REQUEST_TIMEOUT)
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
            global PUBLIC_CLIENT
            if PUBLIC_FETCH_PROXY:
                ptimeout = httpx.Timeout(max(REQUEST_TIMEOUT, 20.0))
                try:
                    try:
                        PUBLIC_CLIENT = httpx.Client(timeout=ptimeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}, proxy=PUBLIC_FETCH_PROXY)
                    except TypeError:  # older httpx
                        PUBLIC_CLIENT = httpx.Client(timeout=ptimeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}, proxies=PUBLIC_FETCH_PROXY)
                    log(f"public price requests (Bisq, Eigenwallet) go through {PUBLIC_FETCH_PROXY}")
                except Exception as exc:
                    # Never fall back to a direct connection: skip those two sources instead.
                    log(f"proxy setup failed ({type(exc).__name__}: {exc}); Bisq and Eigenwallet are skipped until it is fixed")
                    PUBLIC_CLIENT = _BlockedClient()
            # Venues are checked one at a time and start spread across the interval, so the reference moves in small frequent steps instead of one burst. One failing
            # venue never skips another. Haveno is read from a local daemon every HAVENO_EVERY_SECONDS and sent when its price changes (SendGate). BasicSwap is
            # read at most every BASICSWAP_EVERY_SECONDS (default 60), because each read makes it scan its offer database.
            bs_last = {"at": None}

            def _basicswap_gated():
                now = time.monotonic()
                if bs_last["at"] is not None and now - bs_last["at"] < BASICSWAP_EVERY_SECONDS:
                    return
                bs_last["at"] = now
                push_once(client, basicswap_endpoint)

            tasks = []
            if BASICSWAP_ENABLED:
                tasks.append(("BasicSwap", _basicswap_gated))
            if EIGENWALLET_ENABLED:
                if EIGENWALLET_DIRECT:
                    start_eigenwallet_reader()
                tasks.append(("Eigenwallet", lambda: push_eigenwallet_once(client, eigenwallet_endpoint)))
            if HAVENO_ENABLED:
                tasks.append(("Haveno", lambda: push_haveno_once(client, haveno_endpoint)))
            if BISQ_ENABLED:
                tasks.append(("Bisq", lambda: push_bisq_once(client, bisq_endpoint)))
            if not tasks:
                log("configuration error: every source is disabled")
                return 2
            first = time.monotonic()
            due = {name: first + i * POLL_INTERVAL_SECONDS / len(tasks) for i, (name, _) in enumerate(tasks)}
            while True:
                for name, run in tasks:
                    if time.monotonic() < due[name]:
                        continue
                    due[name] = time.monotonic() + POLL_INTERVAL_SECONDS
                    try:
                        good = run()
                        if name == "Haveno":
                            due[name] = time.monotonic() + (HAVENO_EVERY_SECONDS if good else HAVENO_RETRY_SECONDS)
                    except Exception as exc:
                        log(f"{name} cycle error: {type(exc).__name__}: {exc}; retrying")
                time.sleep(max(0.5, min(due.values()) - time.monotonic()))
    except KeyboardInterrupt:
        log("stopped")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
