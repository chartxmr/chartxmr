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


class _Answers:
    """A local BasicSwap that answers every question the same way."""
    def __init__(self, data):
        self.data = data

    def post(self, *a, **k):
        return self

    get = post
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def test_an_error_inside_a_normal_answer_is_a_failed_read_not_an_empty_book(monkeypatch):
    import pytest
    sent = []
    monkeypatch.setattr(bp, "post_snapshot", lambda *a: sent.append(a) or True)
    busy = _Answers({"error": "timed out"})
    with pytest.raises(RuntimeError, match="timed out"):
        bp.fetch_basicswap_offers(busy)
    # Stablecoin offers read a few minutes ago must not stand in for the Bitcoin book.
    offers = [{"coin_from": "Monero", "coin_to": "USDC (Arc)", "rate": "400", "amount_from": "5", "amount_to": "2000"}] * 3
    monkeypatch.setattr(bp, "DOLLAR_CACHE", {"at": 0.0, "good_at": bp.time.time(), "offers": offers, "off": False})
    bp.push_once(busy, "https://example.invalid/api/ingest/basicswap")
    assert sent == []  # no reading and no "no offers" note
    assert bp.fetch_basicswap_dollar_offers(busy) == offers  # the last good list stays


def test_an_empty_book_is_still_reported_as_empty(monkeypatch):
    sent = []
    monkeypatch.setattr(bp, "DOLLAR_CACHE", {"at": 0.0, "good_at": 0.0, "offers": [], "off": False})
    monkeypatch.setattr(bp, "post_snapshot", lambda c, e, snap, label, detail: sent.append(snap) or True)
    bp.push_once(_Answers([]), "https://example.invalid/api/ingest/basicswap")
    assert len(sent) == 1 and sent[0]["note"] == "no_offers"


def test_old_stablecoin_offers_are_dropped_after_15_minutes_of_errors(monkeypatch):
    monkeypatch.setattr(bp, "DOLLAR_CACHE", {"at": 0.0, "good_at": bp.time.time() - 901, "offers": [{"x": 1}], "off": False})
    assert bp.fetch_basicswap_dollar_offers(_Answers({"error": "busy"})) == []
