import asyncio
import thorchain_watch as tw

S = 100_000_000

def pool(status="Available", xmr=2000, rune=500000, usd=360.5):
    return {"asset": "XMR.XMR", "status": status, "balance_asset": str(int(xmr * S)),
            "balance_rune": str(int(rune * S)), "asset_tor_price": str(int(usd * S))}

def test_no_pool_yet():
    r = tw.parse_pool(None, 1000)
    assert r["usable"] is False and r["live"] is False

def test_staged_pool_not_usable():
    r = tw.parse_pool(pool(status="Staged"), 1000)
    assert r["live"] is False and r["usable"] is False and "Staged" in r["why"]

def test_thin_pool_not_usable():
    r = tw.parse_pool(pool(xmr=150), 1000)
    assert r["live"] is True and r["usable"] is False and r["xmr_depth"] == 150

def test_deep_pool_usable_and_scaled():
    r = tw.parse_pool(pool(), 1000)
    assert r["usable"] is True and r["price_usd"] == 360.5 and r["xmr_depth"] == 2000 and r["rune_depth"] == 500000

def test_bad_numbers_never_raise():
    r = tw.parse_pool({"asset": "XMR.XMR", "status": "Available", "balance_asset": "x", "asset_tor_price": None}, 1000)
    assert r["usable"] is False

class _R:
    def __init__(self, code, data=None): self.status_code = code; self._d = data
    def json(self): return self._d

class _C:
    def __init__(self, resp): self.resp = resp; self.url = None
    async def get(self, url, headers=None): self.url = url; return self.resp

def test_fetch_uses_pool_endpoint_and_404_means_no_pool():
    c = _C(_R(404))
    r = asyncio.run(tw.fetch_pool(c, "https://thornode.example/", "XMR.XMR", 1000))
    assert c.url == "https://thornode.example/thorchain/pool/XMR.XMR" and r["usable"] is False

def test_fetch_without_url():
    assert asyncio.run(tw.fetch_pool(None, "", "XMR.XMR", 1000))["why"] == "THORNODE_URL not set"


# The minimum is a setting; these cases use 10. The site itself uses 100 (last test).
def btcpool(btc=10, rune=6_000_000, status="Available"):
    return {"asset": "BTC.BTC", "status": status, "balance_asset": str(int(btc * S)), "balance_rune": str(int(rune * S))}

def test_btc_price_from_two_pools():
    b = tw.btc_per_xmr(pool(xmr=100, rune=500000), btcpool())
    assert abs(b - (5000 / 600000)) < 1e-12

def test_btc_price_needs_live_btc_pool():
    assert tw.btc_per_xmr(pool(), btcpool(status="Staged")) is None
    assert tw.btc_per_xmr(pool(), None) is None

class _Multi:
    def __init__(self, by_url): self.by = by_url; self.urls = []
    async def get(self, url, headers=None):
        self.urls.append(url)
        v = self.by.get(url)
        if isinstance(v, Exception): raise v
        return v if v is not None else _R(404)

def test_fetch_price_ten_xmr_is_enough_and_falls_back():
    c = _Multi({"https://a/thorchain/pool/BTC.BTC": RuntimeError("dns"),
                "https://b/thorchain/pool/XMR.XMR": _R(200, pool(xmr=10, rune=50000)),
                "https://b/thorchain/inbound_addresses": _R(200, [{"chain": "BTC", "halted": False}, {"chain": "XMR", "halted": False}]),
                "https://b/thorchain/pool/BTC.BTC": _R(200, btcpool())})
    r = asyncio.run(tw.fetch_price(c, ["https://a", "https://b/"], "XMR.XMR", 10))
    assert r["usable"] is True and abs(r["btc_per_xmr"] - round(5000 / 600000, 8)) < 1e-12

def test_fetch_price_below_ten_xmr_not_used():
    c = _Multi({"https://b/thorchain/pool/XMR.XMR": _R(200, pool(xmr=9.5, rune=47500)),
                "https://b/thorchain/pool/BTC.BTC": _R(200, btcpool())})
    r = asyncio.run(tw.fetch_price(c, ["https://b"], "XMR.XMR", 10))
    assert r["usable"] is False and "btc_per_xmr" not in r

def test_app_adapter_adds_quote_only_when_usable():
    import app
    a = app.ThorChain(); a.at = 1e18
    a.cache = {"usable": False}
    assert asyncio.run(a.fetch()) == []
    a.cache = {"usable": True, "btc_per_xmr": 0.0081, "xmr_depth": 12}
    q = asyncio.run(a.fetch())
    assert q[0]["provider"] == "THORChain" and q[0]["pair"] == "XMR/BTC" and q[0]["last"] == 0.0081
    assert app.s.thorchain_min_xmr == 100.0


def test_400_for_xmr_on_working_node_means_no_pool_yet():
    c = _Multi({"https://b/thorchain/pool/BTC.BTC": _R(200, btcpool()), "https://b/thorchain/pool/XMR.XMR": _R(400)})
    r = asyncio.run(tw.fetch_price(c, ["https://b"], "XMR.XMR", 10))
    assert r["usable"] is False and r["why"] == "no XMR pool on THORChain yet" and r["node"] == "b"

def test_all_nodes_down_lists_them():
    c = _Multi({"https://a/thorchain/pool/BTC.BTC": _R(400), "https://b/thorchain/pool/BTC.BTC": RuntimeError("x")})
    r = asyncio.run(tw.fetch_price(c, ["https://a", "https://b"], "XMR.XMR", 10))
    assert "no THORNode answered" in r["why"] and "a: HTTP 400" in r["why"]


def _live(inbound):
    c = _Multi({"https://b/thorchain/pool/XMR.XMR": _R(200, pool(xmr=50, rune=250000)),
                "https://b/thorchain/pool/BTC.BTC": _R(200, btcpool()),
                "https://b/thorchain/inbound_addresses": inbound})
    return asyncio.run(tw.fetch_price(c, ["https://b"], "XMR.XMR", 10))

def test_halted_or_unknown_trading_keeps_the_pool_out():
    btc = {"chain": "BTC", "halted": False}
    assert _live(_R(200, [btc, {"chain": "XMR", "halted": False}]))["usable"] is True
    for bad in ([btc, {"chain": "XMR", "halted": True}],
                [btc, {"chain": "XMR", "halted": False, "chain_trading_paused": True}],
                [{"chain": "BTC", "halted": False, "global_trading_paused": True}, {"chain": "XMR", "halted": False}],
                [{"chain": "BTC", "halted": True}, {"chain": "XMR", "halted": False}],
                [btc], [], {"error": "x"}):
        r = _live(_R(200, bad))
        assert r["usable"] is False and "btc_per_xmr" not in r, bad
    assert _live(_R(500))["usable"] is False
    assert _live(RuntimeError("down"))["usable"] is False
