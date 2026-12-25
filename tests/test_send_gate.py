"""Local readings are sent when the price changes, without sending more often overall."""

import basicswap_pusher as bp



def test_change_goes_out_at_once_and_quiet_prices_repeat():
    g = bp.SendGate()
    assert g.due(1, 0)
    g.sent(1, 0)
    assert not g.due(1, 30) and not g.due(2, 5)
    assert g.due(2, 10)
    g.sent(2, 10)
    assert not g.due(2, 54) and g.due(2, 55)


def test_a_price_that_never_settles_stays_within_the_average():
    g, sends = bp.SendGate(), 0
    for now in range(0, 86400, 5):
        if g.due(now, now):
            g.sent(now, now)
            sends += 1
    assert sends <= 86400 / g.REFILL + g.BURST + 1


def test_failed_send_is_tried_again():
    g = bp.SendGate()
    assert g.due(1, 0) and g.due(1, 1)


def test_haveno_sends_only_when_due(monkeypatch):
    import haveno_book
    sent, price = [], [390.0]
    monkeypatch.setattr(bp, "HAVENO_GRPC", "127.0.0.1:1")
    monkeypatch.setattr(bp, "HAVENO_API_PASSWORD", "x")
    monkeypatch.setattr(bp, "HAVENO_GATE", bp.SendGate())
    monkeypatch.setattr(haveno_book, "fetch_offers_by_currency", lambda *a, **k: {})
    monkeypatch.setattr(bp, "normalize_haveno_book", lambda o: [{"pair": "XMR/USD", "usd_price": price[0], "matched_offers": 4}])
    monkeypatch.setattr(bp, "post_snapshot", lambda *a: sent.append(a[2][0]["usd_price"]) or True)
    clock = [100.0]
    monkeypatch.setattr(bp.time, "monotonic", lambda: clock[0])
    for step, p in ((0, 390.0), (10, 390.0), (10, 391.0), (10, 391.0), (36, 391.0)):
        clock[0] += step
        price[0] = p
        assert bp.push_haveno_daemon_once(None, "x") is True
    assert sent == [390.0, 391.0, 391.0]
