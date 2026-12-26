"""The Offer pool circle: every dot stands for the same amount of XMR, closest to the price in the center."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "dashboard.html"
BID = {"Bisq": [30, 0, 500, 0, 0, 1000, 0, 0, 1, 500], "Eigenwallet": [0, 0, 2500, 0, 0, 0, 0, 0, 0, 0]}


def run(script, bid=BID):
    page = PAGE.read_text()
    code = "\n".join([
        re.search(r"const DCOL=.*?;\n", page).group(0),
        re.search(r"const DRING=.*?\nfor\(let i.*?\n", page, re.S).group(0),
        re.search(r"const dcol=.*?;\n", page).group(0),
        re.search(r"function depthRing\(d,names.*?</svg>`\}", page, re.S).group(0),
        re.search(r"function depthRingPick\(.*?\n.*?\n", page).group(0)])
    d = {"venues": {n: {"bid": v, "ask": [0] * 10, "up_to": n == "Eigenwallet"} for n, v in bid.items()}}
    js = code + f"""
const DEPTH_ST={{row:null}},esc=x=>String(x),d={json.dumps(d)},names=['Bisq','Eigenwallet'];
const draw=on=>depthRing(d,names,on,10,'$1.00','Price');
const count=(h,re)=>(h.match(re)||[]).length;
{script}"""
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


@needs_node
def test_every_dot_is_the_same_amount_of_xmr():
    got = run("""const h=draw(()=>true);console.log(JSON.stringify({all:count(h,/<circle/g),empty:count(h,/class="ev"/g),
      eigen:count(h,/fill="none"/g),per:DRING.per,at:DRING.at}))""")
    total = sum(map(sum, BID.values()))
    assert got["empty"] == 0 and len(got["at"]) == got["all"]
    assert got["per"] == pytest.approx(total / got["all"])
    assert got["eigen"] == pytest.approx(2500 / got["per"], abs=1)
    assert got["at"] == sorted(got["at"])  # closest to the price in the center
    for step in range(10):
        listed = sum(v[step] for v in BID.values())
        assert got["at"].count(step) == pytest.approx(listed / got["per"], abs=1), step


@needs_node
def test_picking_a_source_dims_the_rest_in_place():
    got = run("""const a=draw(()=>true),b=draw(n=>n==='Bisq');console.log(JSON.stringify({same:a===b.replace(/ class="off"/g,''),
      off:count(b,/class="off"/g),eigen:count(b,/fill="none"/g)}))""")
    assert got["same"] and got["off"] == got["eigen"] > 0


@needs_node
def test_a_tap_finds_the_dot_under_it():
    got = run("""const h=draw(()=>true),svg={getBoundingClientRect:()=>({left:10,top:20,width:760})};
      const at=[...h.matchAll(/cx="([\\d.]+)" cy="([\\d.]+)"/g)].map(m=>depthRingPick(svg,10+m[1]*2,20+m[2]*2));
      console.log(JSON.stringify({same:JSON.stringify(at)===JSON.stringify(DRING.at),middle:depthRingPick(svg,390,400)}))""")
    assert got == {"same": True, "middle": None}


@needs_node
def test_no_offers_draws_an_empty_circle():
    got = run("""const h=draw(()=>true);console.log(JSON.stringify([count(h,/<circle/g),count(h,/class="ev"/g),DRING.per,/NaN/.test(h)]))""",
              {n: [0] * 10 for n in BID})
    assert got[0] == got[1] > 0 and got[2] == 0 and got[3] is False
