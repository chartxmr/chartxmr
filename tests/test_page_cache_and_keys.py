"""The CDN answers for pages that only change with a deploy; keys and saves fail safely."""
import importlib.util
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app

ROOT = Path(__file__).resolve().parents[1]
client = TestClient(app.app, follow_redirects=False, base_url="https://www.chartxmr.com")


@pytest.mark.parametrize("path", ["/", "/terms", "/privacy", "/pages.css", "/favicon.ico", "/link-card.png", "/fonts/Geist-Variable.woff2"])
def test_fixed_pages_are_kept_by_the_cdn(path):
    r = client.get(path)
    assert r.status_code == 200
    seconds = int(r.headers["cache-control"].split("s-maxage=")[1].split(",")[0])
    assert seconds >= 86400


def test_main_page_is_never_kept_by_the_browser_and_is_the_same_each_time():
    a, b = client.get("/"), client.get("/")
    assert "max-age=0" in a.headers["cache-control"] and a.content == b.content
    assert a.headers["content-security-policy"] == app.page_csp(a.text) and "__POLICY_VERSION__" not in a.text


def test_redirects_and_missing_pages_are_kept_but_uploads_never():
    assert "s-maxage" in client.get("/?x=1").headers["cache-control"]
    assert "s-maxage" in client.get("/nothing-here").headers["cache-control"]
    assert client.get("/api/nothing-here").headers["cache-control"] == "no-store"
    assert client.post("/api/ingest/bisq", json={}).headers["cache-control"] == "no-store"


@pytest.fixture
def ingest(monkeypatch):
    async def nothing(*args, **kwargs):
        return None
    monkeypatch.setattr(app, "INGEST_FAIL", {})
    monkeypatch.setattr(app.s, "basicswap_ingest_key", "main-key")
    monkeypatch.setattr(app.s, "haveno_ingest_key", "")
    for name in ("store", "refresh_after_ingest", "btc_usd_reference", "supabase_store_bridge", "supabase_store_eigenwallet"):
        monkeypatch.setattr(app, name, nothing)
    return lambda venue, key, body: client.post("/api/ingest/" + venue, headers={"X-API-Key": key}, json=body)


HAVENO = {"pair": "XMR/USD", "usd_price": 390.0}
EIGEN = {"pair": "XMR/BTC", "btc_per_xmr": 0.008}


def test_haveno_can_have_its_own_key(ingest, monkeypatch):
    assert ingest("haveno", "main-key", HAVENO).status_code == 200
    monkeypatch.setattr(app.s, "haveno_ingest_key", "haveno-key")
    assert ingest("haveno", "haveno-key", HAVENO).status_code == 200
    assert ingest("haveno", "main-key", HAVENO).status_code == 401
    for venue in ("bisq", "eigenwallet", "basicswap"):
        assert ingest(venue, "haveno-key", EIGEN).status_code == 401
    assert ingest("eigenwallet", "main-key", EIGEN).status_code == 200


def test_oversized_upload_is_refused(ingest):
    assert ingest("haveno", "main-key", {**HAVENO, "x": "a" * app.INGEST_MAX_BYTES}).status_code == 413


def test_a_failed_save_keeps_the_reading(ingest, monkeypatch):
    async def down(*args):
        raise RuntimeError("down")
    agg = app.Aggregator()
    monkeypatch.setattr(app, "A", agg)
    monkeypatch.setattr(app, "supabase_store_bridge", down)
    monkeypatch.setattr(app, "supabase_store_eigenwallet", down)
    assert ingest("haveno", "main-key", HAVENO).status_code == 503 and agg.pi_haveno["quote"]["last"] == 390.0
    assert ingest("eigenwallet", "main-key", EIGEN).status_code == 503 and agg.pi_eigenwallet


def test_status_lists_thorchain_only_while_it_has_a_reading():
    cov = {"now": {}}
    q = {"quotes": [{"provider": "THORChain", "status": "ok", "timestamp": app.ts(), "extra": {}}],
         "benchmark": {"venue_contributors": [{"provider": "THORChain"}]}}
    assert app.status_payload(q, cov)["now"]["THORChain"]["state"] == "ok"
    q["benchmark"] = {"outliers_excluded": [{"provider": "THORChain"}]}
    assert app.status_payload(q, cov)["now"]["THORChain"]["state"] == "warn"
    assert "THORChain" not in app.status_payload({"quotes": []}, cov)["now"]


def test_tor_gateway_serves_a_limited_number_at_once(monkeypatch):
    spec = importlib.util.spec_from_file_location("onion_proxy_limit", ROOT / "deploy/onion/onion_proxy.py")
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    monkeypatch.setattr(proxy, "MAX_THREADS", 2)
    monkeypatch.setattr(proxy, "fetch_cached", lambda key, ttl: (time.sleep(.4), (200, {"Content-Type": "text/plain"}, b"ok"))[1])
    server = proxy.BoundedServer(("127.0.0.1", 0), proxy.OnionGatewayHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    import http.client
    got = []

    def ask():
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            c.request("GET", "/")
            got.append(c.getresponse().read())
        except (http.client.HTTPException, OSError):
            got.append(None)
        finally:
            c.close()

    many = [threading.Thread(target=ask) for _ in range(5)]
    [t.start() for t in many], [t.join() for t in many]
    assert got.count(b"ok") == 2 and got.count(None) == 3
    time.sleep(.1)
    ask()  # the places are free again
    server.shutdown()
    server.server_close()
    assert got[-1] == b"ok"


def test_sender_uses_the_separate_haveno_key_only_for_haveno(monkeypatch):
    import basicswap_pusher as bp
    sent = []

    class Answer:
        status_code = 200

    monkeypatch.setattr(bp, "_post_ingest", lambda client, url, body, headers: sent.append((url, headers["X-API-Key"])) or Answer())
    monkeypatch.setattr(bp, "INGEST_KEY", "main")
    monkeypatch.setattr(bp, "HAVENO_INGEST_KEY", "second")
    for path in (bp.HAVENO_INGEST_PATH, bp.BISQ_INGEST_PATH):
        bp.post_snapshot(None, "https://example.org" + path, {}, "x", "y")
    monkeypatch.setattr(bp, "HAVENO_INGEST_KEY", "")
    bp.post_snapshot(None, "https://example.org" + bp.HAVENO_INGEST_PATH, {}, "x", "y")
    assert [k for _, k in sent] == ["second", "main", "main"]


def test_saved_readings_are_fetched_together(monkeypatch):
    import asyncio
    running = {"now": 0, "most": 0}

    async def slow():
        running["now"] += 1
        running["most"] = max(running["most"], running["now"])
        await asyncio.sleep(.02)
        running["now"] -= 1

    for name in ("basic_swap", "eigenwallet", "haveno", "bisq"):
        monkeypatch.setattr(app, "supabase_latest_" + name, slow)
    a = app.Aggregator()
    asyncio.run(asyncio.wait_for(a.refresh(), 60))
    assert running["most"] == 4


def test_every_text_page_leads_back_to_the_chart_and_to_the_others():
    for path in ("/terms", "/privacy"):
        nav = client.get(path).text.split("<nav>")[1].split("</nav>")[0]
        assert nav.startswith('<a class="home" href="/"') and 'class="bk"' in nav
        assert [h for h in ("/terms", "/privacy") if f'<a href="{h}"' in nav] == ["/terms", "/privacy"], path


def test_a_page_header_change_does_not_ask_visitors_to_agree_again(monkeypatch, tmp_path):
    pages = tmp_path / "pages"
    pages.mkdir()
    monkeypatch.setattr(app, "__file__", str(tmp_path / "app.py"))

    def version(header, text):
        for n in ("terms.html", "privacy.html"):
            (pages / n).write_text(header + "<h1>Title</h1>" + text)
        monkeypatch.setattr(app, "_POLICY_VER", None)
        return app.policy_version()

    assert version("one", "a") == version("two", "a") != version("two", "b")
    monkeypatch.setattr(app, "_POLICY_VER", None)


def test_small_fixed_files_are_kept_by_the_host():
    from fastapi.testclient import TestClient
    import app
    c = TestClient(app.app)
    for path, kind in (("/manifest.webmanifest", "application/manifest+json"), ("/robots.txt", "text/plain")):
        r = c.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith(kind)
        assert "s-maxage=86400" in r.headers["cache-control"], path


def test_a_not_ready_answer_from_quotes_is_never_kept(monkeypatch):
    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(app, "A", app.Aggregator())
    monkeypatch.setattr(app, "refresh_if", nothing)
    r = client.get("/quotes")
    assert r.status_code == 503 and r.headers["cache-control"] == "no-store"


def test_the_price_api_and_embedded_chart_are_gone():
    for path in ("/api/v1/price?accept_terms=yes", "/api/v1/status", "/api/v1/openapi.json", "/embed", "/developers", "/api-terms"):
        r = client.get(path)
        assert r.status_code == 404 and "access-control-allow-origin" not in r.headers, path
