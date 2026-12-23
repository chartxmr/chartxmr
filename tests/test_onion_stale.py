"""When the site cannot be reached, the Tor gateway may repeat its last copy only for a limited time."""
import importlib.util
import time
from pathlib import Path

spec = importlib.util.spec_from_file_location("onion_proxy_stale", Path(__file__).resolve().parents[1] / "deploy" / "onion" / "onion_proxy.py")
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class Down:
    def get(self, url):
        raise RuntimeError("unreachable")


def served(monkeypatch, key, ttl, expired_for):
    monkeypatch.setattr(proxy, "_CLIENT", Down())
    monkeypatch.setattr(proxy, "_CACHE", {key: (time.monotonic() - expired_for, 200, {}, b"old")})
    return proxy.fetch_cached(key, ttl)[0]


def test_old_data_is_not_repeated_forever(monkeypatch):
    price = "/api/v1/price?accept_terms=yes"
    assert served(monkeypatch, price, 15.0, 30) == 200
    assert served(monkeypatch, price, 15.0, 90) == 502
    assert served(monkeypatch, "/quotes", 15.0, 300) == 200
    assert served(monkeypatch, "/quotes", 15.0, 700) == 502
    assert served(monkeypatch, "/static/x.png", proxy.STATIC_TTL, 90000) == 200
