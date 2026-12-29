"""Other currencies: the one dollar price times the European Central Bank's rate, and nothing else."""
import asyncio
import io
import json
import re
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import app
from test_price_feed import agg

RATES = {"USD": 1.25, "JPY": 200.0, "GBP": 0.85, "CHF": 0.95, "CNY": 8.0, "ISK": 140.0, **{c: 10.0 for c in ("AUD", "BRL", "CAD", "CZK", "DKK", "HKD", "HUF", "IDR", "ILS", "INR", "KRW", "MXN")}}
FX = {"day": "2026-12-22", "rates": app.fx_per_usd(RATES)}
DAILY = "<Cube time='2026-12-28'>" + "".join(f"<Cube currency='{c}' rate='{v}'/>" for c, v in RATES.items()) + "</Cube>"


def test_rates_are_units_per_dollar():
    r = app.fx_per_usd(RATES)
    assert r["EUR"] == pytest.approx(0.8) and r["JPY"] == pytest.approx(160) and "USD" not in r and "ZAR" not in r
    assert app.fx_per_usd({}) == {} and app.fx_per_usd(None) == {}


def test_the_banks_file_is_checked():
    today = date(2026, 12, 29)
    assert app.parse_ecb_daily(DAILY)["day"] == "2026-12-28"
    assert app.fx_row("2026-12-28", RATES, today)["rates"]["JPY"] == 200
    assert app.fx_row("2026-12-30", RATES, today) is None  # a day that has not come yet
    assert app.fx_row("2026-12-28", {**RATES, "USD": 9}, today) is None and app.fx_row("2026-12-28", {"USD": 1.2, "JPY": 180}, today) is None
    assert app.fx_row("28/12/2026", RATES, today) is None and app.parse_ecb_daily("<html>sorry</html>") is None
    assert "XYZ" not in app.fx_row("2026-12-28", {**RATES, "XYZ": 3}, today)["rates"]


def test_the_history_file_is_read_oldest_first():
    head = ",".join(RATES); vals = ",".join(str(v) for v in RATES.values())
    table = f"Date,{head},\n2026-12-23,{vals},\n2016-07-04,{vals.replace('140.0', 'N/A')},\n1999-01-04,{vals},\n"
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("eurofxref-hist.csv", table)
    rows = app.parse_ecb_history(f.getvalue())
    assert [x["day"] for x in rows] == ["2016-07-04", "2026-12-23"]
    assert "ISK" not in rows[0]["rates"] and rows[1]["rates"]["ISK"] == 140


def test_the_api_adds_currencies_and_changes_nothing_else():
    a = agg(20); now = datetime(2026, 12, 23, 1, tzinfo=timezone.utc); plain = app.price_feed_body(a, now)
    assert plain["converted"] is None  # no rate: the price itself stays
    p = a.payload(); p["benchmark"]["fx"] = FX; a.payload = lambda: p
    b = app.price_feed_body(a, now)
    assert {k: v for k, v in b.items() if k != "converted"} == {k: v for k, v in plain.items() if k != "converted"}
    got = b["converted"]
    assert got["rates_date"] == "2026-12-22" and got["rates_source"] == "European Central Bank"
    assert got["prices"]["EUR"] == 320.1 and got["prices"]["JPY"] == 64020 and isinstance(got["prices"]["JPY"], int)
    assert all(isinstance(got["prices"][c], int) == (c in app.FX_WHOLE) for c in got["prices"])
    assert app.price_feed_body(agg(3600), now)["converted"] is None  # an old price is not converted either


def test_old_rates_are_not_used(monkeypatch):
    today = datetime.now(timezone.utc).date()
    monkeypatch.setattr(app, "_sb_ready", lambda: False)
    for age, ok in ((0, True), (app.FX_MAX_AGE_DAYS, True), (app.FX_MAX_AGE_DAYS + 1, False)):
        monkeypatch.setattr(app, "FX_NOW", {"at": 1.0, "day": (today - timedelta(days=age)).isoformat(), "rates": {"EUR": 0.8}})
        assert bool(asyncio.run(app.fx_latest())["rates"]) is ok


def test_bars_use_the_rate_of_their_day_or_the_working_day_before():
    bars = [{"ts": d, "open": o, "high": h, "low": l, "close": c, "volume": 0} for d, o, h, l, c in (
        ("2026-12-17", 90, 95, 85, 92), ("2026-12-18", 92, 110, 90, 100), ("2026-12-19", 100, 101, 99, 100), ("2026-12-21", 100, 120, 100, 110))]
    out = app.convert_bars(bars, [("2026-12-18", 0.8), ("2026-12-21", 0.5)])
    assert [x["ts"] for x in out] == ["2026-12-18", "2026-12-19", "2026-12-21"]  # nothing from before the first rate
    assert out[1]["close"] == 80  # a Saturday keeps Friday's rate
    assert out[2]["open"] == 80 and out[2]["high"] == 80 and out[2]["close"] == 55  # opens where the last bar closed
    for a, b in zip(out, out[1:]):
        assert b["open"] == a["close"] and b["low"] <= min(b["open"], b["close"]) and b["high"] >= max(b["open"], b["close"])


def test_the_newest_rates_are_expected_on_working_days_only():
    at = lambda d, h: app.fx_expected(datetime.fromisoformat(f"2026-12-{d:02d}T{h:02d}:00:00+00:00"))
    assert at(29, 10) == "2026-12-28" and at(29, 15) == "2026-12-29"
    assert at(27, 15) == "2026-12-25" and at(28, 9) == "2026-12-25"  # a weekend


def fake_db(monkeypatch, days, posts):
    monkeypatch.setattr(app.s, "supabase_url", "https://db.test"); monkeypatch.setattr(app.s, "supabase_service_role_key", "k")
    monkeypatch.setattr(app, "FX_JOB", {"retry_at": 0.0, "seeded": False}); monkeypatch.setattr(app, "FX_DAYS", {}); monkeypatch.setattr(app, "FX_NOW", {"at": 0.0, "day": None, "rates": {}})
    asked = []

    def answer(req):
        asked.append(req.url.host)
        if req.url.host == "www.ecb.europa.eu":
            assert "supabase" not in str(req.headers) and "authorization" not in req.headers
            return httpx.Response(200, text=DAILY)
        if req.method == "POST":
            posts.append((json.loads(req.content), req.headers["prefer"])); return httpx.Response(201)
        return httpx.Response(200, json=[{"day": days[-1] if req.url.params["order"].endswith("desc") else days[0]}] if days else [])
    monkeypatch.setattr(app, "C", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    return asked


def test_new_rates_are_saved_once(monkeypatch):
    now = datetime(2026, 12, 29, 10, tzinfo=timezone.utc); posts = []
    fake_db(monkeypatch, ["2016-07-01", "2026-12-24"], posts)
    assert asyncio.run(app.fx_maintenance(now)) == 1 and posts[0][0][0]["day"] == "2026-12-28"
    posts.clear(); asked = fake_db(monkeypatch, ["2016-07-01", "2026-12-28"], posts)
    assert asyncio.run(app.fx_maintenance(now)) == 0 and not posts and "www.ecb.europa.eu" not in asked
    asked.clear(); asyncio.run(app.fx_maintenance(now))
    assert asked == []  # not asked again within 20 minutes


def test_chart_data_in_another_currency(monkeypatch):
    bars = [{"ts": (date(2026, 1, 1) + timedelta(days=i)).isoformat(), "open": 100, "high": 110, "low": 90, "close": 100, "volume": 0} for i in range(200)]

    async def usd(unit):
        assert unit == "usd"; return bars, False

    async def rates(code):
        return [("2025-12-31", 0.8)] if code == "EUR" else []
    monkeypatch.setattr(app, "_candles_for", usd); monkeypatch.setattr(app, "fx_history", rates); monkeypatch.setattr(app, "_sb_ready", lambda: True)
    c = TestClient(app.app)
    r = c.get("/candles?unit=eur").json()
    assert r["unit"] == "eur" and r["count"] == 200 and r["candles"][5]["close"] == 80
    none = c.get("/candles?unit=jpy")
    assert none.json()["candles"] == [] and none.headers["cache-control"] == "no-store"
    assert c.get("/candles?limit=10000&unit=xyz", follow_redirects=False).headers["location"] == "/candles?limit=10000"


def test_every_page_lists_the_same_currencies():
    pages = app.PAGES_DIR
    embed = (pages / "embed.html").read_text()
    assert tuple(re.findall(r"'(\w+)'", re.search(r"pick\('unit',\[(.*?)\]", embed).group(1))) == app.CHART_UNITS
    assert tuple(re.findall(r"'(\w+)'", re.search(r"whole=\[(.*?)\]", embed).group(1))) == tuple(c.lower() for c in app.FX_WHOLE)


def test_the_described_fields_are_the_real_ones():
    spec = json.loads((app.PAGES_DIR / "openapi.json").read_text()); shapes = spec["components"]["schemas"]
    p = agg(20).payload(); p["benchmark"]["fx"] = FX
    price = app.price_feed_body(type("A", (), {"payload": lambda self: p})(), datetime(2026, 12, 23, 1, tzinfo=timezone.utc))
    assert set(price) == set(shapes["Price"]["required"]) == set(shapes["Price"]["properties"]) - {"error"}
    assert set(price["converted"]) == set(shapes["Price"]["properties"]["converted"]["properties"])
    status = app.api_status_body(price, [], 4)
    assert set(status) == set(shapes["Status"]["required"]) == set(shapes["Status"]["properties"])
    r = TestClient(app.app).get("/api/v1/openapi.json")
    assert r.json() == spec and r.headers["access-control-allow-origin"] == "*" and "max-age=0" in r.headers["cache-control"]
    assert set(spec["paths"]) == set(app.OPEN_API_PATHS) - {app.OPENAPI_PATH}


def test_the_developers_page_names_every_currency():
    text = (app.PAGES_DIR / "developers.html").read_text(); part = text[text.index('id="currencies"'):text.index("How often it updates")]
    assert set(re.findall(r"\b[A-Z]{3}\b", part)) == set(app.FX_CODES) and f"{len(app.FX_CODES)} other currencies" in text


def test_the_chart_offers_the_same_currencies():
    page = (app.PAGES_DIR.parent / "dashboard.html").read_text()
    names = re.search(r"const CURS=\{(.*?)\},CUR_WHOLE=\[(.*?)\]", page)
    assert set(re.findall(r"\b([A-Z]{3}):'", names.group(1))) == set(app.FX_CODES) and tuple(re.findall(r"'(\w+)'", names.group(2))) == app.FX_WHOLE
    order = re.findall(r":'([^']+)'", names.group(1))
    assert order == sorted(order)


def test_a_moment_without_rates_keeps_the_chosen_currency():
    page = (app.PAGES_DIR.parent / "dashboard.html").read_text()
    # The rates already held stay, and dollars are only shown for now: the saved choice is not replaced.
    assert "if((b.fx||{}).day||!FX.day)FX=b.fx||{};if(isFiat()&&!(fxNow()>0)){setUnit('usd',true);return}" in page
    assert "if(!hold)try{localStorage.setItem('xmr_unit',unit)}catch(e){}" in page
    assert "the currency you chose for the chart (<code>xmr_unit</code>)" in (app.PAGES_DIR / "privacy.html").read_text()
