"""What the server answers when something unusual happens: broken numbers, header-only requests, more than one server."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
import app
from fastapi.testclient import TestClient

client = TestClient(app.app)  # no "with": startup tasks and network reads stay off


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_a_broken_number_from_a_sender_never_reaches_the_price_page(monkeypatch, bad):
    async def rate():
        return 50000.0

    async def nothing(*a, **k):
        return None

    monkeypatch.setattr(app.s, "basicswap_ingest_key", "k")
    monkeypatch.setattr(app.s, "haveno_ingest_key", "")
    monkeypatch.setattr(app, "btc_usd_reference", rate)
    monkeypatch.setattr(app, "store", nothing)
    monkeypatch.setattr(app, "refresh_after_ingest", nothing)
    monkeypatch.setattr(app, "C", None)
    monkeypatch.setattr(app, "A", app.Aggregator())
    saved = []

    async def keep(*a, **k):
        saved.append(a)
        return True

    for name in ("supabase_store_basic_swap", "supabase_store_eigenwallet", "supabase_store_bridge"):
        if hasattr(app, name):
            monkeypatch.setattr(app, name, keep)
    detail = '"details":{"bid":%s,"liquidity":{"ask_xmr":%s,"bid_xmr":5}}' % (bad, bad)
    for path, body in (("haveno", '{"pair":"XMR/USD","usd_price":400,"matched_offers":9,%s}' % detail),
                       ("basicswap", '{"pair":"XMR/BTC","btc_per_xmr":0.008,"matched_offers":5,%s}' % detail),
                       ("eigenwallet", '{"pair":"XMR/BTC","btc_per_xmr":0.008,"matched_offers":3,%s}' % detail)):
        r = client.post("/api/ingest/" + path, content=body, headers={"X-API-Key": "k", "Content-Type": "application/json"})
        assert r.status_code == 200, (path, r.text)
        json.dumps(getattr(app.A, "pi_" + path), allow_nan=False)  # raises when a broken number is left in it
    r = client.post("/api/ingest/haveno", content='{"pair":"XMR/USD","usd_price":%s}' % bad, headers={"X-API-Key": "k"})
    assert r.status_code == 400  # a price that is no number is still refused


@pytest.mark.parametrize("path", ["/terms", "/privacy", "/developers", "/api-terms", "/robots.txt", "/", "/favicon.ico", "/pages.css"])
def test_header_only_requests_get_the_same_answer_and_are_never_kept_as_the_page(path):
    page, head = client.get(path), client.head(path)
    assert page.status_code == head.status_code == 200
    assert head.headers["content-type"] == page.headers["content-type"]
    assert head.headers["vercel-cdn-cache-control"] == "no-store"
    assert "vercel-cdn-cache-control" not in page.headers


def test_header_only_requests_cannot_send_readings():
    assert client.head("/api/ingest/bisq").status_code == 405


def test_a_halt_reported_to_one_server_is_known_to_the_others(monkeypatch):
    now = datetime.now(timezone.utc)
    row = lambda ago, reason="halted": {"source": "Haveno", "reason": reason, "started_at": app._hour_iso(now - timedelta(hours=5)),
                                        "last_seen_at": app._hour_iso(now - timedelta(minutes=ago))}
    monkeypatch.setattr(app, "HAVENO_NETWORK", {"at": 0.0, "halted": False})
    for rows, want in ((None, []), ([], []), ([row(2)], ["Haveno"]), ([row(30)], []), ([row(2, "unavailable")], [])):
        monkeypatch.setattr(app, "OUTAGES", {"at": 0.0, "rows": rows})
        assert app.paused_sources() == want
    # This server heard more recently that trading is open again.
    monkeypatch.setattr(app, "OUTAGES", {"at": 0.0, "rows": [row(2)]})
    monkeypatch.setattr(app, "HAVENO_NETWORK", {"at": now.timestamp(), "halted": False})
    assert app.paused_sources() == []


def test_status_reads_only_the_days_it_shows_in_a_fixed_order(monkeypatch):
    asked = []

    class Reply:
        def __init__(self, rows):
            self.rows = rows

        def raise_for_status(self):
            pass

        def json(self):
            return self.rows

    class Client:
        async def get(self, url, headers=None, params=None):
            asked.append(params)
            return Reply([{}] * (1000 if len(asked) == 1 else 3))

    monkeypatch.setattr(app, "C", Client())
    monkeypatch.setattr(app, "_sb_ready", lambda: True)
    monkeypatch.setattr(app, "SRC_HIST_CACHE", {"at": 0.0, "rows": None})
    rows = asyncio.run(app.source_history(datetime(2027, 6, 30, 12, 30, tzinfo=timezone.utc)))
    assert len(rows) == 1003 and [p["offset"] for p in asked] == ["0", "1000"]
    assert all(p["order"] == "hour.asc,source.asc" and p["hour"] == "gte.2027-05-30T12:00:00Z" for p in asked)
    asyncio.run(app.source_history())
    assert len(asked) == 2  # saved for the next request


def test_the_price_is_complete_before_readings_are_saved():
    import inspect
    code = inspect.getsource(app.Aggregator.refresh)
    assert code.index("self.quotes=[") < code.index("await store(sum(values)/len(values),now,source=name)")
    published = code[code.index("kept,self.outliers=checked_sources"):code.index("self.last=now")]
    assert "await" not in published  # nothing else can run between the parts of one price


def reading(provider, usd, btc, seconds_old=5):
    at = (datetime.now(timezone.utc) - timedelta(seconds=seconds_old)).isoformat()
    native = "XMR/USD" if provider == "Haveno" else "XMR/BTC"
    extra = {"btc_per_xmr": btc, "native_pair": native, "persisted_by_ingest": True, "received_at": at, "feed": app.BISQ_NODE_FEED}
    return {"received_at": at, "quote": app.quote(provider, "XMR/USD", last=usd, extra=extra)}


class OneSourceAnswers:
    """Eigenwallet is the only source the site can also read by itself."""
    name = "Eigenwallet"

    async def fetch(self):
        return [app.quote("Eigenwallet", "XMR/BTC", last=0.0083, currency="BTC", extra={"btc_per_xmr": 0.0083})]


def server(monkeypatch, loaders):
    async def rate():
        return 50000.0

    async def nothing(*a, **k):
        return None

    async def no_agreed():
        return {}

    monkeypatch.setattr(app, "btc_usd_reference", rate)
    monkeypatch.setattr(app, "store", nothing)
    monkeypatch.setattr(app, "supabase_last_agreed", no_agreed)
    monkeypatch.setattr(app.s, "supabase_url", "")
    for name, load in loaders.items():
        monkeypatch.setattr(app, "supabase_latest_" + name, load)
    a = app.Aggregator()
    a.adapters = [OneSourceAnswers()]
    a.agreed = {"usd": (405.0, app.ts()), "btc": (0.0081, app.ts())}
    return a


def gives(record):
    async def load():
        return record
    return load


async def broken():
    raise RuntimeError("no answer from the database")


ALL = {"basic_swap": reading("BasicSwap", 400.0, 0.0080), "haveno": reading("Haveno", 404.0, 0.0081), "bisq": reading("Bisq", 410.0, 0.0082),
       "eigenwallet": reading("Eigenwallet", 415.0, 0.0083)}


def test_a_failed_read_of_the_saved_readings_never_becomes_a_price_from_the_sources_left(monkeypatch):
    a = server(monkeypatch, {n: gives(r) for n, r in ALL.items()})
    asyncio.run(a.refresh())
    good, at = a.benchmark, a.last
    assert len(a.contributors) == 4
    for name in ("pi_basicswap", "pi_haveno", "pi_bisq", "pi_eigenwallet"):
        setattr(a, name, None)
    for name in ALL:
        monkeypatch.setattr(app, "supabase_latest_" + name, broken)
    with pytest.raises(RuntimeError):
        asyncio.run(a.refresh())
    assert (a.benchmark, a.last) == (good, at)  # the last full price stays, with its own time


def test_one_failed_read_is_enough_to_wait(monkeypatch):
    a = server(monkeypatch, {n: gives(r) for n, r in ALL.items()} | {"bisq": broken})
    with pytest.raises(RuntimeError, match="Bisq"):
        asyncio.run(a.refresh())
    assert a.last is None


def test_a_failed_read_does_not_matter_while_this_server_holds_a_current_reading(monkeypatch):
    a = server(monkeypatch, {n: broken for n in ALL})
    a.pi_basicswap, a.pi_haveno, a.pi_bisq, a.pi_eigenwallet = ALL["basic_swap"], ALL["haveno"], ALL["bisq"], ALL["eigenwallet"]
    asyncio.run(a.refresh())
    assert len(a.contributors) == 4


def test_a_source_that_really_has_no_reading_still_leaves_the_others(monkeypatch):
    a = server(monkeypatch, {n: gives(r) for n, r in ALL.items()} | {"haveno": gives(None)})
    asyncio.run(a.refresh())
    assert {c["provider"] for c in a.contributors} == {"BasicSwap", "Bisq", "Eigenwallet"}


def test_a_round_the_host_paused_is_dropped(monkeypatch):
    a = server(monkeypatch, {n: gives(r) for n, r in ALL.items()})
    old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    monkeypatch.setattr(app, "ts", lambda: old)
    with pytest.raises(RuntimeError, match="paused"):
        asyncio.run(a.refresh())
    assert a.last is None


def test_a_failed_read_is_reported_as_failed_not_as_no_reading(monkeypatch):
    class Down:
        async def get(self, *a, **k):
            raise RuntimeError("down")

    monkeypatch.setattr(app, "C", Down())
    monkeypatch.setattr(app.s, "supabase_url", "https://example.invalid")
    monkeypatch.setattr(app.s, "supabase_service_role_key", "k")
    for load in (app.supabase_latest_basic_swap, app.supabase_latest_eigenwallet, app.supabase_latest_haveno, app.supabase_latest_bisq):
        with pytest.raises(RuntimeError):
            asyncio.run(load())


def test_a_read_that_fails_once_is_tried_again(monkeypatch):
    calls = {}

    def once(name):
        async def load():
            calls[name] = calls.get(name, 0) + 1
            if calls[name] == 1:
                raise RuntimeError("connection closed")
            return ALL_NOW[name]
        return load

    ALL_NOW = {"basic_swap": reading("BasicSwap", 400.0, 0.0080), "haveno": reading("Haveno", 404.0, 0.0081),
               "bisq": reading("Bisq", 410.0, 0.0082), "eigenwallet": reading("Eigenwallet", 415.0, 0.0083)}
    a = server(monkeypatch, {n: once(n) for n in ALL_NOW})
    asyncio.run(a.refresh())
    assert len(a.contributors) == 4 and set(calls.values()) == {2}


def test_a_failed_read_is_tried_only_once_more(monkeypatch):
    calls = []

    async def load():
        calls.append(1)
        raise RuntimeError("down")

    a = server(monkeypatch, {n: gives(r) for n, r in ALL.items()} | {"bisq": load})
    with pytest.raises(RuntimeError, match="Bisq"):
        asyncio.run(a.refresh())
    assert len(calls) == 2
