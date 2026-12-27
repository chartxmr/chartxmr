"""The "x seconds ago" counter keeps counting when a visitor's clock is a little off."""
import json
import re
import subprocess
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parent.parent / "dashboard.html").read_text()
CODE = PAGE[PAGE.index("let clockOff=0,"):PAGE.index("function trackLivePrice(")]

# A four-minute visit: a new reading every 8 seconds or so, answers cached for up to 12 seconds, now and then a slow connection.
VISIT = """
const slow=%f,oldDate=%s;let T=1.8e12;Date.now=()=>T-slow*1000;let seed=7;const rnd=()=>(seed=(seed*16807)%%2147483647)/2147483647;
let reading=T-3000,made=T,sent=reading;const out=[];
for(let s=0;s<240;s++){T+=1000;if(rnd()<.12)reading=T-rnd()*900;
  if(s%%8===0){if(T-made>12000){made=T;sent=reading}const wait=rnd()<.15?3500:300;T+=wait;
    serverSaw(Math.floor((oldDate?made:T-wait/2)/1000)*1000);serverSaw(made);serverSaw(sent);T-=wait}
  out.push([Math.max(0,Math.floor((NOW()-sent)/1000)),Math.floor((T-sent)/1000)])}
console.log(JSON.stringify(out))"""


def visit(slow, old_date=False):
    r = subprocess.run(["node", "-e", CODE + VISIT % (slow, json.dumps(old_date))], capture_output=True, text=True, check=True)
    return json.loads(r.stdout)


@pytest.mark.parametrize("old_date", [False, True])
@pytest.mark.parametrize("slow", [0, 4, 8, 18, 19.6, 25, 300])
def test_a_slow_clock_neither_sticks_at_zero_nor_jumps(slow, old_date):
    shown = visit(slow, old_date)[16:]
    assert max(abs(a - b) for a, b in shown) <= 2


def test_a_fast_clock_is_corrected():
    assert max(abs(a - b) for a, b in visit(-60)[60:]) <= 3


def test_one_old_answer_does_not_move_the_clock():
    r = subprocess.run(["node", "-e", CODE + "let T=1.8e12;Date.now=()=>T;for(let i=0;i<8;i++)serverSaw(T-200);const a=clockOff;serverSaw(T-40000);console.log(a,clockOff)"],
                       capture_output=True, text=True, check=True)
    assert r.stdout.split() == ["0", "0"]


def test_the_rule_is_used_by_the_page():
    assert not re.search(r"setClock", PAGE) and PAGE.count("serverSaw(") == 4
