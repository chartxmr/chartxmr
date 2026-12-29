"""The Tor gateway answers with the same open or closed headers as the site, keeps its copies, and writes nothing about visitors."""
import http.client
import importlib.util
import socket
import struct
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("onion_proxy_answers", ROOT / "deploy" / "onion" / "onion_proxy.py")
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)
site = TestClient(app.app)


class Upstream:
    def __init__(self):
        self.asked = []

    def get(self, url):
        path = url.removeprefix(proxy.UPSTREAM_URL)
        self.asked.append(path)
        return site.get(path if not path.startswith(("/api/", "/quotes", "/candles")) else "/terms")


@pytest.fixture
def gateway(monkeypatch):
    upstream = Upstream()
    monkeypatch.setattr(proxy, "_CLIENT", upstream)
    monkeypatch.setattr(proxy, "_CACHE", {})
    server = proxy.BoundedServer(("127.0.0.1", 0), proxy.OnionGatewayHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.upstream = upstream
    yield server
    server.shutdown()
    server.server_close()


def ask(server, method, path):
    c = http.client.HTTPConnection(*server.server_address, timeout=5)
    c.request(method, path)
    r = c.getresponse()
    r.read()
    c.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}


OPEN = ("access-control-allow-origin", "cross-origin-resource-policy", "x-frame-options")


@pytest.mark.parametrize("path", ["/", "/terms", "/logo-mark.png", "/embed?accept_terms=yes", "/api/v1/openapi.json"])
def test_framing_and_reading_from_other_sites_match_the_site(gateway, path):
    here, there = ask(gateway, "GET", path)[1], site.get(path).headers
    assert {k: here.get(k) for k in OPEN} == {k: there.get(k) for k in OPEN}


def test_a_browser_may_ask_before_reading_the_price(gateway):
    names = ("access-control-allow-origin", "access-control-allow-methods", "access-control-allow-headers", "access-control-max-age")
    for path in ("/api/v1/price", "/api/v1/status"):
        code, here = ask(gateway, "OPTIONS", path)
        there = site.options(path)
        assert code == there.status_code == 204
        assert {k: here.get(k) for k in names} == {k: there.headers.get(k) for k in names}
    assert ask(gateway, "OPTIONS", "/quotes")[0] == 405 and ask(gateway, "POST", "/api/v1/price")[0] == 405
    assert gateway.upstream.asked == []


def test_embed_options_share_one_copy_and_other_copies_stay(gateway):
    ask(gateway, "GET", "/terms")
    for unit in proxy.EMBED_OPTIONS["unit"]:
        for tf in proxy.EMBED_OPTIONS["tf"]:
            ask(gateway, "GET", f"/embed?accept_terms=yes&unit={unit}&tf={tf}")
    ask(gateway, "GET", "/terms")
    assert gateway.upstream.asked == ["/terms", "/embed?accept_terms=yes"]


def test_every_possible_copy_fits():
    keys = {proxy.canonical_target(p)[0] for p in proxy.ALLOWED_PATHS}
    keys |= {proxy.canonical_target(f"/candles?unit={u}")[0] for u in proxy.EMBED_OPTIONS["unit"]}
    keys |= {proxy.canonical_target(p + "?accept_terms=yes")[0] for p in ("/embed", "/api/v1/price")}
    assert len(keys) <= proxy.MAX_COPIES


def test_a_dropped_connection_leaves_no_trace(gateway, capfd):
    for _ in range(5):
        s = socket.create_connection(gateway.server_address)
        s.sendall(b"GET /terms HTTP/1.1\r\nHost: x\r\n")
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        s.close()
    time.sleep(.3)
    assert capfd.readouterr() == ("", "")
