"""With fewer than three sources, the last price two of them agreed on decides who counts."""
import asyncio
from datetime import datetime, timezone

import pytest

import app

C = app.checked_sources
SAVED = {}


def kept(prices, agreed=None):
    return sorted(C(prices, agreed)[0])


def test_three_or_more_sources_are_unchanged():
    p = {"Bisq": 380, "BasicSwap": 384, "Eigenwallet": 230}
    assert C(p, 384) == app.split_outlier_venues(p) and kept(p, 230) == ["BasicSwap", "Bisq"]


def test_two_sources():
    assert kept({"Bisq": 380, "Eigenwallet": 395}, 200) == ["Bisq", "Eigenwallet"]  # 3.9% apart: both count
    assert kept({"Bisq": 384, "Eigenwallet": 230}, 385) == ["Bisq"]
    assert kept({"Bisq": 384, "Eigenwallet": 500}, 385) == ["Bisq"]
    assert kept({"Bisq": 350, "Eigenwallet": 300}, 385) == ["Bisq"]  # 9.1% down: still inside the limit for one source


def test_a_second_source_never_loosens_the_limit_for_one():
    # Two that disagree leave one unconfirmed source, so it gets the same 10% limit as a source that is alone.
    assert kept({"A": 450}, 400) == [] and kept({"A": 450, "B": 480}, 400) == []
    assert kept({"A": 330, "B": 300}, 385) == []
    assert [x["reason"] for x in C({"A": 450, "B": 480}, 400)[1]] == ["last_agreed"] * 2
    assert kept({"A": 0.0095, "B": 0.0102}, 0.0082) == []  # the same in BTC
    assert kept({"A": 450, "B": 455}, 400) == ["A", "B"]  # two that agree confirm a big move at once


def test_one_left_of_three_or_more_gets_the_limit_for_one():
    p = {"A": 90, "B": 100, "C": 110}  # nothing confirms the middle one
    assert kept(p, 104) == ["B"] and kept(p, 60) == [] and kept(p) == []
    why = {x["provider"]: x.get("reason") for x in C(p, 60)[1]}
    assert why == {"A": None, "B": "last_agreed", "C": None}
    assert {x["provider"]: x.get("reason") for x in C(p)[1]}["B"] == "no_agreed"
    assert kept({"A": 0.007, "B": 0.008, "C": 0.009}, 0.0095) == []  # the same in BTC
    assert kept({"A": 80, "B": 90, "C": 100, "D": 110, "E": 120}, 60) == []
    assert kept({"A": 99, "B": 100, "C": 130}, 60) == ["A", "B"]  # two that agree still confirm a big move at once


def test_one_source():
    assert kept({"Eigenwallet": 392}, 385) == ["Eigenwallet"]
    assert kept({"Eigenwallet": 230}, 385) == [] and kept({"Eigenwallet": 500}, 385) == []
    _, out = C({"Eigenwallet": 230}, 385)
    assert out[0]["reason"] == "last_agreed" and out[0]["provider"] == "Eigenwallet"


def test_nothing_on_record_means_nothing_unconfirmed_counts():
    assert kept({"Eigenwallet": 392}) == [] and kept({"Bisq": 384, "Eigenwallet": 230}, None) == []
    assert C({"Eigenwallet": 392})[1][0]["reason"] == "no_agreed"
    assert kept({"Bisq": 384, "Eigenwallet": 390}) == ["Bisq", "Eigenwallet"]  # two that agree confirm each other
    assert C({}, 385) == ({}, [])


@pytest.fixture
def site(monkeypatch):
    async def none(*a, **k): return None
    async def rate(): return 48000.0
    async def saved(): return dict(SAVED)
    SAVED.clear()
    for n in ("supabase_latest_basic_swap", "supabase_latest_eigenwallet", "supabase_latest_haveno", "supabase_latest_bisq", "store"):
        monkeypatch.setattr(app, n, none)
    monkeypatch.setattr(app, "btc_usd_reference", rate); monkeypatch.setattr(app, "supabase_last_agreed", saved)

    def price(a, **btc):
        now = datetime.now(timezone.utc).isoformat()
        for n in ("Bisq", "BasicSwap", "Eigenwallet"):
            b = btc.get(n)
            q = b and app._bridge_quote(n, b * 48000, b, {"btc_per_xmr": b, "native_pair": "XMR/BTC", "persisted_by_ingest": True, "received_at": now, "feed": app.BISQ_NODE_FEED})
            setattr(a, "pi_" + n.lower(), {"received_at": now, "quote": q} if b else None)
        asyncio.run(a.refresh())
        names = sorted(c["provider"] for c in a.contributors if c["price"])
        body = app.price_feed_body(a)
        # The site may show one source; the price API never does.
        assert len(body["sources"]) != 1 and (len(names) >= 2 or body["usd"] is None)
        return a.benchmark and round(a.benchmark, 2), a.benchmark_btc, names
    a = app.Aggregator(); a.adapters = []
    return a, price


def test_fake_sellers_cannot_set_the_price_when_the_others_are_gone(site):
    a, price = site
    assert price(a, Bisq=.008, BasicSwap=.008, Eigenwallet=.00805)[0] == 384.8
    assert price(a, Bisq=.008, Eigenwallet=.0048) == (384.0, .008, ["Bisq"])
    assert price(a, Eigenwallet=.0048) == (None, None, [])
    assert price(a, Eigenwallet=.00805)[0] == 386.4
    assert price(a, Bisq=.0079, BasicSwap=.0081)[2] == ["BasicSwap", "Bisq"]


def test_one_source_cannot_walk_the_price_away_in_small_steps(site):
    a, price = site
    start = price(a, Bisq=.008, BasicSwap=.008, Eigenwallet=.008)[0]; b = .008
    for _ in range(20):
        b *= .97; seen = price(a, Eigenwallet=b)[0]
        assert seen is None or seen >= start * .9
    assert seen is None


def test_a_server_that_was_asleep_uses_the_saved_agreed_price(site):
    a, price = site
    SAVED.update({"usd": (384.8, "2026-12-22T20:00:00+00:00"), "btc": (.00802, "2026-12-22T20:00:00+00:00")})
    assert price(a, Eigenwallet=.0048) == (None, None, [])
    assert a.agreed["usd"][0] == 384.8


def test_every_view_treats_one_left_of_three_the_same_way(site):
    a, price = site

    def views():
        q = a.payload(); b = q["benchmark"]; page = app._render_lite(q, [], "usd", "1y")
        return b["price"], b["price_btc"], b["sources"], b["depth"], a.fresh_benchmark, app.price_feed_body(a)["usd"], page
    # Far apart, the middle one is near the last agreed price: it counts alone on the site, and the price API gives none.
    assert price(a, Bisq=.008, BasicSwap=.008)[0] == 384.0
    assert price(a, Bisq=.008, BasicSwap=.0072, Eigenwallet=.0088) == (384.0, .008, ["Bisq"])
    assert views()[2] == ["Bisq"] and views()[4] == 384.0 and views()[5] is None
    # The middle one is far from it: no price anywhere, no bar is saved, no source is in Market depth, and the last agreed price stays.
    assert price(a, Bisq=.0095, BasicSwap=.0085, Eigenwallet=.0105) == (None, None, [])
    usd, btc, sources, depth, bar, feed, page = views()
    assert usd is btc is bar is feed is None and sources == [] and not (depth or {}).get("venues")
    assert "$456" not in page and "Price by source" not in page
    assert {x["provider"]: x.get("reason") for x in a.outliers} == {"Bisq": "last_agreed", "BasicSwap": None, "Eigenwallet": None}
    assert a.agreed["usd"][0] == 384.0


def test_a_server_that_was_asleep_looks_up_the_agreed_price_for_one_left_of_three(site):
    a, price = site
    SAVED.update({"usd": (384.8, "2026-12-22T20:00:00+00:00"), "btc": (.00802, "2026-12-22T20:00:00+00:00")})
    assert price(a, Bisq=.008, BasicSwap=.0072, Eigenwallet=.0088)[2] == ["Bisq"]


def test_an_older_saved_price_never_replaces_a_newer_one(site):
    a, price = site
    price(a, Bisq=.008, BasicSwap=.008)
    SAVED.update({"usd": (200.0, "2020-01-01T00:00:00+00:00")})
    assert price(a, Eigenwallet=.0048)[0] is None and a.agreed["usd"][0] == 384.0


def test_a_failed_lookup_never_shows_an_unconfirmed_price(site, monkeypatch):
    a, price = site

    async def down(): raise RuntimeError("down")
    monkeypatch.setattr(app, "supabase_last_agreed", down)
    assert price(a, Eigenwallet=.00805) == (None, None, [])
    assert price(a, Bisq=.008, Eigenwallet=.0081)[2] == ["Bisq", "Eigenwallet"]
    assert price(a, Eigenwallet=.00805)[0] == 386.4  # this server now has one of its own


def test_the_price_api_needs_two_sources(site):
    a, price = site
    assert price(a, Bisq=.008, BasicSwap=.0081)[2] == ["BasicSwap", "Bisq"] and app.price_feed_body(a)["usd"] == 386.4
    assert price(a, Eigenwallet=.00805)[0] == 386.4  # shown on the site
    body = app.price_feed_body(a)
    assert body["usd"] is None and body["btc"] is None and body["sources"] == [] and body["updated_at"] is None
    a.agreed.clear()  # nothing on record and the two disagree: the API gives no price
    price(a, Bisq=.008, Eigenwallet=.0048)
    assert app.price_feed_body(a)["usd"] is None and app.price_feed_body(a)["btc"] is None
    assert price(a, Bisq=.008, BasicSwap=.0077)[0] and app.price_feed_body(a)["usd"] == 376.8
