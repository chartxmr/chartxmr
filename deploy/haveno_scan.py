"""Read-only scan of the local Haveno (RetoSwap) client: which XMR markets have
offers, how tight they are, and what market price Haveno's own market-based
offers imply. Prints a report; changes nothing.

Run on the Pi:  bash ~/chartxmr/deploy/haveno-scan.sh
"""
from __future__ import annotations

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import haveno_book  # noqa: E402

ADDR = os.environ.get("HAVENO_GRPC", "127.0.0.1:3205")
PW = os.environ.get("HAVENO_API_PASSWORD", "")
CODES = ["USD", "BTC", "USDT-ERC20", "USDT-TRC20", "USDC-ERC20", "DAI-ERC20"]
# Other fiat currencies to check for a usable book (Dec 8 2026: deciding which
# currencies the site can show accurately).
FIAT = ["EUR", "GBP", "CAD", "AUD", "CHF", "JPY", "BRL", "MXN", "ARS", "INR", "NZD",
        "SEK", "NOK", "DKK", "PLN", "CZK", "HUF", "TRY", "ZAR", "NGN", "KRW", "SGD",
        "HKD", "THB", "RUB", "UAH", "COP", "CLP", "PEN", "PHP", "IDR", "VND", "AED"]


# Same as MAX_BOOK_WIDTH in basicswap_pusher.py (Dec 11 2026).
WIDTH_LIMIT = 0.10

def per_xmr(code: str, price: float) -> float:
    # Report every market as "<code> per 1 XMR".
    if code == "BTC":
        return 1 / price if price > 1 else price
    return 1 / price if price < 1 else price


def scan(code: str, offers: list) -> None:
    rows = []
    for o in offers:
        try:
            p = float(o.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if p <= 0:
            continue
        rows.append({
            "dir": str(o.get("direction") or "?"),
            "price": per_xmr(code, p),
            "mkt": bool(o.get("use_market_based_price")),
            "margin": float(o.get("market_price_margin_pct") or 0),
            "method": str(o.get("payment_method_id") or o.get("payment_method_short_name") or "?"),
        })
    if not rows:
        print(f"{code:11s} no offers")
        return
    buys = sorted(r["price"] for r in rows if r["dir"].upper() == "BUY")
    sells = sorted(r["price"] for r in rows if r["dir"].upper() == "SELL")
    mkt = [r for r in rows if r["mkt"]]
    # A market-based offer is priced at Haveno's market price x (1 + margin).
    # Margin may be reported as a fraction (0.02) or a percent (2.0): try both
    # and keep whichever gives the tighter set of implied prices.
    implied = None
    if mkt:
        cands = []
        for scale in (1.0, 100.0):
            vals = [r["price"] / (1 + r["margin"] / scale) for r in mkt if 1 + r["margin"] / scale > 0]
            if vals:
                spread = (max(vals) - min(vals)) / statistics.median(vals)
                cands.append((spread, statistics.median(vals), scale))
        if cands:
            spread, implied, scale = min(cands)
    fmt = (lambda v: f"{v:.6f}") if code == "BTC" else (lambda v: f"{v:,.2f}")
    print(f"{code:11s} offers {len(rows):3d} (buy {len(buys)}, sell {len(sells)}), market-based {len(mkt)}")
    if buys:
        print(f"{'':11s}   buy  offers: best {fmt(max(buys))}  median {fmt(statistics.median(buys))}")
    if sells:
        print(f"{'':11s}   sell offers: best {fmt(min(sells))}  median {fmt(statistics.median(sells))}")
    if implied:
        print(f"{'':11s}   market price implied by market-based offers: {fmt(implied)}  (spread {spread:.2%})")
    methods = sorted({r["method"] for r in rows})
    print(f"{'':11s}   payment methods: {', '.join(methods[:8])}{' ...' if len(methods) > 8 else ''}")


def main() -> None:
    print(f"Haveno client at {ADDR}\n")
    try:  # one GetOffers call for every market (Haveno allows ~3 calls/second)
        books = haveno_book.fetch_offers_by_currency(ADDR, PW, CODES + FIAT)
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {str(exc)[:90]}")
        return
    for code in CODES:
        scan(code, books.get(code) or [])
    dollar = []
    for code in CODES:
        if code != "BTC":
            b = haveno_book.book_midpoint(haveno_book.offer_levels(books.get(code) or [], code))
            if b and b["bid_count"] >= 2 and b["ask_count"] >= 2 and (b["ask"] - b["bid"]) / b["mid"] <= WIDTH_LIMIT:
                dollar.append(b["mid"])
    usd = statistics.median(dollar) if dollar else None
    print("\nBook width under the site's rules (best buy vs best sell after the far and small-offer filters):")
    for code in CODES:
        b = haveno_book.book_midpoint(haveno_book.offer_levels(books.get(code) or [], code))
        if not b:
            print(f"  {code:11s} no usable two-sided book")
            continue
        fmt = (lambda v: f"{v:.6f}") if code == "BTC" else (lambda v: f"{v:,.2f}")
        width = (b["ask"] - b["bid"]) / b["mid"]
        if min(b["bid_count"], b["ask_count"]) < 2:
            verdict = "left out, needs 2 offers per side"
        else:
            verdict = "counts" if width <= WIDTH_LIMIT else f"left out, wider than {WIDTH_LIMIT:.0%}"
        print(f"  {code:11s} bid {fmt(b['bid'])}  ask {fmt(b['ask'])}  width {width:+.2%}  ({b['bid_count']} buy, {b['ask_count']} sell; {verdict})")
    print("\nOther fiat currencies (usable = two-sided book, >=2 offers per side after the site's filters):")
    found = False
    for code in FIAT:
        offers = books.get(code) or []
        if not offers:
            continue
        found = True
        b = haveno_book.book_midpoint(haveno_book.offer_levels(offers, code))
        if b and b["bid_count"] >= 2 and b["ask_count"] >= 2:
            rate = f"  -> {b['mid'] / usd:.4f} {code} per USD" if usd else ""
            print(f"  {code}: USABLE  {len(offers)} offers, bid {b['bid']:,.2f} ask {b['ask']:,.2f} mid {b['mid']:,.2f}{rate}")
        else:
            why = "crossed or one-sided" if not b else f"{b['bid_count']} buy / {b['ask_count']} sell"
            print(f"  {code}: not usable  {len(offers)} offers ({why})")
    if not found:
        print("  none have offers")
    print()
    for code in FIAT:
        if books.get(code):
            scan(code, books[code])
    try:
        sys.path.insert(0, haveno_book.STUB_DIR)
        import grpc
        import grpc_pb2
        import grpc_pb2_grpc
        with grpc.insecure_channel(ADDR) as ch:
            stub = grpc_pb2_grpc.PriceStub(ch)
            print("\nHaveno network market prices (from its price service):")
            for code in ("USD", "BTC"):
                try:
                    r = stub.GetMarketPrice(grpc_pb2.MarketPriceRequest(currency_code=code),
                                            metadata=(("password", PW),), timeout=15)
                    print(f"  {code}: {r.price}")
                except Exception as exc:
                    print(f"  {code}: error {type(exc).__name__}: {str(exc)[:80]}")
    except Exception as exc:
        print(f"\nPrice service not available: {type(exc).__name__}: {str(exc)[:90]}")


if __name__ == "__main__":
    main()
