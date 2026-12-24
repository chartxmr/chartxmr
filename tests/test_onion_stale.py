"""When the site cannot be reached, the Tor gateway may repeat its last copy only for a limited time."""
import importlib.util
import time
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("onion_proxy_stale", Path(__file__).resolve().parents[1] / "deploy" / "onion" / "onion_proxy.py")
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class Down:
    def get(self, url):
        raise RuntimeError("unreachable")


def served(monkeypatch, key, ttl, expired_for):
    monkeypatch.setattr(proxy, "_CLIENT", Down())
    monkeypatch.setattr(proxy, "_CACHE", {key: (time.monotonic() - expired_for, 200, {}, b'{"updated_at": null, "price_read_at": null}')})
    return proxy.fetch_cached(key, ttl)[0]


def test_old_data_is_not_repeated_forever(monkeypatch):
    price = "/api/v1/price?accept_terms=yes"
    assert served(monkeypatch, price, 15.0, 30) == 200
    assert served(monkeypatch, price, 15.0, 90) == 502
    assert served(monkeypatch, "/quotes", 15.0, 300) == 200
    assert served(monkeypatch, "/quotes", 15.0, 700) == 502
    assert served(monkeypatch, "/static/x.png", proxy.STATIC_TTL, 90000) == 200


@pytest.mark.parametrize("price,field", [("/api/v1/price?accept_terms=yes", "updated_at"), ("/quotes", "price_read_at")])
def test_a_price_over_ten_minutes_old_is_never_repeated(monkeypatch, price, field):
    import json
    from datetime import datetime, timedelta, timezone

    def kept(age, expired_for):
        at = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat().replace("+00:00", "Z")
        monkeypatch.setattr(proxy, "_CLIENT", Down())
        monkeypatch.setattr(proxy, "_CACHE", {price: (time.monotonic() - expired_for, 200, {}, json.dumps({field: at}).encode())})
        return proxy.fetch_cached(price, 15.0)[0]
    assert kept(570, 30) == 200
    assert kept(610, 30) == 502
    assert kept(610, -10) == 502  # not even while the copy itself is new
