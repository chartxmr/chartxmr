"""The live price and today's bar in the browser, run from the pages' own code."""
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "dashboard.html").read_text()
EMBED = (ROOT / "pages" / "embed.html").read_text()


def run(js):
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True)
    return json.loads(r.stdout)


def test_a_price_that_is_gone_does_not_come_back_with_the_saved_bars():
    refresh = re.search(r"^async function refreshOnce\(.*$", PAGE, re.M).group(0)
    # Everything the function needs from the page is a stub that does nothing, except the values it reads and writes.
    assert run("""
const T=1.8e12;let answer,tracked=[];
const page={unit:'usd',raw:[1],FX:{day:'x'},livePrice:null,liveDay:null,priceOut:false,bridgeLatest:null,feedOk:null,candlesAt:T,candlesDay:new Date(T).getUTCDate(),CANDLE_REFRESH_MS:1e9,
 window:{},isFiat:()=>false,parseTime:v=>Date.parse(v),$:()=>({style:{}}),fmtPriceHtml:v=>String(v),trackLivePrice:v=>tracked.push(v),
 Date:class extends Date{constructor(...a){super(...(a.length?a:[T]))}static now(){return T}},
 fetch:async u=>({ok:true,headers:{get:()=>null},json:async()=>u==='/quotes'?answer:{unit:'usd',candles:[{}]}})};
const scope=new Proxy(page,{has:()=>true,get:(t,k)=>k===Symbol.unscopables?undefined:k in t?t[k]:k in globalThis?globalThis[k]:()=>{},set:(t,k,v)=>{t[k]=v;return true}});
with(scope){""" + refresh.replace("async function refreshOnce()", "globalThis.go=async()=>") + """}
const at=s=>new Date(T-60000+s*1000).toISOString(),q=(price,s)=>({timestamp:at(s),benchmark:{price,sources:[]},quotes:[]});
(async()=>{const out=[];
 answer=q(400,0);await go();out.push(tracked.splice(0));
 page.candlesAt=0;answer=q(null,10);await go();out.push(tracked.splice(0));
 page.candlesAt=0;answer=q(401,20);await go();out.push(tracked.splice(0));
 console.log(JSON.stringify(out))})()""") == [[400], [], [401, 401]]


def test_the_embedded_chart_opens_a_new_day_at_the_last_close():
    days = re.search(r"days=raw\.slice\(\);(if\(live\)\{.*\})$", EMBED, re.M).group(1)
    bar = lambda live: run(f"const live={live},NOW=()=>86400e3*2+5,raw=[{{t:86400,o:390,h:410,l:380,c:400}}],days=raw.slice();{days}console.log(JSON.stringify(days.pop()))")
    assert bar(405) == {"t": 172800, "o": 400, "h": 405, "l": 400, "c": 405}
    assert bar(395) == {"t": 172800, "o": 400, "h": 400, "l": 395, "c": 395}
