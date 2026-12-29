"""Price-math tests: run with `python3 -m pytest -q` from the repo root.

These pin the rules described in the About panel so a future change that
alters how a source's price or the reference is calculated fails here first.
They need no network, Pi or Supabase.
"""
import inspect
import asyncio
import statistics

import pytest

import app
import basicswap_pusher as bp
import haveno_book as hb


# ---------- shared order-book rule (Bisq, BasicSwap, cloud fallbacks) ----------

def test_book_rule_midpoint_of_best_bid_and_best_ask():
    buys = [(0.0070, 2.0), (0.0071, 3.0)]
    sells = [(0.0073, 2.0), (0.0074, 1.0)]
    mid, bid, ask, why = bp.book_rule(buys, sells)
    assert (bid, ask, why) == (0.0071, 0.0073, "")
    assert mid == pytest.approx((0.0071 + 0.0073) / 2)


def test_book_rule_ignores_offer_far_from_median():
    # One buy at 1.0 BTC/XMR crossed the whole book.
    buys = [(0.0071, 2.0), (0.0070, 2.0), (1.0, 5.0)]
    sells = [(0.0073, 2.0), (0.0074, 2.0)]
    mid, bid, ask, why = bp.book_rule(buys, sells)
    assert bid == 0.0071 and ask == 0.0073
    assert mid == pytest.approx(0.0072)
    assert ">50% from the book median ignored" in why or why == ""


def test_book_rule_far_filter_needs_three_remaining():
    # Only two offers: nothing to compare against, so nothing is dropped.
    buys, sells, dropped = bp.without_far_offers([(0.007, 1.0)], [(0.02, 1.0)])
    assert dropped == 0 and buys == [(0.007, 1.0)] and sells == [(0.02, 1.0)]


def test_book_rule_ignores_small_offers_when_two_larger_remain():
    buys = [(0.0072, 0.1), (0.0070, 1.0), (0.0069, 2.0)]  # 0.1 XMR dust bid is best
    sells = [(0.0073, 1.0), (0.0074, 1.0)]
    mid, bid, ask, _ = bp.book_rule(buys, sells)
    assert bid == 0.0070  # dust bid skipped
    assert mid == pytest.approx((0.0070 + 0.0073) / 2)


def test_book_rule_keeps_small_offers_when_fewer_than_two_large():
    buys = [(0.0072, 0.1), (0.0070, 1.0)]  # only one offer >= 0.5 XMR
    sells = [(0.0073, 1.0), (0.0074, 1.0)]
    _, bid, _, _ = bp.book_rule(buys, sells)
    assert bid == 0.0072


def test_book_rule_tolerates_small_cross_rejects_large_cross():
    ok = bp.book_rule([(0.00731, 1.0), (0.0070, 1.0)], [(0.0073, 1.0), (0.0074, 1.0)])
    assert ok[0] is not None  # 0.14% cross is within 5%
    bad = bp.book_rule([(0.0078, 1.0), (0.0077, 1.0)], [(0.0073, 1.0), (0.0074, 1.0)])
    assert bad[0] is None and "crossed book" in bad[3]


def test_book_rule_stuck_buys_book_is_skipped():
    # Buys far above the market cross the whole book. An overlap over 5% is
    # skipped, no offers set aside.
    buys = [(0.00752000, 1.0), (0.00733015, 1.0), (0.00704, 2.0), (0.00700, 3.0)]
    sells = [(0.00709476, 1.0), (0.00712608, 1.0), (0.00718745, 2.0)]
    mid, _, _, why = bp.book_rule(buys, sells)
    assert mid is None and "crossed book" in why


def test_overlap_up_to_five_percent_counts_for_every_market():
    assert bp.MAX_BOOK_CROSS == inspect.signature(hb.book_midpoint).parameters["max_cross"].default == 0.05
    buys, sells = [(0.00834266, 1.0), (0.0080, 1.0)], [(0.00811900, 1.0), (0.0084, 1.0)]  # 2.75% overlap
    assert bp.book_rule(buys, sells)[0] == pytest.approx(0.00823083)
    snap = bp.normalize_bisq({"xmr_btc": {"buys": [{"price": p, "amount": a} for p, a in buys],
                                          "sells": [{"price": p, "amount": a} for p, a in sells]}})
    assert snap["btc_per_xmr"] == pytest.approx(0.00823083)
    for over, used in ((1.049, True), (1.051, False)):
        assert (bp.book_rule([(100 * over, 1.0), (99, 1.0)], [(100, 1.0), (105, 1.0)])[0] is not None) is used
        levels = [("buy", 100 * over, 1.0), ("buy", 99, 1.0), ("sell", 100, 1.0), ("sell", 105, 1.0)]
        assert (hb.book_midpoint(levels) is not None) is used


def test_book_rule_one_sided_book_is_skipped():
    mid, _, _, why = bp.book_rule([], [(0.0073, 1.0), (0.0074, 1.0)])
    assert mid is None and "one-sided" in why


# ---------- BasicSwap offer parsing ----------

def test_basicswap_normalize_parses_both_directions():
    payload = [
        {"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.0073", "amount_from": "2"},
        {"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.0074", "amount_from": "1"},
        # maker sends BTC for XMR: rate is XMR per BTC, so price = 1/rate
        {"coin_from": "Bitcoin", "coin_to": "Monero", "rate": str(1 / 0.0071), "amount_to": "2"},
        {"coin_from": "Bitcoin", "coin_to": "Monero", "rate": str(1 / 0.0070), "amount_to": "3"},
        {"coin_from": "Particl", "coin_to": "Bitcoin", "rate": "0.001"},  # other market
        {"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.0060", "is_expired": True},
    ]
    snap, matched, parsed = bp.normalize(payload)
    assert matched == 4 and parsed == 4
    assert snap["bid_btc_per_xmr"] == pytest.approx(0.0071)
    assert snap["ask_btc_per_xmr"] == pytest.approx(0.0073)
    assert snap["btc_per_xmr"] == pytest.approx(0.0072)
    assert snap["price_basis"] == "orderbook_midpoint"


def test_basicswap_normalize_wide_book_falls_back_to_sells():
    payload = [
        {"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.00759986", "amount_from": "1"},
        {"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.0076", "amount_from": "2"},
        {"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.0077", "amount_from": "1"},
        {"coin_from": "Bitcoin", "coin_to": "Monero", "rate": str(1 / 0.00533333), "amount_to": "1"},
        {"coin_from": "Bitcoin", "coin_to": "Monero", "rate": str(1 / 0.0052), "amount_to": "1"},
    ]
    snap, _, _ = bp.normalize(payload)
    assert snap["price_basis"] == "sell_only"
    assert snap["btc_per_xmr"] == pytest.approx((0.00759986 + 0.0076) / 2)
    assert snap["bid_btc_per_xmr"] is None and snap["ask_btc_per_xmr"] == pytest.approx(0.00759986)


def test_basicswap_normalize_crossed_book_still_skipped():
    payload = [
        {"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.0073", "amount_from": "1"},
        {"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.0074", "amount_from": "1"},
        {"coin_from": "Bitcoin", "coin_to": "Monero", "rate": str(1 / 0.0078), "amount_to": "1"},
        {"coin_from": "Bitcoin", "coin_to": "Monero", "rate": str(1 / 0.0077), "amount_to": "1"},
    ]
    assert bp.normalize(payload)[0] is None


# ---------- Eigenwallet (sell-only makers) ----------

def _maker(sats, max_sats=1_000_000, **kw):
    return {"price": sats, "maxSwapAmount": max_sats, "testnet": False, **kw}


def test_eigenwallet_average_of_two_lowest_real_size_asks():
    makers = [_maker(730_000), _maker(740_000), _maker(760_000), _maker(700_000, max_sats=100_000)]
    snap, _, _ = bp.normalize_eigenwallet(makers)
    # 700k maker is dust (<0.005 BTC) and two real makers exist, so it is skipped.
    assert snap["btc_per_xmr"] == pytest.approx((0.0073 + 0.0074) / 2)


def test_eigenwallet_drops_far_maker_and_testnet():
    makers = [_maker(730_000), _maker(740_000), _maker(750_000), _maker(100_000),
              _maker(500_000, testnet=True)]
    snap, mainnet, parsed = bp.normalize_eigenwallet(makers)
    assert mainnet == 4  # testnet maker excluded
    assert snap["btc_per_xmr"] == pytest.approx((0.0073 + 0.0074) / 2)


def test_eigenwallet_skips_makers_with_no_size():
    # A maker quoting max 0 can't trade (Eigenwallet's app: out of liquidity),
    # so its cheap price must not set Eigenwallet's price, even with few real makers.
    makers = [_maker(700_000, max_sats=0), _maker(730_000), _maker(740_000, max_sats=200_000)]
    snap, mainnet, parsed = bp.normalize_eigenwallet(makers)
    assert mainnet == 2 and parsed == 2
    assert snap["btc_per_xmr"] == pytest.approx((0.0073 + 0.0074) / 2)


def test_eigenwallet_skips_versions_eigenwallet_cannot_trade_with():
    makers = [_maker(730_000, version="5.1.0"), _maker(740_000, version="5.0.0"),
              _maker(710_000, version="4.13.2"), _maker(735_000)]  # no version field: kept
    snap, mainnet, _ = bp.normalize_eigenwallet(makers)
    assert mainnet == 3 and snap["maker_count"] == 3
    assert snap["btc_per_xmr"] == pytest.approx((0.0073 + 0.00735) / 2)


def test_eigenwallet_maker_usable_rules():
    assert bp.eigenwallet_maker_usable({"maxSwapAmount": 1, "version": "5.0.0-beta.1"})
    assert bp.eigenwallet_maker_usable({"price": 1})  # missing fields are not zero
    assert not bp.eigenwallet_maker_usable({"maxSwapAmount": 0})
    assert not bp.eigenwallet_maker_usable({"maxSwapAmount": 1, "version": "4.13.2"})


# ---------- Haveno daemon book ----------

def _hv(direction, price, xmr, **kw):
    return {"direction": direction, "price": str(price), "amount": str(int(xmr * 1e12)), **kw}


def test_haveno_book_midpoint_filters_far_and_small():
    offers = [_hv("BUY", 348, 2), _hv("BUY", 349, 0.1), _hv("BUY", 345, 1),
              _hv("SELL", 352, 1), _hv("SELL", 355, 2), _hv("SELL", 9000, 5)]
    levels = hb.offer_levels(offers, "USD")
    book = hb.book_midpoint(levels)
    assert book["bid"] == 348 and book["ask"] == 352  # 349 dust bid and 9000 ask ignored
    assert book["mid"] == pytest.approx(350)


def test_haveno_overlapping_book_is_skipped_like_the_others():
    buys, sells = [390.0, 379.0, 378.0], [370.0, 371.0, 372.0]
    levels = [("buy", p, 2.0) for p in buys] + [("sell", p, 2.0) for p in sells]
    assert hb.book_midpoint(levels) is None
    assert bp.book_rule([(p, 2.0) for p in buys], [(p, 2.0) for p in sells])[0] is None
    # A small overlap (up to 5%) still counts, with the same middle for both.
    buys, sells = [374.0, 365.0, 360.0], [371.0, 378.0, 380.0]
    levels = [("buy", p, 2.0) for p in buys] + [("sell", p, 2.0) for p in sells]
    assert hb.book_midpoint(levels)["mid"] == 372.5
    assert bp.book_rule([(p, 2.0) for p in buys], [(p, 2.0) for p in sells])[0] == 372.5


def test_haveno_btc_prices_are_inverted_to_btc_per_xmr():
    levels = hb.offer_levels([_hv("BUY", 1 / 0.0072, 1)], "BTC")
    assert levels[0][1] == pytest.approx(0.0072)


def test_haveno_dollar_price_is_median_of_qualifying_markets():
    def market(mid):
        return [_hv("BUY", mid - 1, 1), _hv("BUY", mid - 2, 1), _hv("SELL", mid + 1, 1), _hv("SELL", mid + 2, 1)]
    books = {"USD": market(350), "USDT-ERC20": market(352), "USDC-ERC20": market(346),
             "DAI-ERC20": [_hv("BUY", 349, 1), _hv("SELL", 351, 1)],  # one offer per side: not used
             "BTC": [_hv("BUY", 1 / 0.0071, 1), _hv("BUY", 1 / 0.0070, 1),
                     _hv("SELL", 1 / 0.0073, 1), _hv("SELL", 1 / 0.0074, 1)]}
    snaps = bp.normalize_haveno_book(books)
    usd = next(s for s in snaps if s["pair"] == "XMR/USD")
    btc = next(s for s in snaps if s["pair"] == "XMR/BTC")
    assert usd["usd_price"] == pytest.approx(350)
    assert set(usd["details"]["dollar_markets"]) == {"USD", "USDT-ERC20", "USDC-ERC20"}
    assert btc["btc_per_xmr"] == pytest.approx(0.0072)


def test_haveno_btc_book_needs_two_offers_per_side():
    # Its midpoint sets the BTC/USD rate for every BTC-priced source.
    books = {"USD": [_hv("BUY", 349, 1), _hv("BUY", 348, 1), _hv("SELL", 351, 1), _hv("SELL", 352, 1)],
             "BTC": [_hv("BUY", 1 / 0.0071, 1), _hv("SELL", 1 / 0.0073, 1), _hv("SELL", 1 / 0.0074, 1)]}
    snaps = bp.normalize_haveno_book(books)
    assert [s["pair"] for s in snaps] == ["XMR/USD"]


# ---------- reference: 5% outlier check, then plain average ----------

def test_outlier_more_than_5_percent_from_median_is_left_out():
    kept, dropped = app.split_outlier_venues({"Bisq": 350, "Haveno": 352, "BasicSwap": 348, "Eigenwallet": 370})
    assert set(kept) == {"Bisq", "Haveno", "BasicSwap"}  # 370 is 5.4% above the median 351
    assert dropped[0]["provider"] == "Eigenwallet"


def test_source_within_5_percent_is_kept():
    # Prices in BTC: Bisq 0.00742, Haveno 0.00747, BasicSwap 0.00757, Eigenwallet 0.00760.
    kept, dropped = app.split_outlier_venues({"Bisq": 0.00742, "Haveno": 0.00747, "BasicSwap": 0.00757, "Eigenwallet": 0.00760})
    assert len(kept) == 4 and dropped == []
    kept, dropped = app.split_outlier_venues({"Bisq": 350, "Haveno": 352, "BasicSwap": 348, "Eigenwallet": 364})
    assert len(kept) == 4 and dropped == []  # 3.7% high: kept


def test_outlier_check_needs_three_sources():
    kept, dropped = app.split_outlier_venues({"Bisq": 350, "Haveno": 500})
    assert len(kept) == 2 and dropped == []


def test_outlier_median_uses_true_median_for_even_count():
    # Even count: the median is the average of the middle two (350). Measured from
    # 350, 368 is 5.1% away (left out); measured from the upper-middle 352 it
    # would be 4.5% and wrongly kept.
    kept, dropped = app.split_outlier_venues({"A": 336, "B": 348, "C": 352, "D": 368})
    assert statistics.median([336, 348, 352, 368]) == 350
    assert [d["provider"] for d in dropped] == ["D"]
    assert set(kept) == {"A", "B", "C"}  # 336 is 4% below 350: kept


def test_reference_is_average_of_kept_sources():
    kept, _ = app.split_outlier_venues({"Bisq": 351.0, "Haveno": 349.0, "BasicSwap": 352.0, "Eigenwallet": 348.0})
    assert app.reference_price(kept.values()) == pytest.approx(350.0)
    assert app.reference_price([350.0, 351.0, 356.0]) == pytest.approx(352.3333333)
    assert app.reference_price([]) is None


def test_far_source_is_left_out_before_averaging():
    kept, _ = app.split_outlier_venues({"Bisq": 350.0, "Haveno": 352.0, "BasicSwap": 348.0, "Eigenwallet": 380.0})
    assert app.reference_price(kept.values()) == pytest.approx(350.0)


def test_average_equation_text():
    f = lambda v: f"{v:g}"
    assert app.average_equation([3], f, 3) == "Only one source: 3"
    assert app.average_equation([3, 1, 2], f, 2) == "(3 + 1 + 2) ÷ 3 = 2"


# ---------- BTC/USD rate ----------

def test_btc_usd_averages_haveno_and_bisq_when_close():
    rate, basis, parts = app.combine_btc_usd([90000, 90200, 90100], [90500], [], [], 0)
    assert rate == pytest.approx((90100 + 90500) / 2) and parts == {"Haveno": 90100, "Bisq": 90500}


def test_btc_usd_counts_both_up_to_five_percent_apart():
    assert app.combine_btc_usd([47591], [46000], [], [], 0, 46000)[0] == pytest.approx(46795.5)  # 3.5% apart


def test_btc_usd_further_apart_uses_the_one_closer_to_the_last_agreed_rate():
    assert app.combine_btc_usd([50000], [46000], [], [], 0, 46100)[:2] == (46000, "Bisq (closer to the last agreed rate)")
    assert app.combine_btc_usd([46000], [40000], [], [], 0, 46100)[0] == 46000
    assert app.combine_btc_usd([90000], [96000], [], [], 0)[0] is None  # nothing on record shows which one is off


@pytest.fixture
def rates(monkeypatch):
    saved = {}
    async def history(): return {"Haveno": [], "Bisq": []}
    async def last(): return dict(saved)
    monkeypatch.setattr(app, "btc_usd_part_history", history); monkeypatch.setattr(app, "supabase_last_agreed", last)
    monkeypatch.setattr(app, "BTCUSD_AGREED", {"rate": None, "time": None, "read": 0.0})
    monkeypatch.setattr(app, "BTCUSD_USED", {"rate": None, "at": 0.0, "read": 0.0})

    def read(haveno, bisq):
        async def h(): return haveno
        async def b(): return bisq
        monkeypatch.setattr(app, "haveno_implied_btc_usd", h); monkeypatch.setattr(app, "bisq_node_btc_usd", b)
        monkeypatch.setattr(app, "P2P_BTCUSD", {"rate": None, "at": 0.0, "parts": {}, "basis": ""})
        return asyncio.run(app.btc_usd_reference())
    return read, saved


def test_a_moved_rate_never_becomes_the_agreed_one(rates):
    read, _ = rates
    assert read(46200, 46000) == 46100
    for _ in range(5): assert read(50000, 46000) == 46000
    assert app.BTCUSD_AGREED["rate"] == 46100


def test_a_new_server_reads_the_saved_agreed_rate(rates):
    read, saved = rates
    saved["btcusd"] = (46100.0, "2026-12-23T20:00:00Z")
    assert read(50000, 46000) == 46000


def test_a_rate_kept_from_two_that_disagree_needs_confirming(rates, monkeypatch):
    read, _ = rates
    async def nothing(): return None
    monkeypatch.setattr(app, "supabase_last_used_rate", nothing); monkeypatch.setattr(app, "basicswap_implied_btc_usd", lambda: None)
    assert read(50200, 50000) == 50100
    assert read(54000, 60000) == 54000  # 8% from the last rate used
    app.BTCUSD_USED.update(rate=50100, at=app.BTCUSD_USED["at"])
    with pytest.raises(RuntimeError, match="not confirmed"):
        read(56000, 60000)
    app.BTCUSD_AGREED.update(rate=None, time=None)
    with pytest.raises(RuntimeError, match="unavailable"):
        read(50000, 60000)  # nothing on record shows which one is off


def test_btc_usd_uses_whichever_part_reports():
    assert app.combine_btc_usd([], [91000, 91200], [], [], 0)[0] == pytest.approx(91100)


def test_btc_usd_falls_back_only_within_30_minutes():
    now = 10_000.0
    fresh = [(now - 20 * 60, 90000.0)]
    stale = [(now - 40 * 60, 90000.0)]
    assert app.combine_btc_usd([], [], fresh, [], now)[0] == 90000.0
    assert app.combine_btc_usd([], [], stale, stale, now)[0] is None


# ---------- other currencies (EUR etc.) ----------

def test_fiat_mid_sent_only_for_tight_two_sided_books(monkeypatch):
    monkeypatch.setattr(bp, "FIAT_CODES", ("EUR", "CAD", "GBP"))
    books = {
        "EUR": [_hv("BUY", 341, 1), _hv("BUY", 340, 1), _hv("SELL", 348, 1), _hv("SELL", 349, 1)],  # ~2% wide
        "CAD": [_hv("BUY", 486, 1), _hv("BUY", 480, 1), _hv("SELL", 535, 1), _hv("SELL", 540, 1)],  # ~10% wide
        "GBP": [_hv("BUY", 262, 1), _hv("SELL", 287, 1), _hv("SELL", 290, 1)],                       # one buy
    }
    assert bp.fiat_mids(books) == {"fiat_EUR": pytest.approx(344.5)}


def test_other_currencies_are_off():
    # USD and BTC only; any currency rate a pusher sends is ignored.
    assert app.FX_CODES == ()
    assert app.clean_fx({"EUR": "0.98", "usd": 1, "XYZ": 2, "GBP": -1}) == {}


# ---------- per-source hourly archive and spread history ----------

def test_source_hours_use_median_per_hour_and_skip_public_bisq():
    from datetime import datetime, timezone
    h = datetime(2026, 12, 8, 14, tzinfo=timezone.utc)
    from datetime import timedelta
    m = lambda k: h + timedelta(minutes=k)
    rows = [(h, "Haveno", 350.0, 0.0072, m(1)), (h, "Haveno", 352.0, 0.0073, m(1)), (h, "Haveno", 900.0, 0.0074, m(7)),
            (h, "BasicSwap", None, 0.0073, m(3))]
    out = {x["source"]: x for x in app.build_source_hours(rows)}
    assert out["Haveno"]["price_usd"] == 352.0 and out["Haveno"]["price_btc"] == 0.0073
    # usable minutes (a reading counts for its minute and the next 9, the price's 10-minute rule): 1-16
    assert out["Haveno"]["readings"] == 16
    assert out["BasicSwap"]["price_usd"] is None and out["BasicSwap"]["readings"] == 10


def test_book_rule_wide_book_is_left_out():
    # BasicSwap best buy 0.0062, best sell 0.00741784 (~18% wide).
    buys = [(0.0062, 1.0), (0.0061, 2.0), (0.0060, 1.0)]
    sells = [(0.00741784, 1.0), (0.0075, 2.0), (0.0076, 1.0)]
    mid, bid, ask, why = bp.book_rule(buys, sells)
    assert mid is None and "wide book" in why


def test_book_rule_normal_width_kept():
    # Bid 0.00694541 / ask 0.0071231 (~2.5% wide) still counts.
    mid, _, _, why = bp.book_rule([(0.00694541, 1.0), (0.0069, 1.0)], [(0.0071231, 1.0), (0.0072, 1.0)])
    assert why == "" and mid == pytest.approx((0.00694541 + 0.0071231) / 2)


# ---------- one book-width limit for every source book ----------

def test_book_rule_keeps_book_under_10_percent_wide():
    # Haveno USD was 8.96% wide here; the same width counts everywhere.
    mid, _, _, why = bp.book_rule([(332.84, 1.0), (330, 1.0)], [(364.05, 1.0), (366, 1.0)])
    assert why == "" and mid == pytest.approx((332.84 + 364.05) / 2)


def test_book_rule_leaves_out_book_over_10_percent_wide():
    mid, _, _, why = bp.book_rule([(0.0067, 1.0), (0.0066, 1.0)], [(0.0075, 1.0), (0.0076, 1.0)])
    assert mid is None and "wide book" in why


def test_haveno_dollar_market_over_10_percent_wide_is_left_out():
    def market(bid, ask):
        return [_hv("BUY", bid, 1), _hv("BUY", bid - 1, 1), _hv("SELL", ask, 1), _hv("SELL", ask + 1, 1)]
    books = {"USD": market(332.84, 364.05),         # 8.96% wide: counts
             "USDT-ERC20": market(334.69, 349.43),  # 4.31% wide: counts
             "USDT-TRC20": market(320, 362)}        # 12.3% wide: left out
    usd = next(s for s in bp.normalize_haveno_book(books) if s["pair"] == "XMR/USD")
    assert set(usd["details"]["dollar_markets"]) == {"USD", "USDT-ERC20"}


def test_haveno_btc_book_over_10_percent_wide_is_left_out():
    books = {"BTC": [_hv("BUY", 1 / 0.0067, 1), _hv("BUY", 1 / 0.0066, 1),
                     _hv("SELL", 1 / 0.0075, 1), _hv("SELL", 1 / 0.0076, 1)]}
    assert [s["pair"] for s in bp.normalize_haveno_book(books)] == []


# ---------- BasicSwap falls back to its sell offers ----------

def test_sell_only_price_averages_two_lowest_real_size_sells():
    buys = [(0.00533333, 1.0), (0.0052, 1.0)]
    sells = [(0.00759986, 1.0), (0.0076, 2.0), (0.0077, 1.0), (0.0075, 0.1)]
    price, lowest = bp.sell_only_price(buys, sells)
    assert price == pytest.approx((0.00759986 + 0.0076) / 2) and lowest == pytest.approx(0.00759986)


def test_basicswap_wide_book_uses_sell_offers():
    # Best buy 0.00533333, best sell 0.00759986, 35% apart (2 buy, 39 sell).
    buys = [(0.00533333, 1.0), (0.0052, 1.0)]
    sells = [(0.00759986, 1.0), (0.0076, 2.0), (0.0077, 1.0)]
    assert bp.book_rule(buys, sells)[0] is None
    assert bp.sell_only_price(buys, sells)[0] == pytest.approx((0.00759986 + 0.0076) / 2)


def test_bisq_book_rule_still_leaves_wide_book_out():
    mid, _, _, why = bp.book_rule([(0.0067, 1.0), (0.0066, 1.0)], [(0.0075, 1.0), (0.0076, 1.0)])
    assert mid is None and "wide book" in why


def test_server_marks_basicswap_sell_only():
    assert app.sell_only_extra({"price_basis": "sell_only"}) == {"price_basis": app.SELL_ONLY_TEXT}
    assert app.sell_only_extra({"price_basis": "orderbook_midpoint"}) == {}
    assert app.sell_only_extra(None) == {}


# ---------- BasicSwap stablecoin books ----------

def _offer(a, b, rate, amt_from=None, amt_to=None):
    return {"coin_from": a, "coin_to": b, "rate": str(rate),
            "amount_from": None if amt_from is None else str(amt_from),
            "amount_to": None if amt_to is None else str(amt_to)}


# A real XMR/USDC (Arc) book (buys priced as USDC per XMR).
DEC11_USDC = [
    _offer("USDC (Arc)", "Monero", 1 / 326.69238, amt_to=1.38356),
    _offer("USDC (Arc)", "Monero", 1 / 326.69238, amt_to=0.306098),
    _offer("USDC (Arc)", "Monero", 1 / 323.03998, amt_to=0.309559),
    _offer("USDC (Arc)", "Monero", 1 / 322.19971, amt_to=4.18995),
    _offer("Monero", "USDC (Arc)", 337.55731, amt_from=5),
    _offer("Monero", "USDC (Arc)", 339.38992, amt_from=44.196),
    _offer("Monero", "USDC (Arc)", 357.32407, amt_from=10),
    _offer("Monero", "USDT0 (Stable)", 355.91393, amt_from=10),
]


def test_usdc_book_counts_and_usdt0_does_not():
    books = bp.dollar_books(DEC11_USDC)
    assert list(books) == ["USDC (Arc)"]  # USDT0: one sell offer, no buys
    b = books["USDC (Arc)"]
    # Buys under 0.5 XMR ignored: best buy 326.69 (1.38 XMR), best sell 337.56.
    assert (round(b["bid"], 2), round(b["ask"], 2)) == (326.69, 337.56)
    assert b["mid"] == pytest.approx((326.69238 + 337.55731) / 2)
    assert (b["bid_count"], b["ask_count"]) == (2, 3)


def test_dollar_book_needs_two_offers_each_side():
    offers = [_offer("USDC (Arc)", "Monero", 1 / 330, amt_to=2),
              _offer("Monero", "USDC (Arc)", 335, amt_from=2),
              _offer("Monero", "USDC (Arc)", 336, amt_from=2)]
    assert bp.dollar_books(offers) == {}


def test_dollar_book_over_10_percent_wide_is_left_out():
    offers = [_offer("USDC (Arc)", "Monero", 1 / 300, amt_to=2), _offer("USDC (Arc)", "Monero", 1 / 299, amt_to=2),
              _offer("Monero", "USDC (Arc)", 340, amt_from=2), _offer("Monero", "USDC (Arc)", 341, amt_from=2)]
    assert bp.dollar_books(offers) == {}


def test_xmr_btc_snapshot_unchanged_by_dollar_books():
    snap = {"source": "BasicSwap", "pair": "XMR/BTC", "btc_per_xmr": 0.0071849,
            "bid_btc_per_xmr": 0.0071784, "ask_btc_per_xmr": 0.0071913, "price_basis": "orderbook_midpoint",
            "liquidity": {"bid_xmr": 1.0, "ask_xmr": 2.0, "bid_offers": 1, "ask_offers": 1, "largest_xmr": 2.0}}
    out = bp.with_dollar_books(snap, bp.dollar_books(DEC11_USDC))
    for k in ("pair", "btc_per_xmr", "bid_btc_per_xmr", "ask_btc_per_xmr", "price_basis"):
        assert out[k] == snap[k]
    assert out["dollar_books"]["USDC (Arc)"]["mid"] == pytest.approx(332.124845, abs=1e-5)
    assert bp.with_dollar_books(snap, {}) is snap


def test_no_xmr_btc_reading_uses_dollar_books_alone():
    out = bp.with_dollar_books(None, bp.dollar_books(DEC11_USDC))
    assert out["pair"] == "XMR/USD"
    assert out["usd_price"] == pytest.approx((326.69238 + 337.55731) / 2)


def test_server_basicswap_books_count_equally():
    # XMR/BTC converted $330 and USDC $332.12: two books -> their average.
    assert app.basicswap_dollar_price([330.0, 332.12]) == pytest.approx(331.06)
    # Three books: the median.
    assert app.basicswap_dollar_price([330.0, 332.0, 340.0]) == pytest.approx(332.0)
    # A book more than 15% from the median is dropped first.
    assert app.basicswap_dollar_price([330.0, 332.0, 420.0]) == pytest.approx(331.0)
    # Two books too far apart: XMR/BTC (listed first) alone.
    assert app.basicswap_dollar_price([330.0, 600.0]) == 330.0
    assert app.basicswap_dollar_price([]) is None


def test_server_cleans_dollar_books():
    raw = {"USDC (Arc)": {"mid": 332.12, "bid": 326.69, "ask": 337.56, "bid_count": 2, "ask_count": 3},
           "Ethereum": {"mid": 5.0}, "USDT0 (Stable)": {"mid": 5.0}}
    assert list(app.clean_dollar_books(raw)) == ["USDC (Arc)"]
    assert app.clean_dollar_books(None) == {}


def _ingest(monkeypatch, body, rate=46000.0):
    from fastapi.testclient import TestClient
    stored = []
    async def fake_rate(): return rate
    async def fake_store(*a, **k): return None
    async def fake_sb(rec): stored.append(rec); return True
    async def fake_refresh(): return None
    monkeypatch.setattr(app, "ingest_authorized", lambda *a: True)
    monkeypatch.setattr(app, "btc_usd_reference", fake_rate)
    monkeypatch.setattr(app, "store", fake_store)
    monkeypatch.setattr(app, "supabase_store_basic_swap", fake_sb)
    monkeypatch.setattr(app, "refresh_after_ingest", fake_refresh)
    r = TestClient(app.app).post("/api/ingest/basicswap", json=body)
    assert r.status_code == 200, r.text
    return stored[-1]


def test_ingest_xmr_btc_alone_is_unchanged(monkeypatch):
    rec = _ingest(monkeypatch, {"pair": "XMR/BTC", "btc_per_xmr": 0.0072})
    assert rec["price"] == pytest.approx(0.0072 * 46000) and rec["btc_per_xmr"] == 0.0072


def test_ingest_averages_xmr_btc_and_usdc_books(monkeypatch):
    rec = _ingest(monkeypatch, {"pair": "XMR/BTC", "btc_per_xmr": 0.0072,
                                "dollar_books": {"USDC (Arc)": {"mid": 332.12, "bid_count": 3, "ask_count": 3}}})
    assert rec["price"] == pytest.approx((0.0072 * 46000 + 332.12) / 2)
    assert rec["btc_per_xmr"] == 0.0072  # BTC price is never mixed


def test_ingest_ignores_two_offer_stablecoin_book_next_to_xmr_btc(monkeypatch):
    # XMR/BTC 0.0081670721 at 46953.3006 = 383.47; USDC (Arc) 2x2 at 370.99 no longer pulls it to 377.23.
    rec = _ingest(monkeypatch, {"pair": "XMR/BTC", "btc_per_xmr": 0.0081670721,
                                "dollar_books": {"USDC (Arc)": {"mid": 370.988088, "bid_count": 2, "ask_count": 2}}},
                  rate=46953.3006)
    assert rec["price"] == pytest.approx(0.0081670721 * 46953.3006)
    assert rec["btc_per_xmr"] == 0.0081670721


def test_ingest_two_offer_book_still_counts_without_xmr_btc(monkeypatch):
    # With no XMR/BTC reading, BasicSwap stays in the price from its stablecoin books (Pi rule: >=2 per side).
    rec = _ingest(monkeypatch, {"pair": "XMR/USD", "usd_price": 370.99,
                                "dollar_books": {"USDC (Arc)": {"mid": 370.99, "bid_count": 2, "ask_count": 2}}})
    assert rec["price"] == pytest.approx(370.99) and rec["btc_per_xmr"] is None


def test_ingest_dollar_books_alone_have_no_btc_price(monkeypatch):
    rec = _ingest(monkeypatch, {"pair": "XMR/USD", "usd_price": 332.12,
                                "dollar_books": {"USDC (Arc)": {"mid": 332.12}}})
    assert rec["price"] == pytest.approx(332.12) and rec["btc_per_xmr"] is None


class _Resp:
    def __init__(self, rows): self.rows, self.status_code = rows, 200
    def json(self): return self.rows


class _Client:
    def __init__(self, answer): self.answer, self.calls = answer, 0
    def post(self, url, json, headers, timeout):
        self.calls += 1
        return _Resp(self.answer(json))


def _reset_dollar_cache(monkeypatch):
    monkeypatch.setattr(bp, "DOLLAR_CACHE", {"at": 0.0, "good_at": 0.0, "offers": [], "off": False})


def test_dollar_offers_asked_at_most_every_5_minutes(monkeypatch):
    _reset_dollar_cache(monkeypatch)
    c = _Client(lambda q: [o for o in DEC11_USDC if {o["coin_from"], o["coin_to"]} == {"Monero", "USDC (Arc)"}]
                if "USDC_ARC" in (q["coin_from"], q["coin_to"]) else [])
    first = bp.fetch_basicswap_dollar_offers(c)
    calls = c.calls
    assert calls == 4 and first
    assert bp.fetch_basicswap_dollar_offers(c) == first and c.calls == calls  # cached, no new queries


def test_dollar_offers_off_when_filter_ignored(monkeypatch):
    _reset_dollar_cache(monkeypatch)
    c = _Client(lambda q: DEC11_USDC + [{"coin_from": "Monero", "coin_to": "Bitcoin", "rate": "0.0072"}])
    assert bp.fetch_basicswap_dollar_offers(c) == []
    assert bp.DOLLAR_CACHE["off"] is True


# ---------- depth view (display only) ----------

def test_depth_buckets_slice_by_distance_from_middle():
    lv = [("buy", 99.9, 1.0), ("buy", 99.6, 2.0), ("sell", 100.1, 3.0), ("sell", 100.3, 0.2), ("sell", 120.0, 9.0)]
    d = bp.depth_buckets(lv, 100.0)
    assert d["bid_buckets"][0] == 1.0 and d["bid_buckets"][1] == 2.0
    assert d["ask_buckets"][0] == 3.0 and d["ask_buckets"][1] == 0.2
    assert sum(d["ask_buckets"]) == pytest.approx(3.2)  # 20% away is beyond 12%, not counted
    assert d["best_bid_off"] == pytest.approx(-0.001)
    # Two sells of 0.5 XMR or more exist, so the 0.2 XMR one can't be the best.
    assert d["best_ask_off"] == pytest.approx(0.001)


def test_book_liquidity_carries_buckets_and_server_keeps_them():
    liq = bp.book_liquidity([("buy", 99.0, 1.0), ("sell", 101.0, 1.0)], 100.0, "offer amounts (local node)")
    clean = app.clean_liquidity(liq)
    assert clean["bid_buckets"][4] == 1.0 and clean["ask_buckets"][4] == 1.0
    assert clean["bucket_step_pct"] == 0.25
    bad = dict(liq, bid_buckets=["x"])
    assert "bid_buckets" not in app.clean_liquidity(bad)


def test_merge_liquidity_adds_buckets():
    a = bp.book_liquidity([("buy", 99.9, 1.0), ("sell", 100.1, 1.0)], 100.0, "x")
    b = bp.book_liquidity([("buy", 99.9, 2.0), ("sell", 100.1, 4.0)], 100.0, "x")
    m = bp.merge_liquidity([a, b])
    assert m["bid_buckets"][0] == 3.0 and m["ask_buckets"][0] == 5.0


def test_depth_view_lines_sources_up_against_reference():
    liq = app.clean_liquidity(bp.book_liquidity([("buy", 99.9, 1.0), ("sell", 100.1, 2.0)], 100.0, "x"))
    eig = app.clean_liquidity(bp.book_liquidity([("sell", 102.0, 5.0)], 101.0, "maker max swap size (stated)"))
    view = app.depth_view([{"provider": "Bisq", "price": 100.0}, {"provider": "Eigenwallet", "price": 101.0}],
                          [{"provider": "Bisq", "extra": {"liquidity": liq}},
                           {"provider": "Eigenwallet", "extra": {"liquidity": eig}}], 100.0)
    assert view["venues"]["Bisq"]["bid"][0] == 1.0 and view["venues"]["Bisq"]["ask"][0] == 2.0
    # Eigenwallet: 102 is 0.99% above its own 101; that 0.75-1.0% slice is placed at its
    # centre (101.88), 1.88% above the 100 reference, so the 1.5-2.0% row (approximate).
    assert view["venues"]["Eigenwallet"]["ask"][3] == 5.0 and view["venues"]["Eigenwallet"]["up_to"] is True
    assert view["best_bid"] == {"price": 99.9, "provider": "Bisq"}
    assert view["best_ask"] == {"price": 100.1, "provider": "Bisq"}


def test_depth_view_is_measured_from_the_price():
    # Market depth shows the same price as the chart. A sell-only source can pull that price above
    # another source's cheapest sell offer, which is then better than any price in the first row and counted there.
    liq = app.clean_liquidity(bp.book_liquidity([("buy", 99.1, 1.0), ("sell", 100.9, 2.0)], 100.0, "x"))
    eig = app.clean_liquidity(bp.book_liquidity([("sell", 106.0, 5.0)], 106.0, "maker max swap size (stated)"))
    view = app.depth_view([{"provider": "Bisq", "price": 100.0}, {"provider": "Eigenwallet", "price": 106.0}],
                          [{"provider": "Bisq", "extra": {"liquidity": liq}},
                           {"provider": "Eigenwallet", "extra": {"liquidity": eig}}], 103.0)
    assert view["reference"] == view["centre"] == 103.0 and view["centre_basis"] == "price"
    # 99.1 sits in Bisq's 0.75-1.0% slice (centre 99.125), 3.76% under 103 -> row 7.
    assert view["venues"]["Bisq"]["bid"][7] == 1.0 and sum(view["venues"]["Bisq"]["bid"]) == 1.0
    # The 100.9 sell offer is below 103 -> the first row.
    assert view["venues"]["Bisq"]["ask"][0] == 2.0 and sum(view["venues"]["Bisq"]["ask"]) == 2.0


def test_depth_view_with_one_side():
    eig = app.clean_liquidity(bp.book_liquidity([("sell", 102.0, 5.0)], 102.0, "maker max swap size (stated)"))
    view = app.depth_view([{"provider": "Eigenwallet", "price": 102.0}],
                          [{"provider": "Eigenwallet", "extra": {"liquidity": eig}}], 100.0)
    assert view["centre"] == 100.0 and view["centre_basis"] == "price" and view["best_bid"] is None


def test_depth_view_absent_without_buckets():
    assert app.depth_view([{"provider": "Bisq", "price": 100.0}],
                          [{"provider": "Bisq", "extra": {"liquidity": {"bid_xmr": 1.0}}}], 100.0) is None


def test_bisq_ingest_accepts_only_own_node(monkeypatch):
    # A Bisq push built from Bisq's public data service is ignored.
    from fastapi.testclient import TestClient
    monkeypatch.setattr(app, "ingest_authorized", lambda *a: True)
    r = TestClient(app.app).post("/api/ingest/bisq", json={"pair": "XMR/BTC", "btc_per_xmr": 0.0072, "details": {"feed": "public"}})
    assert r.status_code == 200 and r.json()["status"] == "ignored"


def test_bisq_adapter_never_reads_public_feed():
    q = asyncio.run(app.Bisq().fetch())[0]
    assert q["status"] == "error" and "own node" in q["error"]


def test_status_coverage_counts_minutes_with_a_reading():
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 10, 12, 30, 20, tzinfo=timezone.utc)
    hour0 = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    # archive: 24 closed hours before the live window; Haveno full, Bisq half of each hour
    rows = []
    for i in range(3, 27):
        h = hour0 - timedelta(hours=i)
        rows += [{"hour": h.isoformat(), "source": "Haveno", "readings": 60},
                 {"hour": h.isoformat(), "source": "Bisq", "readings": 30}]
    rows.append({"hour": "2026-12-04T00:00:00+00:00", "source": "Bisq", "readings": 60})  # before STATUS_FROM: ignored
    # live: last 2 closed hours + current hour, minute by minute
    live = {n: {"minutes": set(), "last": None} for n in app.SRC_NAMES}
    start = hour0 - timedelta(hours=2)
    for k in range(150):  # 10:00 to 12:29
        m = start + timedelta(minutes=k)
        live["Haveno"]["minutes"].add(m)
        if k % 2 == 0:
            live["Bisq"]["minutes"].add(m)
    live["Haveno"]["last"] = start + timedelta(minutes=149)
    cov = app.status_coverage(rows, live, now)
    w = cov["windows"]["24h"]
    assert w["minutes"] == 24 * 60 + 30  # 24 whole hours plus the current 30 minutes
    assert w["Haveno"] == 100 and w["Eigenwallet"] == 0
    # archive: 22 hours at 30 usable minutes; live: a reading every other minute covers every minute
    assert w["Bisq"] == round(100 * (22 * 30 + 150) / (24 * 60 + 30), 1)
    assert cov["now"]["Haveno"]["last_seen_s"] < 60 and cov["now"]["Eigenwallet"]["last_seen_s"] is None
    body = app.status_payload({}, cov)
    assert body["now"]["Eigenwallet"] == {"text": "No reading in the last 2 hours", "state": "idle"}
    assert body["windows"]["7d"]["minutes"] < 7 * 1440  # 7-day column not shown yet (the panel hides it)

# ---------- tiny offers ----------

def test_a_tiny_offer_never_counts_beside_a_larger_one():
    import haveno_book as hb
    book = [("buy", 370, 2), ("buy", 392, .05), ("sell", 385, 2), ("sell", 386, 2)]
    b = hb.book_midpoint(list(book))
    assert b["bid"] == 370 and b["bid_count"] == 1 and b["ask_count"] == 2
    assert bp.book_rule([(370, 2), (392, .05)], [(385, 2), (386, 2)])[0] == 377.5
    assert bp.sell_only_price([], [(380, .05), (384, 1), (386, .3)])[0] == 385


def test_small_honest_offers_still_count():
    import haveno_book as hb
    assert bp.book_rule([(350, 2), (375, .3)], [(385, 2), (386, 2)])[0] == 380
    b = hb.book_midpoint([("buy", 370, .05), ("buy", 372, .06), ("sell", 385, 2), ("sell", 386, 2)])
    assert b["bid"] == 372 and b["bid_count"] == 2  # only tiny ones on this side: they are all there is


def test_overlapping_offer_keeps_its_real_place_in_the_pool():
    # A buy at 408 and a sell at 392.4 around a middle of 400, with the price at 410.
    liq = app.clean_liquidity(bp.book_liquidity([("buy", 408.0, 1.0), ("sell", 392.4, 2.0)], 400.0, "x"))
    view = app.depth_view([{"provider": "Bisq", "price": 400.0}], [{"provider": "Bisq", "extra": {"liquidity": liq}}], 410.0)
    rows = view["venues"]["Bisq"]
    assert rows["bid"][0] == 1.0 and sum(rows["bid"]) == 1.0  # about 0.5% away, not 4.5%
    assert rows["ask"][0] == 2.0 and sum(rows["ask"]) == 2.0  # below the price: first row
    two = bp.merge_liquidity([bp.book_liquidity([("buy", 408.0, 1.0)], 400.0, "x")] * 2)
    assert sum(two["bid_over_buckets"]) == 2.0 and sum(two["bid_buckets"]) == 0
    assert "bid_over_buckets" not in bp.depth_buckets([("buy", 399.0, 1.0), ("sell", 401.0, 1.0)], 400.0)


def test_a_rate_with_one_source_behind_it_needs_a_second_opinion():
    ok = app.lone_rate_ok
    assert ok(50000, 49000, 60, 48500) and ok(50000, 49000, 60) and ok(50000, None, None, 48500) and ok(50000)
    assert not ok(60000, 50000, 60) and not ok(40000, 50000, 60)        # a sudden 20% change
    assert not ok(60000, 50000, 7200) and not ok(60000, 50000, 80000)   # and it stays refused with nothing to confirm it
    assert not ok(50000, 50000, 60, 43000)                              # a stuck rate while BasicSwap's offers moved on
    assert not ok(60000, 50000, 60, 59500) and ok(60000, 50000, 4000, 59500)  # a real move, confirmed after an hour
    assert ok(60000, 50000, 90000)                                      # nothing used for a day: no longer a guide


def test_a_refused_rate_is_not_used_and_does_not_become_the_guide(monkeypatch):
    now = __import__("time").time()

    async def history():
        return {"Haveno": [], "Bisq": [(now - 5, rate["v"])]}

    async def bisq():
        return rate["v"]

    async def none():
        return None

    rate = {"v": 50000.0}
    monkeypatch.setattr(app, "btc_usd_part_history", history); monkeypatch.setattr(app, "haveno_implied_btc_usd", none)
    monkeypatch.setattr(app, "bisq_node_btc_usd", bisq); monkeypatch.setattr(app, "supabase_last_used_rate", none)
    monkeypatch.setattr(app, "basicswap_implied_btc_usd", lambda: None)
    monkeypatch.setattr(app, "BTCUSD_USED", {"rate": None, "at": 0.0, "read": 0.0})

    def run():
        monkeypatch.setattr(app, "P2P_BTCUSD", {"rate": None, "at": 0.0, "parts": {}, "basis": ""})
        return asyncio.run(app.btc_usd_reference())

    assert run() == 50000.0
    rate["v"] = 60000.0
    for _ in range(3):
        with pytest.raises(RuntimeError, match="not confirmed"):
            run()
    assert app.BTCUSD_USED["rate"] == 50000.0
    rate["v"] = 51000.0
    assert run() == 51000.0
