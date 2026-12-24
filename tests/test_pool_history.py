"""Offer pool history: same totals as the live pool, medians per day, kept out of pruning and pricing."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import app


def row(source, price, bid, ask, feed=None, usd=True):
    b = [0.0] * 48; a = [0.0] * 48
    b[2] = bid; a[2] = ask; b[40] = 999.0
    return {"source": source, "price_usd_per_xmr": price if usd else None, "price_btc_per_xmr": price / 100000, "btc_usd": 100000,
            "feed": feed, "liquidity": {"bid_buckets": b, "ask_buckets": a, "bucket_step_pct": 0.25, "best_bid_off": -0.005, "best_ask_off": 0.005, "bid_xmr": bid, "ask_xmr": ask}}


def test_totals_match_live_view_and_skip_outliers():
    rows = [row("Bisq", 400, 10, 20, app.BISQ_NODE_FEED), row("BasicSwap", 401, 3, 4, usd=False), row("Eigenwallet", 402, 0, 50), row("Haveno", 500, 70, 70)]
    assert app.pool_totals(rows) == {"Bisq": 30.0, "BasicSwap": 7.0, "Eigenwallet": 50.0}
    assert app.pool_totals([row("Bisq", 400, 10, 20, "public")]) == {}
    assert app.pool_totals([rows[0], row("Bisq", 400, 1, 1, app.BISQ_NODE_FEED)]) == {"Bisq": 30.0}


def test_day_is_a_median_of_the_times_a_source_was_there():
    assert app.pool_day([{"Bisq": 10}, {"Bisq": 30}, {"Bisq": 20, "BasicSwap": 5}, {}]) == {"Bisq": 20}
    assert app.pool_day([{"Bisq": 10}, {}, {"Bisq": 12}]) is None


def test_days_are_saved_once_and_pruning_leaves_them(monkeypatch):
    now = datetime(2026, 12, 23, 5, tzinfo=timezone.utc); store = {}; deleted = []

    def handler(req):
        p = dict(req.url.params)
        if req.method == "DELETE":
            deleted.append(p); return httpx.Response(204)
        if req.method == "POST":
            import json
            r = json.loads(req.content); assert "id" not in r; store[r["metadata"]["day"]] = r; return httpx.Response(201)
        if p["source"] == "eq." + app.POOL_SOURCE:
            return httpx.Response(200, json=[{"day": r["metadata"]["day"], "pool": r["metadata"]["pool"]} for r in store.values()])
        return httpx.Response(200, json=[row("Bisq", 400, 10, 20, app.BISQ_NODE_FEED)])

    async def go():
        app.C = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        for _ in range(20):
            app.POOL_STATE["retry_at"] = 0
            await app.pool_daily_maintenance(now)
        app.POOL_CACHE.update(at=0.0, days=None)
        days = await app.pool_history(); await app.supabase_prune_snapshots(); return days

    monkeypatch.setattr(app.s, "supabase_url", "https://x.test"); monkeypatch.setattr(app.s, "supabase_service_role_key", "k")
    monkeypatch.setattr(app, "C", None, raising=False)
    monkeypatch.setattr(app, "POOL_STATE", {"done": None, "retry_at": 0.0, "empty": set(), "unsaved": {}}); monkeypatch.setattr(app, "POOL_CACHE", {"at": 0.0, "days": None})
    days = asyncio.run(go())
    assert [d["day"] for d in days] == [(datetime(2026, 12, 11) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(12)]
    assert days[0]["pool"] == {"Bisq": 30.0} and len(store) == 12
    assert deleted[0]["source"] == "neq." + app.POOL_SOURCE
    assert app.POOL_SOURCE not in app.SRC_NAMES


def test_reading_the_history_fills_missing_days_and_reports_a_failure(monkeypatch):
    store = {}; broken = {"on": False}

    def handler(req):
        import json
        p = dict(req.url.params)
        if req.method == "POST":
            if broken["on"]:
                return httpx.Response(400, text="secret detail")
            r = json.loads(req.content); assert "id" not in r; store[r["metadata"]["day"]] = r; return httpx.Response(201)
        if p["source"] == "eq." + app.POOL_SOURCE:
            return httpx.Response(200, json=[{"day": r["metadata"]["day"], "pool": r["metadata"]["pool"]} for r in store.values()])
        return httpx.Response(200, json=[row("Bisq", 400, 10, 20, app.BISQ_NODE_FEED)])

    async def go(times):
        import json
        app.C = httpx.AsyncClient(transport=httpx.MockTransport(handler)); app.POOL_LOCK = asyncio.Lock(); out = []
        for _ in range(times):
            app.POOL_STATE["retry_at"] = 0
            r = await app.pool_history_endpoint(); out.append((json.loads(r.body), r.headers["cache-control"]))
        return out

    monkeypatch.setattr(app.s, "supabase_url", "https://x.test"); monkeypatch.setattr(app.s, "supabase_service_role_key", "k")
    monkeypatch.setattr(app, "C", None, raising=False); monkeypatch.setattr(app, "POOL_LOCK", None)
    fresh = lambda: (monkeypatch.setattr(app, "POOL_STATE", {"done": None, "retry_at": 0.0, "empty": set(), "unsaved": {}}), monkeypatch.setattr(app, "POOL_CACHE", {"at": 0.0, "days": None}))
    fresh(); broken["on"] = True
    body, cache = asyncio.run(go(1))[0]
    assert len(body["days"]) == 3 and body["fault"] == "HTTP 400" and "secret" not in str(body) and body["complete"] is False and "s-maxage=5" in cache
    fresh(); broken["on"] = False
    first, last = (lambda o: (o[0], o[-1]))(asyncio.run(go(7)))
    assert len(first[0]["days"]) == 3 and first[0]["complete"] is False
    assert last[0]["complete"] is True and last[0]["fault"] is None and "s-maxage=600" in last[1]
