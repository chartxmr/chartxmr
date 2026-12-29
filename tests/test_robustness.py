"""Odd inputs, slow storage and wrong keys must not stop a price from being read or served."""
import asyncio
import importlib.util
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import app
import basicswap_pusher as bp
import haveno_book
import morphit_watch
import thorchain_watch

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("read", [app.positive_number, bp.number, haveno_book._num, morphit_watch._num, thorchain_watch._num])
def test_number_readers_refuse_huge_whole_numbers_and_booleans(read):
    assert read(10 ** 400) is None and read(True) is None
    assert read("1.5") == 1.5 and read(2) == 2.0


def test_a_failed_local_write_does_not_reject_a_reading(monkeypatch, tmp_path):
    monkeypatch.setattr(app.s, "database_path", str(tmp_path / "missing" / "x.db"))
    asyncio.run(app.store(380.0, app.ts(), "BasicSwap"))


def test_upkeep_after_a_push_stops_before_the_sender_gives_up(monkeypatch):
    ran = []
    clock = [100.0]
    def job(name):
        async def run(*a, **k): ran.append(name); clock[0] += 4
        return run
    for n in ("p2p_hourly_maintenance", "p2p_daily_maintenance", "source_hourly_maintenance"):
        monkeypatch.setattr(app, n, job(n))
    monkeypatch.setattr(app, "A", SimpleNamespace()); monkeypatch.setattr(app, "quotes_stale", lambda: False)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    asyncio.run(app.refresh_after_ingest())
    assert ran == ["p2p_hourly_maintenance", "p2p_daily_maintenance"]


def test_wrong_keys_are_locked_out_and_the_right_key_works(monkeypatch):
    monkeypatch.setattr(app.s, "basicswap_ingest_key", "k" * 40); monkeypatch.setattr(app, "INGEST_FAIL", {})
    def ask(key, ip): return app.ingest_authorized(SimpleNamespace(headers={"x-real-ip": ip}, client=None), key)
    assert ask("k" * 40, "192.0.2.1")
    for _ in range(app.INGEST_FAIL_MAX): assert not ask("wrong", "192.0.2.2")
    with pytest.raises(app.HTTPException) as e: ask("wrong", "192.0.2.2")
    assert e.value.status_code == 429
    # A right key passes even from an address with many wrong tries: the pushers can share one with whoever mistyped it.
    assert ask("k" * 40, "192.0.2.1") and ask("k" * 40, "192.0.2.2")


def test_tor_gateway_knows_the_embed_options_and_only_lists_pages_that_exist():
    spec = importlib.util.spec_from_file_location("onion_proxy_options", ROOT / "deploy/onion/onion_proxy.py")
    proxy = importlib.util.module_from_spec(spec); spec.loader.exec_module(proxy)
    key = lambda t: proxy.canonical_target(t)[0]
    # The page itself reads its options from the visitor's address, so the gateway needs only one copy of it.
    assert key("/embed?style=candles&tf=1W&unit=btc&accept_terms=yes&x=1") == key("/embed?accept_terms=yes") == "/embed?accept_terms=yes"
    assert "location.search" in (ROOT / "pages/embed.html").read_text()
    assert key("/candles?unit=jpy") == "/candles?limit=10000&unit=jpy" and key("/candles?unit=xyz") == "/candles?limit=10000&unit=usd"
    assert {k: set(v) for k, v in proxy.EMBED_OPTIONS.items()} == {k: set(v) for k, v in app.EMBED_OPTIONS.items()}
    routes = {r.path for r in app.app.routes}
    missing = [p for p in proxy.ALLOWED_PATHS if p not in routes and not p.startswith("/lite/")]
    assert missing == []


def test_pruning_keeps_the_saved_offer_pool_days(monkeypatch):
    asked = []
    class Client:
        async def delete(self, url, headers=None, params=None): asked.append(params); return SimpleNamespace(status_code=204, text="")
    async def none(): return {}
    monkeypatch.setattr(app, "C", Client(), raising=False); monkeypatch.setattr(app, "_sb_ready", lambda: True)
    monkeypatch.setattr(app.s, "supabase_url", "https://x.test"); monkeypatch.setattr(app, "supabase_last_agreed", none)
    asyncio.run(app.supabase_prune_snapshots())
    assert asked and asked[0]["source"] == "neq.pool day"


def test_slow_thorchain_nodes_never_hold_up_the_price(monkeypatch):
    import asyncio
    import thorchain_watch
    calls = []

    async def slow(*args):
        calls.append(1)
        await asyncio.sleep(30)

    monkeypatch.setattr(thorchain_watch, "fetch_price", slow)
    monkeypatch.setattr(app, "SIDE_FETCH_LIMIT", 0.05)
    adapter = app.ThorChain()

    async def twice():
        return await adapter.fetch(), await adapter.fetch()

    assert asyncio.run(twice()) == ([], [])
    assert len(calls) == 1  # the failed check is kept for 30 s, not repeated on every refresh


def test_sender_cannot_supply_the_bitcoin_rate(monkeypatch):
    from fastapi.testclient import TestClient
    saved = []

    async def keep(provider, record):
        saved.append(record)
        return True

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(app.s, "basicswap_ingest_key", "test-key")
    monkeypatch.setattr(app, "supabase_store_bridge", keep)
    for name in ("store", "refresh_after_ingest", "btc_usd_reference"):
        monkeypatch.setattr(app, name, nothing)
    r = TestClient(app.app).post("/api/ingest/bisq", headers={"X-API-Key": "test-key"}, json={
        "pair": "XMR/BTC", "btc_per_xmr": 0.008,
        "details": {"feed": app.BISQ_NODE_FEED, "p2p_btc_usd": 1234567, "p2p_fx": {"EUR": 9}}})
    assert r.status_code == 200, r.text
    assert "p2p_btc_usd" not in saved[0]["details"] and "p2p_fx" not in saved[0]["details"]
    assert saved[0]["details"]["feed"] == app.BISQ_NODE_FEED
