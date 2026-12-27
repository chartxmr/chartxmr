"""The 24-hour change compares the price now with the saved price at the same time yesterday."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import app

NOW = datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc)


class Reply:
    def __init__(self, rows):
        self.rows = rows

    def raise_for_status(self):
        pass

    def json(self):
        return self.rows


class Client:
    """Answers like the database: only rows inside the asked-for window, newest first."""

    def __init__(self, rows, down=False):
        self.rows, self.down, self.calls = rows, down, 0

    async def get(self, url, headers=None, params=None):
        self.calls += 1
        if self.down:
            raise RuntimeError("down")
        at = [v.split(".", 1) for k, v in params if k == "observed_at"]
        lo, hi = (datetime.fromisoformat(dict(at)[k].replace("Z", "+00:00")) for k in ("gte", "lte"))
        hit = sorted((r for r in self.rows if lo <= r[0] <= hi), reverse=True)
        return Reply([{"observed_at": t.isoformat(), "price_usd_per_xmr": u, "price_btc_per_xmr": b} for t, u, b in hit][:8])


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setattr(app, "_sb_ready", lambda: True)
    monkeypatch.setattr(app, "_sb_headers", lambda *a: {})
    monkeypatch.setattr(app.s, "supabase_url", "http://db")
    monkeypatch.setattr(app, "DAY_AGO", {"at": 0.0, "retry": 0.0, "value": None})

    def go(client, now=NOW):
        monkeypatch.setattr(app, "C", client)
        return asyncio.run(app.price_day_ago(now))
    return go


def ago(minutes, usd, btc=.007):
    return (NOW - timedelta(hours=24, minutes=minutes), usd, btc)


def test_uses_the_price_at_this_time_yesterday_not_midnight(ask):
    # 00:05 UTC: the new day is five minutes old, but yesterday at 00:05 is what counts.
    rows = [(NOW - timedelta(minutes=m), 400, .0071) for m in range(0, 30)] + [ago(m, 380) for m in range(0, 30)]
    got = ask(Client(rows))
    assert (got["usd"], got["btc"]) == (380, .007)


def test_one_odd_reading_cannot_set_it(ask):
    assert ask(Client([ago(0, 9000)] + [ago(m, 380) for m in range(1, 6)]))["usd"] == 380


def test_nothing_near_that_moment_gives_nothing(ask):
    assert ask(Client([ago(45, 380), ago(-10, 390)])) is None


def test_a_failed_read_keeps_the_last_answer_and_a_fresh_one_is_reused(ask):
    good = Client([ago(m, 380) for m in range(5)])
    assert ask(good)["usd"] == 380 and ask(good)["usd"] == 380 and good.calls == 1
    app.DAY_AGO["at"] -= 120; app.DAY_AGO["retry"] = 0.0
    assert ask(Client([], down=True))["usd"] == 380
    app.DAY_AGO["at"] -= 600; app.DAY_AGO["retry"] = 0.0
    assert ask(Client([], down=True)) is None
