import asyncio
import morphit_watch as mw

def o(price, cur="USD", kind="fixed", side="sell", status="live", asset="XMR"):
    pm = {"kind": kind, "price": price} if kind == "fixed" else {"kind": "spread", "percent": 2}
    return {"asset": asset, "side": side, "fiat_currency": cur, "status": status, "price_model": pm}

def test_spread_orders_ignored():
    r = mw.summarize([o(400, kind="spread")] * 5, 3)
    assert r["usable"] is False and r["fixed_usd"] == 0

def test_needs_three_fixed_offers():
    assert mw.summarize([o(400), o(410)], 3)["usable"] is False
    r = mw.summarize([o(400), o(410), o(420, side="buy")], 3)
    assert r["usable"] is True and r["usd"] == 410

def test_btc_and_other_assets_and_dead_orders():
    items = [o(0.008, "BTC")] * 3 + [o(5, asset="BTC"), o(400, status="cancelled")]
    r = mw.summarize(items, 3)
    assert r["btc_per_xmr"] == 0.008 and r["usd"] is None

def test_bad_input_never_raises():
    assert mw.summarize(None, 3)["usable"] is False
    assert mw.summarize([{"asset": "XMR", "price_model": {"kind": "fixed", "price": "x"}, "fiat_currency": "USD"}], 1)["usable"] is False

def test_adapter_off_by_default():
    import app
    assert app.s.morphit_enabled is False
    a = app.Morphit(); a.at = 1e18; a.cache = {"usable": True, "usd": 405.0, "fixed_usd": 4}
    q = asyncio.run(a.fetch())
    assert q[0]["provider"] == "Morphit" and q[0]["pair"] == "XMR/USD" and q[0]["last"] == 405.0
