"""BasicSwap: slow answers, no-offers notes and connection status.
No network, Pi or Supabase needed."""
import asyncio
from datetime import datetime, timezone

import app
import basicswap_pusher as bp


def test_local_read_waits_90_seconds():
    assert bp.LOCAL_BASICSWAP_TIMEOUT == 90.0


def test_no_offers_kind_from_book_rule_reason():
    assert bp.no_offers_kind("crossed book: best buy ...") == "crossed"
    assert bp.no_offers_kind("one-sided book: 0 buy, 1 sell offers") == "one_sided"
    assert bp.no_offers_kind("wide book: ...") == "wide"
    assert bp.no_offers_kind("") == "empty"


def test_pusher_sends_note_when_book_has_no_usable_price(monkeypatch):
    sent = []
    monkeypatch.setattr(bp, "fetch_basicswap_offers", lambda c: [])
    monkeypatch.setattr(bp, "fetch_basicswap_dollar_offers", lambda c: [])
    monkeypatch.setattr(bp, "post_snapshot", lambda c, e, snap, label, detail: sent.append(snap) or True)
    bp.push_once(None, "https://example.invalid/api/ingest/basicswap")
    assert sent and sent[0]["note"] == "no_offers" and "btc_per_xmr" not in sent[0]


def test_pusher_sends_no_note_when_basicswap_cannot_be_reached(monkeypatch):
    sent = []
    def boom(c):
        raise RuntimeError("timed out")
    monkeypatch.setattr(bp, "fetch_basicswap_offers", boom)
    monkeypatch.setattr(bp, "post_snapshot", lambda *a: sent.append(a) or True)
    bp.push_once(None, "https://example.invalid/api/ingest/basicswap")
    assert sent == []


def _cov(note):
    return {"as_of": None, "from": "2026-12-06", "windows": {}, "days": [],
            "now": {n: {"last_seen_s": None} for n in app.SRC_NAMES}, "basicswap_note": note}


def test_status_marks_idle_basicswap_with_no_offers_note():
    note = {"at": datetime.now(timezone.utc).isoformat(), "kind": "crossed"}
    out = app.status_payload({"benchmark": {}}, _cov(note))["now"]
    assert out["BasicSwap"]["state"] == "idle"
    assert out["BasicSwap"]["note"] == "no_offers" and out["BasicSwap"]["note_kind"] == "crossed"
    assert "note" not in out["Haveno"]


def test_status_has_no_note_without_one():
    out = app.status_payload({"benchmark": {}}, _cov(None))["now"]
    assert "note" not in out["BasicSwap"]


def test_note_ingest_never_becomes_a_reading(monkeypatch):
    monkeypatch.setattr(app, "_sb_ready", lambda: False)
    res = asyncio.run(app.basicswap_no_offers_note({"note": "no_offers", "kind": "<script>"}))
    assert res["status"] == "noted" and res["kind"] == "empty"
    assert asyncio.run(app.basicswap_note_latest())["kind"] == "empty"


def test_status_counts_basicswap_no_offer_minutes_as_connected():
    from datetime import datetime, timedelta, timezone
    import app
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    h = now - timedelta(hours=5)
    notes = {h + timedelta(minutes=k) for k in range(0, 60, 2)}  # a note every 2 minutes for one hour
    cov = app.status_coverage([], None, now=now, notes=notes)
    day = next(d for d in cov["days"] if d["day"] == "2026-12-20")
    assert day["BasicSwap"] > 0 and day["Haveno"] == 0
    assert cov["windows"]["24h"]["BasicSwap"] == round(100 * 60 / (24 * 60), 1)
