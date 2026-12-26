"""The Offer pool rings: how far a ring goes around must match its XMR."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "dashboard.html"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_distance_around_a_ring_matches_its_xmr():
    page = PAGE.read_text()
    code = "\n".join([
        re.search(r"const DCOL=.*?;\n", page).group(0), re.search(r"const DRING=.*?;\n", page).group(0),
        re.search(r"const dcol=.*?;\n", page).group(0), re.search(r"function depthRing\(d,names.*?</svg>`\}", page, re.S).group(0)])
    bid = {"Bisq": [30, 0, 500, 0, 0, 1000, 0, 0, 1, 500], "Eigenwallet": [0, 0, 2500, 0, 0, 0, 0, 0, 0, 0]}
    d = {"venues": {n: {"bid": v, "ask": [0] * 10, "up_to": n == "Eigenwallet"} for n, v in bid.items()}}
    js = code + f"""
const DEPTH_ST={{row:null}},esc=x=>String(x),d={json.dumps(d)},names=['Bisq','Eigenwallet'];
const rings=on=>depthRing(d,names,on,10,'$1.00','Price').split('<g ').slice(1).map(g=>{{const n=(g.match(/<circle/g)||[]).length;return 1-(g.match(/class="ev"/g)||[]).length/n}});
console.log(JSON.stringify([rings(()=>true),rings(n=>n==='Bisq')]))"""
    every, bisq = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    xmr = [sum(v[i] for v in bid.values()) for i in range(10)]
    for i, amount in enumerate(xmr):
        if amount >= 30:
            assert every[i] == pytest.approx(.92 * amount / max(xmr), abs=.01), i
    assert max(every) < 1  # nothing is cut off
    assert every[8] > 0 and every[1] == 0  # a tiny amount still shows one dot, none shows none
    assert bisq[5] == every[5]  # a source looks the same when it is shown alone
