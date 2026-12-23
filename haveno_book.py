# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Read the full Haveno (RetoSwap) offer book from a local haveno-daemon.

The public haveno.markets ticker only exposes the best bid/ask with no sizes.
A local daemon on the RetoSwap network sees every public offer, so the pusher
can report a real midpoint, offer counts and XMR liquidity.

Setup (Pi): deploy/haveno/setup-haveno.sh builds the RetoSwap daemon, runs it
as the `haveno-reference` service with its gRPC API bound to 127.0.0.1, and
generates the Python stubs into ./haveno_grpc.

Environment used by the pusher:
  HAVENO_GRPC           host:port of the daemon API (e.g. 127.0.0.1:3205)
  HAVENO_API_PASSWORD   the daemon's --apiPassword
"""
from __future__ import annotations

import os
import re
import statistics
import sys
from typing import Any

# Haveno amounts are atomic units: 1 XMR = 1e12 piconero.
ATOMIC_PER_XMR = 1e12
MIN_OFFER_XMR = float(os.environ.get("MIN_OFFER_XMR", "0.5"))
FAR_OFFER_LIMIT = 0.5
STUB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "haveno_grpc")


def _num(value: Any) -> float | None:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if x > 0 and x == x and x != float("inf") else None


def offer_levels(offers: list[dict[str, Any]], currency: str) -> list[tuple[str, float, float]]:
    """Turn daemon OfferInfo dicts into (side, price, xmr_amount) levels.

    side is "buy" (maker buys XMR: a bid) or "sell" (maker sells XMR: an ask).
    Prices are quoted per XMR: USD per XMR for fiat, BTC per XMR for BTC. Haveno
    inverts base/counter on crypto offers, so a BTC price above 1 (XMR per BTC)
    is inverted. Own and inactive offers are skipped.
    """
    out: list[tuple[str, float, float]] = []
    for o in offers:
        if not isinstance(o, dict) or o.get("is_my_offer"):
            continue
        if o.get("is_activated") is False:
            continue
        state = str(o.get("state") or "").upper()
        if state and state not in ("AVAILABLE", "OFFER_FEE_RESERVED", "UNKNOWN"):
            continue
        direction = str(o.get("direction") or "").upper()
        side = "buy" if direction == "BUY" else "sell" if direction == "SELL" else None
        price = _num(o.get("price"))
        atomic = _num(o.get("amount"))
        if side is None or price is None or atomic is None:
            continue
        if currency == "BTC" and price > 1:
            price = 1.0 / price
        elif currency != "BTC" and price < 1:
            # Dollar stablecoin markets: report <coin> per XMR, never XMR per <coin>.
            price = 1.0 / price
        xmr = atomic / ATOMIC_PER_XMR
        if not (0 < xmr < 1e6):
            continue
        out.append((side, price, xmr))
    return out


def without_far_levels(
    levels: list[tuple[str, float, float]],
    far_limit: float = FAR_OFFER_LIMIT,
) -> list[tuple[str, float, float]]:
    """Drop joke/mistyped offers >50% from the book median when >=3 offers remain."""
    prices = sorted(p for _, p, _ in levels if p > 0)
    if len(prices) < 3:
        return list(levels)
    med = statistics.median(prices)
    kept = [(s, p, a) for s, p, a in levels if abs(p / med - 1) <= far_limit]
    return kept if len(kept) >= 3 else list(levels)


def _filter_small(items: list[tuple[float, float]], min_xmr: float) -> list[float]:
    big = [p for p, a in items if a >= min_xmr]
    return big if len(big) >= 2 else [p for p, _ in items]


def book_midpoint(
    levels: list[tuple[str, float, float]],
    max_cross: float = 0.02,
    min_xmr: float = MIN_OFFER_XMR,
    far_limit: float = FAR_OFFER_LIMIT,
    allow_swap: bool = True,
) -> dict[str, Any] | None:
    """Best bid/ask midpoint after far-offer and small-offer filtering.

    If ``allow_swap`` is True (crypto markets where Haveno can invert base and
    counter labels) and the book looks inverted, the sides are swapped in-place
    on ``levels``; a small cross is tolerated, and a two-sided book is required.
    """
    cleaned = without_far_levels(levels, far_limit=far_limit)
    raw_buys = [(p, a) for s, p, a in cleaned if s == "buy"]
    raw_sells = [(p, a) for s, p, a in cleaned if s == "sell"]
    if not raw_buys or not raw_sells:
        return None
    bids = _filter_small(raw_buys, min_xmr)
    asks = _filter_small(raw_sells, min_xmr)
    if not bids or not asks:
        return None
    bid, ask = max(bids), min(asks)
    # Haveno crypto offers can carry inverted side labels. Read the book both
    # ways and keep the reading whose best bid/ask cross least; only then apply
    # the small-cross tolerance, so it is always measured at the top of the book
    # (never between the outer edges of a mislabelled book).
    swapped = False
    if allow_swap:
        alt_bid, alt_ask = max(asks), min(bids)
        if alt_bid / alt_ask < bid / ask:
            bid, ask = alt_bid, alt_ask
            raw_buys, raw_sells = raw_sells, raw_buys
            swapped = True
    if bid > ask * (1 + max_cross):
        return None
    if swapped:
        cleaned = [("sell" if s == "buy" else "buy", p, a) for s, p, a in cleaned]
    levels[:] = cleaned
    return {
        "bid": bid,
        "ask": ask,
        "mid": (bid + ask) / 2,
        "bid_count": len(raw_buys),
        "ask_count": len(raw_sells),
    }


def fetch_offers(address: str, password: str, currency: str, timeout: float = 15.0) -> list[dict[str, Any]]:
    """GetOffers for both directions of one currency, as plain dicts."""
    if STUB_DIR not in sys.path:
        sys.path.insert(0, STUB_DIR)
    import grpc  # noqa: WPS433 (optional dependency, only on the Pi)
    import grpc_pb2  # generated by setup-haveno.sh
    import grpc_pb2_grpc
    from google.protobuf.json_format import MessageToDict

    metadata = (("password", password),)
    out: list[dict[str, Any]] = []
    with grpc.insecure_channel(address) as channel:
        stub = grpc_pb2_grpc.OffersStub(channel)
        for direction in ("BUY", "SELL"):
            reply = stub.GetOffers(
                grpc_pb2.GetOffersRequest(direction=direction, currency_code=currency),
                metadata=metadata, timeout=timeout)
            for offer in reply.offers:
                out.append(MessageToDict(offer, preserving_proto_field_name=True))
    return out


def fetch_offers_by_currency(
    address: str,
    password: str,
    currencies: tuple[str, ...] | list[str],
    timeout: float = 15.0,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch all requested Haveno markets in a single GetOffers RPC call.

    Haveno's mainnet GrpcOffersService enforces a 3-calls/second rate meter on
    GetOffers and scans the entire offer book on every call. An unfiltered
    GetOffers(direction='', currency_code='') returns the whole book in one RPC,
    avoiding rate-limit errors and cutting daemon CPU work by ~12x.
    """
    if STUB_DIR not in sys.path:
        sys.path.insert(0, STUB_DIR)
    import grpc  # noqa: WPS433 (optional dependency, only on the Pi)
    import grpc_pb2
    import grpc_pb2_grpc
    from google.protobuf.json_format import MessageToDict

    wanted = {c.upper(): c for c in currencies if c}
    grouped: dict[str, list[dict[str, Any]]] = {c: [] for c in wanted.values()}
    metadata = (("password", password),)
    with grpc.insecure_channel(address) as channel:
        stub = grpc_pb2_grpc.OffersStub(channel)
        reply = stub.GetOffers(
            grpc_pb2.GetOffersRequest(direction="", currency_code=""),
            metadata=metadata,
            timeout=timeout,
        )
        for offer in reply.offers:
            d = MessageToDict(offer, preserving_proto_field_name=True)
            c1 = str(d.get("counter_currency_code") or "").upper()
            c2 = str(d.get("base_currency_code") or "").upper()
            canon = wanted.get(c1) or wanted.get(c2)
            if canon is not None:
                grouped[canon].append(d)
    return grouped


RESUMED = re.compile(r"\bre-?enabl(?:es|ed|ing)\b|\bresume[sd]\b|\btrading is (?:back|live|open)\b")
NOT_YET = re.compile(r"\b(?:until|once|when|will|not|before|after (?:it|trading) (?:is|resumes))\b")


def alert_means_halt(message: str) -> bool:
    """True when a network alert says trading is halted or suspended.

    An alert announcing that trading is back ("re-enables trading after it was
    halted") is not a halt; "halted until it is re-enabled" still is. Display only.
    """
    text = str(message or "").lower()
    if "halt" not in text and "suspend" not in text:
        return False
    for sentence in re.split(r"(?:[.!?](?=\s|$)|\n)", text):
        if RESUMED.search(sentence) and not NOT_YET.search(sentence):
            return False
    return True


def fetch_alert(address: str, password: str, timeout: float = 15.0) -> dict[str, Any]:
    """The network alert the local daemon currently holds ({} when none).

    Read only: one small Notifications.GetAlert call. Keys when present:
    message, version, is_update_info, is_pre_release_info.
    """
    if STUB_DIR not in sys.path:
        sys.path.insert(0, STUB_DIR)
    import grpc  # noqa: WPS433 (optional dependency, only on the Pi)
    import grpc_pb2
    import grpc_pb2_grpc
    from google.protobuf.json_format import MessageToDict

    with grpc.insecure_channel(address) as channel:
        stub = grpc_pb2_grpc.NotificationsStub(channel)
        reply = stub.GetAlert(grpc_pb2.GetAlertRequest(), metadata=(("password", password),), timeout=timeout)
    if not reply.HasField("alert"):
        return {}
    return MessageToDict(reply.alert, preserving_proto_field_name=True)
