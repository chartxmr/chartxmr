"""Market depth: every bar is on one linear scale, buy offers left and sell offers right, closest to the price first."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import app
import basicswap_pusher as bp

PAGE = Path(__file__).resolve().parents[1] / "dashboard.html"
# [distance from the price, XMR]
VENUES = {
    "Bisq": {"levels": {"bid": [[-.005, 30], [-.02, 500]], "ask": [[-.005, 40], [.01, 250], [.02, .02]]}},
    "Eigenwallet": {"levels": {"bid": [], "ask": [[.0104, 750]]}},
}
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


def draw(on="()=>true", venues=VENUES, reference=400, btc=0):
    page = PAGE.read_text()
    code = "\n".join([
        re.search(r"const xmrAmt=.*?;\n", page).group(0),
        f"const SRCN=n=>n,DU={{btc:{'true' if btc else 'false'},f:{btc or 1}}},dFmt=v=>'$'+Number(v).toFixed(2);",
        re.search(r"const roundStep=.*?(?=document\.addEventListener\('click',e=>\{const host)", page, re.S).group(0)])
    js = code + f"""
const DEPTH_ST={{row:null}},esc=x=>String(x),d={json.dumps({"row_pct": .5, "max_pct": 5, "reference": reference, "venues": venues})};
console.log(depthBars(d,['Bisq','Eigenwallet'],{on},{reference},'Price'))"""
    return subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout


def ladder(*args, **kwargs):
    out = {}
    for row in re.findall(r"<button.*?</button>", draw(*args, **kwargs), re.S):
        buy, sell = row.split('class="md"')
        width = lambda part: float((re.search(r"width:([\d.]+)%", part) or [0, 0])[1])
        out[re.search(r'class="md">([^<]+)<', row)[1]] = (width(buy), width(sell), *re.findall(r'class="mn(?: r)?">([^<]*(?:<0\.1)?)', row))
    return out


def test_one_round_price_per_row_highest_first():
    prices = list(ladder())
    assert prices[0] == "$420" and prices[-1] == "$380" and len(prices) == 21 and "$402" in prices


def test_bars_match_the_xmr_at_each_price_on_both_sides():
    got = ladder()
    assert got["$404"] == (0, 100, "", "1,000")  # 250 + 750, the largest amount
    assert got["$392"] == (50, 0, "500", "")
    assert got["$398"] == (3, 4, "30.0", "40.0")  # an offer to sell below the price keeps its own price
    assert got["$408"][3] == "<0.1" and got["$410"] == (0, 0, "", "")


def test_the_price_is_marked_between_the_rows_around_it():
    html = draw(reference=401)
    assert html.index(">$402<") < html.index('class="mdp"') < html.index(">$400<")


def test_totals_are_the_sum_of_the_rows():
    assert re.findall(r"<b>([\d,]+)<em>", draw()) == ["530", "1,040"]


def test_a_source_keeps_its_length_when_shown_alone():
    assert ladder("n=>n==='Bisq'")["$404"][1] == 25 and ladder("n=>n==='Eigenwallet'")["$404"][1] == 75


@pytest.mark.parametrize("reference,btc,first,second", [
    (100, 0, "$105.00", "$104.50"), (800, 0, "$840", "$835"), (400, .0000175, "0.00735", "0.00730")])
def test_the_step_follows_the_price(reference, btc, first, second):
    assert list(ladder(reference=reference, btc=btc))[:2] == [first, second]


def test_no_offers_draws_no_bars():
    empty = {n: {"levels": {"bid": [], "ask": []}} for n in VENUES}
    assert all(v == (0, 0, "", "") for v in ladder(venues=empty).values())


def test_levels_keep_each_offer_at_its_own_price():
    liq = app.clean_liquidity(bp.book_liquidity([("buy", 99.1, 1.0), ("sell", 100.9, 2.0)], 100.0, "x"))
    v = app.depth_view([{"provider": "Bisq", "price": 100.0}], [{"provider": "Bisq", "extra": {"liquidity": liq}}], 103.0)["venues"]["Bisq"]
    assert [round(103 * (1 + o)) for o, _ in v["levels"]["bid"] + v["levels"]["ask"]] == [99, 101]
    assert sum(x for _, x in v["levels"]["ask"]) == sum(v["ask"]) == 2.0
