"""Public price feed and embed: the average only, never stale, and only those two addresses are open to other sites."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient
import app

NOW = datetime(2026, 12, 23, 1, tzinfo=timezone.utc)


def agg(age, price=400.1234, btc=0.0045123456, now=NOW):
    t = (now - timedelta(seconds=age)).isoformat()
    return SimpleNamespace(payload=lambda: {"price_read_at": t, "bridge_latest": t, "timestamp": t, "benchmark": {"price": price, "price_btc": btc,
        "venue_contributors": [{"provider": "Haveno", "price": 401, "price_btc": 0.0045}, {"provider": "Bisq", "price": 399, "price_btc": 0.0045}]}})


def test_feed_has_the_average_and_names_but_no_source_prices():
    b = app.price_feed_body(agg(20), NOW)
    assert (b["usd"], b["btc"], b["sources"]) == (400.12, 0.00451235, ["Bisq", "RetoSwap"])
    assert b["updated_at"] == "2026-12-23T00:59:40Z"
    assert "399" not in str(b) and "401" not in str(b)


def test_old_or_missing_price_is_null():
    for a in (agg(3600), agg(20, None, None)):
        b = app.price_feed_body(a, NOW)
        assert b["usd"] is None and b["btc"] is None and b["updated_at"] is None and b["sources"] == []


def test_only_the_feed_and_embed_are_open(monkeypatch):
    monkeypatch.setattr(app, "A", agg(0, now=datetime.now(timezone.utc))); monkeypatch.setattr(app, "quotes_stale", lambda: False)
    c = TestClient(app.app)
    no = c.get("/api/v1/price")
    assert no.status_code == 403 and "usd" not in no.json() and "api-terms" in no.json()["terms"]
    assert c.get("/api/v1/price?accept_terms=no").status_code == 403
    r = c.get("/api/v1/price?accept_terms=yes")
    assert r.status_code == 200 and r.json()["usd"] == 400.12
    assert r.headers["access-control-allow-origin"] == "*" and r.headers["cross-origin-resource-policy"] == "cross-origin"
    e = c.get("/embed")
    assert "x-frame-options" not in e.headers and "frame-ancestors" not in e.headers["content-security-policy"] and "default-src 'none'" in e.headers["content-security-policy"]
    assert "localStorage" not in e.text and "document.cookie" not in e.text
    assert e.headers["cross-origin-resource-policy"] == "cross-origin"
    for path in ("/", "/terms", "/developers", "/api-terms", "/privacy", "/robots.txt"):
        h = c.get(path).headers
        assert h["x-frame-options"] == "DENY" and "access-control-allow-origin" not in h, path


def test_the_logo_can_be_shown_beside_the_credit():
    b = app.price_feed_body(agg(20), NOW)
    assert b["logo"] == "https://www.chartxmr.com/logo-mark.png"
    c = TestClient(app.app)
    r = c.get("/logo-mark.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.headers["cross-origin-resource-policy"] == "cross-origin"
    assert c.get("/icon-192.png").headers["cross-origin-resource-policy"] == "same-origin"
    for page in ("developers.html", "api-terms.html"):
        assert "ChartXMR logo" in (app.PAGES_DIR / page).read_text()


def test_terms_cover_the_feed():
    t = (app.PAGES_DIR / "terms.html").read_text()
    assert "/api-terms" in t and "/api/v1/price" in t and "/embed" in t
    a = (app.PAGES_DIR / "api-terms.html").read_text()
    assert "accept_terms=yes" in a and "7. No liability" in a and "without warranty of any kind" in a
    assert "accept_terms" in (app.PAGES_DIR / "embed.html").read_text()


def test_browser_checks_and_head_requests_work(monkeypatch):
    monkeypatch.setattr(app, "A", agg(0, now=datetime.now(timezone.utc))); monkeypatch.setattr(app, "quotes_stale", lambda: False)
    c = TestClient(app.app)
    o = c.options("/api/v1/price?accept_terms=yes", headers={"Origin": "https://a.test", "Access-Control-Request-Method": "GET"})
    assert o.status_code == 204 and o.headers["access-control-allow-origin"] == "*" and "GET" in o.headers["access-control-allow-methods"]
    assert c.head("/api/v1/price?accept_terms=yes").status_code == 200


def test_a_failed_refresh_still_serves_a_current_price(monkeypatch):
    a = agg(60, now=datetime.now(timezone.utc))

    async def boom():
        raise RuntimeError("down")

    a.refresh = boom
    monkeypatch.setattr(app, "A", a); monkeypatch.setattr(app, "quotes_stale", lambda: True)
    r = TestClient(app.app).get("/api/v1/price?accept_terms=yes")
    assert r.status_code == 200 and r.json()["usd"] == 400.12


def served(monkeypatch, a, stale, refresh=None):
    async def boom():
        raise RuntimeError("down")

    a.refresh = refresh or boom
    monkeypatch.setitem(app.REFRESH_RETRY, "at", 0.0)
    monkeypatch.setattr(app, "REFRESH_LOCK", asyncio.Lock())
    monkeypatch.setattr(app, "A", a); monkeypatch.setattr(app, "quotes_stale", lambda: stale)
    return TestClient(app.app).get("/api/v1/price?accept_terms=yes")


def test_a_price_that_could_not_be_worked_out_is_an_error_and_never_kept(monkeypatch):
    r = served(monkeypatch, agg(3600, now=datetime.now(timezone.utc)), True)
    assert r.status_code == 503 and r.headers["cache-control"] == "no-store" and r.headers["access-control-allow-origin"] == "*"
    b, ok = r.json(), app.price_feed_body(agg(5, now=datetime.now(timezone.utc)))
    assert b.pop("error") == "unavailable" and set(b) == set(ok)  # the same fields as a normal answer
    assert (b["usd"], b["btc"], b["sources"], b["updated_at"]) == (None, None, [], None) and b["credit"] == ok["credit"]


def test_answers_that_may_soon_be_better_are_kept_only_briefly(monkeypatch):
    now = datetime.now(timezone.utc)
    r = served(monkeypatch, agg(5, None, None, now=now), False)  # worked out, and there is no price
    assert r.status_code == 200 and r.json()["usd"] is None and r.headers["cache-control"] == "public, max-age=0, s-maxage=10"
    r = served(monkeypatch, agg(200, now=now), True)  # the refresh failed, the last price is still current
    assert r.status_code == 200 and r.json()["usd"] == 400.12 and r.headers["cache-control"] == "public, max-age=0, s-maxage=10"
    assert "s-maxage=30" in served(monkeypatch, agg(5, now=now), False).headers["cache-control"]


def test_a_slow_refresh_does_not_hold_the_answer(monkeypatch):
    async def slow():
        await asyncio.sleep(5)

    monkeypatch.setattr(app, "PRICE_FEED_HELD_WAIT_SECONDS", 0.1)  # a current price is in hand
    began = datetime.now(timezone.utc)
    r = served(monkeypatch, agg(60, now=began), True, slow)
    assert r.status_code == 200 and r.json()["usd"] == 400.12 and (datetime.now(timezone.utc) - began).total_seconds() < 3
    monkeypatch.setattr(app, "PRICE_FEED_WAIT_SECONDS", 0.1)  # nothing in hand
    began = datetime.now(timezone.utc)
    r = served(monkeypatch, agg(3600, now=began), True, slow)
    assert r.status_code == 503 and (datetime.now(timezone.utc) - began).total_seconds() < 3


def test_callers_with_a_ten_second_limit_always_get_an_answer():
    assert app.PRICE_FEED_HELD_WAIT_SECONDS < app.PRICE_FEED_WAIT_SECONDS <= 8.5


def test_embed_keeps_the_chart_library_credit():
    e = (app.PAGES_DIR / "embed.html").read_text()
    assert "sessionStorage" not in e
    assert "https://www.tradingview.com/" in e and "TradingView Lightweight Charts" in e


def test_every_accept_terms_value_must_be_yes(monkeypatch):
    monkeypatch.setattr(app, "A", agg(0, now=datetime.now(timezone.utc))); monkeypatch.setattr(app, "quotes_stale", lambda: False)
    c = TestClient(app.app)
    for q in ("", "?accept_terms=", "?accept_terms=YES", "?accept_terms=no&accept_terms=yes", "?accept_terms=yes&accept_terms=no"):
        assert c.get("/api/v1/price" + q).status_code == 403, q
    assert c.head("/api/v1/price").status_code == 403
    assert c.post("/api/v1/price?accept_terms=yes").status_code == 405
    assert c.head("/embed").status_code == 200


def real(last, bisq, read_at="same"):
    iso = lambda s: (NOW - timedelta(seconds=s)).isoformat()
    a = app.Aggregator(); a.benchmark = 400.0; a.benchmark_btc = 0.0045; a.last = iso(last)
    a.price_read_at = iso(last) if read_at == "same" else read_at; a.pi_bisq = {"received_at": iso(bisq)}
    a.contributors = [{"provider": "Bisq", "price": 400.0, "price_btc": 0.0045}, {"provider": "BasicSwap", "price": 400.0, "price_btc": 0.0045}, {"provider": "Eigenwallet", "price": None, "price_btc": 0.0045}]
    return a


def test_a_new_reading_never_makes_an_old_price_look_new():
    b = app.price_feed_body(real(7200, 5), NOW)
    assert b["usd"] is None and b["btc"] is None and b["updated_at"] is None
    b = app.price_feed_body(real(120, 5), NOW)
    assert b["usd"] == 400.0 and b["updated_at"] == "2026-12-23T00:58:00Z"
    assert app.price_feed_body(real(5, 5, None), NOW)["usd"] is None


def test_sources_are_the_ones_in_the_dollar_price():
    assert app.price_feed_body(real(5, 5), NOW)["sources"] == ["BasicSwap", "Bisq"]
    a = real(5, 5); a.benchmark = None; a.contributors[0]["price"] = a.contributors[1]["price"] = None
    assert app.price_feed_body(a, NOW)["sources"] == ["BasicSwap", "Bisq", "Eigenwallet"]


def test_newest_reading_comes_from_the_sources_in_the_price():
    now = NOW.isoformat(); iso = lambda s: (NOW - timedelta(seconds=s)).isoformat()
    f = app.Aggregator._newest_reading
    bridges = {"Bisq": {"received_at": iso(90)}, "BasicSwap": {"received_at": iso(5)}}
    assert f(["Bisq"], bridges, [], now) == iso(90)
    q = [{"provider": "Eigenwallet", "status": "ok", "timestamp": now, "extra": {"served_from_supabase_cache": True, "supabase_observed_at": iso(40)}}]
    assert f(["Bisq", "Eigenwallet"], bridges, q, now) == iso(40)
    assert f([], bridges, q, now) is None
    q = [{"provider": "THORChain", "status": "ok", "timestamp": now, "extra": {"read_at": iso(25)}}]
    assert f(["THORChain"], {}, q, now) == iso(25)


def test_a_price_near_the_limit_is_not_cached():
    assert app.price_feed_cache(app.price_feed_body(agg(560), NOW), NOW) == "no-store"
    assert "s-maxage=30" in app.price_feed_cache(app.price_feed_body(agg(60), NOW), NOW)
    assert "s-maxage=30" in app.price_feed_cache(app.price_feed_body(agg(520), NOW), NOW)
    assert app.price_feed_cache(app.price_feed_body(agg(521), NOW), NOW) == "no-store"


def test_no_other_data_path_is_open_to_other_sites():
    from starlette.requests import Request
    from starlette.responses import Response

    async def answer(_): return Response("{}", media_type="application/json")
    for path in ("/quotes", "/candles", "/status.json", "/lite", "/api/thorchain/xmr-pool"):
        req = Request({"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": [(b"host", b"www.chartxmr.com")], "scheme": "https", "server": ("www.chartxmr.com", 443)})
        h = asyncio.run(app.security_headers(req, answer)).headers
        assert "access-control-allow-origin" not in h and h["cross-origin-resource-policy"] == "same-origin" and h["x-frame-options"] == "DENY", path


def test_deployment_address_sends_visitors_to_the_real_one(monkeypatch):
    monkeypatch.setattr(app, "PREVIEW_DEPLOY", False)
    r = TestClient(app.app, base_url="http://example.vercel.app").get("/api/v1/price?accept_terms=yes", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "https://www.chartxmr.com/api/v1/price?accept_terms=yes"
    page = TestClient(app.app, base_url="http://example.vercel.app").get("/terms", follow_redirects=False)
    assert page.status_code == 308 and page.headers["location"] == "https://www.chartxmr.com/terms"
    assert TestClient(app.app, base_url="http://example.vercel.app").post("/api/ingest/bisq", json={}, follow_redirects=False).status_code != 308
    monkeypatch.setattr(app, "PREVIEW_DEPLOY", True)
    assert TestClient(app.app, base_url="http://example.vercel.app").get("/terms", follow_redirects=False).status_code == 200
