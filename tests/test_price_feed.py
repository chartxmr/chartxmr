"""Public price feed and embed: the average only, never stale, and only those two addresses are open to other sites."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient
import app

NOW = datetime(2026, 12, 23, 1, tzinfo=timezone.utc)


def agg(age, price=400.1234, btc=0.0045123456, now=NOW):
    t = (now - timedelta(seconds=age)).isoformat()
    return SimpleNamespace(payload=lambda: {"bridge_latest": t, "timestamp": t, "benchmark": {"price": price, "price_btc": btc,
        "venue_contributors": [{"provider": "Haveno", "price": 401}, {"provider": "Bisq", "price": 399}]}})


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
    assert "x-frame-options" not in e.headers and "frame-ancestors *" in e.headers["content-security-policy"]
    assert "localStorage" not in e.text and "document.cookie" not in e.text
    for path in ("/", "/terms", "/developers", "/privacy", "/robots.txt"):
        h = c.get(path).headers
        assert h["x-frame-options"] == "DENY" and "access-control-allow-origin" not in h, path


def test_terms_cover_the_feed():
    t = (app.PAGES_DIR / "terms.html").read_text()
    assert "/api-terms" in t and "/api/v1/price" in t and "/embed" in t
    a = (app.PAGES_DIR / "api-terms.html").read_text()
    assert "accept_terms=yes" in a and "7. No liability" in a and "without warranty of any kind" in a
    assert "accept_terms" in (app.PAGES_DIR / "embed.html").read_text()
