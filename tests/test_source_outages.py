"""Outages of a source are saved while they last and left out of the Status figure. No network or database needed."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import app

U = timezone.utc


def parse(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


class Table:
    """The one table, with the calls the site makes to it."""

    def __init__(self, broken=False):
        self.rows, self.broken, self.calls = [], broken, 0

    def _r(self, data, code=200):
        self.calls += 1
        return httpx.Response(404 if self.broken else code, json=data, request=httpx.Request("GET", "https://x"))

    async def patch(self, url, json=None, headers=None, params=None):
        lo = parse(params["last_seen_at"][4:])
        hit = [r for r in self.rows if "eq." + r["source"] == params["source"] and parse(r["last_seen_at"]) >= lo]
        for r in hit:
            r.update(json)
        return self._r(hit)

    async def post(self, url, json=None, headers=None):
        if not self.broken:
            self.rows.append(dict(json))
        return self._r(None, 201)

    async def get(self, url, headers=None, params=None):
        return self._r(list(self.rows))


@pytest.fixture
def table(monkeypatch):
    t = Table()
    monkeypatch.setattr(app, "C", t)
    monkeypatch.setattr(app, "_sb_ready", lambda: True)
    monkeypatch.setattr(app, "_sb_headers", lambda extra=None: {})
    monkeypatch.setattr(app.s, "supabase_url", "https://x")
    app.OUTAGE_NOTED.clear()
    app.OUTAGES.update(at=0.0, rows=None)
    yield t
    app.OUTAGE_NOTED.clear()
    app.OUTAGES.update(at=0.0, rows=None)


def note(n="Haveno", why="halted"):
    app.OUTAGE_NOTED.clear()
    asyncio.run(app.note_source_outage(n, why))


def test_reports_close_together_are_one_outage(table):
    note(); note(); note()
    assert len(table.rows) == 1 and table.rows[0]["reason"] == "halted"


def test_a_report_long_after_the_last_starts_a_new_outage(table):
    note()
    old = datetime.now(U) - timedelta(hours=5)
    table.rows[0].update(started_at=app._hour_iso(old), last_seen_at=app._hour_iso(old))
    note()
    assert len(table.rows) == 2


def test_sources_are_kept_apart(table):
    note("Haveno"); note("Eigenwallet", "unavailable")
    assert {r["source"] for r in table.rows} == {"Haveno", "Eigenwallet"}


def test_saving_is_at_most_about_once_a_minute(table):
    asyncio.run(app.note_source_outage("Haveno", "halted"))
    n = table.calls
    asyncio.run(app.note_source_outage("Haveno", "halted"))
    assert table.calls == n


def test_a_missing_table_changes_nothing(table):
    table.broken = True
    note()
    assert asyncio.run(app.source_outages()) == {}


NOW = datetime(2026, 12, 30, 12, tzinfo=U)


def cov(gap, outages, source="Eigenwallet"):
    rows, h = [], datetime(2026, 12, 6, tzinfo=U)
    while h < NOW:
        rows += [{"hour": h.isoformat(), "source": n, "readings": gap.get(h, 60) if n == source else 60} for n in app.SRC_NAMES]
        h += timedelta(hours=1)
    return app.status_coverage(rows, None, NOW, outages=outages)


H = datetime(2026, 12, 28, 9, tzinfo=U)


def test_part_of_an_hour_is_left_out_to_the_minute():
    # Down 09:20 to 09:50, and 40 minutes have no reading: 30 are theirs, 10 are ours.
    c = cov({H: 20}, {"Eigenwallet": [(H + timedelta(minutes=20), H + timedelta(minutes=50))]})
    d = next(x for x in c["days"] if x["day"] == "2026-12-28")
    assert d["offline"]["Eigenwallet"] == 30 and d["connected"]["Eigenwallet"] == int(1000 * 1400 / 1410) / 10


def test_an_outage_without_a_gap_changes_nothing():
    c = cov({}, {"Eigenwallet": [(H, H + timedelta(hours=3))]})
    assert c["connected"]["Eigenwallet"] == 100 and all("Eigenwallet" not in d["offline"] for d in c["days"][-3:])


def test_overlapping_outages_are_counted_once():
    o = [(H, H + timedelta(minutes=40)), (H + timedelta(minutes=20), H + timedelta(hours=1))]
    d = next(x for x in cov({H: 0}, {"Eigenwallet": o})["days"] if x["day"] == "2026-12-28")
    assert d["offline"]["Eigenwallet"] == 60 and d["connected"]["Eigenwallet"] == 100


def test_an_outage_of_one_source_never_excuses_another():
    c = cov({H: 0}, {"Eigenwallet": [(H, H + timedelta(hours=1))]}, source="Bisq")
    assert c["connected"]["Bisq"] < 100


def eigen(monkeypatch, answer):
    """The site's own read of the list, after the node has sent nothing for 10 minutes."""
    said = []

    async def none(*a, **k):
        return None

    async def noted(source, reason):
        said.append((source, reason))

    monkeypatch.setattr(app, "supabase_latest_venue_quote", none)
    monkeypatch.setattr(app, "supabase_store_venue_quote", none)
    monkeypatch.setattr(app, "note_source_outage", noted)
    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(app, "venue_client", lambda: client)
    asyncio.run(app.Eigenwallet().fetch())
    return said


def boom(req):
    raise httpx.ConnectError("no answer", request=req)


def slow(req):
    raise httpx.ReadTimeout("too slow", request=req)


@pytest.mark.parametrize("answer", [boom, slow, lambda r: httpx.Response(530), lambda r: httpx.Response(503), lambda r: httpx.Response(200, json=[])])
def test_a_list_that_is_down_is_their_outage(monkeypatch, answer):
    assert eigen(monkeypatch, answer) == [("Eigenwallet", "unavailable")]


@pytest.mark.parametrize("answer", [
    lambda r: httpx.Response(403), lambda r: httpx.Response(429),  # refused: about this site
    lambda r: httpx.Response(200, json=[{"testnet": False, "version": "5.3.1", "price": 797256, "minSwapAmount": 1, "maxSwapAmount": 29990728}]),
])
def test_a_refusal_or_a_working_list_is_not(monkeypatch, answer):
    assert eigen(monkeypatch, answer) == []


def test_a_list_that_hangs_is_their_outage(monkeypatch):
    async def hang(req):
        await asyncio.sleep(5)

    monkeypatch.setattr(app, "VENUE_FETCH_DEADLINE", .2)
    assert eigen(monkeypatch, hang) == [("Eigenwallet", "unavailable")]
