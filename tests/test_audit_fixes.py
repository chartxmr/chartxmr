"""Single offers stay on the node machine, and public headers and /lite match what the site says."""
import asyncio
import json

import app
import basicswap_pusher as bp
import thorchain_watch
from fastapi.testclient import TestClient

client = TestClient(app.app)  # no "with": startup tasks and network reads stay off


def test_pusher_sends_no_single_offers_or_maker_ids():
    offers = [{"offer_id": f"offer-secret-{i}", "coin_from": "Monero", "coin_to": "Bitcoin", "rate": r,
               "amount_from": "2", "amount_to": str(2 * float(r))} for i, r in enumerate(("0.0055", "0.0056"))]
    offers += [{"offer_id": f"offer-secret-b{i}", "coin_from": "Bitcoin", "coin_to": "Monero", "rate": str(1 / r),
                "amount_from": str(2 * r), "amount_to": "2"} for i, r in enumerate((0.0053, 0.0054))]
    makers = [{"peerId": f"peer-secret-{i}", "price": 550000 + i, "minSwapAmount": 1, "maxSwapAmount": 5000000,
               "testnet": False, "version": "5.0.0"} for i in range(3)]
    a, b = bp.normalize(offers)[0], bp.normalize_eigenwallet(makers)[0]
    assert a and b and a["matched_offers"] == 4 and b["maker_count"] == 3
    assert "secret" not in json.dumps([a, b])


def test_site_drops_samples_an_older_pusher_still_sends(monkeypatch):
    saved = []

    async def keep(record):
        saved.append(record)
        return True

    async def rate():
        return 70000.0

    async def nothing(*a, **k):
        return None

    monkeypatch.setattr(app.s, "basicswap_ingest_key", "k")
    monkeypatch.setattr(app, "supabase_store_basic_swap", keep)
    monkeypatch.setattr(app, "supabase_store_eigenwallet", keep)
    monkeypatch.setattr(app, "btc_usd_reference", rate)
    monkeypatch.setattr(app, "store", nothing)
    monkeypatch.setattr(app, "refresh_after_ingest", nothing)
    for path, key in (("basicswap", "offers_sample"), ("eigenwallet", "makers_sample")):
        r = client.post(f"/api/ingest/{path}", headers={"X-API-Key": "k"},
                        json={"pair": "XMR/BTC", "btc_per_xmr": 0.0055, key: [{"peer_id": "secret", "offer_id": "secret"}]})
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
    assert len(saved) == 2 and "secret" not in json.dumps(saved)


def test_outbound_links_send_no_referrer():
    assert client.get("/terms").headers["referrer-policy"] == "no-referrer"


def test_thorchain_status_is_cached_and_reads_upstream_once(monkeypatch):
    calls = []

    async def fetch(*a):
        calls.append(1)
        return {"live": False, "usable": False, "why": "test"}

    monkeypatch.setattr(thorchain_watch, "fetch_price", fetch)
    monkeypatch.setattr(app, "THOR_POOL", {"at": 0.0, "rec": None, "lock": asyncio.Lock()})
    for i in range(5):
        r = client.get(f"/api/thorchain/xmr-pool?x={i}")
        assert r.status_code == 200 and r.json()["in_price"] is False
        assert "s-maxage=60" in r.headers["cache-control"]
    assert len(calls) == 1


def _quotes():
    liq = {"bid_xmr": 5, "ask_xmr": 5, "bid_xmr_5pct": 5, "ask_xmr_5pct": 5}
    c = [{"provider": "BasicSwap", "price": 384.0, "price_btc": 0.0055, "native_pair": "XMR/BTC"},
         {"provider": "Haveno", "price": 380.0, "price_btc": None, "native_pair": "XMR/USD"}]
    return {"bridge_latest": app.ts(), "quotes": [{"provider": x["provider"], "status": "ok", "extra": {}} for x in c],
            "benchmark": {"price": 382.0, "price_btc": 0.0055, "sources": [x["provider"] for x in c], "venue_contributors": c,
                          "p2p_market": {"depth": {"venues": [{"provider": "Haveno", "kind": "orderbook", **liq}]}}}}


def test_lite_shows_price_by_source():
    for unit in ("usd", "btc"):
        html = app._render_lite(_quotes(), [], unit, "1y")
        table = html.split("<h2>Price by source</h2>")[1].split("</table>")[0]
        assert all(n in table for n in ("BasicSwap", "Bisq", "Eigenwallet", "RetoSwap"))
        assert "THORChain" not in table and "Morphit" not in table
        assert "<strong>Haveno</strong>" not in html


def test_lite_shows_how_full_the_thorchain_pool_is():
    q = _quotes()
    q["thorchain_pool"] = {"xmr": 4.27, "min_xmr": 10.0, "state": "filling"}
    assert "Its pool holds 4.2 of the 10 XMR needed to count." in app._render_lite(q, [], "usd", "1y")
    q["thorchain_pool"]["state"] = "halted"
    assert "Trading halted." in app._render_lite(q, [], "usd", "1y")


def test_a_failed_maker_list_read_is_not_described_in_the_answer(monkeypatch):
    async def saved(name):
        return {"age": app.SUPABASE_CACHE_SERVE_SECONDS + 5, "quote": app.quote("Eigenwallet", "XMR/BTC", last=0.0055, extra={})}

    async def fails(self, failures):
        failures.append("ConnectError: internal-address.example")

    monkeypatch.setattr(app, "supabase_latest_venue_quote", saved)
    monkeypatch.setattr(app.Eigenwallet, "fetch_live", fails)
    q = asyncio.run(app.Eigenwallet().fetch())[0]
    assert q["extra"]["cached_fallback"] is True
    assert "internal-address" not in json.dumps(app.public_quote(q))


def test_lite_in_btc_counts_the_sources_with_a_btc_price():
    q = _quotes()  # BasicSwap has a BTC price, RetoSwap only a dollar price
    assert "2 of 4 sources" in app._render_lite(q, [], "usd", "1y")
    assert "1 of 4 sources" in app._render_lite(q, [], "btc", "1y")
