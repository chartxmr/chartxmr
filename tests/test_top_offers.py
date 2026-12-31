"""The highest buy and lowest sell offer: which offers can be shown, and that they are display only."""
from datetime import datetime, timedelta, timezone

import app
import basicswap_pusher as bp

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def source(name, top, age=10, price=400.0):
    q = {"provider": name, "extra": {"liquidity": {"top": top}, "received_at": (NOW - timedelta(seconds=age)).isoformat()}}
    return {"provider": name, "price": price}, q


def across(*items, price=400.0, rate=50000.0):
    return app.top_offers([c for c, _ in items], [q for _, q in items], price, rate, now=NOW)


def test_small_and_far_offers_are_left_out():
    levels = [("buy", 0.0079, 2), ("buy", 0.00795, 0.9), ("sell", 0.0081, 1), ("sell", 0.0070, 50), ("sell", 0.0081, 3)]
    assert bp.top_offers({"BTC": (levels, 0.008)}) == {"BTC": {"buy": [0.0079, 2], "sell": [0.0081, 3]}}
    assert bp.top_offers({"BTC": (levels, None)}) == {}


def test_the_better_source_takes_the_place():
    top = across(source("Bisq", {"BTC": {"buy": [0.0079, 2.0], "sell": [0.00805, 1.5]}}),
                 source("BasicSwap", {"BTC": {"buy": [0.0078, 5.0], "sell": [0.00802, 1.0]}}))
    assert (top["buy"]["provider"], top["buy"]["usd"], top["buy"]["btc"]) == ("Bisq", 395.0, 0.0079)
    assert (top["sell"]["provider"], top["sell"]["usd"], top["sell"]["xmr"]) == ("BasicSwap", 401.0, 1.0)


def test_dollar_offers_are_not_compared_with_btc_offers():
    usd = source("Haveno", {"USD": {"buy": [399.0, 3.0], "sell": [396.0, 2.7]}, "BTC": {"sell": [0.0081, 5.0]}})
    assert across(usd)["buy"] is None and across(usd)["sell"]["btc"] == 0.0081
    assert across(source("Haveno", {"USD": {"sell": [396.0, 2.7]}})) is None


def test_old_readings_far_prices_and_sources_not_in_the_price_are_left_out():
    good = {"BTC": {"sell": [0.00804, 1.0]}}
    assert across(source("Haveno", good, age=200)) is None
    assert across(source("Haveno", {"BTC": {"sell": [0.0074, 1.0]}})) is None
    assert across(source("Haveno", good, price=None)) is None
    assert across(source("Haveno", good), rate=None) is None
    assert across(source("Haveno", good))["buy"] is None


def test_the_server_checks_what_it_is_sent():
    def clean(top):
        return app.clean_liquidity({"ask_xmr": 5, "top": top}).get("top")
    assert clean({"BTC": {"buy": [0.008, 2], "x": [1, 1]}, "EUR": {"buy": [300, 2]}}) == {"BTC": {"buy": [0.008, 2.0]}}
    for bad in ("x", {"BTC": 1}, {"BTC": {"buy": [0.008, 0.5]}}, {"USD": {"sell": [float("nan"), 2]}}, {"USD": {"sell": [400]}}):
        assert clean(bad) is None


def test_dollar_and_btc_offers_reach_the_reading_and_the_price_is_unchanged():
    def offer(side, price, xmr):
        return {"direction": side, "price": price, "amount": xmr * 1e12, "state": "AVAILABLE"}
    usd = [offer("BUY", 395, 2), offer("BUY", 394, 2), offer("SELL", 405, 0.6), offer("SELL", 406, 2)]
    snap = bp.normalize_haveno_book({"USD": usd, "USDT-ERC20": [offer("SELL", 396, 9)]})[0]
    assert snap["liquidity"]["top"] == {"USD": {"buy": [395, 2], "sell": [406, 2]}}
    rows = [{"coin_from": "XMR", "coin_to": "BTC", "rate": r, "amount_from": 2} for r in (0.0081, 0.0082)]
    rows += [{"coin_from": "BTC", "coin_to": "XMR", "rate": 1 / r, "amount_to": 3} for r in (0.0079, 0.0078)]
    got = bp.normalize(rows)[0]
    assert got["liquidity"]["top"] == {"BTC": {"buy": [0.0079, 3], "sell": [0.0081, 2]}} and round(got["btc_per_xmr"], 6) == 0.008
