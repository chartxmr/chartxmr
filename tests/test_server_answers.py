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
