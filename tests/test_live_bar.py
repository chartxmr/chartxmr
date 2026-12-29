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


CANVAS = """
const said=[],x=new Proxy({},{get:(t,k)=>k==='fillText'?s=>said.push(s):k==='measureText'?()=>({width:10}):k in t?t[k]:()=>{},set:(t,k,v)=>{t[k]=v;return true}});
const document={createElement:()=>({getContext:()=>x,toBlob(){}}),querySelector:s=>({textContent:s})};class Image{set src(v){this.onerror()}}
const isFiat=()=>unit==='eur',SRCN=n=>n,xmrAmt=String,depthAmt=String,DU={btc:false},DEPTH_ORDER=['Bisq'],depthSums=()=>({buy:1,sell:1,rows:[],peak:0});
const DEPTH_ST={hl:new Set(),q:{timestamp:'2026-12-03T00:00:00Z',benchmark:{depth:{venues:{Bisq:{bid:[1],ask:[1]}},max_pct:5,row_pct:.5}}}};
"""


def test_a_shared_picture_in_another_currency_names_the_source_of_its_rates():
    draws = "\n".join(re.search(rf"^  function {n}\(\).*?^  \}}$", PAGE, re.M | re.S).group(0) for n in ("shareOffers", "shareSources"))
    pic = "const SRC_PIC={at:0,from:'open offers',price:'1',used:1,list:[['Bisq','1',true]],fx:unit==='eur'};"
    said = lambda unit, name: " ".join(run(f"const unit='{unit}';{CANVAS}{pic}{draws}\n{name}();console.log(JSON.stringify(said))"))
    for name in ("shareOffers", "shareSources"):
        assert "chartxmr.com" in said("eur", name) and "ECB" in said("eur", name) and "ECB" not in said("usd", name)
    assert "fx:isFiat()&&!showBtc" in PAGE


def test_the_source_list_in_btc_uses_the_btc_check():
    line = re.search(r"^  const left=new Set\(.*$", PAGE, re.M).group(0)
    left = lambda show, unit: run(f"const b={{outliers_excluded:[{{provider:'Bisq'}}],outliers_excluded_btc:[{{provider:'Haveno'}}]}},name=p=>p,showBtc={show},unit='{unit}';{line}console.log(JSON.stringify([...left]))")
    # Without a dollar price the list shows BTC prices, whatever currency is chosen.
    assert left("true", "usd") == left("true", "btc") == ["Haveno"] and left("false", "usd") == ["Bisq"]
