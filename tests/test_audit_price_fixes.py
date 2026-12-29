"""BTC view, rate age and candle rules (see README, "How the reference is calculated")."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import app

BTC = {"Bisq": 0.0083, "Eigenwallet": 0.0084}


def aggregate(monkeypatch, rate, quotes, agreed=(385.0, 0.0084)):
    async def none(*a, **k):
        return None

    async def btcusd():
        if rate is None:
            raise RuntimeError("no rate")
        return rate

    monkeypatch.setattr(app, "btc_usd_reference", btcusd)
    monkeypatch.setattr(app, "store", none)
    for n in ("basic_swap", "eigenwallet", "haveno", "bisq"):
        monkeypatch.setattr(app, f"supabase_latest_{n}", none)
    monkeypatch.setattr(app, "bisq_from_own_node", lambda r: True)
    monkeypatch.setattr(app, "BISQ_PAUSED", False)
    a = app.Aggregator()
    a.agreed = {u: (v, app.ts()) for u, v in zip(("usd", "btc"), agreed)}
    for name, attr in (("BasicSwap", "pi_basicswap"), ("Eigenwallet", "pi_eigenwallet"), ("Haveno", "pi_haveno"), ("Bisq", "pi_bisq")):
        if name in quotes:
            setattr(a, attr, {"received_at": app.ts(), "quote": quotes[name]})
    asyncio.run(a.refresh())
    return a


def pushed(name, usd, btc, native="XMR/BTC", **extra):
    return app._bridge_quote(name, usd, btc, {"btc_per_xmr": btc, "native_pair": native, "persisted_by_ingest": True, "received_at": app.ts(), **extra})


def test_btc_view_keeps_every_btc_price_when_there_is_no_rate(monkeypatch):
    # Only BasicSwap has a dollar price (its stablecoin books); Bisq and Eigenwallet quote BTC.
    q = {n: pushed(n, None, b) for n, b in BTC.items()}
    q["BasicSwap"] = pushed("BasicSwap", 385.0, None, native="XMR/USD")
    a = aggregate(monkeypatch, None, q)
    assert a.benchmark == pytest.approx(385.0)
    assert a.benchmark_btc == pytest.approx((0.0083 + 0.0084) / 2)
    p = a.payload()["benchmark"]
    assert p["sources"] == ["BasicSwap"]  # the sources behind the dollar price
    assert {c["provider"] for c in p["venue_contributors"]} == {"BasicSwap", "Bisq", "Eigenwallet"}


def test_a_dollar_outlier_still_counts_in_btc_when_its_btc_price_agrees(monkeypatch):
    q = {n: pushed(n, None, b) for n, b in {**BTC, "BasicSwap": 0.00835}.items()}
    q["Haveno"] = pushed("Haveno", 420.0, 0.0083, native="XMR/USD")
    a = aggregate(monkeypatch, 46000.0, q)
    assert [o["provider"] for o in a.outliers] == ["Haveno"] and not a.outliers_btc
    assert a.benchmark_btc == pytest.approx((0.0083 + 0.0084 + 0.00835 + 0.0083) / 4)


def test_btc_price_is_never_converted_from_dollars(monkeypatch):
    a = aggregate(monkeypatch, 46000.0, {"BasicSwap": pushed("BasicSwap", 385.0, None, native="XMR/USD")})
    assert a.benchmark == pytest.approx(385.0) and a.payload()["benchmark"]["price_btc"] is None


def test_pushed_btc_prices_use_the_current_rate(monkeypatch):
    # Pushed while the rate was 47,000 and 46,500; now it is 46,000.
    q = {"Bisq": pushed("Bisq", 0.0083 * 47000, 0.0083), "Eigenwallet": pushed("Eigenwallet", 0.0084 * 46500, 0.0084)}
    before = {n: dict(x) for n, x in q.items()}
    a = aggregate(monkeypatch, 46000.0, q)
    assert a.benchmark == pytest.approx((0.0083 + 0.0084) / 2 * 46000)
    assert q == before  # the stored reading itself is not altered


def test_expired_rate_leaves_btc_sources_out_of_the_dollar_price(monkeypatch):
    a = aggregate(monkeypatch, None, {"Bisq": pushed("Bisq", 390.0, 0.0083)})
    assert a.benchmark is None and a.benchmark_btc == pytest.approx(0.0083)


def test_basicswap_stablecoin_books_are_kept_when_requoted(monkeypatch):
    books = {"USDC": {"mid": 380.0, "bid_count": 3, "ask_count": 3}}
    q = pushed("BasicSwap", 999.0, 0.0084, dollar_books=books)
    assert aggregate(monkeypatch, 46000.0, {"BasicSwap": q}).benchmark == pytest.approx((0.0084 * 46000 + 380.0) / 2)
    a = aggregate(monkeypatch, None, {"BasicSwap": q})
    assert a.benchmark == pytest.approx(380.0) and a.benchmark_btc == pytest.approx(0.0084)


def day(prices, step=30):
    t0 = datetime(2026, 12, 20, tzinfo=timezone.utc)
    return [(t0 + timedelta(seconds=i * step), p) for i, p in enumerate(prices)]


def test_normal_day_is_unchanged():
    pts = day([380 + (i % 40) for i in range(2880)])
    assert app.steady_readings(pts) == pts


def test_brief_glitch_never_reaches_the_bar():
    for n in (1, 5, 14):  # up to 7 minutes, in the middle of the day or as the latest reading
        assert app.bar_from_prices(day([380.0] * 1000 + [600.0] * n + [380.0] * 1000))[0]["high"] == 380
        bar = app.bar_from_prices(day([380.0] * 1000 + [250.0] * n))[0]
        assert bar["low"] == bar["close"] == 380


def test_a_real_move_over_20_percent_is_kept():
    bar = app.bar_from_prices(day([380.0] * 2000 + [280.0] * 880))[0]
    assert bar["low"] == bar["close"] == 280 and bar["high"] == 380


def test_hourly_bars_follow_the_same_rule():
    t0 = datetime(2026, 12, 20, tzinfo=timezone.utc)
    rows = [(t, p, p / 46000) for t, p in day([380.0] * 1000 + [600.0] * 3 + [380.0] * 500 + [280.0] * 1377)]
    bars = app.build_hourly_bars_from_snapshots(rows, t0, t0 + timedelta(days=1))
    assert "600" not in str(bars) and "280" in str(bars[-1])


def test_a_btc_reading_leaves_the_dollar_price_when_the_rate_goes(monkeypatch):
    # The same saved readings are used round after round, so a dollar figure from a round with a rate must not stay on them.
    q = {n: app.quote(n, "XMR/BTC", last=b, extra={"btc_per_xmr": b, "native_pair": "XMR/BTC", "persisted_by_ingest": True}) for n, b in BTC.items()}
    a = aggregate(monkeypatch, 46000.0, q)
    assert a.benchmark == pytest.approx((0.0083 + 0.0084) / 2 * 46000)

    async def no_rate():
        return None
    monkeypatch.setattr(app, "btc_usd_reference", no_rate)
    asyncio.run(a.refresh())
    assert a.benchmark is None and a.benchmark_btc == pytest.approx((0.0083 + 0.0084) / 2)
    assert "mid_usd" not in a.pi_bisq["quote"]
