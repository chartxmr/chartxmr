"""Today's bar always ends on the most current price, whatever the server last remembered."""
import asyncio
from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest

import app


def iso(t):
    return t.isoformat()


@pytest.fixture
def site(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    if (now - now.replace(hour=0, minute=0, second=0, microsecond=0)) < timedelta(minutes=40):
        pytest.skip("too close to midnight UTC for these readings")
    monkeypatch.setattr(app.s, "database_path", str(tmp_path / "t.db"))
    monkeypatch.setattr(app.s, "supabase_url", ""); monkeypatch.setattr(app.s, "supabase_service_role_key", "")
    monkeypatch.setattr(app, "HIST_TASK", None); monkeypatch.setattr(app, "HIST_RETRY_AT", float("inf"))
    monkeypatch.setattr(app, "CANDLES_MEMO", {}); monkeypatch.setattr(app, "CANDLES_MEMO_LOCK", asyncio.Lock()); monkeypatch.setattr(app, "REFRESH_LOCK", asyncio.Lock()); monkeypatch.setattr(app, "REFRESH_RETRY", {"at": 0.0})
    a = app.Aggregator(); monkeypatch.setattr(app, "A", a)

    async def setup():
        async with aiosqlite.connect(app.s.database_path) as db:
            await db.execute("CREATE TABLE snapshots(id INTEGER PRIMARY KEY,pair TEXT,price REAL,timestamp TEXT,source TEXT)")
            await db.execute("CREATE TABLE candles(timeframe TEXT,ts TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL,source TEXT,PRIMARY KEY(timeframe,ts))")
            for m in range(20, 0, -1):
                await db.execute("INSERT INTO snapshots(pair,price,timestamp,source) VALUES('XMR/USD',384,?,'aggregate')", (iso(now - timedelta(minutes=m)),))
            await db.commit()
    asyncio.run(setup())
    return a, now


@pytest.mark.parametrize("age,close,high", [(1500, 384, 384), (300, 384, 400), (5, 400, 400)])
def test_an_older_remembered_price_never_ends_the_bar(site, age, close, high):
    a, now = site; a.fresh_benchmark = 400.0; a.last = a.price_read_at = iso(now - timedelta(seconds=age))
    bar = asyncio.run(app.daily_candles())[-1]
    assert (bar["close"], bar["high"]) == (close, high)


def test_an_idle_server_gets_the_current_price_first(site, monkeypatch):
    a, now = site; a.fresh_benchmark = 400.0; a.last = a.price_read_at = iso(now - timedelta(minutes=25))

    async def refresh():
        a.fresh_benchmark = 386.5; a.last = a.price_read_at = app.ts()
    monkeypatch.setattr(a, "refresh", refresh)
    data, _ = asyncio.run(app._candles_for("usd", None))
    assert data[-1]["close"] == 386.5 and data[-1]["high"] == 386.5


def test_a_failed_refresh_leaves_the_newest_saved_price(site, monkeypatch):
    a, now = site; a.fresh_benchmark = 400.0; a.last = a.price_read_at = iso(now - timedelta(minutes=25))

    async def refresh():
        raise RuntimeError("down")
    monkeypatch.setattr(a, "refresh", refresh)
    data, _ = asyncio.run(app._candles_for("usd", None))
    assert data[-1]["close"] == 384


def test_yesterdays_price_is_never_in_todays_bar(site):
    a, _ = site; day = datetime(2026, 12, 23, tzinfo=timezone.utc); a.last = a.price_read_at = iso(day - timedelta(seconds=5))
    assert app.live_point(400.0, day + timedelta(seconds=5), day) == []
    a.last = a.price_read_at = iso(day + timedelta(seconds=1))
    assert app.live_point(400.0, day + timedelta(seconds=5), day) == [(day + timedelta(seconds=1), 400.0)]
    a.last = None
    assert app.live_point(400.0, day, day) == []


def test_a_price_from_old_readings_is_left_out_however_recently_it_was_worked_out(site):
    a, now = site; a.fresh_benchmark = 400.0
    a.last = iso(now - timedelta(seconds=300)); a.price_read_at = iso(now - timedelta(seconds=890))
    assert app.live_point(400.0, now, now - timedelta(hours=5)) == []
    assert asyncio.run(app.daily_candles())[-1]["high"] == 384


def test_after_a_failed_refresh_nobody_retries_for_ten_seconds(site, monkeypatch):
    a, now = site; a.last = a.price_read_at = iso(now - timedelta(minutes=25)); tries = []

    async def refresh():
        tries.append(1); await asyncio.sleep(0.01); raise RuntimeError("down")
    monkeypatch.setattr(a, "refresh", refresh)

    async def many():
        await asyncio.gather(*(app.refresh_if(app.quotes_stale, 5) for _ in range(5)), app.current_price_first())
    asyncio.run(many())
    assert len(tries) == 1


def test_a_refresh_cut_short_while_saving_keeps_price_and_time_together(monkeypatch):
    a = app.Aggregator(); a.last = "2026-01-01T00:00:00+00:00"; a.agreed = {"usd": (388.0, app.ts())}; monkeypatch.setattr(app, "A", a)

    class One:
        name = "Eigenwallet"

        async def fetch(self):
            return [app.quote("Eigenwallet", "XMR/USD", last=390.0)]
    a.adapters = [One()]

    async def none(): return None
    for n in ("supabase_latest_basic_swap", "supabase_latest_eigenwallet", "supabase_latest_haveno", "supabase_latest_bisq"):
        monkeypatch.setattr(app, n, none)

    async def slow(price, when, source="aggregate"):
        if source == "aggregate": await asyncio.sleep(5)
    monkeypatch.setattr(app, "store", slow)

    async def go():
        with pytest.raises(asyncio.TimeoutError): await asyncio.wait_for(a.refresh(), 0.3)
    asyncio.run(go())
    assert a.benchmark == 390.0 and not app.quotes_stale()
    assert a.last > "2026-01-02" and a.price_read_at == a.last
