"""Status uptime: the hourly save must see every saved row.

Supabase returns at most 1000 rows per request. Before Dec 15 2026 the hourly
save read its saved hours in one request, so once the table passed 1000 rows
the newest hours never looked saved, new hours were never written, and they
counted as 0 on Status. No network, Pi or Supabase needed.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import app

CAP = 1000


class Resp:
    def __init__(self, data, code=200):
        self._d, self.status_code, self.text = data, code, ""

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


class FakeSupabase:
    """Tiny PostgREST stand-in with Supabase's 1000-row cap. Rows come back in
    storage order unless 'order' is given, and an upsert moves a row to the end
    (as an UPDATE does in Postgres)."""

    def __init__(self, hourly, raw):
        self.hourly = dict(hourly)  # (hour_iso, source) -> row
        self.raw = raw

    async def get(self, url, headers=None, params=None):
        p = dict(params) if isinstance(params, list) else dict(params or {})
        lim, off = min(CAP, int(p.get("limit", CAP))), int(p.get("offset", 0))
        if url.endswith(app.SRC_HOURLY_TABLE):
            rows = list(self.hourly.values())
            lo = p.get("hour", "gte.").split(".", 1)[1]
            rows = [r for r in rows if r["hour"] >= lo]
            if "order" in p:
                rows.sort(key=lambda r: (r["hour"], r["source"]))
            return Resp(rows[off:off + lim])
        lo = [v for k, v in params if k == "observed_at" and v.startswith("gte.")][0][4:]
        hi = [v for k, v in params if k == "observed_at" and v.startswith("lt.")][0][3:]
        rows = [r for r in self.raw if lo <= r["observed_at"] < hi]
        return Resp(rows[off:off + lim])

    async def post(self, url, json=None, headers=None):
        for r in json:
            key = (r["hour"], r["source"])
            self.hourly.pop(key, None)
            self.hourly[key] = r
        return Resp(None, 201)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def test_hourly_save_reaches_new_hours_past_1000_rows(monkeypatch):
    start = datetime(2026, 12, 3, tzinfo=timezone.utc)
    saved_to = datetime(2026, 12, 14, 18, tzinfo=timezone.utc)
    now = datetime(2026, 12, 15, 10, 58, tzinfo=timezone.utc)
    hourly, h = {}, start
    while h < saved_to:
        for n in app.SRC_NAMES:
            hourly[(iso(h), n)] = {"hour": iso(h), "source": n, "readings": 60,
                                   "updated_at": "2026-12-14T00:00:00Z"}
        h += timedelta(hours=1)
    assert len(hourly) > CAP
    raw, m = [], saved_to - timedelta(minutes=5)
    while m < now:
        for n in app.SRC_NAMES:
            raw.append({"source": n, "price_usd_per_xmr": 300.0, "price_btc_per_xmr": 0.003,
                        "observed_at": iso(m + timedelta(seconds=10)),
                        "feed": app.BISQ_NODE_FEED if n == "Bisq" else None})
        m += timedelta(minutes=1)
    fake = FakeSupabase(hourly, raw)
    monkeypatch.setattr(app, "C", fake)
    monkeypatch.setattr(app, "_sb_ready", lambda: True)
    monkeypatch.setattr(app, "_sb_headers", lambda extra=None: {})
    monkeypatch.setattr(app, "SRC_STATE", {"done_hour": None, "retry_at": 0.0, "empty": set()})
    for _ in range(20):
        app.SRC_STATE["retry_at"] = 0.0
        asyncio.run(app.source_hourly_maintenance(now))
    h = saved_to
    while h < now.replace(minute=0):
        for n in app.SRC_NAMES:
            row = fake.hourly.get((iso(h), n))
            assert row and row["readings"] == 60, (iso(h), n)
        h += timedelta(hours=1)
