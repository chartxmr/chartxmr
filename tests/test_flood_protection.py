"""Made-up addresses must not make the server build and send whole pages again and again."""
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app

ROOT = Path(__file__).resolve().parents[1]
client = TestClient(app.app, follow_redirects=False, base_url="https://www.chartxmr.com")


@pytest.mark.parametrize("asked,plain", [
    ("/?x=1", "/"), ("/?utm_source=a&fbclid=b", "/"), ("/quotes?_=17", "/quotes"), ("/status.json?a", "/status.json"),
    ("/candles?x=1", "/candles?limit=10000"), ("/candles?limit=37", "/candles?limit=10000"), ("/candles?unit=BTC&z=1", "/candles?limit=10000&unit=btc"),
    ("/pages.css?v=123", "/pages.css"), ("/fonts/Geist-Variable.woff2?x=1", "/fonts/Geist-Variable.woff2"), ("/api/thorchain/xmr-pool?x=1", "/api/thorchain/xmr-pool"),
    ("/embed?accept_terms=yes&junk=1", "/embed?accept_terms=yes"), ("/embed?accept_terms=yes&accept_terms=no", "/embed?accept_terms=no"),
    ("/embed?accept_terms=yes&unit=btc&unit=usd&tf=9z", "/embed?accept_terms=yes&unit=btc"),
])
def test_junk_is_sent_to_the_plain_address(asked, plain):
    r = client.get(asked)
    assert r.status_code == 308 and r.headers["location"] == plain and not r.content
    assert app.clean_query(*(plain + "?").split("?")[:2]) == (plain + "?").split("?")[1], "a plain address must not redirect again"


@pytest.mark.parametrize("path", ["/embed?accept_terms=yes&unit=btc&tf=1w&style=candles", "/embed?unit=BTC&accept_terms=yes", "/pages.css?v=8", "/favicon.ico?v=14", "/api/v1/price?accept_terms=yes&_=5"])
def test_real_addresses_are_untouched(path):
    assert client.get(path).status_code != 308


def test_every_address_the_site_itself_uses_is_plain():
    text = "".join((ROOT / f).read_text() for f in ("dashboard.html", "app.py", *(str(p.relative_to(ROOT)) for p in (ROOT / "pages").glob("*.html"))))
    for path, query in set(re.findall(r'["\'(](/[\w./-]+)\?(v=\d+)', text)):
        assert app.clean_query(path, query) == query, path
    for q in ("limit=10000", "limit=10000&unit=btc", "limit=10000&unit=usd", "unit=usd", "unit=btc"):
        assert app.clean_query("/candles", q) == q


def test_it_never_redirects_to_another_site():
    for path in ("//evil.example?x=1", "/\\evil.example?x=1", "/%5Cevil.example?x=1", "/nothing?x=1"):
        r = client.get("https://www.chartxmr.com" + path)
        assert r.status_code == 404 and "location" not in r.headers, path


def test_uploads_are_untouched():
    assert client.post("/api/ingest/bisq?x=1", json={}).status_code == 401

