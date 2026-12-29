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


def draw(on="()=>true", venues=VENUES, reference=400, row="null"):
    page = PAGE.read_text()
    code = "\n".join([
        re.search(r"const xmrAmt=.*?;\n", page).group(0),
        "const SRCN=n=>n,DU={btc:false,f:1},isFiat=()=>false,dFmt=v=>fmtUsd(v),fmtUsd=v=>'$'+Number(v).toFixed(2);",
        re.search(r"function depthSums\(.*?(?=document\.addEventListener\('click',e=>\{const host)", page, re.S).group(0)])
    js = code + f"""
const DEPTH_ST={{row:{row}}},esc=x=>String(x),d={json.dumps({"row_pct": .5, "max_pct": 2, "reference": reference, "venues": venues})};
console.log(depthBars(d,['Bisq','Eigenwallet'],{on},4,'$1.00','Price'))"""
    return subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout


def rows(*args, **kwargs):
    html, out = draw(*args, **kwargs), []
    for row in re.findall(r'<button.*?</button>', html, re.S):
        buy, sell = row.split('class="md"')
        width = lambda part: float((re.search(r"width:([\d.]+)%", part) or [0, 0])[1])
        amounts = re.findall(r"<b(?: class=.r.)?>([^<]*(?:<0\.1)?)</b>", row)
        out.append({"buy": width(buy), "sell": width(sell), "amounts": amounts,
                    "at": re.search(r'class="md">([^<]+)<', row)[1]})
    return out


def test_bar_length_matches_the_xmr_listed():
    got = rows()
    assert [r["at"] for r in got] == ["0.5%", "1.0%", "1.5%", "2.0%"]
    assert got[2]["sell"] == 100 and got[2]["buy"] == 50  # 1,000 XMR for sale on both sources, 500 wanted
    assert got[0]["buy"] == 3 and got[0]["sell"] == 1
    assert got[1]["buy"] == got[1]["sell"] == 0
    assert got[2]["amounts"] == ["500", "1,000"] and got[1]["amounts"] == ["0", "0"]
    assert got[3]["amounts"] == ["0", "<0.1"]  # a tiny amount is never shown as none


def test_totals_are_the_sum_of_the_rows():
    assert re.findall(r"<b>([\d,]+)<em>", draw()) == ["530", "1,010"]


def test_a_source_keeps_its_length_when_shown_alone():
    assert rows("n=>n==='Bisq'")[2]["buy"] == 50 and rows("n=>n==='Bisq'")[2]["sell"] == 25
    assert rows("n=>n==='Eigenwallet'")[2]["sell"] == 75


def test_no_offers_draws_no_bars():
    empty = {n: {"bid": [0] * 4, "ask": [0] * 4, "up_to": v["up_to"]} for n, v in VENUES.items()}
    assert all(r["buy"] == r["sell"] == 0 and r["amounts"] == ["0", "0"] for r in rows(venues=empty))


def test_a_tapped_row_shows_its_price_range_and_each_source():
    html = draw(row=2)
    panel = html[html.index('class="mdd"'):]
    assert "1.0% to 1.5% from the price" in panel
    assert "$394.00 to $396.00" in panel and "$404.00 to $406.00" in panel
    assert "<span>Eigenwallet</span><b>750</b>" in panel and "<span>Bisq</span><b>250</b>" in panel
    first = draw(row=0)
    assert "$398.00 or more" in first and "$402.00 or less" in first  # offers better than the price are counted here
    assert "mdd" not in draw()
