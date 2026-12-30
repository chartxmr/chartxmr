"""Eigenwallet's makers are asked directly, through Tor only, and the public list is the fallback."""
import asyncio
import json

import httpx
import pytest

import basicswap_pusher as bp

em = pytest.importorskip("eigenwallet_makers", reason="needs the cryptography package")


def maker(price, max_sats, version="5.2.0", peer="p"):
    return {"peerId": peer, "price": price, "minSwapAmount": 46000, "maxSwapAmount": max_sats, "version": version, "testnet": False}


class FakeReader:
    def __init__(self, found):
        self.found, self.asked = found, []

    def makers(self):
        return self.found

    def also(self, listed):
        self.asked += listed


def pushed(monkeypatch, found, listed, status=200):
    sent = []
    monkeypatch.setattr(bp, "EIGENWALLET_READER", FakeReader(found) if found is not None else None)
    monkeypatch.setattr(bp, "PUBLIC_CLIENT", None)
    monkeypatch.setattr(bp, "post_snapshot", lambda c, e, snap, name, text: sent.append((snap, text)))
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status, json=listed)))
    bp.push_eigenwallet_once(client, "https://x/api/ingest/eigenwallet")
    return sent


LISTED = [maker(842689, 50_000_000, peer="a")]


def test_makers_own_answers_come_before_the_list(monkeypatch):
    (snap, text), = pushed(monkeypatch, [maker(840000, 50_000_000), maker(844000, 90_000_000), maker(100, 0), maker(700000, 9_000_000, "4.9.2")], LISTED)
    assert snap["btc_per_xmr"] == pytest.approx(0.00842) and snap["maker_count"] == 2 and "(direct)" in text


@pytest.mark.parametrize("found", [None, [], [maker(840000, 0)]])
def test_the_list_is_used_when_no_maker_answers(monkeypatch, found):
    (snap, text), = pushed(monkeypatch, found, LISTED)
    assert snap["btc_per_xmr"] == pytest.approx(0.00842689) and "(list)" in text


def test_a_list_that_is_gone_does_not_stop_the_makers(monkeypatch):
    assert len(pushed(monkeypatch, [maker(840000, 50_000_000)], {"error": "gone"}, 503)) == 1
    assert pushed(monkeypatch, None, {"error": "gone"}, 503) == []


def test_listed_makers_are_asked_too():
    r = em.Reader(lambda t: None)
    r.also([{"peerId": "12D3KooWGRvf7qVQDrNR5nfYD6rKrbgeTi9x8RrbdxbmsPvxL4mw", "multiAddr": "/dns4/example.org/tcp/9939"}, {"peerId": "x"}, {"peerId": "y", "multiAddr": "/unix/tmp"}])
    assert list(r.list.known) == ["12D3KooWGRvf7qVQDrNR5nfYD6rKrbgeTi9x8RrbdxbmsPvxL4mw"]


def test_every_default_point_can_be_read():
    points = [em.parse_address(a) for a in em.RENDEZVOUS_POINTS]
    assert all(points) and len({p["peer"] for p in points}) == 4 and sum(p["host"].endswith(".onion") for p in points) == 4


def test_nothing_connects_without_tor(monkeypatch):
    seen = []

    async def refuse(host, port):
        seen.append((host, port))
        raise ConnectionRefusedError

    monkeypatch.setenv("TOR_SOCKS", "127.0.0.1:9")
    monkeypatch.setattr(em.asyncio, "open_connection", refuse)
    m = em.Makers(points=em.RENDEZVOUS_POINTS[:1])
    m.add("12D3KooWGRvf7qVQDrNR5nfYD6rKrbgeTi9x8RrbdxbmsPvxL4mw", ["/ip4/1.2.3.4/tcp/9939"])
    asyncio.run(m.round())
    assert set(seen) == {("127.0.0.1", 9)} and m.current() == [] and m.points_answered == 0


def test_addresses():
    onion = bytes(range(35))
    raw = em.varint(445) + onion + (9939).to_bytes(2, "big")
    text = em.address_text(raw)
    assert text.startswith("/onion3/") and em.parse_address(text)["port"] == 9939
    assert em.parse_address("/dns4/a.example/tcp/443/wss") == {"host": "a.example", "port": 443, "ws": True, "tls": True, "peer": None}
    for bad in ("", "/ip4/1.2.3.4/udp/1", "/dns4/a b/tcp/1", "/dns4/a/tcp/99999", "/onion3/short:1"):
        assert em.parse_address(bad) is None
    assert em.address_text(b"\xff\xff") is None


def test_broken_messages_are_refused():
    for raw in (b"\x0a\xff", b"\x0a\x05ab", b"\x0f", b"\xff" * 12):
        with pytest.raises(em.PeerError):
            em.fields(raw)
    assert em.fields(em.field(1, 3) + em.field(5, em.field(1, "ns"))) == {1: [3], 5: [em.field(1, "ns")]}


def test_busy_makers_are_asked_often_and_silent_ones_rarely(monkeypatch):
    m = em.Makers()
    m.add("a", ["/ip4/1.2.3.4/tcp/1"])
    answers = iter([(840000, 50_000_000), (840000, 0), None, None, None])

    async def answer(peer):
        got = next(answers)
        if got:
            m.quotes[peer] = {"at": 0.0, "maker": maker(*got)}
        return bool(got)

    monkeypatch.setattr(m, "quote_from", answer)
    monkeypatch.setattr(em.time, "monotonic", lambda: 1000.0)
    waits = []
    for i in range(5):
        if i == 3:
            m.quotes.clear()
        asyncio.run(m.ask_maker("a"))
        waits.append(m.known["a"]["due"] - 1000)
        assert m.due() == []
    assert waits == [em.MAKER_EVERY, em.EMPTY_EVERY, em.FAIL_FIRST, em.FAIL_FIRST * 2, em.FAIL_FIRST * 4]


def test_being_listed_again_keeps_the_address_that_worked_and_the_schedule():
    m = em.Makers()
    m.add("a", ["/ip4/1.2.3.4/tcp/1", "/ip4/1.2.3.4/tcp/2"])
    m.known["a"].update(addresses=["/ip4/1.2.3.4/tcp/2", "/ip4/1.2.3.4/tcp/1"], due=5.0, fails=2)
    m.add("a", ["/ip4/1.2.3.4/tcp/1", "/ip4/1.2.3.4/tcp/2"])
    assert m.known["a"]["addresses"][0].endswith("/2") and m.known["a"]["due"] == 5.0 and m.known["a"]["fails"] == 2
