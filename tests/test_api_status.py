"""Health, the API status address and the record of times without a price."""
import asyncio
import hashlib
import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

import app
import basicswap_pusher as bp


def agg(prices, age=20):
    """An aggregator whose price rests on these {source: price}."""
    now = datetime.now(timezone.utc); t = (now - timedelta(seconds=age)).isoformat()
    usd = sum(prices.values()) / len(prices) if prices else None
    rec = {"received_at": t, "quote": {"provider": "x"}}
    return SimpleNamespace(last=t, quotes=[{"provider": n} for n in prices], pi_basicswap=rec, pi_eigenwallet=None, pi_haveno=None, pi_bisq=None,
        payload=lambda: {"price_read_at": t if prices else None, "benchmark": {"price": usd, "price_btc": usd and usd / 50000,
            "venue_contributors": [{"provider": n, "price": p, "price_btc": p / 50000} for n, p in prices.items()]}})


def client(monkeypatch, a):
    monkeypatch.setattr(app, "A", a); monkeypatch.setattr(app, "quotes_stale", lambda: False)
    monkeypatch.setitem(app.API_OUTAGES, "rows", None)
    return TestClient(app.app)


def test_health_fails_when_the_api_has_no_price(monkeypatch):
    ok = client(monkeypatch, agg({"Bisq": 400, "Haveno": 402})).get("/health")
    assert ok.status_code == 200 and ok.json()["status"] == "ok" and ok.json()["sources"] == 2
    # One source still reports, so there is data, but the price API gives no price.
    one = client(monkeypatch, agg({"Bisq": 400})).get("/health")
    assert one.status_code == 503 and one.json()["status"] == "no_price" and one.json()["price"] is False
    assert client(monkeypatch, agg({"Bisq": 400, "Haveno": 402}, age=400)).get("/health").json()["status"] == "stale"


def test_status_says_how_healthy_the_price_is_without_showing_it(monkeypatch):
    r = client(monkeypatch, agg({"Bisq": 400, "Haveno": 402, "Eigenwallet": 404})).get("/api/v1/status")
    b = r.json()
    assert r.status_code == 200 and b["status"] == "ok" and b["price_available"] == {"usd": True, "btc": True}
    assert b["sources"] == {"in_price": 3, "total": 4} and 0 <= b["age_seconds"] < 60 and b["max_age_seconds"] == 600
    assert r.headers["access-control-allow-origin"] == "*" and "s-maxage=15" in r.headers["cache-control"]
    assert "402" not in r.text and "Bisq" not in r.text  # no price and no source by name
    none = client(monkeypatch, agg({"Bisq": 400})).get("/api/v1/status")
    assert none.status_code == 200 and none.json()["status"] == "no_price" and none.json()["updated_at"] is None
    assert client(monkeypatch, agg({})).options("/api/v1/status").status_code == 204


def database(monkeypatch, last_agreed, saved):
    monkeypatch.setattr(app.s, "supabase_url", "https://db.test"); monkeypatch.setattr(app.s, "supabase_service_role_key", "k")

    def answer(req):
        if req.method == "POST":
            saved.append(json.loads(req.content)); return httpx.Response(201)
        if "xmr_api_outages" in req.url.path:
            return httpx.Response(200, json=[{"started_at": "2026-12-24T10:00:00+00:00", "ended_at": "2026-12-24T10:12:30+00:00"}])
        usd = req.url.params["select"].endswith("agreed_usd") and last_agreed
        return httpx.Response(200, json=[{"observed_at": last_agreed.isoformat(), "agreed": "400"}] if usd else [])
    monkeypatch.setattr(app, "C", httpx.AsyncClient(transport=httpx.MockTransport(answer)))


def test_a_stretch_without_a_price_is_saved_when_it_ends(monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0); saved = []
    database(monkeypatch, now - timedelta(minutes=35), saved)
    asyncio.run(app.note_price_back((now - timedelta(minutes=50)).timestamp(), now.isoformat()))
    # The last price stays valid for 10 minutes, so 25 of the 35 minutes were without one.
    assert saved == [{"started_at": app._iso_z(now - timedelta(minutes=25)), "ended_at": app._iso_z(now)}]


def test_nothing_is_saved_while_all_is_well(monkeypatch):
    now = datetime.now(timezone.utc); saved = []
    database(monkeypatch, now - timedelta(minutes=2), saved)
    asyncio.run(app.note_price_back((now - timedelta(seconds=40)).timestamp(), now.isoformat()))
    asyncio.run(app.note_price_back(None, now.isoformat()))  # a new server: another one had a price 2 minutes ago
    assert saved == []


def test_past_stretches_are_listed(monkeypatch):
    database(monkeypatch, datetime.now(timezone.utc), [])
    monkeypatch.setitem(app.API_OUTAGES, "rows", None)
    assert asyncio.run(app.api_outages()) == [{"from": "2026-12-24T10:00:00Z", "to": "2026-12-24T10:12:30Z", "minutes": 12}]


# Everything that decides the price from what the sources list. A change here changes the method, so METHOD_VERSION must change with it: set it to the
# day of the change, then put the new value from the failure message below.
METHOD = {"2026-12-30": "f80d03e64c1abf47"}


def method_hash():
    parts = [app.split_outlier_venues, app.two_agree, app.needs_agreed, app.checked_sources, app.sources_agree, app.reference_price, app.source_weights, app.weighted_price,
             app.depth_view, app.depth_totals, app.basicswap_dollar_price,
             app.lone_rate_ok, app.rates_agree, app.combine_btc_usd, app.requote_at, bp.without_small_offers, bp.without_far_offers, bp.book_rule,
             bp.sell_only_price, bp.dollar_book, bp.normalize_eigenwallet, bp.normalize_haveno_book, bp.normalize_bisq]
    limits = [app.WEIGHT_LIMIT, app.DEPTH_MAX_PCT, app.OUTLIER_MAX_DEVIATION, app.SINGLE_SOURCE_LIMIT, app.BRIDGE_FRESHNESS_SECONDS, app.BTCUSD_SMOOTH_MINUTES, app.RATE_MAX_AGE_MINUTES,
              app.BTCUSD_AGREE, app.RATE_ALONE_LIMIT, app.DOLLAR_BOOK_MIN_WITH_BTC, app.s.thorchain_min_xmr]
    return hashlib.sha256(("".join(inspect.getsource(f) for f in parts) + repr(limits)).encode()).hexdigest()[:16]


def test_health_judges_the_readings_after_the_refresh_it_starts(monkeypatch):
    # A server that was idle for a while still holds an old reading when the request comes in, and reads the newest one before it answers.
    a = agg({"Bisq": 400, "Haveno": 402}, age=400); c = client(monkeypatch, a)

    async def refresh(due, wait):
        a.pi_basicswap["received_at"] = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(app, "refresh_if", refresh)
    r = c.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["data_age_seconds"] < 5


def test_health_looks_for_a_newer_saved_reading_before_it_says_stale(monkeypatch):
    async def saved(): return {"received_at": datetime.now(timezone.utc).isoformat()}
    c = client(monkeypatch, agg({"Bisq": 400, "Haveno": 402}, age=400))
    assert c.get("/health").status_code == 503
    monkeypatch.setattr(app, "supabase_latest_bisq", saved)
    assert c.get("/health").json()["status"] == "ok"


def test_the_method_version_follows_the_price_rules():
    assert METHOD == {app.METHOD_VERSION: method_hash()}


def test_the_alarm_needs_no_key_and_names_no_one():
    w = (Path(app.__file__).parent / ".github/workflows/price-alarm.yml").read_text()
    assert "secrets." not in w and "@" not in w and "/health" in w and "actions: read" in w


def test_health_answers_monitors_that_ask_without_a_body(monkeypatch):
    ok = client(monkeypatch, agg({"Bisq": 400, "Haveno": 402})).head("/health")
    assert ok.status_code == 200 and ok.content == b""
    assert client(monkeypatch, agg({"Bisq": 400})).head("/health").status_code == 503
