"""One example per source, from the raw data it sends to the price, worked out by hand."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app
import basicswap_pusher as bp
import thorchain_watch as tw


def _reader():
    spec = importlib.util.spec_from_file_location("bisq_node_reader", ROOT / "deploy/bisq-node/bisq_node_reader.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_basicswap():
    # rate = coin_to per coin_from. A maker selling XMR at 0.0082 BTC, and one paying BTC who wants 125 XMR per BTC
    # (a bid of 1/125 = 0.0080). Middle: 0.0081.
    offers = [{"offer_id": "a", "coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.00820000", "amount_from": "5", "amount_to": "0.041"},
              {"offer_id": "b", "coin_from": "Bitcoin", "coin_to": "Monero", "rate": "125", "amount_from": "0.04", "amount_to": "5"}]
    snap, _, _ = bp.normalize(offers)
    assert snap["btc_per_xmr"] == pytest.approx(0.0081)


def test_bisq():
    # Prices and amounts are scaled by 10^8. Best buy 0.0079, best sell 0.0083: middle 0.0081.
    r = _reader()
    def o(code, side, price, amount):
        return {"currencyCode": code, "primaryMarketDirection": side, "primaryMarketPrice": round(price * 1e8), "primaryMarketAmount": round(amount * 1e8)}
    raw = [o("XMR", "BUY", .0079, 3), o("XMR", "BUY", .0078, 3), o("XMR", "SELL", .0083, 3), o("XMR", "SELL", .0084, 3)]
    assert bp.normalize_bisq({"xmr_btc": r.market_book(raw, "XMR")})["btc_per_xmr"] == pytest.approx(0.0081)
    # BTC/USD: middle of the median buy (44,000) and the median sell (46,000).
    usd = [o("USD", "BUY", p, 1) for p in (43000, 44000, 45000)] + [o("USD", "SELL", p, 1) for p in (45500, 46000, 47000)]
    assert r.btc_usd_mid(r.market_book(usd, "USD")) == pytest.approx(45000)
    # Tiny sells at a markup and an absurd price don't move it.
    extra = [o("USD", "SELL", p, .001) for p in (50000, 51000, 52000, 53000)] + [o("USD", "BUY", 400000, 1)]
    assert r.btc_usd_mid(r.market_book(usd + extra, "USD")) == pytest.approx(45000)
    # With too few larger sells, the small ones still count: median of 45,500 / 46,000 / 50,000.
    thin = usd[:5] + [o("USD", "SELL", 50000, .001)]
    assert r.btc_usd_mid(r.market_book(thin, "USD")) == pytest.approx((44000 + 46000) / 2)
    # Under 3 offers on a side there is no rate.
    assert r.btc_usd_mid(r.market_book(usd[:5], "USD")) is None


def test_retoswap():
    # Amounts are in piconero (10^12 per XMR). USD middle (360 + 380) / 2 = 370.
    def o(side, price, xmr):
        return {"direction": side, "price": str(price), "amount": str(int(xmr * 1e12)), "state": "AVAILABLE", "is_activated": True}
    snaps = bp.normalize_haveno_book({"USD": [o("BUY", 360, 2), o("BUY", 355, 2), o("SELL", 380, 2), o("SELL", 385, 2)],
                                      "BTC": [o("BUY", .0080, 2), o("BUY", .0079, 2), o("SELL", .0082, 2), o("SELL", .0083, 2)]})
    by = {s["pair"]: s for s in snaps}
    assert by["XMR/USD"]["usd_price"] == pytest.approx(370)
    assert by["XMR/BTC"]["btc_per_xmr"] == pytest.approx(0.0081)


def test_eigenwallet():
    # Prices are satoshis per XMR. Two lowest: 820,000 and 830,000, so 0.00825.
    makers = [{"price": p, "maxSwapAmount": 5_000_000, "version": "5.1.0", "testnet": False} for p in (830000, 820000, 900000)]
    snap, _, _ = bp.normalize_eigenwallet(makers)
    assert snap["btc_per_xmr"] == pytest.approx(0.00825)


def test_thorchain():
    # 100 XMR against 81,000 RUNE is 810 RUNE per XMR. 10 BTC against 1,000,000 RUNE is 100,000 RUNE per BTC.
    # 810 / 100,000 = 0.0081 BTC per XMR.
    s = 100_000_000
    xmr = {"asset": "XMR.XMR", "status": "Available", "balance_asset": str(100 * s), "balance_rune": str(81_000 * s)}
    btc = {"asset": "BTC.BTC", "status": "Available", "balance_asset": str(10 * s), "balance_rune": str(1_000_000 * s)}
    assert tw.btc_per_xmr(xmr, btc) == pytest.approx(0.0081)


def test_final_average_and_outlier():
    # 0.0081, 0.0082 and 0.0083 average 0.0082. A fourth source at 0.0095 is over 5% from the median and is left out.
    kept, out = app.split_outlier_venues({"a": .0081, "b": .0082, "c": .0083, "d": .0095})
    assert [x["provider"] for x in out] == ["d"]
    assert app.reference_price(kept.values()) == pytest.approx(0.0082)
