"""4-hour bars: saved hourly bars in groups of four, plus the readings since the last saved hour."""
import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app

client = TestClient(app.app)
START = datetime(2026, 12, 3, tzinfo=timezone.utc)


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


def hour_row(t, o, h, l, c):
    return {"hour": t.isoformat(), "open": o, "high": h, "low": l, "close": c,
            "open_btc": o / 1e5, "high_btc": h / 1e5, "low_btc": l / 1e5, "close_btc": c / 1e5}


class Answer:
    def __init__(self, rows):
        self.rows = rows

    def raise_for_status(self):
        pass

    def json(self):
        return self.rows


class FakeDatabase:
    """Returns at most 1000 rows per request, as Supabase does."""

    def __init__(self, hours, raw):
        self.hours, self.raw, self.asked = hours, raw, []

    async def get(self, url, headers=None, params=None):
        p = params if isinstance(params, list) else list(params.items())
        d, off = dict(p), int(dict(p).get("offset", 0))
        if url.endswith("xmr_hourly_candles"):
            self.asked.append(d["hour"])
            lo = app._parse_hour(d["hour"][4:])
            rows = [r for r in self.hours if app._parse_hour(r["hour"]) >= lo]
        else:
            lo, hi = [datetime.fromisoformat(v.split(".", 1)[1].replace("Z", "+00:00")) for k, v in p if k == "observed_at"]
            rows = [{"price_usd_per_xmr": u, "price_btc_per_xmr": b, "observed_at": iso(t)} for t, u, b in self.raw if lo <= t < hi]
        return Answer(rows[off:off + 1000])


@pytest.fixture
def database(monkeypatch):
    def use(hours, raw=()):
        db = FakeDatabase(hours, list(raw))
        monkeypatch.setattr(app, "C", db)
        monkeypatch.setattr(app.s, "supabase_url", "https://db.example")
        monkeypatch.setattr(app.s, "supabase_service_role_key", "k")
        app.H4_HOURS.update(rows={}, full_at=None)
        app.H4_MEMO.clear()
        return db
    yield use
    app.H4_HOURS.update(rows={}, full_at=None)
    app.H4_MEMO.clear()


def test_four_hours_make_one_bar():
    h = [hour_row(START + timedelta(hours=i), 100 + i, 110 + i, 90 + i, 101 + i) for i in range(1, 6)]
    bars = app.four_hour_bars(reversed(h))
    assert bars == [{"ts": "2026-12-03T00:00:00Z", "open": 101, "high": 113, "low": 91, "close": 104},
                    {"ts": "2026-12-03T04:00:00Z", "open": 104, "high": 115, "low": 94, "close": 106}]
    assert app.four_hour_bars(h, "btc")[0]["close"] == pytest.approx(104 / 1e5)
    assert app.four_hour_bars([dict(h[0], close=None)]) == []


def test_bars_cover_every_saved_hour_and_end_with_the_newest_readings(database):
    n = 1210
    now = START + timedelta(hours=n, minutes=30)
    hours = [hour_row(START + timedelta(hours=i), 400, 401, 399, 400) for i in range(n)]
    raw = [(START + timedelta(hours=n, minutes=m), 402 + m / 10, 0.004) for m in range(30)]
    raw.append((START + timedelta(hours=n, minutes=15, seconds=5), 4000, 0.04))  # a glitch
    db = database(hours, raw)
    bars = asyncio.run(app.four_hour_candles("usd", now))
    assert len(bars) == n // 4 + 1 and bars[0]["ts"] == "2026-12-03T00:00:00Z"
    assert bars[-1]["open"] == 400 and bars[-1]["close"] == pytest.approx(404.9) and bars[-1]["high"] < 410
    app.H4_MEMO.clear()
    db.hours.append(hour_row(START + timedelta(hours=n), 400, 406, 400, 405))
    asyncio.run(app.four_hour_candles("btc", now + timedelta(hours=1)))
    assert db.asked == ["gte.2026-12-03T00:00:00Z"] * 2 + ["gte." + iso(START + timedelta(hours=n - 1))]  # then only newer hours


def test_a_failed_or_empty_read_is_not_cached(database, monkeypatch):
    database([])
    r = client.get("/candles?tf=4h")
    assert r.json()["candles"] == [] and r.headers["cache-control"] == "no-store"

    class Broken:
        async def get(self, *a, **k):
            raise RuntimeError("down")

    monkeypatch.setattr(app, "C", Broken())
    r = client.get("/candles?tf=4h&unit=btc")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"


def test_four_hour_address_is_cached_and_has_one_form(database):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    database([hour_row(now - timedelta(hours=i), 400, 401, 399, 400) for i in range(1, 9)][::-1])
    r = client.get("/candles?tf=4h", follow_redirects=False)
    assert r.status_code == 200 and r.json()["timeframe"] == "4H" and "s-maxage=120" in r.headers["cache-control"]
    assert app.clean_query("/candles", "x=1&unit=btc&tf=4h") == "tf=4h&unit=btc"
    assert app.clean_query("/candles", "tf=1h") == "limit=10000"
    spec = importlib.util.spec_from_file_location("onion_proxy_h4", Path(app.__file__).with_name("deploy") / "onion" / "onion_proxy.py")
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    assert proxy.canonical_target("/candles?tf=4h&unit=btc")[0] == "/candles?tf=4h&unit=btc"
    assert proxy.canonical_target("/candles?unit=btc")[0] == "/candles?limit=10000&unit=btc"
