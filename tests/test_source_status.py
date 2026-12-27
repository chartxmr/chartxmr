"""Status: connected minutes over the minutes a source was open. Known outages of a source are left out; every other gap counts."""
from datetime import datetime, timedelta, timezone

import app

U = timezone.utc


def cov(gaps, now, start=datetime(2026, 12, 6, tzinfo=U)):
    """Every hour full for every source, except gaps {source: {hour: minutes}}."""
    rows, h = [], start
    while h < now:
        for n in app.SRC_NAMES:
            rows.append({"hour": h.isoformat(), "source": n, "readings": gaps.get(n, {}).get(h, 60)})
        h += timedelta(hours=1)
    return app.status_coverage(rows, None, now)


def span(a, b, v=0):
    return {a + timedelta(hours=k): v for k in range(int((b - a).total_seconds() // 3600))}


HALT = (datetime(2026, 12, 18, 21, tzinfo=U), datetime(2026, 12, 23, 14, tzinfo=U))
NOW = datetime(2026, 12, 27, tzinfo=U)


def day(c, k):
    return next(d for d in c["days"] if d["day"] == k)


def test_every_minute_connected_is_100():
    c = cov({}, NOW)
    assert c["connected"] == {**{n: 100.0 for n in app.SRC_NAMES}, "all": 100.0}
    assert all(d["offline"] == {} for d in c["days"])


def test_an_announced_halt_is_left_out():
    c = cov({"Haveno": span(*HALT)}, NOW)
    assert c["connected"]["Haveno"] == 100 and c["connected"]["all"] == 100
    assert c["windows"]["all"]["Haveno"] < 80  # the plain record keeps the gap
    d = day(c, "2026-12-20")
    assert d["connected"]["Haveno"] is None and d["offline"]["Haveno"] == 1440


def test_the_gap_after_the_halt_ended_counts():
    c = cov({"Haveno": span(HALT[0], HALT[1] + timedelta(hours=8))}, NOW)
    open_h = (NOW - datetime(2026, 12, 6, tzinfo=U)).total_seconds() / 3600 - (HALT[1] - HALT[0]).total_seconds() / 3600
    assert c["connected"]["Haveno"] == int(1000 * (open_h - 8) / open_h) / 10
    assert day(c, "2026-12-23")["connected"]["Haveno"] == 20.0  # 2 of the 10 open hours


def test_the_same_gap_on_another_source_counts():
    c = cov({"Bisq": span(*HALT)}, NOW)
    assert c["connected"]["Bisq"] < 80 and day(c, "2026-12-20")["connected"]["Bisq"] == 0
    assert "Bisq" not in day(c, "2026-12-20")["offline"]


def test_minutes_read_during_an_outage_still_count():
    c = cov({"Haveno": span(*HALT, v=15)}, NOW)
    d = day(c, "2026-12-20")
    assert d["connected"]["Haveno"] == 100 and d["offline"]["Haveno"] == 45 * 24


def test_one_missed_minute_never_rounds_to_100():
    c = cov({"Bisq": {datetime(2026, 12, 9, 4, tzinfo=U): 59}}, NOW)
    assert c["connected"]["Bisq"] == 99.9 and c["connected"]["all"] == 99.9


def test_the_total_adds_minutes_not_percentages():
    gone = span(datetime(2026, 12, 9, tzinfo=U), datetime(2026, 12, 11, tzinfo=U))
    c = cov({"Haveno": span(*HALT), "Bisq": gone}, NOW)
    opened = 4 * 21 * 24 - 113
    assert c["connected"]["all"] == int(1000 * (opened - 48) / opened) / 10


def test_outages_are_whole_hours_in_order():
    for n, spans in app.SOURCE_OFFLINE.items():
        assert n in app.SRC_NAMES
        for a, b in spans:
            x, y = (datetime.fromisoformat(v.replace("Z", "+00:00")) for v in (a, b))
            assert x < y and x.minute == y.minute == 0


def test_a_live_halt_shows_as_the_source_being_offline(monkeypatch):
    c = cov({}, NOW)
    for n in app.SRC_NAMES:
        c["now"][n] = {"last_seen_s": None}
    monkeypatch.setattr(app, "paused_sources", lambda: ["Haveno"])
    now = app.status_payload({}, c)["now"]
    assert now["Haveno"]["offline"] is True and "offline" not in now["Bisq"]


def test_the_footer_opens_status():
    page = open("dashboard.html", encoding="utf-8").read()
    assert '<a href="/#status" id="fStatus"' in page and "statusLink" not in page


def test_only_a_day_the_source_was_closed_throughout_is_drawn_empty():
    page = open("dashboard.html", encoding="utf-8").read()
    assert "shut:off>0&&open<=0," in page and "q.shut?'<i class=\"off\"></i>':'<i><u style" in page


def test_the_figures_cover_the_same_30_days_as_the_boxes():
    gone = span(datetime(2026, 12, 17, tzinfo=U), datetime(2026, 12, 18, tzinfo=U))
    c = cov({"BasicSwap": gone}, datetime(2027, 1, 15, 12, tzinfo=U))
    assert len(c["days"]) == 30 and c["days"][0]["day"] == "2026-12-17"
    assert c["connected"]["BasicSwap"] == int(1000 * (29.5 - 1) / 29.5) / 10
    c = cov({"BasicSwap": gone}, datetime(2027, 1, 16, 12, tzinfo=U))
    assert len(c["days"]) == 30 and c["connected"]["BasicSwap"] == 100
    assert c["windows"]["all"]["BasicSwap"] < 100  # the plain record keeps every day
