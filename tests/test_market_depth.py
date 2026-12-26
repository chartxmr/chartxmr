"""Market depth: every bar is on one linear scale, buy offers left and sell offers right, closest to the price first."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "dashboard.html"
VENUES = {
    "Bisq": {"bid": [30, 0, 500, 0], "ask": [10, 0, 250, 0.02], "up_to": False},
    "Eigenwallet": {"bid": [0] * 4, "ask": [0, 0, 750, 0], "up_to": True},
}
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


def draw(on="()=>true", venues=VENUES, reference=400):
    page = PAGE.read_text()
    code = "\n".join([
        re.search(r"const xmrAmt=.*?;\n", page).group(0),
        "const SRCN=n=>n,DU={btc:false,f:1},fmtUsd=v=>'$'+Number(v).toFixed(2);",
        re.search(r"function depthSums\(.*?(?=function depthReadout)", page, re.S).group(0)])
    js = code + f"""
const DEPTH_ST={{row:null}},esc=x=>String(x),d={json.dumps({"row_pct": .5, "max_pct": 2, "reference": reference, "venues": venues})};
console.log(depthBars(d,['Bisq','Eigenwallet'],{on},4,'$1.00','Price'))"""
    return subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout


def rows(*args, **kwargs):
    html, out = draw(*args, **kwargs), []
    for row in re.findall(r'<button.*?</button>', html, re.S):
        buy, sell = row.split('class="md"')
        width = lambda part: float((re.search(r"width:([\d.]+)%", part) or [0, 0])[1])
        amounts = re.findall(r'class="mn(?: r)?">([^<]*(?:<0\.1)?)', row)
        out.append({"buy": width(buy), "sell": width(sell), "amounts": amounts,
                    "at": re.findall(r"<i>([^<]+)</i>", row)})
    return out


def test_bar_length_matches_the_xmr_listed():
    got = rows()
    assert [r["at"] for r in got] == [["$398", "$402"], ["$396", "$404"], ["$394", "$406"], ["$392", "$408"]]
    assert got[2]["buy"] == 100 and got[2]["sell"] == 50  # 500 XMR wanted, 250 in fixed sell offers
    assert got[0]["buy"] == 6 and got[0]["sell"] == 2
    assert got[1]["buy"] == got[1]["sell"] == 0
    assert got[2]["amounts"] == ["500", "250"] and got[1]["amounts"] == ["0", "0"]
    assert got[3]["amounts"] == ["0", "<0.1"]  # a tiny amount is never shown as none


def test_maximum_sizes_have_their_own_line_and_the_totals_add_up():
    html = draw()
    assert re.search(r'class="mdx"><span>Eigenwallet</span><b>750</b>', html)
    assert re.findall(r"<b>([\d,]+)<em>", html) == ["530", "1,010"]  # buy 530; sell 260 in the rows + 750


def test_a_source_keeps_its_length_when_shown_alone():
    got = rows("n=>n==='Bisq'")
    assert got[2]["buy"] == 100 and got[2]["sell"] == 50 and got[0]["buy"] == 6
    assert "mdx" not in draw("n=>n==='Bisq'")


def test_maximum_sizes_get_bars_when_picked_alone():
    assert rows("n=>n==='Eigenwallet'")[2]["sell"] == 100 and "mdx" not in draw("n=>n==='Eigenwallet'")


def test_no_offers_draws_no_bars():
    empty = {n: {"bid": [0] * 4, "ask": [0] * 4, "up_to": v["up_to"]} for n, v in VENUES.items()}
    assert all(r["buy"] == r["sell"] == 0 and r["amounts"] == ["0", "0"] for r in rows(venues=empty))


def test_prices_show_cents_when_rows_are_under_a_dollar_apart():
    assert rows(reference=100)[0]["at"] == ["$99.50", "$100.50"]
