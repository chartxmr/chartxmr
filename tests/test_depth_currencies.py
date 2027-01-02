"""Market depth counts open offers in every currency. None of it may reach a price."""
import copy

import pytest

import basicswap_pusher as bp
import haveno_book

XMR = 10 ** 12
ECB_XML = """<Cube time='2026-12-28'><Cube currency='USD' rate='1.2000'/><Cube currency='GBP' rate='0.8000'/><Cube currency='JPY' rate='180.00'/></Cube>"""


def offer(side, price, xmr):
    return {"direction": side, "price": str(price), "amount": str(int(xmr * XMR)), "state": "AVAILABLE"}


def two_sided(bid, ask, xmr=1):
    return [offer("BUY", bid, xmr), offer("BUY", bid, xmr), offer("SELL", ask, xmr), offer("SELL", ask, xmr)]


class Client:
    """Answers the ECB, the site's own chart address and BasicSwap."""

    def __init__(self, rows=(), ecb=ECB_XML, price=(400.0, 0.008)):
        self.rows, self.ecb, self.price, self.asked = list(rows), ecb, price, []

    def get(self, url, **_):
        self.asked.append(url)
        if "ecb" in url:
            if self.ecb is None:
                raise RuntimeError("down")
            return Answer(self.ecb)
        read_at = bp.datetime.now(bp.timezone.utc).isoformat()
        return Answer({"price_read_at": read_at, "benchmark": {"price": self.price[0], "price_btc": self.price[1]}})

    def post(self, url, json=None, **_):
        self.asked.append(json)
        side = "coin_from" if "coin_from" in json else "coin_to"
        return Answer([r for r in self.rows if r[side] == "Monero"])


class Answer:
    status_code = 200

    def __init__(self, body):
        self.body, self.text = body, body if isinstance(body, str) else ""

    def json(self):
        return self.body

    def raise_for_status(self):
        pass


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(bp, "PUBLIC_CLIENT", None)
    bp.ECB.update(next=0.0, at=0.0, usd={})
    bp.SITE_RATE.update(next=0.0, at=0.0, rate=None)
    bp.OTHER_OFFERS.update(at=0.0, good_at=0.0, offers=[])
    bp.DEPTH_LOG.clear()


def near(liq, side, pct=5):
    return sum(sum(liq.get(k, [])[:int(pct / bp.BUCKET_STEP_PCT)]) for k in (side + "_buckets", side + "_over_buckets"))


def reto(extra, client=None):
    book = {"USD": two_sided(396, 404), "USDT-ERC20": two_sided(396, 404), "BTC": two_sided(0.00792, 0.00808), **extra}
    before = bp.normalize_haveno_book(copy.deepcopy(book))
    after = bp.normalize_haveno_book(copy.deepcopy(book))
    bp.haveno_other_markets(client or Client(), book, after)
    strip = lambda snaps: [{k: v for k, v in s.items() if k != "liquidity"} for s in snaps]
    assert strip(before) == strip(after) and bp.price_of(before) == bp.price_of(after)
    return before[0]["liquidity"], after[0]["liquidity"]


def test_ecb_rates_are_dollars_per_unit():
    rates = bp.parse_ecb(ECB_XML)
    assert rates == {"EUR": 1.2, "GBP": pytest.approx(1.5), "JPY": pytest.approx(1.2 / 180)}
    assert bp.parse_ecb("<html>") == {}


def test_government_currencies_count_by_real_distance_even_with_one_side():
    # $400 is EUR 333.33 and GBP 266.67. A tiny offer counts like any other; one 6% away is outside 5%.
    before, after = reto({"EUR": [offer("SELL", 340, 7), offer("SELL", 353.4, 50), offer("BUY", 330, 0.02)], "GBP": [offer("SELL", 270, 3)]})
    assert near(after, "ask") - near(before, "ask") == pytest.approx(10)
    assert near(after, "bid") - near(before, "bid") == pytest.approx(0.02)
    assert near(after, "ask", 12) - near(before, "ask", 12) == pytest.approx(60)


def test_thin_dollar_and_btc_markets_count():
    before, after = reto({"USDC-ERC20": [offer("SELL", 405, 4)]})
    assert near(after, "ask") - near(before, "ask") == pytest.approx(4)
    book = {"USD": two_sided(396, 404), "BTC": [offer("SELL", 0.0081, 9)]}
    snaps = bp.normalize_haveno_book(copy.deepcopy(book))
    start = near(snaps[0]["liquidity"], "ask")
    bp.haveno_other_markets(Client(), book, snaps)  # the site's rate is 400 / 0.008 = $50,000, so $400 is 0.008 BTC
    assert near(snaps[0]["liquidity"], "ask") - start == pytest.approx(9)


@pytest.mark.parametrize("flip", [False, True])
def test_coins_are_placed_from_their_own_middle_whichever_way_round(flip):
    q = (lambda p: 1 / p) if flip else (lambda p: p)
    book = {"USD": two_sided(396, 404), "BTC": two_sided(q(0.00792), q(0.00808)),
            "ETH": [offer("BUY", q(0.129), 2), offer("SELL", q(0.131), 5), offer("SELL", q(0.145), 40)]}
    snaps = bp.normalize_haveno_book(copy.deepcopy(book))
    ask, bid = near(snaps[0]["liquidity"], "ask"), near(snaps[0]["liquidity"], "bid")
    bp.haveno_other_markets(Client(), book, snaps)
    assert near(snaps[0]["liquidity"], "ask") - ask == pytest.approx(5)
    assert near(snaps[0]["liquidity"], "bid") - bid == pytest.approx(2)


def test_a_coin_with_only_sellers_cannot_be_placed():
    before, after = reto({"LTC": [offer("SELL", 4.1, 30)]})
    assert before == after


def test_without_ecb_a_currency_uses_its_own_middle_or_is_left_out():
    before, after = reto({"EUR": [offer("BUY", 330, 2), offer("SELL", 336, 3)], "GBP": [offer("SELL", 270, 3)]}, Client(ecb=None))
    assert near(after, "ask") - near(before, "ask") == pytest.approx(3)
    assert near(after, "bid") - near(before, "bid") == pytest.approx(2)


def test_dollar_markets_are_placed_from_retoswaps_own_dollar_price():
    # Cash dollars sit 6% above the other market: an offer 2% above their own middle is about 5% above RetoSwap's price of 412, not 2%.
    book = {"USD": two_sided(420, 428, 10), "USDT-ERC20": two_sided(396, 404)}
    snaps = bp.normalize_haveno_book(book)
    assert snaps[0]["usd_price"] == 412
    liq = snaps[0]["liquidity"]
    assert near(liq, "ask", 3) == pytest.approx(2) and near(liq, "ask", 4) == pytest.approx(22)


def swap(a, b, rate, amount_from, amount_to, n=[0]):
    n[0] += 1
    return {"offer_id": str(n[0]), "coin_from": a, "coin_to": b, "rate": str(rate), "amount_from": str(amount_from), "amount_to": str(amount_to)}


def test_basicswap_counts_every_coin(monkeypatch):
    monkeypatch.setattr(bp, "BASICSWAP_URL", "http://127.0.0.1:12700/json/offers")
    btc = [swap("Monero", "Bitcoin", 0.00808, 5, 0.04), swap("Monero", "Bitcoin", 0.0081, 5, 0.04),
           swap("Bitcoin", "Monero", 1 / 0.00792, 0.04, 5), swap("Bitcoin", "Monero", 1 / 0.0079, 0.04, 5)]
    other = [swap("Monero", "Litecoin", 4.04, 6, 24), swap("Litecoin", "Monero", 1 / 3.96, 8, 2),
             swap("Monero", "USDT0 (Stable)", 404, 11, 4444), swap("Monero", "Dogecoin", 3000, 99, 1)]
    snap, _, _ = bp.normalize(btc)
    before = copy.deepcopy(snap)
    client = Client(btc + other)
    bp.basicswap_other_markets(client, snap)
    assert near(snap["liquidity"], "ask") - near(before["liquidity"], "ask") == pytest.approx(17)  # LTC 6 + USDT 11; one-sided DOGE can't be placed
    assert near(snap["liquidity"], "bid") - near(before["liquidity"], "bid") == pytest.approx(2)
    for k in before:
        assert k == "liquidity" or before[k] == snap[k]
    asked = len(client.asked)
    bp.basicswap_other_markets(client, copy.deepcopy(before))
    assert len(client.asked) == asked  # kept for five minutes


def test_a_fault_never_stops_a_reading():
    def broken(*_):
        raise ValueError("x")
    bp.with_other_markets(broken)
    book = {"USD": two_sided(396, 404), "XAU": [{"direction": "SELL", "price": "N/A", "amount": "1"}], "ZZZ": [None, {}]}
    snaps = bp.normalize_haveno_book(copy.deepcopy(book))
    bp.with_other_markets(bp.haveno_other_markets, Client(), book, snaps)
    assert snaps[0]["usd_price"] == 400


def test_coins_inverted():
    assert haveno_book.coins_inverted({"BTC": [offer("SELL", 125, 1)]}) is True
    assert haveno_book.coins_inverted({"USDT-ERC20": [offer("SELL", 400, 1)]}) is False
    assert haveno_book.coins_inverted({"EUR": [offer("SELL", 340, 1)]}) is None


def test_senders_never_look_at_who_posted_an_offer():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for name in ("basicswap_pusher.py", "haveno_book.py", "deploy/bisq-node/bisq_node_reader.py"):
        text = (root / name).read_text()
        for field in ("owner_node_address", "ownerNodeAddress", "pub_key_ring", "addr_from", "makerNodeAddress"):
            assert field not in text, (name, field)


def test_site_rate_comes_from_the_chart_address_and_only_while_fresh():
    class Site:
        def __init__(self, read_at):
            self.read_at, self.asked = read_at, []

        def get(self, url):
            self.asked.append(url)
            return Answer({"price_read_at": self.read_at, "benchmark": {"price": 400.0, "price_btc": 0.008}})

    site = Site(bp.datetime.now(bp.timezone.utc).isoformat())
    assert bp.site_btc_usd(site) == pytest.approx(50000)
    assert site.asked == [bp.SITE_URL + "/quotes"]
    bp.SITE_RATE.update(next=0.0, at=0.0, rate=None)
    assert bp.site_btc_usd(Site("2020-01-01T00:00:00+00:00")) is None
