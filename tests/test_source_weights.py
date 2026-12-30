"""How much each source counts: its share of the listed XMR, never more than 40%."""
import pytest
import app


def liquidity(bid, ask, at=0):
    """All of a source's XMR in one 0.25% slice, `at` slices from its own price."""
    row = lambda v: [0] * at + [v] + [0] * (app.DEPTH_SOURCE_BUCKETS - at - 1)
    return {"bucket_step_pct": 0.25, "bid_buckets": row(bid), "ask_buckets": row(ask)}


def rows(**sizes):
    return [{"provider": n, "extra": {"liquidity": liquidity(*v)} if v else {}} for n, v in sizes.items()]


def test_shares_follow_the_listed_xmr_when_none_is_over_the_limit():
    w = app.source_weights({"A": 100, "B": 200, "C": 300, "D": 400})
    assert w == pytest.approx({"A": .1, "B": .2, "C": .3, "D": .4})


def test_what_is_over_the_limit_goes_to_the_others_by_size():
    w = app.source_weights({"Eigenwallet": 7653, "Haveno": 2506, "Bisq": 447, "BasicSwap": 150})
    assert w["Eigenwallet"] == w["Haveno"] == pytest.approx(.4)
    assert w["Bisq"] == pytest.approx(.2 * 447 / 597) and w["BasicSwap"] == pytest.approx(.2 * 150 / 597)


@pytest.mark.parametrize("sizes", [
    {"A": 1}, {"A": 0}, {"A": 9000, "B": 1}, {"A": 0, "B": 5}, {"A": 9000, "B": 1, "C": 1}, {"A": 9000, "B": 0, "C": 0, "D": 0}, {"A": 0, "B": 0, "C": 0},
    {"A": 1e9, "B": 1e9, "C": 1e-9, "D": 0, "E": 3}, {"A": 5, "B": 5, "C": 5, "D": 5}])
def test_weights_add_up_to_one_and_keep_the_limit(sizes):
    w = app.source_weights(sizes)
    assert set(w) == set(sizes) and sum(w.values()) == pytest.approx(1)
    assert all(0 <= v <= max(app.WEIGHT_LIMIT, 1 / len(sizes)) + 1e-9 for v in w.values())


def test_two_sources_count_for_half_each():
    assert app.source_weights({"A": 9000, "B": 1}) == pytest.approx({"A": .5, "B": .5})


def test_a_missing_amount_makes_all_count_equally():
    assert app.source_weights({"A": 9000, "B": None, "C": 1}) == pytest.approx({"A": 1 / 3, "B": 1 / 3, "C": 1 / 3})
    price, w = app.weighted_price({"A": 400, "B": 404, "C": 408}, rows(A=(10, 10), B=None, C=(5, 5)))
    assert price == pytest.approx(404)
    assert app.source_weights({}) == {} and app.weighted_price({}, []) == (None, {})


def test_the_price_is_the_weighted_average():
    prices = {"Eigenwallet": 410.68, "Haveno": 397.71, "Bisq": 409.27, "BasicSwap": 400.45}
    price, w = app.weighted_price(prices, rows(Eigenwallet=(0, 7653), Haveno=(1500, 1006), Bisq=(217, 230), BasicSwap=(50, 100)))
    assert price == pytest.approx(404.77, abs=.01) and sum(w.values()) == pytest.approx(1, abs=.001)
    assert min(prices.values()) <= price <= max(prices.values())


def test_buy_and_sell_offers_count_the_same():
    prices = {"A": 400, "B": 400, "C": 400, "D": 400}
    _, w = app.weighted_price(prices, rows(A=(100, 0), B=(0, 100), C=(50, 50), D=(70, 30)))
    assert w == pytest.approx({n: .25 for n in prices})


def test_offers_past_five_percent_add_no_weight():
    prices = {"A": 400, "B": 400, "C": 400, "D": 400}
    near = rows(A=(10, 10), B=(20, 20), C=(20, 20), D=(20, 20))
    near[0]["extra"]["liquidity"]["ask_buckets"][30] = 100000  # 7.6% above
    assert app.weighted_price(prices, near)[1] == app.weighted_price(prices, rows(A=(10, 10), B=(20, 20), C=(20, 20), D=(20, 20)))[1]


def test_a_very_large_listing_moves_the_price_only_so_far():
    prices = {"A": 410, "B": 398, "C": 409, "D": 400}
    before, _ = app.weighted_price(prices, rows(A=(0, 7600), B=(1500, 1000), C=(200, 250), D=(50, 100)))
    for name in prices:
        sizes = dict(A=(0, 7600), B=(1500, 1000), C=(200, 250), D=(50, 100)); sizes[name] = (0, 1e6)
        after, w = app.weighted_price(prices, rows(**sizes))
        assert w[name] <= app.WEIGHT_LIMIT + 1e-9 and abs(after / before - 1) < .01


def test_btc_prices_use_the_same_rule():
    usd = {"A": 410, "B": 398, "C": 409, "D": 400}; r = rows(A=(0, 7600), B=(1500, 1000), C=(200, 250), D=(50, 100))
    p, w = app.weighted_price(usd, r); pb, wb = app.weighted_price({n: v / 49000 for n, v in usd.items()}, r)
    assert pb * 49000 == pytest.approx(p) and wb == pytest.approx(w)
