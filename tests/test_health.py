"""Health, and the version of the price method."""
import asyncio
import hashlib
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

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
    return TestClient(app.app)


def test_health_fails_without_two_agreeing_sources(monkeypatch):
    ok = client(monkeypatch, agg({"Bisq": 400, "Haveno": 402})).get("/health")
    assert ok.status_code == 200 and ok.json()["status"] == "ok" and ok.json()["sources"] == 2
    # One source still reports, so there is data, but there is no agreed price.
    one = client(monkeypatch, agg({"Bisq": 400})).get("/health")
    assert one.status_code == 503 and one.json()["status"] == "no_price" and one.json()["price"] is False
    assert client(monkeypatch, agg({"Bisq": 400, "Haveno": 402}, age=400)).get("/health").json()["status"] == "stale"


# Everything that decides the price from what the sources list. A change here changes the method, so METHOD_VERSION must change with it: set it to the
# day of the change, then put the new value from the failure message below.
METHOD = {"2026-12-30": "76322c83348b81a8"}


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
