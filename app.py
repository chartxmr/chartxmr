# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
import asyncio, os, math, base64, statistics, json
from bisect import bisect_left,bisect_right
from datetime import datetime,timezone,timedelta
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl,urlencode
import httpx, aiosqlite, secrets, hashlib, re
# Every outbound request identifies the site, so a venue operator can tell what the traffic is. Set SITE_URL when the domain changes.
SITE_URL=(os.environ.get("SITE_URL") or "https://www.chartxmr.com").rstrip("/")
USER_AGENT="XMRReferenceChart/1.0 (+"+SITE_URL+"/terms; read-only public price reference)"
def _clean_onion_url(raw):
 v=(raw or "").strip().rstrip("/")
 if not v:return ""
 if not v.startswith(("http://","https://")):v="http://"+v
 return v if re.fullmatch(r"https?://[a-z2-7]{56}\.onion(?::\d{1,5})?",v,re.I) else ""
ONION_URL=_clean_onion_url(os.environ.get("ONION_URL"))
from fastapi import FastAPI,Query,Request,Header,HTTPException
from fastapi.responses import HTMLResponse,Response,RedirectResponse,JSONResponse
from pydantic_settings import BaseSettings,SettingsConfigDict
class Settings(BaseSettings):
 model_config=SettingsConfigDict(env_file=".env",extra="ignore")
 supabase_url:str=""
 supabase_service_role_key:str=""
 poll_interval_seconds:int=60;http_timeout_seconds:float=10;database_path:str="/tmp/prices.db"
 bisq_enabled:bool=True;basicswap_enabled:bool=False;basicswap_url:str="http://127.0.0.1:12700";basicswap_ingest_key:str="";haveno_ingest_key:str="";eigenwallet_enabled:bool=True;haveno_enabled:bool=True
 # THORChain's XMR pool joins the price once it is Available and holds 10+ XMR. Morphit reader: off until MORPHIT_ENABLED=1, fixed-price XMR orders
 # only.
 morphit_enabled:bool=False;morphit_url:str="https://morphit.io";morphit_min_offers:int=3
 thorchain_enabled:bool=True;thornode_url:str="https://gateway.liquify.com/chain/thorchain_api,https://thornode.thorchain.network,https://api.redacted.money";thorchain_xmr_asset:str="XMR.XMR";thorchain_min_xmr:float=10.0
s=Settings();C=None;A=None;task=None
def ts():return datetime.now(timezone.utc).isoformat()
def quote(src,pair,bid=None,ask=None,last=None,currency="USD",status="ok",error=None,extra=None):return dict(provider=src,pair=pair,bid=bid,ask=ask,last=last,currency=currency,status=status,error=error,timestamp=ts(),extra=extra or {})
def positive_number(*values):
 for value in values:
  if isinstance(value,bool):continue
  try:
   number=float(value)
   if math.isfinite(number) and number>0:return number
  except (TypeError,ValueError,OverflowError):pass  # OverflowError: a whole number too long for a float
 return None
# Venue liquidity reported by the Pi: XMR on each side of the book and how much
# sits within 5% of the venue midpoint. Only known numeric keys are kept.
LIQUIDITY_KEYS=("ask_xmr","bid_xmr","ask_xmr_5pct","bid_xmr_5pct","ask_xmr_2pct","bid_xmr_2pct","ask_offers","bid_offers","largest_xmr","largest_ask_xmr")
TOP_MIN_XMR=1.0  # the smallest offer shown as the highest buy or lowest sell; the pusher uses the same number
def clean_liquidity(value):
 if not isinstance(value,dict):return None
 out={}
 for k in LIQUIDITY_KEYS:
  v=positive_number(value.get(k))
  if v is not None and v<1e7:out[k]=round(v,4)
 if out:
  for k in ("bid_buckets","ask_buckets","bid_over_buckets","ask_over_buckets"):
   v=value.get(k)
   if isinstance(v,list) and 0<len(v)<=DEPTH_SOURCE_BUCKETS and all(isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x) and 0<=x<1e7 for x in v):out[k]=[round(float(x),4) for x in v]
  step=value.get("bucket_step_pct")
  if isinstance(step,(int,float)) and not isinstance(step,bool) and 0<step<=2 and ("bid_buckets" in out or "ask_buckets" in out):out["bucket_step_pct"]=float(step)
  else:
   for k in ("bid_buckets","ask_buckets","bid_over_buckets","ask_over_buckets"):out.pop(k,None)
  for k in ("best_bid_off","best_ask_off"):
   v=value.get(k)
   if isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) and abs(v)<0.5:out[k]=round(float(v),6)
 if out:
  top={}
  for cur,most in (("BTC",100),("USD",1e6)):
   for side in ("buy","sell"):
    o=((value.get("top") if isinstance(value.get("top"),dict) else {}).get(cur) or {})
    o=o.get(side) if isinstance(o,dict) else None
    if isinstance(o,list) and len(o)==2:
     p,x=positive_number(o[0]),positive_number(o[1])
     if p and x and p<most and TOP_MIN_XMR<=x<1e7:top.setdefault(cur,{})[side]=[round(p,8),round(x,4)]
  if top:out["top"]=top
 basis=value.get("basis")
 if out and isinstance(basis,str):out["basis"]=basis[:60]
 return out or None
# Each source's summary carries XMR per 0.25% slice of distance from that source's own middle (bid/ask_buckets). The site lines them up against one
# centre price: a slice centred d% from a source priced p sits at p*(1-+d) and is counted in the DEPTH_ROW_PCT row of its distance from the centre, out
# to DEPTH_MAX_PCT. Only sources in the price are shown. The same sums, around the sources' plain average, set each source's weight (weighted_price). On the page the centre is the price itself, so the
# Market depth and the chart show one number. The price is an average, so a source's cheapest sell offer can be below it (or its best buy above it).
# Those are better than any price in the first row and are counted there, so the price shown beside every row holds.
DEPTH_SOURCE_BUCKETS=60
DEPTH_ROW_PCT=0.5
DEPTH_MAX_PCT=5.0
def depth_view(contributors,quotes,reference):
 if not positive_number(reference):return None
 rows=int(round(DEPTH_MAX_PCT/DEPTH_ROW_PCT));qby={str(q.get("provider")):q for q in quotes or [] if isinstance(q,dict)}
 books=[];best_bid=None;best_ask=None
 for c in contributors or []:
  name=str(c.get("provider") or "");price=positive_number(c.get("price"))
  liq=((qby.get(name) or {}).get("extra") or {}).get("liquidity")
  if not price or not isinstance(liq,dict):continue
  step=positive_number(liq.get("bucket_step_pct"))
  if not step:continue
  books.append((name,price,liq,step))
  for key,side in (("best_bid_off","bid"),("best_ask_off","ask")):
   off=liq.get(key)
   if isinstance(off,(int,float)) and not isinstance(off,bool):
    p=price*(1+off)
    if side=="bid" and (best_bid is None or p>best_bid["price"]):best_bid={"price":round(p,2),"provider":name}
    if side=="ask" and (best_ask is None or p<best_ask["price"]):best_ask={"price":round(p,2),"provider":name}
 if not books:return None
 centre=float(reference)
 venues={}
 for name,price,liq,step in books:
  side_rows={"bid":[0.0]*rows,"ask":[0.0]*rows}
  for side,key,sign in (("bid","bid_buckets",-1),("bid","bid_over_buckets",1),("ask","ask_buckets",1),("ask","ask_over_buckets",-1)):
   for i,x in enumerate(liq.get(key) or []):
    if not x:continue
    at=price*(1+sign*(i+0.5)*step/100)
    away=(at/centre-1)*100
    if abs(away)>=DEPTH_MAX_PCT:continue
    side_rows[side][max(0,int((away if side=="ask" else -away)/DEPTH_ROW_PCT))]+=float(x)
  upto="max swap" in str(liq.get("basis") or "")
  venues[name]={"bid":[round(v,4) for v in side_rows["bid"]],"ask":[round(v,4) for v in side_rows["ask"]],"up_to":upto}
  if liq.get("basis")=="trading pool":venues[name]["pool"]=True
  la=positive_number(liq.get("largest_ask_xmr"))
  if la:venues[name]["largest_ask"]=round(la,4)
 return {"row_pct":DEPTH_ROW_PCT,"max_pct":DEPTH_MAX_PCT,"reference":round(float(reference),4),"centre":round(centre,4),"centre_basis":"price","venues":venues,"best_bid":best_bid,"best_ask":best_ask}
# The highest buy and the lowest sell offer across the sources in the price: BTC offers of TOP_MIN_XMR or more, within DEPTH_MAX_PCT of the
# price. Dollar offers are a market of their own (payment methods, and often other prices), so they are not compared with BTC offers here. The dollar
# figure is the BTC price at the site's own BTC/USD rate. Display only: they set no price. The two can overlap, as the sources are
# separate markets.
# A source not heard from for TOP_MAX_AGE seconds is left out of them, sooner than out of the price, as a single offer goes stale faster than an average.
TOP_MAX_AGE=180.0
def top_offers(contributors,quotes,reference,btc_usd,now=None):
 rate=positive_number(btc_usd)
 if not positive_number(reference) or not rate:return None
 now_dt=now or datetime.now(timezone.utc)
 def stale(q):
  ex=q.get("extra") or {};at=ex.get("received_at") or ex.get("supabase_observed_at") or q.get("timestamp")
  try:
   t=datetime.fromisoformat(str(at).replace("Z","+00:00"))
   return (now_dt-(t if t.tzinfo else t.replace(tzinfo=timezone.utc))).total_seconds()>TOP_MAX_AGE
  except ValueError:return True
 qby={str(q.get("provider")):q for q in quotes or [] if isinstance(q,dict)};best={}
 for c in contributors or []:
  name=str(c.get("provider") or "");q=qby.get(name) or {};top=((q.get("extra") or {}).get("liquidity") or {}).get("top")
  if not positive_number(c.get("price")) or not isinstance(top,dict) or stale(q):continue
  for side,(p,x) in (top.get("BTC") or {}).items():
   usd=p*rate
   if abs(usd/float(reference)-1)*100>DEPTH_MAX_PCT:continue
   had=best.get(side)
   if had is None or (p>had["btc"] if side=="buy" else p<had["btc"]):best[side]={"provider":name,"usd":usd,"btc":p,"xmr":x,"currency":"BTC"}
 for o in best.values():o["usd"]=round(o["usd"],2)
 return {"buy":best.get("buy"),"sell":best.get("sell"),"min_xmr":TOP_MIN_XMR} if best else None
def depth_totals(view):
 # One [buy, sell] pair of XMR per source, the same rows the Market depth adds up.
 return {name:[round(sum(v["bid"]),2),round(sum(v["ask"]),2)] for name,v in ((view or {}).get("venues") or {}).items()}
def exception_text(exc):
 detail=str(exc).strip()
 return type(exc).__name__+((": "+detail) if detail else "")
# No price is taken from a centralized exchange: chart history comes from bundled Bisq trade history and BTC/USD conversion comes from decentralized
# offer books.
CEX_EXCLUDED=("Kraken","Coinbase","Bitfinex")
def is_cex_excluded(provider):
 return str(provider) in CEX_EXCLUDED
# A venue whose average sits further than this from the median of all venues is
# dropped from the benchmark (needs >=3 venues, otherwise there is no majority to
# compare against). Applied to both the displayed and the fresh/candle benchmark.
OUTLIER_MAX_DEVIATION=0.05  # 5%
def split_outlier_venues(prices):
 """prices: {venue: average USD price}. Returns (kept, dropped) where dropped is a
 list of {provider, price, median, deviation_pct}."""
 if len(prices)<3:return dict(prices),[]
 med=statistics.median(prices.values());kept={};dropped=[]
 for name,price in prices.items():
  deviation=abs(price/med-1) if med>0 else 0
  if deviation<=OUTLIER_MAX_DEVIATION:kept[name]=price
  else:dropped.append({"provider":name,"price":price,"median":med,"deviation_pct":round(100*deviation,2)})
 return kept,dropped
# With fewer than three sources a median can't show which one is wrong, so the last price that two or more sources agreed on is the check. Two sources
# up to 5% apart: both count. Further apart: only the one closer to the last agreed price can count. A source left on its own, either way or
# because three or more sources are all too far from each other, counts only within 10% of it. Otherwise there is no price. With no agreed price on record there is nothing to check them against, so none count. Checked
# separately in USD and BTC.
SINGLE_SOURCE_LIMIT=0.10
LEFT_OUT_WHY={"last_agreed":"Too far from the last price two sources agreed on. Left out.","no_agreed":"No second source confirms it yet. Left out."}
def two_agree(prices):
 vals=list(prices.values());return len(vals)==2 and max(vals)/min(vals)-1<=OUTLIER_MAX_DEVIATION
def needs_agreed(prices):return len(split_outlier_venues(prices)[0])==1 or (len(prices)==2 and not two_agree(prices))
def checked_sources(prices,agreed=None):
 """(kept, dropped) by the rule above. dropped rows carry reason 'last_agreed' when the last agreed price decided."""
 agreed=positive_number(agreed)
 left,dropped=split_outlier_venues(prices)
 if not needs_agreed(prices):return left,dropped
 if not agreed:return {},dropped+[{"provider":n,"price":p,"median":None,"deviation_pct":None,"reason":"no_agreed"} for n,p in left.items()]
 off={n:abs(p/agreed-1) for n,p in left.items()}
 keep=min(off,key=off.get)
 if off[keep]>SINGLE_SOURCE_LIMIT:keep=None
 return ({n:p for n,p in left.items() if n==keep},
  dropped+[{"provider":n,"price":p,"median":agreed,"deviation_pct":round(100*off[n],2),"reason":"last_agreed"} for n,p in left.items() if n!=keep])
def sources_agree(prices,kept):
 # Two or more sources confirm each other: only such a price may become the last agreed price.
 return len(kept)>=2 and (len(prices)>=3 or two_agree(prices))
async def supabase_last_agreed():
 # {"usd": (price, time), "btc": (price, time), "btcusd": (rate, time)} from the newest combined-price rows that carry an agreed price.
 out={}
 if not (s.supabase_url and s.supabase_service_role_key):return out
 for unit in ("usd","btc","btcusd"):
  key="agreed_"+unit
  r=await asyncio.wait_for(C.get(s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots",headers=_sb_headers(),params={"select":"observed_at,agreed:metadata->>"+key,"source":"eq.aggregate","metadata->>"+key:"not.is.null","order":"observed_at.desc","limit":"1"}),timeout=4)
  r.raise_for_status();rows=r.json()
  if rows and positive_number(rows[0].get("agreed")):out[unit]=(positive_number(rows[0]["agreed"]),str(rows[0]["observed_at"]))
 return out
# Per-venue offer/maker counts are recorded for metadata and open-offer depth
# summaries only; a source's weight comes from the XMR it has listed (weighted_price).
DEPTH_UNKNOWN_PROVIDERS={"Haveno"}
# Where each venue's price is natively quoted, and where USD comes from.
CONVERSION_DISCLOSURE={
 "native_pairs":{"Bisq":"XMR/BTC","BasicSwap":"XMR/BTC","Eigenwallet":"XMR/BTC","Haveno":"XMR/USD + XMR/BTC"},
 "btc_usd_sources":["Haveno (implied from its XMR/USD and XMR/BTC books, 10-min median)","Bisq BTC/USD offer book from the site's own Bisq node (10-min median; averaged with Haveno when within 5%, else the one closer to the last rate they agreed on)","Latest reading of either within 30 minutes"],
 "note":"XMR prices are read from decentralized sources. Bisq, BasicSwap and Eigenwallet quote XMR in BTC, so their USD estimate uses a BTC/USD rate from offers on decentralized markets: RetoSwap's (Haveno) implied rate (its USD price / its BTC price) and Bisq's BTC/USD offers, each the median of its last 10 minutes, averaged when within 5% of each other (otherwise the one closer to the last rate they agreed on). A rate with only one of the two behind it, including when they disagree, is used only within 10% of the last rate used and of the rate in BasicSwap's own offers, when it has dollar offers; otherwise BTC-priced sources have no USD price. With neither in 10 minutes, the latest reading within 30 minutes is used; older rates are never used. No price is taken directly from a centralized exchange. Offers on Bisq and RetoSwap can also be set as a percentage of a market price, which those networks' own software works out from outside price data that includes exchanges. The XMR/BTC view uses each source's own XMR/BTC price without USD conversion.",
}
HAVENO_TRUSTED_BASIS={"daemon_orderbook_midpoint","median of Haveno dollar-market midpoints"}
def reference_price(values):
 vals=[float(v) for v in values if positive_number(v)]
 return statistics.fmean(vals) if vals else None
# A source counts by its part of all the XMR listed within DEPTH_MAX_PCT of the sources' plain average, worked out again with every price. No source
# counts for more than WEIGHT_LIMIT: what is over goes to the others by size. With two sources each counts for half.
WEIGHT_LIMIT=0.40
def source_weights(sizes):
 """{source: XMR listed, or None when it could not be read} -> {source: weight}, adding up to 1."""
 if not sizes:return {}
 if any(v is None for v in sizes.values()):return {n:1/len(sizes) for n in sizes}  # a size is missing: all count equally
 limit=max(WEIGHT_LIMIT,1/len(sizes));full={}
 while True:
  free={n:v for n,v in sizes.items() if n not in full}
  if not free:return full
  room=1-limit*len(full);listed=sum(free.values())
  share={n:room*v/listed if listed>0 else room/len(free) for n,v in free.items()}
  over=[n for n,w in share.items() if w>limit+1e-12]
  if not over:return {**full,**share}
  full.update({n:limit for n in over})
def weighted_price(prices,quotes):
 """({source: price}, the sources' rows) -> (price, {source: weight})."""
 middle=reference_price(prices.values())
 if not middle:return None,{}
 listed=depth_totals(depth_view([{"provider":n,"price":p} for n,p in prices.items()],quotes,middle))
 weights=source_weights({n:sum(listed[n]) if n in listed else None for n in prices})
 return sum(weights[n]*float(p) for n,p in prices.items()),{n:round(w,4) for n,w in weights.items()}
def quote_depth(x):
 ex=x.get("extra") or {}
 # Only trust Haveno counts when read from a local RetoSwap daemon's full book.
 if x.get("provider") in DEPTH_UNKNOWN_PROVIDERS and ex.get("basis") not in HAVENO_TRUSTED_BASIS:return None
 b=positive_number(ex.get("bid_offer_count"));a=positive_number(ex.get("ask_offer_count"))
 if b or a:return int((b or 0)+(a or 0))
 for key in ("maker_count","matched_offers","parsed_price_count"):
  v=positive_number(ex.get(key))
  if v:return int(v)
 return None
# Bisq, Haveno and BasicSwap
# contribute a bid/ask midpoint. Eigenwallet's atomic-swap protocol only lists
# makers selling XMR (no bids), so its price is the average of its two lowest
# non-dust maker asks (after >50% far-maker filtering), labelled via price_basis.
ASK_ONLY_PROVIDERS={"Eigenwallet"}
# When BasicSwap's book is too wide (or has no buy offers), the pusher sends the average of its two lowest sell offers with price_basis "sell_only".
SELL_ONLY_TEXT="average of the two lowest sell offers (no usable buy side)"
# BasicSwap's stablecoin books (USDT0 on Stable, USDC on Arc), each counted at $1, count equally with its XMR/BTC book, by the rule Haveno's dollar
# markets use: drop any book more than 15% from the median of BasicSwap's books, then take the median of the rest (two books: their average). If none
# are left, the XMR/BTC book alone. BasicSwap's BTC price stays its own XMR/BTC reading; with no XMR/BTC reading it has no BTC price.
BASICSWAP_DOLLAR_BOOKS=("USDT0 (Stable)","USDC (Arc)")
DOLLAR_BOOK_MIN_WITH_BTC=3  # offers per side a stablecoin book needs next to an XMR/BTC reading
def clean_dollar_books(raw):
 out={}
 if not isinstance(raw,dict):return out
 for name in BASICSWAP_DOLLAR_BOOKS:
  b=raw.get(name)
  mid=positive_number(b.get("mid")) if isinstance(b,dict) else None
  if mid and math.isfinite(mid) and 10<mid<100000:
   out[name]={k:b.get(k) for k in ("mid","bid","ask","bid_count","ask_count") if isinstance(b.get(k),(int,float)) and not isinstance(b.get(k),bool)}
 return out
def basicswap_dollar_price(values):
 vals=[float(v) for v in values if positive_number(v)]
 if not vals:return None
 center=statistics.median(vals)
 kept=[v for v in vals if abs(v/center-1)<=0.15]
 return statistics.median(kept) if kept else vals[0]
def sell_only_extra(src):
 return {"price_basis":SELL_ONLY_TEXT} if isinstance(src,dict) and src.get("price_basis")=="sell_only" else {}
# Ingest key check. Fails closed when no key is configured. Compared as bytes so a
# non-ASCII header can't raise (compare_digest refuses non-ASCII str) and turn a
# wrong key into a 500. Repeated wrong keys from one address get 429 for a while
# (per server instance). A right key always passes, so wrong tries from the same
# network can't lock the pushers out. HAVENO_INGEST_KEY, when set, is the only key
# the Haveno address takes, so a machine that sends one source can't send the others.
INGEST_MAX_BYTES=262144  # a real push is a few KB
INGEST_FAIL={};INGEST_FAIL_MAX=20;INGEST_FAIL_WINDOW=600.0
def _client_ip(request):
 h=request.headers
 return (h.get("x-real-ip") or (h.get("x-forwarded-for") or "").split(",")[0] or (request.client.host if request.client else "") or "?").strip()[:64]
def _ingest_blocked(ip):
 import time as _t
 rec=INGEST_FAIL.get(ip)
 if rec and _t.time()-rec[1]>INGEST_FAIL_WINDOW:INGEST_FAIL.pop(ip,None);return False
 return bool(rec and rec[0]>=INGEST_FAIL_MAX)
def _ingest_failed(ip):
 import time as _t
 now=_t.time()
 if len(INGEST_FAIL)>5000:
  for k in [k for k,v in INGEST_FAIL.items() if now-v[1]>INGEST_FAIL_WINDOW]:INGEST_FAIL.pop(k,None)
  while len(INGEST_FAIL)>5000:INGEST_FAIL.pop(next(iter(INGEST_FAIL)))  # oldest first; never wipe every lockout at once
 rec=INGEST_FAIL.get(ip)
 INGEST_FAIL[ip]=(1,now) if not rec or now-rec[1]>INGEST_FAIL_WINDOW else (rec[0]+1,rec[1])
def ingest_authorized(request,x_api_key,key=None):
 key=key or s.basicswap_ingest_key
 if not key:return False
 ip=_client_ip(request)
 candidates=[]
 if x_api_key:candidates.append(x_api_key.strip())
 authorization=request.headers.get("authorization","")
 if authorization.lower().startswith("bearer "):candidates.append(authorization[7:].strip())
 kb=key.encode("utf-8")
 ok=any(candidate and secrets.compare_digest(candidate.encode("utf-8","surrogateescape"),kb) for candidate in candidates)
 if not ok:
  if _ingest_blocked(ip):raise HTTPException(status_code=429,detail="Too many failed attempts",headers={"Retry-After":str(int(INGEST_FAIL_WINDOW))})
  _ingest_failed(ip);return False
 INGEST_FAIL.pop(ip,None)
 try:size=int(request.headers.get("content-length") or 0)
 except ValueError:size=0
 if size>INGEST_MAX_BYTES:raise HTTPException(status_code=413,detail="Too large")
 return True

def _bridge_quote(provider,usd,btc,extra):
 if positive_number(usd):return quote(provider,"XMR/USD",last=float(usd),currency="USD",extra=extra)
 if positive_number(btc):return quote(provider,"XMR/BTC",last=float(btc),currency="BTC",extra=extra)
 return None

async def supabase_latest_basic_swap():
 if not s.supabase_url or not s.supabase_service_role_key:return None
 url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
 headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key}
 params={"select":"price_usd_per_xmr,price_btc_per_xmr,observed_at,matched_offers,parsed_price_count,metadata","source":"eq.BasicSwap","metadata->>ingest_method":"eq.raspberry_pi_pusher","order":"observed_at.desc","limit":"1"}
 r=await C.get(url,headers=headers,params=params);r.raise_for_status();rows=r.json()
 if not rows:return None
 row=rows[0];received=row.get("observed_at")
 if not received:return None
 try:
  age=(datetime.now(timezone.utc)-datetime.fromisoformat(received.replace("Z","+00:00"))).total_seconds()
  if age>BRIDGE_FRESHNESS_SECONDS or age< -30:return None
 except Exception:return None
 usd=positive_number(row.get("price_usd_per_xmr"));btc=positive_number(row.get("price_btc_per_xmr"))
 if not usd and not btc:return None
 meta=row.get("metadata") or {}
 extra={"btc_per_xmr":btc,"native_pair":"XMR/BTC","matched_offers":row.get("matched_offers",0),"parsed_price_count":row.get("parsed_price_count",0),"source":"Pi bridge (Supabase)","persisted_by_ingest":True,"received_at":received,"liquidity":clean_liquidity(meta.get("liquidity"))}
 for k in ("bid_btc_per_xmr","ask_btc_per_xmr"):
  if positive_number(meta.get(k)):extra[k]=float(meta[k])
 extra.update(sell_only_extra(meta))
 books=clean_dollar_books(meta.get("dollar_books"))
 if books:extra["dollar_books"]=books
 q=_bridge_quote("BasicSwap",usd,btc,extra)
 return {"received_at":received,"quote":q} if q else None

async def supabase_store_basic_swap(record):
 if not s.supabase_url or not s.supabase_service_role_key:return False
 url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
 headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key,"Content-Type":"application/json","Prefer":"return=minimal"}
 meta={"liquidity":record.get("liquidity"),"native_pair":"XMR/BTC","ingest_method":"raspberry_pi_pusher"}
 for k in ("bid_btc_per_xmr","ask_btc_per_xmr"):
  if positive_number(record.get(k)):meta[k]=record[k]
 if record.get("price_basis")=="sell_only":meta["price_basis"]="sell_only"
 if record.get("dollar_books"):meta["dollar_books"]=record["dollar_books"]
 payload={"source":"BasicSwap","pair":"XMR/BTC","price_btc_per_xmr":record.get("btc_per_xmr"),"price_usd_per_xmr":record.get("price"),"btc_usd":record.get("btc_usd"),"matched_offers":record.get("matched_offers",0),"parsed_price_count":record.get("parsed_price_count",0),"metadata":meta,"observed_at":record.get("received_at")}
 r=await C.post(url,json=payload,headers=headers)
 if r.status_code>=400:raise RuntimeError("Supabase insert failed: HTTP "+str(r.status_code)+" "+r.text[:200])
 return True

# Mirror of the BasicSwap bridge for the Pi's Eigenwallet poll. The Eigenwallet
# adapter also writes short-lived venue-cache rows under the same source, so the
# read filters metadata->>ingest_method=raspberry_pi_pusher (allowing BTC-only
# Pi pushes to survive even if BTC/USD conversion is temporarily unavailable).
async def supabase_latest_eigenwallet():
 if not s.supabase_url or not s.supabase_service_role_key:return None
 url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
 headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key}
 params={"select":"price_usd_per_xmr,price_btc_per_xmr,observed_at,matched_offers,parsed_price_count,metadata","source":"eq.Eigenwallet","metadata->>ingest_method":"eq.raspberry_pi_pusher","order":"observed_at.desc","limit":"1"}
 r=await C.get(url,headers=headers,params=params);r.raise_for_status();rows=r.json()
 if not rows:return None
 row=rows[0];received=row.get("observed_at")
 if not received:return None
 try:
  age=(datetime.now(timezone.utc)-datetime.fromisoformat(received.replace("Z","+00:00"))).total_seconds()
  if age>BRIDGE_FRESHNESS_SECONDS or age< -30:return None
 except Exception:return None
 usd=positive_number(row.get("price_usd_per_xmr"));btc=positive_number(row.get("price_btc_per_xmr"))
 if not usd and not btc:return None
 meta=row.get("metadata") or {}
 q=_bridge_quote("Eigenwallet",usd,btc,{"btc_per_xmr":btc,"native_pair":"XMR/BTC","maker_count":row.get("matched_offers",0),"parsed_price_count":row.get("parsed_price_count",0),"source":"Pi bridge (Supabase)","persisted_by_ingest":True,"received_at":received,"liquidity":clean_liquidity(meta.get("liquidity"))})
 return {"received_at":received,"quote":q} if q else None

async def supabase_store_eigenwallet(record):
 if not s.supabase_url or not s.supabase_service_role_key:return False
 url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
 headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key,"Content-Type":"application/json","Prefer":"return=minimal"}
 payload={"source":"Eigenwallet","pair":"XMR/BTC","price_btc_per_xmr":record.get("btc_per_xmr"),"price_usd_per_xmr":record.get("price"),"btc_usd":record.get("btc_usd"),"matched_offers":record.get("maker_count",0),"parsed_price_count":record.get("parsed_price_count",0),"metadata":{"cache_kind":"pi_bridge","native_pair":"XMR/BTC","liquidity":record.get("liquidity"),"ingest_method":"raspberry_pi_pusher"},"observed_at":record.get("received_at")}
 r=await C.post(url,json=payload,headers=headers)
 if r.status_code>=400:raise RuntimeError("Supabase insert failed: HTTP "+str(r.status_code)+" "+r.text[:200])
 return True

# Same durable bridge for the Haveno and Bisq polls. Filtered by metadata->>ingest_method=raspberry_pi_pusher so venue-cache rows never shadow pushed
# rows while BTC-only pushes still survive without a USD rate. A reading counts as fresh for 600 s (10 min).
BRIDGE_FRESHNESS_SECONDS=600
QUOTES_MAX_AGE=15.0
REFRESH_MAX_SECONDS=30.0
# Another server may hold a newer reading, so one older than this is checked against the database.
BRIDGE_MEMORY_TRUST_SECONDS=5.0
AGG_WRITE_EVERY=30.0
PRIVATE_EXTRA_KEYS={"offers_sample","makers","makers_sample","endpoint","peerId","peer_id"}
# The Haveno source is the RetoSwap network; pages show "RetoSwap", data keeps "Haveno".
def src_name(p):return "RetoSwap" if str(p)=="Haveno" else str(p)
def public_quote(x):
 # Individual offers, maker IDs, internal endpoints and raw upstream errors are not published.
 out=dict(x)
 if out.get("error"):out["error"]="unavailable"
 ex=out.get("extra")
 if isinstance(ex,dict):out["extra"]={k:v for k,v in ex.items() if k not in PRIVATE_EXTRA_KEYS}
 return out
def record_age(record):
 try:return (datetime.now(timezone.utc)-datetime.fromisoformat(str(record["received_at"]).replace("Z","+00:00"))).total_seconds()
 except Exception:return float("inf")
def fresh_bridge_record(record):
 if not isinstance(record,dict) or not record.get("quote") or not record.get("received_at"):return None
 try:age=(datetime.now(timezone.utc)-datetime.fromisoformat(str(record["received_at"]).replace("Z","+00:00"))).total_seconds()
 except Exception:return None
 return record if -30<=age<=BRIDGE_FRESHNESS_SECONDS else None
async def supabase_latest_bridge(provider):
 if not s.supabase_url or not s.supabase_service_role_key:return None
 try:
  url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
  headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key}
  params={"select":"pair,price_usd_per_xmr,price_btc_per_xmr,observed_at,matched_offers,parsed_price_count,metadata","source":"eq."+provider,"metadata->>ingest_method":"eq.raspberry_pi_pusher","order":"observed_at.desc","limit":"1"}
  r=await C.get(url,headers=headers,params=params);r.raise_for_status();rows=r.json()
  if not rows:return None
  row=rows[0];received=row.get("observed_at")
  if not received:return None
  usd=positive_number(row.get("price_usd_per_xmr"));btc=positive_number(row.get("price_btc_per_xmr"))
  if not usd and not btc:return None
  meta=row.get("metadata") or {}
  native=meta.get("native_pair") or ("XMR/USD" if (provider=="Haveno" and usd) else "XMR/BTC")
  extra={"source":"Pi bridge (Supabase)","persisted_by_ingest":True,"received_at":received,"native_pair":native,"matched_offers":row.get("matched_offers",0),"parsed_price_count":row.get("parsed_price_count",0)}
  if btc:extra["btc_per_xmr"]=float(btc)
  for key in ("basis","endpoint","bid","ask","bid_btc_per_xmr","ask_btc_per_xmr","bid_offer_count","ask_offer_count","maker_count","market_details","p2p_btc_usd","feed"): 
   if meta.get(key) is not None:extra[key]=meta[key]
  liq=clean_liquidity(meta.get("liquidity"))
  if liq:extra["liquidity"]=liq
  q=_bridge_quote(provider,usd,btc,extra)
  return fresh_bridge_record({"received_at":received,"quote":q}) if q else None
 except Exception as e:
  print("Supabase bridge recovery failure:",provider,exception_text(e)[:160]);raise  # a failed read is not the same as no reading
async def supabase_latest_haveno():return await supabase_latest_bridge("Haveno")
async def supabase_latest_bisq():return await supabase_latest_bridge("Bisq")
async def supabase_store_bridge(provider,record):
 if not s.supabase_url or not s.supabase_service_role_key:return False
 url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
 headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key,"Content-Type":"application/json","Prefer":"return=minimal"}
 native=record.get("pair") or "XMR/BTC"
 meta={"cache_kind":"pi_bridge","ingest_method":"raspberry_pi_pusher","native_pair":native}
 if record.get("liquidity"):meta["liquidity"]=record["liquidity"]
 details=record.get("details")
 if isinstance(details,dict):
  meta.update({k:v for k,v in details.items() if k not in ("market_details",)})
  if record.get("pair")=="XMR/BTC":
   for key,bkey in (("bid","bid_btc_per_xmr"),("ask","ask_btc_per_xmr")):
    val=positive_number(details.get(key))
    if val:meta[bkey]=val
   # A BTC-quoted observation carries bid/ask in BTC/XMR. Persist them in USD when
   # a conversion rate exists so a cold-start recovery never shows BTC bid/ask next to USD.
   if positive_number(record.get("btc_usd")):
    rate=record["btc_usd"]
    for key in ("bid","ask"):
     value=positive_number(details.get(key))
     if value:meta[key]=value*rate
   else:
    meta.pop("bid",None);meta.pop("ask",None)
 payload={"source":provider,"pair":"XMR/USD" if positive_number(record.get("price")) else "XMR/BTC","price_btc_per_xmr":record.get("btc_per_xmr"),"price_usd_per_xmr":record.get("price"),"btc_usd":record.get("btc_usd"),"matched_offers":record.get("matched_offers",0),"parsed_price_count":record.get("parsed_price_count",0),"metadata":meta,"observed_at":record.get("received_at")}
 r=await C.post(url,json=payload,headers=headers)
 if r.status_code>=400:raise RuntimeError("Supabase insert failed: HTTP "+str(r.status_code)+" "+r.text[:200])
 return True
async def supabase_store_haveno(record):return await supabase_store_bridge("Haveno",record)
async def supabase_store_bisq(record):return await supabase_store_bridge("Bisq",record)

# Persistent venue cache for rate-limited public registries. On Vercel the
# in-process caches are wiped by cold starts, so successful upstream quotes are
# written to Supabase and re-used briefly before another upstream request.
SUPABASE_CACHE_SERVE_SECONDS=60.0
SUPABASE_CACHE_FALLBACK_SECONDS=90.0
SUPABASE_CACHE_READ_TIMEOUT=httpx.Timeout(connect=2.5,read=3.5,write=3.5,pool=2.5)
SUPABASE_CACHE_READ_DEADLINE=3.0
SUPABASE_CACHE_WRITE_DEADLINE=3.0
CACHE_PROVIDERS=("Bisq","Eigenwallet")
VENUE_TIMEOUT=httpx.Timeout(connect=4.0,read=6.0,write=6.0,pool=4.0)
# Hard per-adapter budget for the concurrent endpoint race. With a single
# endpoint allowed connect=4s+read=6s (+1 retry) the old sequential loops could
# exceed the aggregator's 20s guard; racing them keeps each adapter well under.
VENUE_FETCH_DEADLINE=9.0
CV=None
def venue_client():return CV or C4 or C
async def race_first(candidates,deadline,failures=None):
 """Run competing endpoint attempts concurrently and return the first valid
 result. Each candidate is (label, coroutine-factory). Attempts record their
 own detailed failure in ``failures`` and return None when they find no usable
 price. Pending attempts are cancelled as soon as a winner arrives or the
 deadline expires, so an adapter can never burn its whole budget walking slow
 endpoints one by one (the old behaviour that tripped the aggregator's 20s
 ceiling)."""
 tasks=[(label,asyncio.create_task(factory())) for label,factory in candidates]
 failures=failures if failures is not None else []
 winner=None
 try:
  loop=asyncio.get_event_loop();deadline_at=loop.time()+deadline
  pending={task for _,task in tasks}
  while pending and winner is None:
   remaining=deadline_at-loop.time()
   if remaining<=0:break
   done,pending=await asyncio.wait(pending,timeout=remaining,return_when=asyncio.FIRST_COMPLETED)
   if not done:break
   for task in done:
    try:value=task.result()
    except Exception as e:failures.append(exception_text(e)[:180]);continue
    if value is not None and winner is None:winner=value
 finally:
  for _,task in tasks:
   if not task.done():task.cancel()
  if any(task.cancelled() for _,task in tasks):
   await asyncio.gather(*(task for _,task in tasks),return_exceptions=True)
 if winner is None and not failures:failures.append("no endpoint responded within "+str(int(deadline))+"s")
 return winner,failures
def cache_age_seconds(received):
 if not received:return None
 try:
  observed=datetime.fromisoformat(str(received).replace("Z","+00:00")).astimezone(timezone.utc)
  return (datetime.now(timezone.utc)-observed).total_seconds()
 except Exception:return None
async def supabase_latest_venue_quote(provider):
 if not (s.supabase_url and s.supabase_service_role_key):return None
 try:
  url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
  headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key}
  params={"select":"source,pair,price_btc_per_xmr,price_usd_per_xmr,btc_usd,metadata,observed_at","source":"eq."+provider,"order":"observed_at.desc","limit":"1"}
  r=await asyncio.wait_for(C.get(url,headers=headers,params=params,timeout=SUPABASE_CACHE_READ_TIMEOUT),timeout=SUPABASE_CACHE_READ_DEADLINE)
  r.raise_for_status()
  rows=r.json()
  if not rows:return None
  row=rows[0];age=cache_age_seconds(row.get("observed_at"))
  if age is None or age<-30:return None
  btc=positive_number(row.get("price_btc_per_xmr"));usd=positive_number(row.get("price_usd_per_xmr"))
  if usd:pair,last,currency="XMR/USD",usd,"USD"
  elif btc:pair,last,currency="XMR/BTC",btc,"BTC"
  else:return None
  extra=dict(row.get("metadata") or {})
  if "liquidity" in extra:
   liq=clean_liquidity(extra.get("liquidity"))
   if liq:extra["liquidity"]=liq
   else:extra.pop("liquidity",None)
  extra["supabase_observed_at"]=row.get("observed_at")
  return {"age":age,"quote":quote(provider,pair,last=last,currency=currency,extra=extra)}
 except Exception as e:
  print("Supabase venue cache read failure:",provider,type(e).__name__,str(e)[:160])
  return None
async def supabase_store_venue_quote(q):
 if not (s.supabase_url and s.supabase_service_role_key):return False
 provider=q.get("provider")
 if provider not in CACHE_PROVIDERS:return False
 ex=q.get("extra") or {}
 if ex.get("cached_fallback") or ex.get("served_from_supabase_cache"):return False
 try:
  url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
  headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key,"Content-Type":"application/json","Prefer":"return=minimal"}
  payload={"source":provider,"pair":q.get("pair"),"price_btc_per_xmr":q.get("last") if q.get("currency")=="BTC" else None,"price_usd_per_xmr":q.get("last") if q.get("currency")=="USD" else None,"btc_usd":ex.get("btc_usd_conversion"),"metadata":{"endpoint":ex.get("endpoint"),"cache_kind":"venue",**({"liquidity":ex["liquidity"]} if isinstance(ex.get("liquidity"),dict) else {})},"observed_at":q.get("timestamp") or ts()}
  r=await asyncio.wait_for(C.post(url,json=payload,headers=headers),timeout=SUPABASE_CACHE_WRITE_DEADLINE)
  if r.status_code>=400:raise RuntimeError("HTTP "+str(r.status_code)+" "+r.text[:180])
  return True
 except Exception as e:
  print("Supabase venue cache write failure:",provider,type(e).__name__,str(e)[:160])
  return False

# BTC/USD comes only from decentralized markets (no price is taken from an exchange). Two parts, each the median of its own readings over the last
# BTCUSD_SMOOTH_MINUTES: (1) Haveno's implied rate: its XMR/USD price / its XMR/BTC midpoint, both read from the same network in the same push; (2)
# Bisq's BTC/USD offer book as read by the site's own Bisq node (never the public feed). When both report and are within BTCUSD_AGREE of each other,
# their average is used; further apart, the one closer to the last rate they agreed on. Cached briefly per instance.
P2P_BTCUSD={"rate":None,"at":0.0,"parts":{}}
P2P_HAVENO_RATE={"rate":None,"at":0.0}
P2P_BISQ_RATE={"rate":None,"at":0.0,"node":False}
# The site's own Bisq node (deploy/bisq-node) reads Bisq's network directly and tags its pushes feed="bisq-node". Only those records are used (the node
# reader has its own freshness rules: offer file <= 30 min old, a Bisq trade seen in the last 12 h).
BISQ_NODE_FEED="bisq-node"
def bisq_from_own_node(record):
 return isinstance(record,dict) and ((record.get("quote") or {}).get("extra") or {}).get("feed")==BISQ_NODE_FEED
P2P_BTCUSD_TTL=60.0
P2P_HAVENO_MAX_AGE=600.0  # same 10-minute freshness as source prices
# Bisq comes only from the site's own node; Bisq's public data service (markets.bisq.network) is never read for live prices. BISQ_PAUSED is reported in
# /quotes; set True to leave Bisq out entirely.
BISQ_PAUSED=False
async def haveno_implied_btc_usd():
 import time
 if P2P_HAVENO_RATE["rate"] and time.time()-P2P_HAVENO_RATE["at"]<=P2P_HAVENO_MAX_AGE:return P2P_HAVENO_RATE["rate"]
 rec=fresh_bridge_record(A.pi_haveno if A is not None else None) or fresh_bridge_record(await supabase_latest_haveno())
 if rec:
  v=positive_number(((rec.get("quote") or {}).get("extra") or {}).get("p2p_btc_usd"))
  if v:return v
 return None
async def bisq_node_btc_usd():
 # Bisq BTC/USD book midpoint pushed by our own Bisq node (never markets.bisq.network).
 import time
 if P2P_BISQ_RATE["rate"] and P2P_BISQ_RATE.get("node") and time.time()-P2P_BISQ_RATE["at"]<=P2P_HAVENO_MAX_AGE:return P2P_BISQ_RATE["rate"]
 rec=fresh_bridge_record(A.pi_bisq if A is not None else None) or fresh_bridge_record(await supabase_latest_bisq())
 if rec and bisq_from_own_node(rec):return positive_number(((rec.get("quote") or {}).get("extra") or {}).get("p2p_btc_usd"))
 return None
# BTC/USD smoothing: each part is the median of its own readings over the last BTCUSD_SMOOTH_MINUTES, so one offer appearing or disappearing in a thin
# book can't move every BTC-priced source at once. No rate older than RATE_MAX_AGE_MINUTES is ever used; without one, BTC-priced sources have no USD
# price.
BTCUSD_SMOOTH_MINUTES=10
RATE_MAX_AGE_MINUTES=30
BTCUSD_AGREE=0.05  # 5%, the same limit as the sources
BTCUSD_AGREED={"rate":None,"time":None,"read":0.0}  # last rate both parts agreed on
BTCUSD_HIST={"at":0.0,"data":{}}
# With one part left, or two that disagree, nothing else confirms the rate, and every BTC-priced source would move with an error in it. It then has to be within 10% of the last
# rate used and of the rate in BasicSwap's own offers (dollar price / BTC price), when it has dollar offers. After an hour without a used rate, BasicSwap's
# offers alone decide, so a real move is not refused for long. Otherwise there is no rate: BTC-priced sources stay out of the dollar price.
RATE_ALONE_LIMIT=0.10
RATE_USED_MAX_AGE=86400.0
BTCUSD_USED={"rate":None,"at":0.0,"read":0.0}  # last rate that was used, and when
def lone_rate_ok(rate,used=None,used_age=None,offers=None):
 near=lambda v:abs(rate/v-1)<=RATE_ALONE_LIMIT
 offers=positive_number(offers);used=positive_number(used)
 if offers and not near(offers):return False
 if not used or used_age is None or used_age>RATE_USED_MAX_AGE or near(used):return True
 return bool(offers) and used_age>3600
def basicswap_implied_btc_usd():
 rec=fresh_bridge_record(A.pi_basicswap if A is not None else None)
 ex=((rec or {}).get("quote") or {}).get("extra") or {};b=positive_number(ex.get("btc_per_xmr"))
 mids=[m for m in (positive_number(v.get("mid")) for v in clean_dollar_books(ex.get("dollar_books")).values()) if m]
 return statistics.median(mids)/b if mids and b else None
async def supabase_last_used_rate():
 # (rate, epoch) from the newest combined-price row: each carries the rate it used, and none when there was no rate.
 if not _sb_ready():return None
 r=await asyncio.wait_for(C.get(s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots",headers=_sb_headers(),params={"select":"observed_at,btc_usd","source":"eq.aggregate","btc_usd":"not.is.null","order":"observed_at.desc","limit":"1"}),timeout=4)
 r.raise_for_status();rows=r.json();rate=positive_number(rows[0].get("btc_usd")) if rows else None
 return (rate,datetime.fromisoformat(str(rows[0]["observed_at"]).replace("Z","+00:00")).timestamp()) if rate else None
async def btc_usd_part_history():
 # {"Haveno": [(epoch, rate)], "Bisq": [(epoch, rate)]} from the last
 # RATE_MAX_AGE_MINUTES, newest first. Bisq rows only from our own node.
 import time
 if time.time()-BTCUSD_HIST["at"]<=60:return BTCUSD_HIST["data"]
 data={"Haveno":[],"Bisq":[]}
 if s.supabase_url and s.supabase_service_role_key:
  since=(datetime.now(timezone.utc)-timedelta(minutes=RATE_MAX_AGE_MINUTES)).isoformat()
  url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
  headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key}
  for part in ("Haveno","Bisq"):
   try:
    params={"select":"observed_at,rate:metadata->>p2p_btc_usd","source":"eq."+part,"observed_at":"gte."+since,"order":"observed_at.desc","limit":"1000"}
    if part=="Bisq":params["metadata->>feed"]="eq."+BISQ_NODE_FEED
    r=await C.get(url,headers=headers,params=params);r.raise_for_status()
    for row in r.json():
     v=positive_number(row.get("rate"))
     try:t=datetime.fromisoformat(str(row.get("observed_at")).replace("Z","+00:00")).timestamp()
     except Exception:continue
     if v and 1000<v<10000000:data[part].append((t,v))
   except Exception as e:print("BTC/USD history read failure:",part,exception_text(e)[:160])
 BTCUSD_HIST.update(at=time.time(),data=data)
 return data
RATE_BOTH="Haveno + Bisq (10-min medians)"
def rates_agree(parts):return len(parts)==2 and max(parts.values())/min(parts.values())-1<=BTCUSD_AGREE
def combine_btc_usd(haveno_recent,bisq_recent,haveno_hist,bisq_hist,now,agreed=None):
 """(rate, basis, parts) from each part's readings in the smoothing window, else the
 newest reading of either within RATE_MAX_AGE_MINUTES. Pure: tested directly."""
 parts={}
 if haveno_recent:parts["Haveno"]=statistics.median(haveno_recent)
 if bisq_recent:parts["Bisq"]=statistics.median(bisq_recent)
 if "Haveno" in parts and "Bisq" in parts:
  h,b=parts["Haveno"],parts["Bisq"]
  if rates_agree(parts):return (h+b)/2,RATE_BOTH,parts
  # Further apart, one of them is off. The last rate they agreed on shows which; with none on record nothing does, so neither is used.
  if not positive_number(agreed):return None,"Haveno + Bisq (more than 5% apart, no agreed rate on record)",parts
  name=min(parts,key=lambda n:abs(parts[n]/agreed-1))
  return parts[name],name+" (closer to the last agreed rate)",parts
 if parts:
  name,rate=next(iter(parts.items()))
  return rate,name+" (10-min median)",parts
 cutoff=now-RATE_MAX_AGE_MINUTES*60
 latest=[(t,v,n) for n,hist in (("Haveno",haveno_hist),("Bisq",bisq_hist)) for t,v in hist[:1] if t>=cutoff]
 if latest:
  t,v,n=max(latest)
  return v,n+" (latest within 30 min)",{n:v}
 return None,"",{}
async def btc_usd_reference():
 # BTC/USD = Haveno's implied rate and the Bisq node's BTC/USD book, each the median of its readings over the last 10 minutes plus its current one;
 # averaged when they agree within 5%, else the one closer to the last rate they agreed on. With neither, the newest reading within 30 minutes; never
 # Bisq's public data service.
 import time
 now=time.time()
 if P2P_BTCUSD["rate"] and now-P2P_BTCUSD["at"]<=P2P_BTCUSD_TTL:return P2P_BTCUSD["rate"]
 hist={"Haveno":[],"Bisq":[]}
 try:hist=await btc_usd_part_history()
 except Exception as e:print("BTC/USD history failure:",exception_text(e)[:120])
 hv=bq=None
 try:hv=await haveno_implied_btc_usd()
 except Exception as e:print("Haveno implied BTC/USD failure:",exception_text(e)[:120])
 try:bq=await bisq_node_btc_usd()
 except Exception as e:print("Bisq node BTC/USD failure:",exception_text(e)[:120])
 win=BTCUSD_SMOOTH_MINUTES*60
 h_recent=[v for t,v in hist.get("Haveno",[]) if now-t<=win]+([hv] if hv else [])
 b_recent=[v for t,v in hist.get("Bisq",[]) if now-t<=win]+([bq] if bq else [])
 both={"Haveno":statistics.median(h_recent),"Bisq":statistics.median(b_recent)} if h_recent and b_recent else {}
 if both and not rates_agree(both) and now-BTCUSD_AGREED["read"]>=30:
  # Another server copy may have a newer one, so the saved one is read too.
  try:
   row=(await supabase_last_agreed()).get("btcusd");BTCUSD_AGREED["read"]=now
   if row and (not BTCUSD_AGREED["time"] or datetime.fromisoformat(row[1].replace("Z","+00:00"))>datetime.fromisoformat(BTCUSD_AGREED["time"])):BTCUSD_AGREED.update(rate=row[0],time=row[1].replace("Z","+00:00"))
  except Exception as e:print("Last agreed BTC/USD read failure:",exception_text(e)[:160])
 rate,basis,parts=combine_btc_usd(h_recent,b_recent,hist.get("Haveno",[]),hist.get("Bisq",[]),now,BTCUSD_AGREED["rate"])
 if basis==RATE_BOTH:BTCUSD_AGREED.update(rate=rate,time=ts())
 if not rate:raise RuntimeError("BTC/USD rate unavailable")
 if basis!=RATE_BOTH:  # one part alone, or the one kept of two that disagree
  if now-BTCUSD_USED["read"]>=30:
   # Another server copy may have used a newer one.
   try:
    row=await supabase_last_used_rate();BTCUSD_USED["read"]=now
    if row and row[1]>BTCUSD_USED["at"]:BTCUSD_USED.update(rate=row[0],at=row[1])
   except Exception as e:print("Last used BTC/USD read failure:",exception_text(e)[:160])
  if not lone_rate_ok(rate,BTCUSD_USED["rate"],now-BTCUSD_USED["at"],basicswap_implied_btc_usd()):raise RuntimeError("BTC/USD rate not confirmed: "+basis)
 BTCUSD_USED.update(rate=rate,at=now)
 P2P_BTCUSD.update(rate=rate,at=now,parts=parts,basis=basis)
 return rate
# Other currencies. There is one price, in US dollars. The others are that price times the European Central Bank's reference rate, which the bank sets once
# per working day (about 16:00 in Frankfurt). Only currencies the bank lists are offered. No exchange data, and nothing here feeds the price.
FX_CODES=("EUR","AUD","BRL","CAD","CHF","CNY","CZK","DKK","GBP","HKD","HUF","IDR","ILS","INR","ISK","JPY","KRW","MXN","MYR","NOK","NZD","PHP","PLN","RON","SEK","SGD","THB","TRY","ZAR")
FX_WHOLE=("HUF","IDR","ISK","JPY","KRW")  # shown and given as whole numbers
FX_TABLE="xmr_fx_rates";FX_SOURCE="European Central Bank";FX_FROM="2016-07-01"
FX_DAILY_URL="https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml";FX_HISTORY_URL="https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
FX_MAX_AGE_DAYS=10  # weekends and holidays have no new rate; older than this, the other currencies are left out
FX_NOW={"at":0.0,"day":None,"rates":{}};FX_JOB={"retry_at":0.0,"seeded":False};FX_DAYS={}
def fx_row(day,per_eur,today=None):
 """One day of the bank's rates (units per euro), checked. None when anything about it looks wrong."""
 try:
  d=datetime.strptime(day,"%Y-%m-%d").date();out={c:float(v) for c,v in per_eur.items() if (c=="USD" or c in FX_CODES) and positive_number(v)}
 except (ValueError,TypeError):return None
 if d>(today or datetime.now(timezone.utc).date()) or not 0.5<out.get("USD",0)<2.5 or len(out)<15:return None
 return {"day":day,"rates":out,"updated_at":ts()}
def parse_ecb_daily(text):
 day=re.search(r"time=['\"](\d{4}-\d\d-\d\d)['\"]",text)
 return fx_row(day.group(1),dict(re.findall(r"currency=['\"]([A-Z]{3})['\"]\s+rate=['\"]([0-9.]+)['\"]",text))) if day else None
def parse_ecb_history(blob):
 # A zip with one table: Date,USD,JPY,... and N/A where the bank had no rate.
 import csv,io,zipfile
 with zipfile.ZipFile(io.BytesIO(blob)) as z:
  name=z.namelist()[0]
  if z.getinfo(name).file_size>30_000_000:raise ValueError("history file too large")
  rows=csv.DictReader(io.StringIO(z.read(name).decode("utf-8-sig")))
  got=[fx_row(str(x.get("Date") or "").strip(),{str(k or "").strip():v for k,v in x.items() if isinstance(v,str)}) for x in rows if str(x.get("Date") or "")>=FX_FROM]
 return sorted((x for x in got if x),key=lambda x:x["day"])
def fx_per_usd(per_eur):
 usd=positive_number((per_eur or {}).get("USD"))
 return {c:(1/usd if c=="EUR" else float(per_eur[c])/usd) for c in FX_CODES if c=="EUR" or positive_number(per_eur.get(c))} if usd else {}
def fx_round(code,value):return round(value) if code in FX_WHOLE else round(value,2)
async def fx_latest():
 """{"day", "rates": {code: units per US dollar}} from the newest saved day. Rates are {} when there is none from the last FX_MAX_AGE_DAYS days."""
 import time
 if not FX_NOW["at"] or time.time()-FX_NOW["at"]>600:
  if _sb_ready():
   try:
    r=await C.get(s.supabase_url.rstrip("/")+"/rest/v1/"+FX_TABLE,headers=_sb_headers(),params={"select":"day,rates","order":"day.desc","limit":"1"});r.raise_for_status();rows=r.json()
    if rows:FX_NOW.update(day=rows[0]["day"],rates=fx_per_usd(rows[0]["rates"]))
    FX_NOW["at"]=time.time()
   except Exception as e:print("Currency rate read failure:",exception_text(e)[:160]);FX_NOW["at"]=time.time()-540  # the last ones stay; asked again in a minute
 day=FX_NOW["day"]
 if not day or (datetime.now(timezone.utc).date()-datetime.strptime(day,"%Y-%m-%d").date()).days>FX_MAX_AGE_DAYS:return {"day":None,"rates":{}}
 return {"day":day,"rates":FX_NOW["rates"]}
def fx_expected(now):
 # The last working day whose rates should be out by now (the bank's own holidays aside).
 d=now.date() if now.hour>=14 else now.date()-timedelta(days=1)
 while d.weekday()>4:d-=timedelta(days=1)
 return d.strftime("%Y-%m-%d")
async def fx_save(rows,keep_old):
 for i in range(0,len(rows),500):
  r=await C.post(s.supabase_url.rstrip("/")+"/rest/v1/"+FX_TABLE+"?on_conflict=day",json=rows[i:i+500],headers=_sb_headers({"Content-Type":"application/json","Prefer":"resolution="+("ignore" if keep_old else "merge")+"-duplicates,return=minimal"}))
  if r.status_code>=400:raise RuntimeError("HTTP "+str(r.status_code)+" "+r.text[:200])
async def fx_maintenance(now_utc=None):
 """Saves the bank's newest rates once they are out, and the past once. Looks at most every 20 minutes per server."""
 import time as _t
 if not _sb_ready() or _t.time()<FX_JOB["retry_at"]:return 0
 FX_JOB["retry_at"]=_t.time()+1200;now=now_utc or datetime.now(timezone.utc);url=s.supabase_url.rstrip("/")+"/rest/v1/"+FX_TABLE
 async def edge(order):
  r=await C.get(url,headers=_sb_headers(),params={"select":"day","order":"day."+order,"limit":"1"});r.raise_for_status();x=r.json();return x[0]["day"] if x else None
 newest=await edge("desc");saved=0
 if not newest or newest<fx_expected(now):
  r=await C.get(FX_DAILY_URL,timeout=5);r.raise_for_status();row=parse_ecb_daily(r.text)
  if not row:raise RuntimeError("the bank's daily file could not be read")
  if not newest or row["day"]>newest:await fx_save([row],False);FX_NOW["at"]=0.0;FX_DAYS.clear();saved=1
 if not FX_JOB["seeded"]:
  oldest=await edge("asc")
  if not oldest or oldest>"2016-07-15":
   r=await C.get(FX_HISTORY_URL,timeout=6);r.raise_for_status();rows=parse_ecb_history(r.content)
   if len(rows)<2000:raise RuntimeError("the bank's history file is shorter than expected")
   # Newest first, so a run that is cut short leaves the oldest day missing and the next one starts again. Saved days stay as they are.
   await fx_save(rows[::-1],True);FX_DAYS.clear();saved+=len(rows)
  FX_JOB["seeded"]=True
 return saved
async def fx_history(code):
 """[(day, units per US dollar)] oldest first, for one currency. Cached an hour per server."""
 import time as _t
 hit=FX_DAYS.get(code)
 if hit and _t.time()-hit[0]<3600 and hit[1][-1][0]>=(FX_NOW["day"] or ""):return hit[1]
 out=[]
 for page in range(10):
  r=await C.get(s.supabase_url.rstrip("/")+"/rest/v1/"+FX_TABLE,headers=_sb_headers(),params={"select":"day,usd:rates->USD"+("" if code=="EUR" else ",x:rates->"+code),"order":"day.asc","limit":"1000","offset":str(page*1000)});r.raise_for_status();items=r.json()
  for x in items:
   usd,v=positive_number(x.get("usd")),1.0 if code=="EUR" else positive_number(x.get("x"))
   if usd and v:out.append((x["day"],v/usd))
  if len(items)<1000:break
 if out:FX_DAYS[code]=(_t.time(),out)
 return out
def convert_bars(bars,rates):
 # Each dollar bar times that day's rate, or the last working day's before it. A bar opens where the one before it closed, as in dollars. Bars from before
 # the bank's first rate for the currency are left out.
 days=[d for d,_ in rates];out=[];prev=None
 for x in bars:
  i=bisect_right(days,str(x["ts"])[:10])-1
  if i<0:continue
  o,h,l,c=(x[k]*rates[i][1] for k in ("open","high","low","close"))
  if prev is not None:o=prev
  o,h,l,c=(round(v,4) for v in (o,max(h,o),min(l,o),c))
  out.append({**x,"open":o,"high":h,"low":l,"close":c});prev=c
 return out
async def store(price,time,source="aggregate"):
 # A local copy only. If this disk write fails, the reading is still saved in Supabase and still used.
 try:
  async with aiosqlite.connect(s.database_path) as db:await db.execute("INSERT INTO snapshots(pair,price,timestamp,source) VALUES(?,?,?,?)",("XMR/USD",price,time,source));await db.commit()
 except Exception as e:print("Local snapshot write failure:",exception_text(e)[:160])
# Closed daily bars built from the site's own periodic snapshots. Earlier history comes from the bundled Bisq trade history; every UTC day from Dec 3
# 2026 onward is stored here once readings cover >=20 hours.
P2P_DAY_TABLE="xmr_daily_candles";P2P_MIN_COVERAGE=timedelta(hours=20)
P2P_DAYS_CACHE={"at":None,"rows":{}};P2P_LAST_UPSERT={"at":None};P2P_READ_OK={"ok":True}
P2P_BTC_DAY_TABLE="xmr_daily_candles_btc";P2P_BTC_DAYS_CACHE={"at":None,"rows":{}};P2P_BTC_READ_OK={"ok":False}
P2P_HOURLY_TABLE="xmr_hourly_candles";P2P_HOURLY_STATE={"finalized_hour":None,"retry_at":0.0}
P2P_MIN_HOURS=20;P2P_MIN_SNAPSHOTS=100
P2P_REBUILD_FROM="2026-12-02"
# First UTC day whose bars come from the site's own readings with the current sources. Earlier days are not shown from saved bars.
P2P_SHOW_FROM="2026-12-03"
import contextvars;CANDLES_DEGRADED=contextvars.ContextVar("candles_degraded",default=False)
def hours_covered(prices):return len({t.strftime("%Y-%m-%d %H") for t,_ in prices})
def _sb_headers(extra=None):
 h={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key}
 if extra:h.update(extra)
 return h
def _sb_ready():return bool(s.supabase_url and s.supabase_service_role_key)
async def p2p_days_load(day_key):
 # Closed days (cached 5 min per instance). Returns {"YYYY-MM-DD": row}.
 now=datetime.now(timezone.utc);c=P2P_DAYS_CACHE
 if c["at"] and c.get("day")==day_key and (now-c["at"]).total_seconds()<300:return c["rows"]
 rows={}
 try:
  url=s.supabase_url.rstrip("/")+"/rest/v1/"+P2P_DAY_TABLE
  for page in range(20):
   params={"select":"day,open,high,low,close,first_at,last_at,updated_at,snapshot_count,source","day":"lt."+day_key,"order":"day.asc","limit":"1000","offset":str(page*1000)}
   r=await C.get(url,headers=_sb_headers(),params=params);r.raise_for_status();items=r.json()
   for it in items:rows[it["day"]]=it
   if len(items)<1000:break
  c["at"]=now;c["rows"]=rows;c["day"]=day_key;P2P_READ_OK["ok"]=True
 except Exception as e:print("Supabase daily read failure:",exception_text(e));P2P_READ_OK["ok"]=False;return c["rows"]
 return rows
async def p2p_day_upsert(day_key,bar,first_at,last_at,count,hours=None):
 url=s.supabase_url.rstrip("/")+"/rest/v1/"+P2P_DAY_TABLE+"?on_conflict=day"
 payload={"day":day_key,"open":bar["open"],"high":bar["high"],"low":bar["low"],"close":bar["close"],"first_at":first_at.isoformat(),"last_at":last_at.isoformat(),"snapshot_count":count,"updated_at":ts()}
 if hours is not None:payload["source"]="p2p h="+str(int(hours))
 r=await C.post(url,json=payload,headers=_sb_headers({"Content-Type":"application/json","Prefer":"resolution=merge-duplicates,return=minimal"}))
 if r.status_code>=400:raise RuntimeError("HTTP "+str(r.status_code)+" "+r.text[:200])
async def aggregate_snapshots_between(start_iso,end_iso,field="price_usd_per_xmr"):
 out=[];url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
 for page in range(30):
  params=[("select",field+",observed_at"),("source","eq.aggregate"),("observed_at","gte."+start_iso),("observed_at","lt."+end_iso),("order","observed_at.asc"),("limit","1000"),("offset",str(page*1000))]
  r=await C.get(url,headers=_sb_headers(),params=params);r.raise_for_status();items=r.json()
  for it in items:
   p=positive_number(it.get(field))
   try:stamp=datetime.fromisoformat(str(it.get("observed_at")).replace("Z","+00:00")).astimezone(timezone.utc)
   except Exception:continue
   if p:out.append((stamp,p))
  if len(items)<1000:break
 return out
STEADY_WINDOW=timedelta(minutes=15);STEADY_MIN=10
def steady_readings(prices):
 # One rule for every bar, open or closed. A reading within 20% of the day's median counts. One further
 # away counts only when it holds: within 20% of the median of the readings up to 15 minutes either side
 # (at least 10 of them). So a brief glitch never reaches a bar, and a real move of more than 20% does.
 pts=sorted(prices,key=lambda x:x[0])
 if not pts:return []
 med=statistics.median(p for _,p in pts);times=[t for t,_ in pts];out=[]
 for t,p in pts:
  if not med*0.8<=p<=med*1.2:
   near=[v for _,v in pts[bisect_left(times,t-STEADY_WINDOW):bisect_right(times,t+STEADY_WINDOW)]]
   m=statistics.median(near)
   if len(near)<STEADY_MIN or not m*0.8<=p<=m*1.2:continue
  out.append((t,p))
 return out
def live_point(price,now,day_start):
 # The current price for today's bar, stamped with the time it was worked out and not with the time of
 # the request, so a newer saved price always wins. Left out: a price from before today, or one whose newest
 # reading is over 10 minutes old.
 p=positive_number(price)
 try:at,read=[datetime.fromisoformat(x.replace("Z","+00:00")) for x in (A.last,A.price_read_at)]
 except Exception:return []
 return [(at,p)] if p and at>=day_start and (now-min(at,read)).total_seconds()<=BRIDGE_FRESHNESS_SECONDS else []
def bar_from_prices(prices,opening=None):
 # Same rule as today's bar, open = previous close.
 kept=steady_readings(prices)
 if not kept:return None
 o=positive_number(opening) or kept[0][1]
 return {"open":o,"high":max([o]+[p for _,p in kept]),"low":min([o]+[p for _,p in kept]),"close":kept[-1][1]},kept[0][0],kept[-1][0],len(kept),hours_covered(kept)
async def hist_close(day_key):
 try:
  async with aiosqlite.connect(s.database_path) as db:
   cur=await db.execute("SELECT close FROM candles WHERE timeframe='1D' AND source=? AND ts=?",(HIST_SOURCE,day_key));r=await cur.fetchone()
   return positive_number(r[0]) if r else None
 except Exception:return None
async def p2p_finalize_days(day_start,rows_by_day,lookback=3,need_open=False):
 # Rebuild each of the last few closed days from its stored snapshots unless it
 # was already rebuilt after it ended. Oldest first, so each day opens at the
 # close the chart shows for the day before (a complete day, else Bisq history).
 for k in range(lookback,0,-1):
  d=day_start-timedelta(days=k);dk=d.strftime("%Y-%m-%d");end=d+timedelta(days=1);row=rows_by_day.get(dk)
  if dk<P2P_REBUILD_FROM:continue  # never touch days from before the first recorded day
  try:
   if row and datetime.fromisoformat(str(row.get("updated_at")).replace("Z","+00:00"))>=end:continue
  except Exception:pass
  prices=await aggregate_snapshots_between(d.isoformat().replace("+00:00","Z"),end.isoformat().replace("+00:00","Z"))
  if not prices:continue
  pk=(d-timedelta(days=1)).strftime("%Y-%m-%d");prev=rows_by_day.get(pk)
  opening=positive_number(prev.get("close")) if prev and p2p_day_complete(prev) else await hist_close(pk)
  # From a Pi push the Bisq history may not be loaded on this instance yet; leave
  # the day for the next /candles call rather than open it at the wrong price.
  if need_open and not opening:raise RuntimeError("previous close not loaded yet")
  built=bar_from_prices(prices,opening)
  if not built:continue
  bar,first,last,n,h=built
  await p2p_day_upsert(dk,bar,first,last,n,h)
  rows_by_day[dk]={"day":dk,**bar,"first_at":first.isoformat(),"last_at":last.isoformat(),"updated_at":ts(),"snapshot_count":n,"source":"p2p h="+str(h)}
async def p2p_btc_days_load(day_key):
 # Permanent closed XMR/BTC days (cached 5 min per instance). Falls back
 # cleanly if the table has not been created in Supabase yet.
 now=datetime.now(timezone.utc);c=P2P_BTC_DAYS_CACHE
 if c["at"] and c.get("day")==day_key and (now-c["at"]).total_seconds()<300:return c["rows"]
 rows={}
 try:
  url=s.supabase_url.rstrip("/")+"/rest/v1/"+P2P_BTC_DAY_TABLE
  for page in range(20):
   params={"select":"day,open,high,low,close,first_at,last_at,updated_at,snapshot_count,source","day":"lt."+day_key,"order":"day.asc","limit":"1000","offset":str(page*1000)}
   r=await C.get(url,headers=_sb_headers(),params=params);r.raise_for_status();items=r.json()
   for it in items:rows[it["day"]]=it
   if len(items)<1000:break
  c["at"]=now;c["rows"]=rows;c["day"]=day_key;P2P_BTC_READ_OK["ok"]=True
 except Exception as e:print("Supabase daily BTC read failure:",exception_text(e)[:160]);P2P_BTC_READ_OK["ok"]=False;return c["rows"]
 return rows
async def p2p_btc_day_upsert(day_key,bar,first_at,last_at,count,hours=None):
 url=s.supabase_url.rstrip("/")+"/rest/v1/"+P2P_BTC_DAY_TABLE+"?on_conflict=day"
 payload={"day":day_key,"open":bar["open"],"high":bar["high"],"low":bar["low"],"close":bar["close"],"first_at":first_at.isoformat(),"last_at":last_at.isoformat(),"snapshot_count":count,"updated_at":ts()}
 if hours is not None:payload["source"]="p2p h="+str(int(hours))
 r=await C.post(url,json=payload,headers=_sb_headers({"Content-Type":"application/json","Prefer":"resolution=merge-duplicates,return=minimal"}))
 if r.status_code>=400:raise RuntimeError("HTTP "+str(r.status_code)+" "+r.text[:200])
async def hist_close_btc(day_key):
 try:
  async with aiosqlite.connect(s.database_path) as db:
   cur=await db.execute("SELECT close FROM candles WHERE timeframe='1D-BTC' AND ts=?",(day_key,));r=await cur.fetchone()
   return positive_number(r[0]) if r else None
 except Exception:return None
async def p2p_btc_finalize_days(day_start,rows_by_day,lookback=35,need_open=False):
 # Persist closed XMR/BTC days permanently so they survive the 14-day pruning of raw readings.
 for k in range(lookback,0,-1):
  d=day_start-timedelta(days=k);dk=d.strftime("%Y-%m-%d");end=d+timedelta(days=1);row=rows_by_day.get(dk)
  if dk<P2P_SHOW_FROM:continue
  try:
   if row and datetime.fromisoformat(str(row.get("updated_at")).replace("Z","+00:00"))>=end:continue
  except Exception:pass
  prices=[(t,p) for t,p in await aggregate_snapshots_between(d.isoformat().replace("+00:00","Z"),end.isoformat().replace("+00:00","Z"),"price_btc_per_xmr") if p<1]
  if not prices:continue
  pk=(d-timedelta(days=1)).strftime("%Y-%m-%d");prev=rows_by_day.get(pk)
  opening=positive_number(prev.get("close")) if prev and p2p_day_complete(prev) else await hist_close_btc(pk)
  if need_open and not opening:continue
  built=bar_from_prices(prices,opening)
  if not built:continue
  bar,first,last,n,h=built
  await p2p_btc_day_upsert(dk,bar,first,last,n,h)
  rows_by_day[dk]={"day":dk,**bar,"first_at":first.isoformat(),"last_at":last.isoformat(),"updated_at":ts(),"snapshot_count":n,"source":"p2p h="+str(h)}
async def aggregate_both_snapshots_between(start_iso,end_iso):
 out=[];url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
 for page in range(50):
  params=[("select","price_usd_per_xmr,price_btc_per_xmr,observed_at"),("source","eq.aggregate"),("observed_at","gte."+start_iso),("observed_at","lt."+end_iso),("order","observed_at.asc"),("limit","1000"),("offset",str(page*1000))]
  r=await C.get(url,headers=_sb_headers(),params=params);r.raise_for_status();items=r.json()
  for it in items:
   u=positive_number(it.get("price_usd_per_xmr"))
   b=positive_number(it.get("price_btc_per_xmr"))
   if b and b>=1:b=None
   if not u and not b:continue
   try:stamp=datetime.fromisoformat(str(it.get("observed_at")).replace("Z","+00:00")).astimezone(timezone.utc)
   except Exception:continue
   out.append((stamp,u,b))
  if len(items)<1000:break
 return out
def build_hourly_bars_from_snapshots(rows,start_dt,end_dt,prev_u=None,prev_b=None,skip_hours=None):
 if not rows:return []
 skip=skip_hours or set()
 by_day_u={};by_day_b={}
 for t,u,b in rows:
  dk=t.strftime("%Y-%m-%d")
  if u:by_day_u.setdefault(dk,[]).append((t,u))
  if b:by_day_b.setdefault(dk,[]).append((t,b))
 ok_u={x for vs in by_day_u.values() for x in steady_readings(vs)}
 ok_b={x for vs in by_day_b.values() for x in steady_readings(vs)}
 by_hr={}
 for t,u,b in rows:
  hr=t.replace(minute=0,second=0,microsecond=0)
  if hr<start_dt or hr>=end_dt:continue
  cu=u if (t,u) in ok_u else None
  cb=b if (t,b) in ok_b else None
  if cu or cb:by_hr.setdefault(hr,[]).append((t,cu,cb))
 out=[];now_iso=ts()
 for hr in sorted(by_hr):
  pts=sorted(by_hr[hr],key=lambda x:x[0])
  us=[u for _,u,_ in pts if u];bs=[b for _,_,b in pts if b]
  if not us and not bs:continue
  if us:
   ou=positive_number(prev_u) or us[0];cu=us[-1];hiu=max([ou]+us);lou=min([ou]+us);prev_u=cu
  else:ou=hiu=lou=cu=None
  if bs:
   ob=positive_number(prev_b) or bs[0];cb=bs[-1];hib=max([ob]+bs);lob=min([ob]+bs);prev_b=cb
  else:ob=hib=lob=cb=None
  h_iso=hr.isoformat().replace("+00:00","Z")
  if h_iso in skip:continue
  out.append({"hour":h_iso,"open":round(ou,6) if ou else None,"high":round(hiu,6) if hiu else None,"low":round(lou,6) if lou else None,"close":round(cu,6) if cu else None,"open_btc":round(ob,10) if ob else None,"high_btc":round(hib,10) if hib else None,"low_btc":round(lob,10) if lob else None,"close_btc":round(cb,10) if cb else None,"first_at":pts[0][0].isoformat(),"last_at":pts[-1][0].isoformat(),"snapshot_count":len(pts),"source":"p2p","updated_at":now_iso})
 return out
async def p2p_hourly_maintenance(now_utc=None,force_sweep=False):
 # Roll closed UTC hours into permanent xmr_hourly_candles (USD + BTC) so hourly history is kept before 14-day raw snapshot pruning. Skips cleanly if the
 # table has not been created in Supabase yet.
 import time as _t
 if not _sb_ready():return 0
 now_utc=now_utc or datetime.now(timezone.utc)
 hour_start=now_utc.replace(minute=0,second=0,microsecond=0)
 hour_key=hour_start.isoformat().replace("+00:00","Z")
 if not force_sweep:
  if P2P_HOURLY_STATE.get("finalized_hour")==hour_key:return 0
  if _t.time()<P2P_HOURLY_STATE.get("retry_at",0):return 0
  P2P_HOURLY_STATE["retry_at"]=_t.time()+600
 floor_dt=datetime.fromisoformat(P2P_SHOW_FROM+"T00:00:00+00:00")
 if hour_start<=floor_dt:return 0
 base_url=s.supabase_url.rstrip("/")+"/rest/v1/"+P2P_HOURLY_TABLE
 window_floor=max(floor_dt,hour_start-timedelta(days=SUPABASE_RETENTION_DAYS))
 prev_u=None;prev_b=None
 if force_sweep:
  r=await C.get(base_url,headers=_sb_headers(),params={"select":"hour,close,close_btc","hour":"gte."+(window_floor-timedelta(hours=1)).isoformat().replace("+00:00","Z"),"order":"hour.asc","limit":"500"})
  r.raise_for_status();saved=r.json()
  by_saved={}
  for row in saved:
   try:dt=datetime.fromisoformat(str(row["hour"]).replace("Z","+00:00")).astimezone(timezone.utc).replace(minute=0,second=0,microsecond=0)
   except Exception:continue
   by_saved[dt]=row
  missing=[];cur=window_floor
  while cur<hour_start:
   if cur not in by_saved:missing.append(cur)
   cur+=timedelta(hours=1)
  if not missing:
   P2P_HOURLY_STATE["finalized_hour"]=hour_key;return 0
  spans=[]
  for mh in missing:
   if spans and mh==spans[-1][1]:spans[-1]=(spans[-1][0],mh+timedelta(hours=1))
   else:spans.append((mh,mh+timedelta(hours=1)))
  bars=[];saved_hours=sorted(by_saved)
  for sp_start,sp_end in spans:
   prev_dt=next((h for h in reversed(saved_hours) if h<sp_start),None)
   pu=positive_number(by_saved[prev_dt].get("close")) if prev_dt else None
   pb=positive_number(by_saved[prev_dt].get("close_btc")) if prev_dt else None
   raw=await aggregate_both_snapshots_between(sp_start.isoformat().replace("+00:00","Z"),sp_end.isoformat().replace("+00:00","Z"))
   built=build_hourly_bars_from_snapshots(raw,sp_start,sp_end,prev_u=pu,prev_b=pb)
   for b_row in built:
    bars.append(b_row)
    b_dt=datetime.fromisoformat(b_row["hour"].replace("Z","+00:00")).astimezone(timezone.utc)
    by_saved[b_dt]=b_row;saved_hours=sorted(by_saved)
 else:
  r=await C.get(base_url,headers=_sb_headers(),params={"select":"hour,close,close_btc","hour":"lt."+hour_key,"order":"hour.desc","limit":"1"})
  r.raise_for_status();rows=r.json()
  if rows:
   last_dt=datetime.fromisoformat(str(rows[0]["hour"]).replace("Z","+00:00")).astimezone(timezone.utc).replace(minute=0,second=0,microsecond=0)
   if last_dt>=hour_start-timedelta(hours=1):
    P2P_HOURLY_STATE["finalized_hour"]=hour_key;return 0
   start_dt=max(window_floor,last_dt+timedelta(hours=1))
   prev_u=positive_number(rows[0].get("close"));prev_b=positive_number(rows[0].get("close_btc"))
  else:
   start_dt=window_floor
  raw=await aggregate_both_snapshots_between(start_dt.isoformat().replace("+00:00","Z"),hour_key)
  bars=build_hourly_bars_from_snapshots(raw,start_dt,hour_start,prev_u=prev_u,prev_b=prev_b)
 for idx in range(0,len(bars),200):
  chunk=bars[idx:idx+200]
  up=await C.post(base_url+"?on_conflict=hour",json=chunk,headers=_sb_headers({"Content-Type":"application/json","Prefer":"resolution=merge-duplicates,return=minimal"}))
  if up.status_code>=400:raise RuntimeError("HTTP "+str(up.status_code)+" "+up.text[:200])
 P2P_HOURLY_STATE["finalized_hour"]=hour_key
 return len(bars)
async def p2p_daily_maintenance(day_start,day_key,from_ingest=False):
 # Once per UTC day per instance: rebuild recently closed days, sweep permanent hourly candles, and prune old raw rows. Runs from /candles and from the
 # pushes, so it happens even on a day nobody opens the chart.
 import time as _t
 if not _sb_ready() or P2P_LAST_UPSERT.get("finalized")==day_key:return
 if _t.time()<P2P_LAST_UPSERT.get("retry_at",0):return
 P2P_LAST_UPSERT["retry_at"]=_t.time()+300
 rows=await p2p_days_load(day_key)
 if not P2P_READ_OK["ok"]:return
 await p2p_finalize_days(day_start,rows,need_open=from_ingest)
 try:
  btc_rows=await p2p_btc_days_load(day_key)
  if P2P_BTC_READ_OK["ok"]:await p2p_btc_finalize_days(day_start,btc_rows,need_open=from_ingest)
 except Exception as e:print("BTC daily maintenance skipped:",exception_text(e)[:160])
 try:await p2p_hourly_maintenance(datetime.now(timezone.utc),force_sweep=True)
 except Exception as e:print("Hourly pre-prune sweep skipped:",exception_text(e)[:160])
 await supabase_prune_snapshots()
 P2P_LAST_UPSERT["finalized"]=day_key
def p2p_day_complete(row):
 try:
  a=datetime.fromisoformat(str(row["first_at"]).replace("Z","+00:00"));b=datetime.fromisoformat(str(row["last_at"]).replace("Z","+00:00"))
  if not all(positive_number(row.get(k)) for k in ("open","high","low","close")):return False
  src=str(row.get("source") or "")
  if src.startswith("p2p h="):return int(src.split("=",1)[1])>=P2P_MIN_HOURS
  return b-a>=P2P_MIN_COVERAGE and int(row.get("snapshot_count") or 0)>=P2P_MIN_SNAPSHOTS
 except Exception:return False
HIST_TASK=None;HIST_RETRY_AT=0.0
async def hist_rows_present():
 try:
  async with aiosqlite.connect(s.database_path) as db:
   cur=await db.execute("SELECT (SELECT 1 FROM candles WHERE timeframe='1D' AND source=? LIMIT 1) IS NOT NULL AND (SELECT 1 FROM candles WHERE timeframe='1D-BTC' LIMIT 1) IS NOT NULL",(HIST_SOURCE,));r=await cur.fetchone();return bool(r and r[0])
 except Exception:return False
BTC_P2P_CACHE={}
async def btc_p2p_closed_days(day_start,opening):
 # Closed XMR/BTC days from P2P_SHOW_FROM on: read from permanent xmr_daily_candles_btc
 # when available (kept past the 14-day pruning of raw readings), falling back to raw snapshots
 # if a day has not been persisted yet or the table is not yet created.
 out=[]
 if not _sb_ready():return out
 saved=await p2p_btc_days_load(day_start.strftime("%Y-%m-%d"))
 d=datetime.fromisoformat(P2P_SHOW_FROM+"T00:00:00+00:00")
 while d<day_start:
  dk=d.strftime("%Y-%m-%d")
  row=saved.get(dk) if saved else None
  if row and p2p_day_complete(row):
   bar={"open":float(row["open"]),"high":float(row["high"]),"low":float(row["low"]),"close":float(row["close"])}
   out.append({"ts":dk,**bar,"volume":0.0,"source":"live decentralized aggregate (BTC)"});opening=bar["close"]
   d+=timedelta(days=1);continue
  if dk not in BTC_P2P_CACHE:
   try:raw=await aggregate_snapshots_between(d.isoformat().replace("+00:00","Z"),(d+timedelta(days=1)).isoformat().replace("+00:00","Z"),"price_btc_per_xmr")
   except Exception as e:print("Supabase BTC day read failure:",exception_text(e)[:120]);CANDLES_DEGRADED.set(True);return out
   raw=[(t,p) for t,p in raw if p<1]
   BTC_P2P_CACHE[dk]=raw if len(raw)>=P2P_MIN_SNAPSHOTS and hours_covered(raw)>=P2P_MIN_HOURS else []
  built=bar_from_prices(BTC_P2P_CACHE[dk],opening) if BTC_P2P_CACHE[dk] else None
  if built:
   bar,first,last,n,h=built
   out.append({"ts":dk,**bar,"volume":0.0,"source":"live decentralized aggregate (BTC)"});opening=bar["close"]
   if P2P_BTC_READ_OK["ok"]:
    try:
     await p2p_btc_day_upsert(dk,bar,first,last,n,h)
     saved[dk]={"day":dk,**bar,"first_at":first.isoformat(),"last_at":last.isoformat(),"updated_at":ts(),"snapshot_count":n,"source":"p2p h="+str(h)}
    except Exception as e:print("Supabase daily BTC write failure:",exception_text(e)[:160])
  d+=timedelta(days=1)
 return out
async def daily_candles_btc(limit=10000):
 # XMR/BTC daily bars. Closed days: Bisq's own XMR/BTC trade history (no USD
 # conversion at all). Today: the live four-source price in BTC, from the
 # combined-price snapshots (which store their BTC value) plus the current price.
 global HIST_TASK,HIST_RETRY_AT
 import time
 if (HIST_TASK is None or HIST_TASK.done()) and time.monotonic()>=HIST_RETRY_AT and not await hist_rows_present():
  HIST_RETRY_AT=time.monotonic()+60;HIST_TASK=asyncio.create_task(seed_daily_history())
 if HIST_TASK is not None and not HIST_TASK.done():
  try:await asyncio.wait_for(asyncio.shield(HIST_TASK),8)
  except Exception:pass
 now=datetime.now(timezone.utc)
 day_start=now.replace(hour=0,minute=0,second=0,microsecond=0)
 day_key=day_start.strftime("%Y-%m-%d");day_start_iso=day_start.isoformat().replace("+00:00","Z")
 async with aiosqlite.connect(s.database_path) as db:
  db.row_factory=aiosqlite.Row
  cur=await db.execute("SELECT ts,open,high,low,close,volume,source FROM candles WHERE timeframe='1D-BTC' AND ts<? ORDER BY ts ASC",(day_key,))
  rows=[dict(x) for x in await cur.fetchall()]
 if not rows:CANDLES_DEGRADED.set(True)  # history not loaded on this instance yet
 rows=[r for r in rows if r["ts"]<P2P_SHOW_FROM]
 rows+=await btc_p2p_closed_days(day_start,positive_number(rows[-1]["close"]) if rows else None)
 raw=[]
 if s.supabase_url and s.supabase_service_role_key:
  try:
   url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
   for page in range(30):
    params={"select":"price_btc_per_xmr,observed_at","source":"eq.aggregate","price_btc_per_xmr":"not.is.null","observed_at":"gte."+day_start_iso,"order":"observed_at.asc","limit":"1000","offset":str(page*1000)}
    r=await C.get(url,headers=_sb_headers(),params=params);r.raise_for_status();items=r.json()
    for it in items:
     v=positive_number(it.get("price_btc_per_xmr"))
     try:t=datetime.fromisoformat(str(it.get("observed_at")).replace("Z","+00:00")).astimezone(timezone.utc)
     except Exception:continue
     if v and v<1 and t>=day_start:raw.append((t,v))
    if len(items)<1000:break
  except Exception as e:print("Supabase BTC candle snapshot read failure:",exception_text(e)[:160]);CANDLES_DEGRADED.set(True)
 prices=steady_readings(raw+live_point(getattr(A,"fresh_benchmark_btc",None),now,day_start))  # the live price passes the same check
 if prices:
  prices.sort(key=lambda x:x[0])
  opening=positive_number(rows[-1]["close"]) if rows else None
  opening=opening or prices[0][1]
  rows.append({"ts":day_key,"open":opening,"high":max([opening]+[p for _,p in prices]),"low":min([opening]+[p for _,p in prices]),"close":prices[-1][1],"volume":0.0,"source":"live decentralized aggregate (BTC)"})
 return rows[-limit:]
async def daily_candles(limit=10000):
 # History loads from the bundled Bisq archive at startup; only /candles waits
 # for it if still running, and retries at most once a minute on failure.
 global HIST_TASK,HIST_RETRY_AT
 import time
 if (HIST_TASK is None or HIST_TASK.done()) and time.monotonic()>=HIST_RETRY_AT and not await hist_rows_present():
  HIST_RETRY_AT=time.monotonic()+60;HIST_TASK=asyncio.create_task(seed_daily_history())
 if HIST_TASK is not None and not HIST_TASK.done():
  try:await asyncio.wait_for(asyncio.shield(HIST_TASK),8)
  except Exception:pass
 # Closed bars before Dec 3 2026 come from Bisq's public trade history; closed
 # days from Dec 3 2026 onward and today's bar come from decentralized aggregate snapshots.
 now=datetime.now(timezone.utc)
 day_start=now.replace(hour=0,minute=0,second=0,microsecond=0)
 day_key=day_start.strftime("%Y-%m-%d")
 day_start_iso=day_start.isoformat().replace("+00:00","Z")
 async with aiosqlite.connect(s.database_path) as db:
  db.row_factory=aiosqlite.Row
  cur=await db.execute("SELECT ts,open,high,low,close,volume,source FROM candles WHERE timeframe='1D' AND source='Bisq historical' AND ts<? ORDER BY ts ASC",(day_key,))
  merged={}
  for x in await cur.fetchall():
   row=dict(x)
   merged[row["ts"]]=row
  if not merged:CANDLES_DEGRADED.set(True)  # Bisq history not loaded on this instance yet
  cur=await db.execute("SELECT price,timestamp FROM snapshots WHERE source='aggregate' AND timestamp>=? ORDER BY timestamp ASC",(day_start_iso,))
  snapshots=[dict(x) for x in await cur.fetchall()]
 snap_read_failed=False
 # Supabase is the durable snapshot source on the cloud deployment. Local SQLite
 # remains a fallback and is merged in so this also works in persistent deployments.
 if s.supabase_url and s.supabase_service_role_key:
  try:
   url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
   headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key}
   # Page through the day: PostgREST/Supabase caps one response (default 1000 rows),
   # so a single limit=10000 request silently drops the later part of the day.
   page_size=1000
   for page in range(30):
    params={"select":"price_usd_per_xmr,observed_at","source":"eq.aggregate","observed_at":"gte."+day_start_iso,"order":"observed_at.asc","limit":str(page_size),"offset":str(page*page_size)}
    r=await C.get(url,headers=headers,params=params);r.raise_for_status();items=r.json()
    for item in items:
     if item.get("observed_at") and positive_number(item.get("price_usd_per_xmr")):
      snapshots.append({"price":float(item["price_usd_per_xmr"]),"timestamp":item["observed_at"]})
    if len(items)<page_size:break
  except Exception as e:print("Supabase daily candle snapshot read failure:",repr(e));snap_read_failed=True;CANDLES_DEGRADED.set(True)
 if s.supabase_url and s.supabase_service_role_key:
  try:
   try:await p2p_daily_maintenance(day_start,day_key)
   except Exception as e:print("Daily rebuild failure:",exception_text(e))
   p2p=await p2p_days_load(day_key)
   if not P2P_READ_OK["ok"]:CANDLES_DEGRADED.set(True)
   for k,row in p2p.items():
    if k>=P2P_SHOW_FROM and p2p_day_complete(row):merged[k]={"ts":k,"open":float(row["open"]),"high":float(row["high"]),"low":float(row["low"]),"close":float(row["close"]),"volume":0.0,"source":"decentralized aggregate"}
  except Exception as e:print("Daily merge failure:",exception_text(e));CANDLES_DEGRADED.set(True)
 rows=[merged[k] for k in sorted(merged)]
 # Where a recorded day follows a history day, open it at the bar before it so the
 # chart stays continuous (history bars already open at the previous close).
 for i in range(1,len(rows)):
  r,pv=rows[i],rows[i-1]
  if r.get("source")=="decentralized aggregate" and pv.get("source")!="decentralized aggregate" and positive_number(pv.get("close")):
   o=float(pv["close"]);rows[i]={**r,"open":o,"high":max(float(r["high"]),o),"low":min(float(r["low"]),o)}
 # A bad aggregate snapshot can poison the day's OHLC (e.g. an API unit error), so bars use
 # steady_readings(). This does not filter live source observations or benchmark votes.
 raw=[]
 if snapshots:
  seen_sec=set()
  for item in snapshots:
   try:
    stamp=datetime.fromisoformat(item["timestamp"].replace("Z","+00:00")).astimezone(timezone.utc)
    price=float(item["price"])
    sec=int(stamp.timestamp())
    if stamp>=day_start and math.isfinite(price) and price>0 and sec not in seen_sec:
     seen_sec.add(sec);raw.append((stamp,price))
   except Exception:continue
 # Include the current fresh four-source aggregate even if its latest poll has not
 # yet been committed to either snapshot store. Cached/fallback observations are
 # excluded so they can never extend the day's high/low wick.
 prices=steady_readings(raw+live_point(getattr(A,"fresh_benchmark",None),now,day_start))  # the live price passes the same check
 if prices:
  prices.sort(key=lambda item:item[0])
  previous_close=rows[-1]["close"] if rows else None
  first_snapshot=prices[0][1]
  opening=positive_number(previous_close) or first_snapshot
  high=max([opening]+[p for _,p in prices])
  low=min([opening]+[p for _,p in prices])
  closing=prices[-1][1]
  rows.append({"ts":day_key,"open":opening,"high":high,"low":low,"close":closing,"volume":0.0,"source":"live decentralized aggregate"})
  last_up=P2P_LAST_UPSERT["at"]
  if s.supabase_url and s.supabase_service_role_key and not snap_read_failed and (last_up is None or (now-last_up).total_seconds()>=300):
   P2P_LAST_UPSERT["at"]=now
   try:await p2p_day_upsert(day_key,{"open":opening,"high":high,"low":low,"close":closing},prices[0][0],prices[-1][0],len(prices),hours_covered(prices))
   except Exception as e:print("Supabase daily write failure:",exception_text(e))
 return rows[-limit:]
# Chart history comes from Bisq's public trade history (executed trades). XMR/BTC daily bars are converted to USD with Bisq's own BTC/USD trade history,
# so no price is taken from an exchange.
HIST_SOURCE="Bisq historical"
HIST_SOURCE_BTC="Bisq historical BTC"
HIST_OUTLIER=0.25   # skip a day whose average is >25% from its neighbours' median average
HIST_WICK_MULT=2.0   # wick may reach this many "typical daily moves" beyond the body
def _hloc_rows(payload):
 # day -> (volume-weighted average, high, low); avg falls back to close.
 out={}
 for x in payload if isinstance(payload,list) else []:
  try:
   day=datetime.fromtimestamp(int(x["period_start"]),timezone.utc).strftime("%Y-%m-%d")
   v=float(x.get("avg") or x["close"]);h=float(x.get("high") or v);l=float(x.get("low") or v)
   if v>0:out[day]=(v,max(h,v),min(l,v) if l>0 else v)
  except Exception:continue
 return out
def build_bisq_history(xmr_payload,usd_payload,unit="usd"):
 # Bodies: each day runs from the previous day's volume-weighted average (VWAP)
 # to this day's VWAP.
 # Wicks: the day's real trade range, TRIMMED. Bisq's raw high/low are single
 # trades that can sit far from the rest, so a wick may extend at most HIST_WICK_MULT x
 # the typical daily move (median of the last 30 day-to-day VWAP changes,
 # minimum 1%) beyond the body. Volatile periods get longer wicks, quiet
 # periods shorter, and one odd trade can no longer fake a spike.
 xmr=_hloc_rows(xmr_payload);usd=_hloc_rows(usd_payload) if unit!="btc" else {"_":(1.0,1.0,1.0)}
 if not xmr or not usd:return []
 usd_days=sorted(usd);usd_avg=[usd[d][0] for d in usd_days]
 def rate_for(day):
  import bisect
  if unit=="btc":return 1.0
  i=bisect.bisect_right(usd_days,day)
  if i==0:return None
  w=sorted(usd_avg[max(0,i-7):i]);return w[len(w)//2]
 days=sorted(xmr);vals=[xmr[d][0] for d in days];pts=[]
 for i,day in enumerate(days):
  v=vals[i];nb=sorted(vals[max(0,i-7):i]+vals[i+1:i+8])
  if nb and abs(v/nb[len(nb)//2]-1)>HIST_OUTLIER:continue
  r=rate_for(day)
  if r:_,hi,lo=xmr[day];pts.append((day,v*r,hi*r,lo*r))
 rows=[];prev=None;moves=[]
 for day,c,hi,lo in pts:
  o=prev if prev is not None else c
  if prev is not None:moves.append(abs(c/prev-1))
  recent=sorted(moves[-30:]);typical=max(0.01,recent[len(recent)//2]) if recent else 0.02
  cap=HIST_WICK_MULT*typical;top,bot=max(o,c),min(o,c)
  h=min(max(hi,top),top*(1+cap));l=max(min(lo,bot),bot/(1+cap))
  rows.append((day,o,h,l,c));prev=c
 return rows
BISQ_HIST_LOCAL=Path(__file__).with_name("static")/"bisq-history.json"
BISQ_HIST_SHA256=(os.environ.get("BISQ_HISTORY_SHA256","").strip().lower() or "4044eaaf5fc0da21da159e0d8c26ff337170c149da56932cc249b0172bb76022")
def _load_bundled_bisq_history():
 if not BISQ_HIST_LOCAL.is_file():return None
 raw=BISQ_HIST_LOCAL.read_bytes()
 digest=hashlib.sha256(raw).hexdigest()
 if BISQ_HIST_SHA256 and digest!=BISQ_HIST_SHA256:
  print("Bundled Bisq history hash mismatch:",digest);return None
 data=json.loads(raw)
 usd=[(str(r[0]),float(r[1]),float(r[2]),float(r[3]),float(r[4])) for r in (data.get("usd") or []) if isinstance(r,list) and len(r)>=5]
 btc=[(str(r[0]),float(r[1]),float(r[2]),float(r[3]),float(r[4])) for r in (data.get("btc") or []) if isinstance(r,list) and len(r)>=5]
 return (usd,btc) if usd and btc else None
async def seed_daily_history():
 try:
  bundled=_load_bundled_bisq_history()
  # Only the bundled, hash-checked archive is used. If it is missing or changed, the
  # chart waits for it rather than loading unchecked history from somewhere else.
  if not bundled:raise RuntimeError("bundled Bisq history missing or failed its SHA-256 check")
  rows,rows_btc=bundled
  async with aiosqlite.connect(s.database_path) as db:
   await db.execute("DELETE FROM candles WHERE timeframe='1D' AND source<>?",(HIST_SOURCE,))
   # Candles are keyed (timeframe, ts), so BTC rows use their own timeframe key.
   for tfk,src,rs in (("1D",HIST_SOURCE,rows),("1D-BTC",HIST_SOURCE_BTC,rows_btc)):
    await db.executemany("INSERT OR REPLACE INTO candles(timeframe,ts,open,high,low,close,volume,source) VALUES(?,?,?,?,?,?,0.0,?)",[(tfk,day,o,h,l,c,src) for day,o,h,l,c in rs])
   await db.commit()
  print("Bisq trade history (bundled archive):",len(rows),"daily candles")
 except Exception as e:print("Historical seed error:",exception_text(e)[:200])
class Adapter:
 name="Adapter"
 async def fetch(self):return []
import basicswap_pusher as _bp
class Bisq(Adapter):
 name="Bisq"
 async def fetch(self):
  # Bisq comes only from the site's own node's pushes. When the node is not reporting, Bisq is left out; Bisq's public data service is never read.
  return [quote(self.name,"XMR/BTC",currency="BTC",status="error",error="Bisq: own node not reporting",extra={"excluded_from_average":True})]
class BasicSwap(Adapter):
 name="BasicSwap"
 async def fetch(self):
  try:
   r=await C.get(s.basicswap_url.rstrip("/")+"/json/offers");r.raise_for_status();d=r.json()
   snap,matched,parsed=_bp.normalize(d)
   if not snap:
    return [quote(self.name,"XMR/BTC",currency="BTC",status="empty" if not matched else "unparsed",extra={"matched_offers":matched,"parsed_price_count":parsed,"excluded_from_average":True})]
   return [quote(self.name,"XMR/BTC",currency="BTC",status="ok",last=snap["btc_per_xmr"],extra={"btc_per_xmr":snap["btc_per_xmr"],"bid_btc_per_xmr":snap.get("bid_btc_per_xmr"),"ask_btc_per_xmr":snap.get("ask_btc_per_xmr"),**sell_only_extra(snap),"matched_offers":matched,"parsed_price_count":parsed,"liquidity":clean_liquidity(snap.get("liquidity"))})]
  except Exception as e:return [quote(self.name,"XMR/BTC",currency="BTC",status="error",error=exception_text(e)[:200],extra={"excluded_from_average":True})]
C4=None
TARGET_TIMEOUT=httpx.Timeout(connect=5.0,read=8.0,write=8.0,pool=5.0)
def read_at(seconds):return datetime.fromtimestamp(seconds,timezone.utc).isoformat()  # when a kept reading was really taken
SIDE_FETCH_LIMIT=10.0  # seconds for one THORChain or Morphit check in all, so slow nodes never hold up the price; the result is kept like any other
class ThorChain(Adapter):
 # THORChain's XMR pool, read on the site's server. Adds nothing until the pool is Available and holds at least THORCHAIN_MIN_XMR (10); then one XMR/BTC
 # quote = pool RUNE-per-XMR / BTC pool RUNE-per-BTC. USD uses the shared BTC/USD rate; the usual 5% outlier check applies. Checked at most every 30 s,
 # or every 15 s once there is a pool. "pool" is its size while it doesn't count yet; with no answer from a node the last one stands for 10 minutes.
 name="THORChain"
 def __init__(self):self.cache=None;self.at=0.0;self.pool=None;self.pool_at=0.0
 async def fetch(self):
  import time as _t,thorchain_watch as _tw
  if self.cache is None or _t.time()-self.at>=(15 if self.cache.get("asset") else 30):
   urls=[u.strip() for u in str(s.thornode_url or "").split(",") if u.strip()]
   async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0),follow_redirects=True,headers={"User-Agent":USER_AGENT}) as client:
    try:self.cache=await asyncio.wait_for(_tw.fetch_price(client,urls,s.thorchain_xmr_asset,s.thorchain_min_xmr),SIDE_FETCH_LIMIT)
    except asyncio.TimeoutError:self.cache={"usable":False,"why":"no answer in time"}
   self.at=_t.time()
   if self.cache.get("node"):self.pool=_tw.pool_progress(self.cache);self.pool_at=self.at
   elif self.at-self.pool_at>BRIDGE_FRESHNESS_SECONDS:self.pool=None
  r=self.cache or {}
  b=positive_number(r.get("btc_per_xmr"))
  if not r.get("usable") or not b:return []
  return [quote(self.name,"XMR/BTC",last=b,currency="BTC",extra={"btc_per_xmr":b,"native_pair":"XMR/BTC","read_at":read_at(self.at),"pool_xmr":r.get("xmr_depth"),"liquidity":clean_liquidity(_tw.pool_liquidity(r.get("xmr_depth"))),"price_basis":"pool ratio (RUNE per XMR ÷ RUNE per BTC)"})]
def pool_xmr_text(pool):
 # Rounded down, so a pool never reads as full before it is.
 x=pool["xmr"];return f"{int(x):,}" if x>=10 else f"{int(x*10)/10:.1f}" if x>=.1 else "less than 0.1"
class Morphit(Adapter):
 # Morphit's public order book (morphit_watch.py). Only live fixed-price XMR orders count ("market +N%" orders follow exchange prices and are skipped);
 # used only with MORPHIT_MIN_OFFERS (3) of them. Off by default.
 name="Morphit"
 def __init__(self):self.cache=None;self.at=0.0
 async def fetch(self):
  import time as _t,morphit_watch as _mw
  if self.cache is None or _t.time()-self.at>=60:
   urls=[u.strip() for u in str(s.morphit_url or "").split(",") if u.strip()]
   async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0),follow_redirects=True,headers={"User-Agent":USER_AGENT}) as client:
    try:self.cache=await asyncio.wait_for(_mw.fetch(client,urls,s.morphit_min_offers),SIDE_FETCH_LIMIT)
    except asyncio.TimeoutError:self.cache={"usable":False,"why":"no answer in time"}
   self.at=_t.time()
  r=self.cache or {}
  if not r.get("usable"):return []
  if positive_number(r.get("usd")):return [quote(self.name,"XMR/USD",last=r["usd"],extra={"native_pair":"XMR/USD","read_at":read_at(self.at),"fixed_offers":r.get("fixed_usd"),"price_basis":"median of fixed-price offers"})]
  b=r["btc_per_xmr"]
  return [quote(self.name,"XMR/BTC",last=b,currency="BTC",extra={"btc_per_xmr":b,"native_pair":"XMR/BTC","read_at":read_at(self.at),"fixed_offers":r.get("fixed_btc"),"price_basis":"median of fixed-price offers"})]
class Eigenwallet(Adapter):
 name="Eigenwallet"
 async def fetch(self):
  cached=await supabase_latest_venue_quote(self.name)
  if cached and cached["age"]<=SUPABASE_CACHE_SERVE_SECONDS:
   q=cached["quote"];q["extra"]={**q["extra"],"served_from_supabase_cache":True,"cache_age_seconds":int(cached["age"]),"status_note":"Using recent Supabase observation ("+str(int(cached["age"]))+"s old)"}
   return [q]
  failures=[];live=None;self.list_down=False
  try:live=await self.fetch_live(failures)
  except Exception as e:failures.append(exception_text(e)[:200])
  if live is not None:
   await supabase_store_venue_quote(live)
   return [live]
  # The site reads the list itself only after the node has sent nothing for 10 minutes. When neither can read it because it is down, the outage is theirs.
  if self.list_down:await note_source_outage(self.name,"unavailable")
  if cached and cached["age"]<=SUPABASE_CACHE_FALLBACK_SECONDS:
   q=cached["quote"];q["extra"]={**q["extra"],"cached_fallback":True,"cache_age_seconds":int(cached["age"]),"status_note":"Using last-known-good Supabase quote ("+str(int(cached["age"]))+"s old); latest request failed"}
   print("Eigenwallet maker list failure:"," | ".join(failures)[:200])
   return [q]
  return [quote(self.name,"XMR/BTC",currency="BTC",status="error",error="Eigenwallet maker registry unavailable: "+(" | ".join(failures)[:500] or "no valid price"),extra={"excluded_from_average":True})]
 async def fetch_live(self,failures):
  # Public Eigenwallet/UnstoppableSwap maker registry. Maker prices are
  # denominated in satoshis per XMR and converted to BTC per XMR here.
  endpoints=("https://api.eigenwallet.org/api/list","https://api.unstoppableswap.net/api/list","https://api.unstoppableswap.net/api/list?refresh=1")
  def find_makers(payload):
   if isinstance(payload,list):return payload
   if not isinstance(payload,dict):return []
   for key in ("makers","items","providers","peers","data","result"):
    value=payload.get(key)
    if isinstance(value,list):return value
    if isinstance(value,dict):
     found=find_makers(value)
     if found:return found
   return []
  async def attempt(endpoint):
   # Eigenwallet's own list counts as down until it answers: no answer in time, a server error or an empty list all leave it so.
   official=endpoint==endpoints[0]
   if official:self.list_down=True
   try:
    r=await venue_client().get(endpoint,timeout=VENUE_TIMEOUT,headers={"Accept":"application/json","User-Agent":USER_AGENT})
    r.raise_for_status()
    d=r.json()
    makers=find_makers(d)
    if not makers:
     failures.append(endpoint+": response contained no maker list; keys="+str(list(d.keys()) if isinstance(d,dict) else type(d).__name__));return None
    if official:self.list_down=False
    usd=[]
    for m in makers:
     if not isinstance(m,dict):continue
     try:
      if m.get("testnet") is True or str(m.get("network","")).lower() in ("testnet","stagenet"):continue
      if not _bp.eigenwallet_maker_usable(m):continue  # no size (max 0) or a version Eigenwallet's app can't trade with
      p_btc=_bp.maker_price_btc(m)  # the pusher's own rule, so both read a maker the same way
      if p_btc is None or not (0<p_btc<100):continue
      usd.append({"peerId":m.get("peerId",m.get("peer_id",m.get("id"))),"btc_per_xmr":p_btc,"minSwapAmount":m.get("minSwapAmount",m.get("min_amount")),"maxSwapAmount":m.get("maxSwapAmount",m.get("max_amount")),"relevancy":m.get("relevancy")})
     except (TypeError,ValueError):continue
    if not usd:
     failures.append(endpoint+": maker list contained no valid mainnet prices; count="+str(len(makers)));return None
    # Same rule as the Pi pusher: drop >50% far makers when >=3 remain, then average
    # the two lowest non-dust maker asks (>=0.005 BTC max swap when >=2 exist).
    kept_m=list(usd)
    if len(kept_m)>=3:
     med_m=statistics.median(x["btc_per_xmr"] for x in kept_m)
     near_m=[x for x in kept_m if abs(x["btc_per_xmr"]/med_m-1)<=_bp.FAR_OFFER_LIMIT]
     if len(near_m)>=3:kept_m=near_m
    real_m=[x["btc_per_xmr"] for x in kept_m if (positive_number(x.get("maxSwapAmount")) or 0)>=500000]
    pool_m=real_m if len(real_m)>=2 else [x["btc_per_xmr"] for x in kept_m]
    lows_m=sorted(pool_m)[:2]
    ask_m=sum(lows_m)/len(lows_m)
    # Depth shows the same sources as the price. When the price uses this read, summarize the same makers the same way the pusher does, from this same
    # response. Display only; no extra fetch, no price change.
    try:
     lv_m=[("sell",x["btc_per_xmr"],(positive_number(x.get("maxSwapAmount")) or 0)/1e8/x["btc_per_xmr"]) for x in kept_m]
     liq_m=clean_liquidity(_bp.with_top(_bp.book_liquidity(lv_m,ask_m,"maker max swap size (stated)"),{"BTC":(lv_m,ask_m)}))
    except Exception:liq_m=None
    ex_m={"maker_count":len(usd),"price_unit":"BTC per XMR","endpoint":endpoint}
    if liq_m:ex_m["liquidity"]=liq_m
    return quote(self.name,"XMR/BTC",currency="BTC",status="ok",last=ask_m,extra=ex_m)
   except Exception as e:
    # A refusal (4xx) is about this site, so it is not their outage.
    if official and isinstance(e,httpx.HTTPStatusError) and e.response.status_code<500:self.list_down=False
    failures.append(endpoint+": "+exception_text(e)[:200]);return None
  live,_=await race_first([(endpoint,(lambda ep=endpoint:attempt(ep))) for endpoint in endpoints],VENUE_FETCH_DEADLINE,failures)
  return live
def requote_at(x,rate):
 # A pushed XMR/BTC reading is converted with the current BTC/USD rate each time the price is worked
 # out, not with the rate from when it arrived, so every source uses one rate and it is never older
 # than the 30-minute limit. Without a rate the reading counts in BTC only. Native dollar readings are untouched.
 ex=x.get("extra") or {};b=positive_number(ex.get("btc_per_xmr"))
 if not (ex.get("persisted_by_ingest") and x.get("status")=="ok" and x.get("pair")=="XMR/USD" and ex.get("native_pair")=="XMR/BTC" and b):return x
 usd=b*rate if rate else None
 mids=[v["mid"] for v in (ex.get("dollar_books") or {}).values()] if x.get("provider")=="BasicSwap" else []
 if mids:usd=basicswap_dollar_price(([usd] if usd else [])+mids)
 if usd:return {**x,"last":float(usd),"extra":{**ex,"btc_usd_conversion":rate}}
 return {**x,"pair":"XMR/BTC","last":b,"currency":"BTC","extra":{**ex,"btc_usd_conversion":None}}
class Aggregator:
 def __init__(self):self.adapters=[];self.quotes=[];self.last=None;self.benchmark=None;self.fresh_benchmark=None;self.benchmark_btc=None;self.fresh_benchmark_btc=None;self.price_read_at=None;self.agreed={};self.agreed_read=0.0;self.usd_seen=None;self.last_agg_write=0.0;self.btcusd=None;self.contributors=[];self.outliers=[];self.outliers_btc=[];self.pi_basicswap=None;self.pi_eigenwallet=None;self.pi_haveno=None;self.pi_bisq=None;self.fx={"day":None,"rates":{}}
 async def refresh(self):
  now=ts()
  # Pi bridges first. A fresh bridge snapshot (in memory after an ingest, or
  # recovered from Supabase inside the freshness window) is the single
  # authoritative quote for its venue: the matching serverless adapter is not
  # run at all, so /quotes can never show a failed adapter row next to a live
  # Pi bridge row for the same provider.
  # Readings that need a second look are fetched from Supabase together, not one after another.
  bridges={};unread=[]
  async def newest(provider,attr,loader):
   record=fresh_bridge_record(getattr(self,attr));broken=False
   if record is None or record_age(record)>BRIDGE_MEMORY_TRUST_SECONDS:
    began=asyncio.get_running_loop().time()
    try:
     try:stored=await loader()
     except Exception:
      # One more try after a quick failure, such as a connection that closed while the server was paused.
      if asyncio.get_running_loop().time()-began>2:raise
      await asyncio.sleep(0.2);stored=await loader()
    except Exception as e:print(provider+" Supabase recovery failure:",repr(e));stored=None;broken=True
    if stored and (record is None or record_age(stored)<record_age(record)):record=stored
    held=fresh_bridge_record(getattr(self,attr))  # one may have arrived meanwhile
    if held and (record is None or record_age(held)<record_age(record)):record=held
    if record:setattr(self,attr,record)
   record=fresh_bridge_record(record)
   if broken and record is None:unread.append(provider)
   return provider,record
  for provider,record in await asyncio.gather(
   newest("BasicSwap","pi_basicswap",supabase_latest_basic_swap),
   newest("Eigenwallet","pi_eigenwallet",supabase_latest_eigenwallet),
   newest("Haveno","pi_haveno",supabase_latest_haveno),
   newest("Bisq","pi_bisq",supabase_latest_bisq),
  ):
   # A Bisq record pushed from its frozen public feed is not current data.
   if record and provider=="Bisq" and (BISQ_PAUSED or not bisq_from_own_node(record)):record=None  # own node only
   if record:bridges[provider]=record
  # A source whose saved reading could not be read may well be reporting, so this round has no price: the last one stays and the next round tries again.
  if unread:raise RuntimeError("saved readings could not be read: "+", ".join(unread))
  async def guarded(adapter):
   if adapter.name in bridges:return []
   try:return await asyncio.wait_for(adapter.fetch(),timeout=20.0)
   except asyncio.TimeoutError as e:return [quote(adapter.name,"unknown",status="error",error=exception_text(e),extra={"excluded_from_average":True})]
  results=await asyncio.gather(*(guarded(a) for a in self.adapters),return_exceptions=True);qs=[]
  for a,r in zip(self.adapters,results):qs.extend([quote(a.name,"unknown",status="error",error=exception_text(r),extra={"excluded_from_average":True})] if isinstance(r,Exception) else r)
  # Drop any stale/error entry for a venue that has a fresh bridge quote.
  qs=[x for x in qs if x.get("provider") not in bridges]
  # Copies, because the figures worked out below belong to this round only. A saved reading is used again until it is 10 minutes old.
  for provider,record in bridges.items():qs.append(dict(record["quote"]))
  if "BasicSwap" not in bridges and not any(str(x.get("provider","")).lower()=="basicswap" for x in qs):
   qs.append(quote("BasicSwap","XMR/USD",status="waiting",extra={"note":"waiting for Pi push","excluded_from_average":True}))
  def midpoint(x):
   b=x.get("bid");a=x.get("ask");last=x.get("last")
   if b is not None and a is not None and b>0 and a>0:
    if a>=b:return (b+a)/2
    # Never turn a crossed book into a valid quote by silently choosing its bid.
    # Haveno may supply a last price only after its adapter validates a small cross.
    if (x.get("extra") or {}).get("validated_midpoint"):return positive_number(last)
    return None
   side=positive_number(b,a)
   return side if side is not None else positive_number(last)
  # BTC/USD is a conversion-only reference, not an XMR venue.
  conversion_quotes=[x for x in qs if x["pair"]=="BTC/USD" and x["status"]=="ok" and midpoint(x)]
  self.btcusd=(sum(midpoint(x) for x in conversion_quotes)/len(conversion_quotes) if conversion_quotes else None)
  if not self.btcusd:
   try:self.btcusd=await btc_usd_reference()
   except Exception as e:print("BTC/USD conversion reference failure:",repr(e))
  try:self.fx=await asyncio.wait_for(fx_latest(),4)
  except asyncio.TimeoutError:pass  # the last rates stay
  # The host can pause this server at any moment. A round that took this long mixes older and newer readings, so it is dropped and started again.
  if (datetime.now(timezone.utc)-datetime.fromisoformat(now)).total_seconds()>REFRESH_MAX_SECONDS:raise RuntimeError("the server was paused during this round")
  qs=[requote_at(x,self.btcusd) for x in qs]
  for x in qs:
   if x["pair"]=="XMR/BTC" and midpoint(x) and self.btcusd:
    x["mid_btc"]=midpoint(x);x["mid_usd"]=x["mid_btc"]*self.btcusd;x["pair_usd"]="XMR/USD"
    x["extra"]={**(x.get("extra") or {}),"btc_usd_conversion":self.btcusd}
  live_allowed={"Bisq","BasicSwap","Eigenwallet","Haveno","THORChain","Morphit"}
  qs=[x for x in qs if x.get("provider") in live_allowed]
  # Belt-and-suspenders guard: centralized exchanges never enter live quotes.
  qs=[x for x in qs if not is_cex_excluded(x.get("provider"))]
  venue_values={};snapshot_values={};fresh_venue_values={};venue_depth={};venue_native={}
  btc_by={};fresh_btc_by={}
  for x in qs:
   if x.get("provider") in ASK_ONLY_PROVIDERS:x["extra"]={**(x.get("extra") or {}),"price_basis":"average of the two lowest maker asks (sellers only)"}
   ex=x.get("extra") or {}
   prov=x.get("provider")
   # The price and the daily bar use the same readings. A reading the site itself took from a source in the last 60 s (served_from_supabase_cache) counts
   # in both; an older last-known-good reading kept after a failed request (cached_fallback) counts in neither.
   if ex.get("cached_fallback"):continue
   if prov and x.get("status")=="ok":
    d=quote_depth(x)
    if d and d>(venue_depth.get(prov) or 0):venue_depth[prov]=d
    nat=ex.get("native_pair") or ("XMR/USD" if (prov=="Haveno" and x.get("pair")=="XMR/USD" and not ex.get("btc_usd_conversion")) else "XMR/BTC")
    if prov not in venue_native or nat=="XMR/USD":venue_native[prov]=nat
    b=positive_number(ex.get("btc_per_xmr"))
    if b is None and x.get("pair")=="XMR/BTC":b=positive_number(midpoint(x))
    if b and b<1:
     btc_by.setdefault(prov,b)
     fresh_btc_by.setdefault(prov,b)
   p=midpoint(x) if x["pair"]=="XMR/USD" and x["status"]=="ok" else x.get("mid_usd") if x.get("pair_usd")=="XMR/USD" and x["status"]=="ok" else None
   if p is not None and p>0:
    venue_values.setdefault(prov,[]).append(p)
    # Same readings for the price and the daily bar (see above); a reading the site re-served from its own
    # cache is not stored again as a per-source snapshot.
    fresh_venue_values.setdefault(prov,[]).append(p)
    if not ex.get("served_from_supabase_cache") and not ex.get("persisted_by_ingest"):snapshot_values.setdefault(prov,[]).append(p)
  # Exactly one row per venue in /quotes and the UI modal. A venue can publish
  # two pairs (Haveno also quotes XMR/BTC) and a bridge quote can coexist with
  # an adapter quote for one refresh; keep the best row: ok beats waiting/error,
  # Pi bridge beats adapter, USD beats BTC. Every valid observation counts in
  # that source's own price; the row kept here is the one shown, and the one whose listed XMR sets the source's weight.
  best={}
  for x in qs:
   ex=x.get("extra") or {}
   score=(2 if x.get("status")=="ok" else 1 if x.get("status") in ("waiting","empty") else 0,
          1 if ex.get("persisted_by_ingest") else 0,
          1 if x.get("pair")=="XMR/USD" else 0,
          1 if midpoint(x) else 0)
   provider=str(x.get("provider") or "")
   if provider not in best or score>best[provider][0]:best[provider]=(score,x)
  rows=[item[1] for item in best.values()]
  # Per-venue averages first; then drop any venue far from the median of the others
  # (outlier rejection). Raw per-venue observations are still stored unchanged.
  venue_avg={name:sum(vals)/len(vals) for name,vals in venue_values.items()}
  agreed=await self._last_agreed(venue_avg,btc_by)
  kept,self.outliers=checked_sources(venue_avg,agreed.get("usd"))
  for item in self.outliers:print("Benchmark outlier excluded:",item)
  # Average of the source prices that pass the check, each weighted by the XMR it has listed.
  self.benchmark,weights=weighted_price(kept,rows)
  fresh_avg={name:sum(values)/len(values) for name,values in fresh_venue_values.items()}
  fresh_kept,_=checked_sources(fresh_avg,agreed.get("usd"))
  self.fresh_benchmark,_=weighted_price(fresh_kept,rows)
  # XMR/BTC straight from each source's own BTC price (Haveno: its XMR/BTC book),
  # with its own 5% check, whatever the USD side did: a source with no dollar price, or left
  # out of the dollar price, still counts in BTC when its BTC price agrees with the others.
  kept_btc,self.outliers_btc=checked_sources(btc_by,agreed.get("btc"))
  fresh_kept_btc,_=checked_sources(fresh_btc_by,agreed.get("btc"))
  for item in self.outliers_btc:print("Benchmark BTC outlier excluded:",item)
  if kept:
   self.contributors=[{"provider":name,"price":venue_avg[name],"price_btc":kept_btc.get(name),"native_pair":venue_native.get(name,"XMR/BTC"),"observations":len(venue_values[name]),"depth":venue_depth.get(name),"depth_known":venue_depth.get(name) is not None} for name in venue_values if name in kept]
   self.contributors+=[{"provider":name,"price":None,"price_btc":kept_btc[name],"native_pair":venue_native.get(name,"XMR/BTC"),"observations":1,"depth":venue_depth.get(name),"depth_known":venue_depth.get(name) is not None} for name in btc_by if name in kept_btc and name not in kept]
  else:
   if not self.outliers and self.outliers_btc:self.outliers=self.outliers_btc
   self.contributors=[{"provider":name,"price":None,"price_btc":kept_btc[name],"native_pair":venue_native.get(name,"XMR/BTC"),"observations":1,"depth":venue_depth.get(name),"depth_known":venue_depth.get(name) is not None} for name in btc_by if name in kept_btc]
  self.benchmark_btc,weights_btc=weighted_price(kept_btc,rows)
  self.fresh_benchmark_btc,_=weighted_price(fresh_kept_btc,rows)
  for c in self.contributors:c["weight"]=weights.get(c["provider"]);c["weight_btc"]=weights_btc.get(c["provider"])
  confirmed={}
  if sources_agree(fresh_avg,fresh_kept):confirmed["usd"]=self.fresh_benchmark
  if sources_agree(fresh_btc_by,fresh_kept_btc):confirmed["btc"]=self.fresh_benchmark_btc
  for unit,v in confirmed.items():self.agreed[unit]=(v,now)
  # Newest reading among the sources in this price (not a left-out source, and not one that arrived later).
  # Shown as updated_at in the price API. It does not affect the price.
  self.price_read_at=self._newest_reading([c["provider"] for c in self.contributors if c["price"] or not self.benchmark],bridges,qs,now)
  if self.benchmark:
   for x in qs:
    m=midpoint(x);p=m if x["pair"]=="XMR/USD" else x.get("mid_usd")
    if p:x["spread_vs_benchmark_pct"]=100*(p/self.benchmark-1)
  elif self.benchmark_btc:
   for x in qs:
    ex=x.get("extra") or {};b=positive_number(ex.get("btc_per_xmr")) or (midpoint(x) if x["pair"]=="XMR/BTC" else None)
    if b:x["spread_vs_benchmark_pct"]=100*(b/self.benchmark_btc-1)
  self.quotes=rows;self.last=now
  # Saving comes last: if it fails or is cut short, the price above and its time still match.
  for name,values in snapshot_values.items():await store(sum(values)/len(values),now,source=name)
  import time as _t
  if (self.fresh_benchmark or self.fresh_benchmark_btc) and _t.time()-self.last_agg_write>=AGG_WRITE_EVERY:
   self.last_agg_write=_t.time()
   if self.fresh_benchmark:await store(self.fresh_benchmark,now)
   # Persist only the fresh-live aggregate separately for durable UTC-day OHLC
   # assembly; cached fallbacks are excluded so they cannot create wicks.
   if s.supabase_url and s.supabase_service_role_key:
    if "usd" in confirmed:
     try:await asyncio.wait_for(note_price_back(self.usd_seen,now),4);self.usd_seen=datetime.fromisoformat(now).timestamp()
     except Exception as e:print("API outage save failure:",exception_text(e)[:160])
    try:
     url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
     headers={"apikey":s.supabase_service_role_key,"Authorization":"Bearer "+s.supabase_service_role_key,"Content-Type":"application/json","Prefer":"return=minimal"}
     payload={"source":"aggregate","pair":"XMR/USD" if self.fresh_benchmark else "XMR/BTC","price_usd_per_xmr":self.fresh_benchmark,"observed_at":now}
     if self.fresh_benchmark_btc:payload.update(price_btc_per_xmr=self.fresh_benchmark_btc)
     if self.btcusd:payload.update(btc_usd=self.btcusd)
     meta={"agreed_"+unit:v for unit,v in confirmed.items()}
     if self.btcusd and P2P_BTCUSD.get("basis")==RATE_BOTH:meta["agreed_btcusd"]=self.btcusd
     listed=depth_totals(depth_view(self.contributors,self.quotes,self.benchmark)) if self.fresh_benchmark else None
     if listed:meta["depth"]=listed
     if meta:payload.update(metadata=meta)
     response=await C.post(url,json=payload,headers=headers)
     if response.status_code>=400:raise RuntimeError("HTTP "+str(response.status_code)+" "+response.text[:200])
    except Exception as e:print("Supabase aggregate snapshot write failure:",repr(e))
 async def _last_agreed(self,usd,btc):
  # Only looked up when it is needed. Another server may have a newer one, so the saved one is read too (at most every 30 s).
  import time as _t
  if (needs_agreed(usd) or needs_agreed(btc)) and (not self.agreed_read or _t.time()-self.agreed_read>=30):
   try:
    for unit,row in (await supabase_last_agreed()).items():
     mine=self.agreed.get(unit)
     if not mine or datetime.fromisoformat(row[1].replace("Z","+00:00"))>datetime.fromisoformat(mine[1].replace("Z","+00:00")):self.agreed[unit]=row
    self.agreed_read=_t.time()
   except Exception as e:print("Last agreed price read failure:",exception_text(e)[:160])
  return {unit:row[0] for unit,row in self.agreed.items()}
 @staticmethod
 def _newest_reading(names,bridges,quotes,now):
  best=None
  for name in names:
   if name in bridges:t=bridges[name].get("received_at")
   else:
    q=next((x for x in quotes if x.get("provider")==name and x.get("status")=="ok"),{});ex=q.get("extra") or {}
    t=ex.get("supabase_observed_at") if ex.get("served_from_supabase_cache") else ex.get("read_at") or q.get("timestamp")
   try:t=min(datetime.fromisoformat(str(t).replace("Z","+00:00")),datetime.fromisoformat(now))
   except Exception:continue
   if best is None or t>best:best=t
  return best.isoformat() if best else None
 def _p2p_market_summary(self,price_btc):
  order=["BasicSwap","Bisq","Eigenwallet","Morphit","Haveno","THORChain"]
  contrib=sorted(self.contributors,key=lambda c:order.index(c.get("provider")) if c.get("provider") in order else 99)
  q_by={str(x.get("provider")):x for x in self.quotes if isinstance(x,dict)}
  usd_vals=[float(c["price"]) for c in contrib if positive_number(c.get("price"))]
  btc_vals=[float(c["price_btc"]) for c in contrib if positive_number(c.get("price_btc"))]
  spread={}
  if len(usd_vals)>=2:
   lo_u,hi_u=min(usd_vals),max(usd_vals)
   spread["usd"]={"low":round(lo_u,2),"high":round(hi_u,2),"range":round(hi_u-lo_u,2),"pct":round(100*(hi_u-lo_u)/lo_u,2) if lo_u>0 else 0.0}
  if len(btc_vals)>=2:
   lo_b,hi_b=min(btc_vals),max(btc_vals)
   spread["btc"]={"low":round(lo_b,8),"high":round(hi_b,8),"range":round(hi_b-lo_b,8),"pct":round(100*(hi_b-lo_b)/lo_b,2) if lo_b>0 else 0.0}
  venues=[];ob_b5=0.0;ob_a5=0.0;ob_bt=0.0;ob_at=0.0;ob_offers=0;ao_a5=0.0;ao_at=0.0;ao_makers=0
  for c in contrib:
   prov=str(c.get("provider") or "");q=q_by.get(prov) or {};ex=q.get("extra") or {};L=ex.get("liquidity")
   if not isinstance(L,dict):continue
   b5=float(positive_number(L.get("bid_xmr_5pct"),L.get("bid_xmr_2pct")) or 0.0)
   a5=float(positive_number(L.get("ask_xmr_5pct"),L.get("ask_xmr_2pct")) or 0.0)
   bt=float(positive_number(L.get("bid_xmr")) or 0.0);at=float(positive_number(L.get("ask_xmr")) or 0.0)
   bo=int(positive_number(L.get("bid_offers"),ex.get("bid_offer_count")) or 0)
   ao=int(positive_number(L.get("ask_offers"),ex.get("ask_offer_count")) or 0)
   is_ao=prov in ASK_ONLY_PROVIDERS
   top_sp=None
   if not is_ao:
    if positive_number(ex.get("bid_btc_per_xmr")) and positive_number(ex.get("ask_btc_per_xmr")):
     tb,ta=float(ex["bid_btc_per_xmr"]),float(ex["ask_btc_per_xmr"])
    elif positive_number(ex.get("bid")) and positive_number(ex.get("ask")):
     tb,ta=float(ex["bid"]),float(ex["ask"])
    elif positive_number(q.get("bid")) and positive_number(q.get("ask")):
     tb,ta=float(q["bid"]),float(q["ask"])
    else:tb=ta=None
    if tb and ta and (tb+ta)>0:top_sp=round(100*(ta-tb)/((tb+ta)/2),2)
    ob_b5+=b5;ob_a5+=a5;ob_bt+=bt;ob_at+=at;ob_offers+=(bo+ao)
   else:
    mk=int(positive_number(ex.get("maker_count"),ao) or 0)
    ao_a5+=a5;ao_at+=at;ao_makers+=mk
   venues.append({"provider":prov,"kind":"ask_only" if is_ao else "orderbook","bid_xmr_5pct":round(b5,2),"ask_xmr_5pct":round(a5,2),"bid_xmr":round(bt,2),"ask_xmr":round(at,2),"bid_offers":bo,"ask_offers":ao,"makers":int(positive_number(ex.get("maker_count")) or 0) if is_ao else None,"top_spread_pct":top_sp})
  return {"spread":spread,"depth":{"orderbook_bid_xmr_5pct":round(ob_b5,2),"orderbook_ask_xmr_5pct":round(ob_a5,2),"orderbook_bid_xmr":round(ob_bt,2),"orderbook_ask_xmr":round(ob_at,2),"orderbook_offers":ob_offers,"ask_only_xmr_5pct":round(ao_a5,2),"ask_only_xmr":round(ao_at,2),"ask_only_makers":ao_makers,"venues":venues}}
 def payload(self):
  # The freshest authenticated Pi bridge push, exposed so the dashboard can
  # tick a real "updated Xs ago" counter instead of guessing from the poll time.
  bridges={}
  for provider,attr in (("BasicSwap","pi_basicswap"),("Eigenwallet","pi_eigenwallet"),("Haveno","pi_haveno"),("Bisq","pi_bisq")):
   record=getattr(self,attr) or {}
   received=record.get("received_at")
   if received:bridges[provider]=received
  latest=None
  for received in bridges.values():
   try:stamp=datetime.fromisoformat(str(received).replace("Z","+00:00"))
   except Exception:continue
   if latest is None or stamp>latest:latest=stamp
  price_btc=self.benchmark_btc  # never converted from dollars
  return {"timestamp":self.last,"thorchain_pool":next((a.pool for a in self.adapters if isinstance(a,ThorChain)),None),"onion_url":ONION_URL or None,"bridges":bridges,"bridge_latest":(latest.isoformat() if latest else None),"price_read_at":self.price_read_at,"benchmark":{"pair":"XMR/USD","price":self.benchmark,"price_btc":price_btc,"btc_usd":self.btcusd,"fx":self.fx,"bisq_paused":BISQ_PAUSED,"paused_sources":paused_sources(),"conversion":CONVERSION_DISCLOSURE,"sources":[x["provider"] for x in self.contributors if x.get("price") or not self.benchmark],"venue_contributors":self.contributors,"outliers_excluded":self.outliers,"outliers_excluded_btc":self.outliers_btc,"p2p_market":self._p2p_market_summary(price_btc),"depth":depth_view(self.contributors,self.quotes,self.benchmark),"top_offers":top_offers(self.contributors,self.quotes,self.benchmark,self.btcusd),"methodology":"Each source's price is the midpoint of its best buy and best sell offer (after ignoring offers >50% from the source's middle when >=3 remain, and on order books offers <0.5 XMR when >=2 larger remain, and offers <0.1 XMR when any larger remains on that side); where a source lists only sell offers, the average of its two lowest sell offers is used (ignoring <0.005 BTC max-swap makers when >=2 larger exist). When BasicSwap's book is more than 10% wide or has no buy offers, the average of its two lowest sell offers is used instead. BasicSwap's USD price is the median of its XMR/BTC reading (converted) and its USDT0 (Stable) and USDC (Arc) books (each stablecoin = $1; a book counts with >=2 offers per side and best buy/sell <=10% apart, and with >=3 per side when BasicSwap also has an XMR/BTC reading; books >15% from their median dropped), each book counting equally; its BTC price is its XMR/BTC reading only. BTC prices are converted to USD with a BTC/USD rate from offers on decentralized markets: Haveno's implied rate (its USD price / its BTC price) and Bisq's BTC/USD offers from the site's own Bisq node (middle of the median buy and median sell, ignoring offers >50% from the book's middle when >=3 remain and offers <0.005 BTC when >=3 larger remain on that side), each the median of its last 10 minutes, averaged when within 5% of each other (otherwise the one closer to the last rate they agreed on); one alone, or kept when they disagree, is used only within 10% of the last rate used and of the rate in BasicSwap's own offers, when it has dollar offers; with neither, the latest reading within 30 minutes, never older. The reference is the average of the reporting sources' prices, after leaving out any source more than 5% from the median when three or more report. Each source is weighted by its share of the XMR listed within 5% of the sources' plain average, up to 40%; what is over 40% goes to the others by size. With two sources each counts for half, and if any source's listed XMR can't be read all count equally. A source that would count on its own is used only within 10% of the last price that two or more agreed on. The BTC price is worked out the same way from the sources' own BTC prices, with no conversion.","tracked_venues":sorted({str(x.get("provider")) for x in self.quotes if x.get("status")=="ok"})},"quotes":[public_quote(x) for x in self.quotes]}
async def backfill():
 # Fallback /history series from the Bisq trade-history candles (no exchange prices).
 try:
  async with aiosqlite.connect(s.database_path) as db:
   cur=await db.execute("SELECT ts,close FROM candles WHERE timeframe='1D' AND source=? ORDER BY ts",(HIST_SOURCE,))
   vals=[(r[0]+"T00:00:00+00:00",float(r[1])) for r in await cur.fetchall()]
  if not vals:return
  async with aiosqlite.connect(s.database_path) as db:
   for t,p in vals:await db.execute("INSERT INTO snapshots(pair,price,timestamp,source) VALUES(?,?,?,?)",("XMR/USD",p,t,"ohlc-backfill"))
   await db.commit()
  print("Historical backfill from Bisq candles:",len(vals))
 except Exception as e:print("Historical-only backfill error:",e)
REFRESH_LOCK=asyncio.Lock()
SNAPSHOT_RETENTION_DAYS=14
PRUNE_EVERY_SECONDS=3600.0
_last_prune=0.0
SUPABASE_RETENTION_DAYS=14
async def supabase_prune_snapshots():
 # Once a day, delete raw readings older than 14 days. Daily candles and daily depth live in their own tables and are never touched here. Rows
 # named "pool day" (early depth totals) are kept.
 if not _sb_ready():return
 limit=datetime.now(timezone.utc)-timedelta(days=SUPABASE_RETENTION_DAYS)
 try:
  # The rows holding the last agreed prices stay, however old: they are the check for a source that counts on its own.
  for _,at in (await supabase_last_agreed()).values():limit=min(limit,datetime.fromisoformat(at.replace("Z","+00:00")))
  cutoff=limit.isoformat().replace("+00:00","Z")
  r=await C.delete(s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots",headers=_sb_headers({"Prefer":"return=minimal"}),params={"observed_at":"lt."+cutoff,"source":"neq.pool day"})
  if r.status_code>=400:print("Supabase prune failure: HTTP",r.status_code,r.text[:160])
 except Exception as e:print("Supabase prune failure:",exception_text(e)[:160])
async def prune_old_snapshots():
 # Local SQLite only. Keeps recent observations for /history and today's candle;
 # the closed history lives in the candles table and 'ohlc-backfill' rows are kept.
 global _last_prune
 import time
 if time.monotonic()-_last_prune<PRUNE_EVERY_SECONDS and _last_prune:return
 _last_prune=time.monotonic()
 cutoff=(datetime.now(timezone.utc)-timedelta(days=SNAPSHOT_RETENTION_DAYS)).isoformat()
 try:
  async with aiosqlite.connect(s.database_path) as db:
   await db.execute("DELETE FROM snapshots WHERE source!='ohlc-backfill' AND timestamp<?",(cutoff,));await db.commit()
 except Exception as e:print("Snapshot prune failure:",repr(e))
async def refresh_locked():
 # One refresh at a time, shared by the polling loop and on-demand requests.
 async with REFRESH_LOCK:await A.refresh()
# Per-source hourly archive: each source's own price per UTC hour (median of that hour's readings, USD and BTC), kept permanently in xmr_hourly_sources
# with the minutes that had one, for Status. Starts Dec 3 2026. Bisq counts only from the site's own node.
SRC_HOURLY_TABLE="xmr_hourly_sources";SRC_NAMES=("Bisq","Haveno","BasicSwap","Eigenwallet")
SRC_STATE={"done_hour":None,"retry_at":0.0,"empty":set()};SRC_HIST_CACHE={"at":0.0,"rows":None}
SRC_HOURS_PER_RUN=4  # closed hours saved per maintenance run (each saved as soon as it is built)
SRC_MINUTES_FROM="2026-12-13T02:30:00+00:00"  # hourly rows written before this are rebuilt with usable-minute counts
def _hour_iso(dt):return dt.isoformat().replace("+00:00","Z")
def _parse_minute(v):
 try:return datetime.fromisoformat(str(v).replace("Z","+00:00")).astimezone(timezone.utc).replace(second=0,microsecond=0)
 except Exception:return None
def _parse_hour(v):
 try:return datetime.fromisoformat(str(v).replace("Z","+00:00")).astimezone(timezone.utc).replace(minute=0,second=0,microsecond=0)
 except Exception:return None
async def source_rows_between(start_dt,end_dt):
 out=[];url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
 for page in range(40):
  params=[("select","source,price_usd_per_xmr,price_btc_per_xmr,observed_at,feed:metadata->>feed"),("source","in.("+",".join(list(SRC_NAMES)+['"'+BASICSWAP_NOTE_SOURCE+'"'])+")"),("metadata->>ingest_method","eq.raspberry_pi_pusher"),("observed_at","gte."+_hour_iso(start_dt)),("observed_at","lt."+_hour_iso(end_dt)),("order","observed_at.asc"),("limit","1000"),("offset",str(page*1000))]
  r=await C.get(url,headers=_sb_headers(),params=params);r.raise_for_status();items=r.json()
  for it in items:
   src=it.get("source")
   if src=="Bisq" and it.get("feed")!=BISQ_NODE_FEED:continue
   h=_parse_hour(it.get("observed_at"));m=_parse_minute(it.get("observed_at"))
   # Status counts BasicSwap's connection, not its offers. A no-offers note means BasicSwap answered but its book gave no usable price, so that minute
   # counts as connected (no price).
   if src==BASICSWAP_NOTE_SOURCE:
    if h and m:out.append((h,"BasicSwap",None,None,m))
    continue
   u=positive_number(it.get("price_usd_per_xmr"));b=positive_number(it.get("price_btc_per_xmr"))
   if b and b>=1:b=None
   if h and m and src in SRC_NAMES and (u or b):out.append((h,src,u,b,m))
  if len(items)<1000:break
 return out
STATUS_FRESH_MINUTES=10  # same as BRIDGE_FRESHNESS_SECONDS (600 s): how long the price keeps using a reading
def covered_minutes(minutes,start,end):
 # Minutes m in [start,end) in which the source had a reading the price could use,
 # i.e. one that arrived in m or in the STATUS_FRESH_MINUTES-1 minutes before it.
 out=0;m=start
 while m<end:
  if any((m-timedelta(minutes=k)) in minutes for k in range(STATUS_FRESH_MINUTES)):out+=1
  m+=timedelta(minutes=1)
 return out
def build_source_hours(rows):
 # "readings" is the number of minutes in the hour (0-60) in which the source had a usable reading (arrived within the last 10 minutes, the price's own
 # freshness rule). The status panel adds these up, so its percentages are minutes available to the price / minutes elapsed. Rows from the
 # STATUS_FRESH_MINUTES before an hour count toward its first minutes, so callers pass them in too.
 groups={};mins={}
 for h,src,u,b,m in rows:
  mins.setdefault(src,set()).add(m)
  g=groups.setdefault((h,src),([],[]))
  if u:g[0].append(u)
  if b:g[1].append(b)
 out=[]
 for (h,src),(us,bs) in sorted(groups.items()):
  if not us and not bs:continue
  out.append({"hour":_hour_iso(h),"source":src,"price_usd":round(statistics.median(us),6) if us else None,"price_btc":round(statistics.median(bs),10) if bs else None,"readings":covered_minutes(mins.get(src,set()),h,h+timedelta(hours=1)),"updated_at":ts()})
 return out
async def source_hourly_maintenance(now_utc=None):
 # Fills closed hours that are not saved yet, at most 12 per run (so the first
 # backfill spreads over several pushes). Runs at most every 20 s-2 min per
 # instance while hours are missing, then once per hour.
 import time as _t
 if not _sb_ready():return 0
 now_utc=now_utc or datetime.now(timezone.utc)
 hour_start=now_utc.replace(minute=0,second=0,microsecond=0);hour_key=_hour_iso(hour_start)
 if SRC_STATE["done_hour"]==hour_key or _t.time()<SRC_STATE["retry_at"]:return 0
 SRC_STATE["retry_at"]=_t.time()+120
 floor=max(datetime.fromisoformat(P2P_SHOW_FROM+"T00:00:00+00:00"),hour_start-timedelta(days=SUPABASE_RETENTION_DAYS-1))
 base=s.supabase_url.rstrip("/")+"/rest/v1/"+SRC_HOURLY_TABLE
 # Read every saved row, 1000 at a time: Supabase returns at most 1000 rows per request whatever the limit says.
 have=[]
 for page in range(40):
  r=await C.get(base,headers=_sb_headers(),params={"select":"hour,readings,updated_at","hour":"gte."+_hour_iso(floor),"order":"hour.asc,source.asc","limit":"1000","offset":str(page*1000)})
  if r.status_code==404:SRC_STATE["retry_at"]=_t.time()+3600;return 0  # table not created yet
  r.raise_for_status();items=r.json();have+=items
  if len(items)<1000:break
 saved=set();stale=set();cut=datetime.fromisoformat(SRC_MINUTES_FROM)
 for x in have:
  h=_parse_hour(x.get("hour"))
  if not h:continue
  try:up=datetime.fromisoformat(str(x.get("updated_at")).replace("Z","+00:00"))
  except Exception:up=None
  # Rows written before the minute count (or by an older instance) are rebuilt
  # from the raw readings while those still exist (14 days).
  if up is None or up<cut or int(x.get("readings") or 0)>60:stale.add(h)
  else:saved.add(h)
 saved-={h for h in stale}
 missing=[];cur=floor
 while cur<hour_start:
  if cur not in saved and cur not in SRC_STATE["empty"]:missing.append(cur)
  cur+=timedelta(hours=1)
 if not missing:SRC_STATE["done_hour"]=hour_key;return 0
 # This runs under a time limit after each ingest. Each hour is fetched and saved on its own, oldest first, so a run that hits the limit keeps the hours
 # it finished.
 batch=missing[:SRC_HOURS_PER_RUN];n_rows=0
 for a in batch:
  b=a+timedelta(hours=1);pre=a-timedelta(minutes=STATUS_FRESH_MINUTES)
  got=[x for x in build_source_hours(await source_rows_between(pre,b)) if a<=_parse_hour(x["hour"])<b]
  if not got:SRC_STATE["empty"].add(a);continue
  up=await C.post(base+"?on_conflict=hour,source",json=got,headers=_sb_headers({"Content-Type":"application/json","Prefer":"resolution=merge-duplicates,return=minimal"}))
  if up.status_code>=400:raise RuntimeError("HTTP "+str(up.status_code)+" "+up.text[:200])
  n_rows+=len(got);SRC_HIST_CACHE["at"]=0.0
 if len(missing)<=len(batch):SRC_STATE["done_hour"]=hour_key
 else:SRC_STATE["retry_at"]=_t.time()+20
 return n_rows
# Market depth by day and source, kept permanently in xmr_daily_depth: the middle (median) of the day's readings, and in how many hours of the day the
# source was in the price. A source that was never read that day has no row. Days before DEPTH_DAYS_FROM were filled in once from the saved readings.
DEPTH_DAY_TABLE="xmr_daily_depth";DEPTH_DAYS_FROM="2026-12-29"
DEPTH_DAY_STATE={"done_day":None,"retry_at":0.0,"empty":set()}
def build_depth_day(rows):
 # rows: (time, {source: [buy, sell]}) for one UTC day
 by={}
 for at,listed in rows:
  for name,pair in (listed or {}).items():
   try:b,a=float(pair[0]),float(pair[1])
   except Exception:continue
   if math.isfinite(b) and math.isfinite(a) and b>=0 and a>=0:by.setdefault(str(name)[:40],[]).append((at,b,a))
 return [{"source":name,"bid_xmr":round(statistics.median(b for _,b,_ in v),4),"ask_xmr":round(statistics.median(a for _,_,a in v),4),"total_xmr":round(statistics.median(b+a for _,b,a in v),4),"readings":len(v),"hours":hours_covered([(t,1) for t,_,_ in v])} for name,v in sorted(by.items())]
async def depth_day_maintenance(now_utc=None):
 # Saves closed days that have no row yet, oldest first, one per run. The readings are kept 14 days, so a missed day is still filled in later.
 # A saved day is never written again.
 import time as _t
 if not _sb_ready():return 0
 now_utc=now_utc or datetime.now(timezone.utc);today=now_utc.strftime("%Y-%m-%d")
 if DEPTH_DAY_STATE["done_day"]==today or _t.time()<DEPTH_DAY_STATE["retry_at"]:return 0
 DEPTH_DAY_STATE["retry_at"]=_t.time()+60
 day_start=now_utc.replace(hour=0,minute=0,second=0,microsecond=0)
 floor=max(datetime.fromisoformat(DEPTH_DAYS_FROM+"T00:00:00+00:00"),day_start-timedelta(days=SUPABASE_RETENTION_DAYS-1))
 base=s.supabase_url.rstrip("/")+"/rest/v1/"
 r=await C.get(base+DEPTH_DAY_TABLE,headers=_sb_headers(),params={"select":"day","day":"gte."+floor.strftime("%Y-%m-%d"),"limit":"1000"});r.raise_for_status()
 saved={str(x.get("day")) for x in r.json()}|DEPTH_DAY_STATE["empty"]
 missing=[];cur=floor
 while cur<day_start:
  if cur.strftime("%Y-%m-%d") not in saved:missing.append(cur)
  cur+=timedelta(days=1)
 if not missing:DEPTH_DAY_STATE["done_day"]=today;return 0
 a=missing[0];day=a.strftime("%Y-%m-%d");rows=[]
 for page in range(30):
  params=[("select","observed_at,depth:metadata->depth"),("source","eq.aggregate"),("metadata->depth","not.is.null"),("observed_at","gte."+_hour_iso(a)),("observed_at","lt."+_hour_iso(a+timedelta(days=1))),("order","observed_at.asc"),("limit","1000"),("offset",str(page*1000))]
  r=await C.get(base+"xmr_quote_snapshots",headers=_sb_headers(),params=params);r.raise_for_status();items=r.json()
  for x in items:
   try:rows.append((datetime.fromisoformat(str(x.get("observed_at")).replace("Z","+00:00")).astimezone(timezone.utc),x.get("depth") if isinstance(x.get("depth"),dict) else {}))
   except Exception:continue
  if len(items)<1000:break
 got=[dict(x,day=day,basis="all",updated_at=ts()) for x in build_depth_day(rows)]
 if got:
  up=await C.post(base+DEPTH_DAY_TABLE+"?on_conflict=day,source",json=got,headers=_sb_headers({"Content-Type":"application/json","Prefer":"resolution=ignore-duplicates,return=minimal"}))
  if up.status_code>=400:raise RuntimeError("HTTP "+str(up.status_code)+" "+up.text[:200])
 else:DEPTH_DAY_STATE["empty"].add(day)
 if len(missing)==1:DEPTH_DAY_STATE["done_day"]=today
 return len(got)
DEPTH_DAY_MIN_HOURS=12  # a source in the price for fewer hours of a day than this shows no amount for it
# The view over time is offered once this many days are saved that count offers in every currency (basis "all"). Earlier days counted fewer and stay out of it.
DEPTH_HIST_MIN_DAYS=30
DEPTH_HIST_FROM="2026-12-31"  # the first full day with Eigenwallet's makers asked directly; before that only those on its public list were counted
DEPTH_HIST={"at":0.0,"days":None}
def depth_days(rows):
 """[{day, basis, xmr: {source: total}}] oldest first, with every day in between, from the saved rows."""
 by={}
 for x in rows:
  d=by.setdefault(str(x["day"]),{"basis":x.get("basis"),"xmr":{}});v=positive_number(x.get("total_xmr"))
  if v and (x.get("hours") is None or int(x["hours"])>=DEPTH_DAY_MIN_HOURS):d["xmr"][x["source"]]=round(float(v),1)
 if not by:return []
 out=[];cur=datetime.fromisoformat(min(by)).date();end=datetime.fromisoformat(max(by)).date();basis=None
 while cur<=end:
  k=cur.isoformat();basis=by.get(k,{}).get("basis") or basis
  out.append({"day":k,"basis":basis,"xmr":by.get(k,{}).get("xmr",{})});cur+=timedelta(days=1)
 return out
async def depth_history():
 """The saved days, cached 10 minutes per server. None when they can't be read and none are held."""
 import time as _t
 if DEPTH_HIST["days"] is not None and _t.time()-DEPTH_HIST["at"]<600:return DEPTH_HIST["days"]
 if not _sb_ready():return DEPTH_HIST["days"]
 rows=[]
 try:
  for page in range(20):
   r=await C.get(s.supabase_url.rstrip("/")+"/rest/v1/"+DEPTH_DAY_TABLE,headers=_sb_headers(),params={"select":"day,source,total_xmr,hours,basis","basis":"eq.all","day":"gte."+DEPTH_HIST_FROM,"order":"day.asc,source.asc","limit":"1000","offset":str(page*1000)});r.raise_for_status();items=r.json();rows+=items
   if len(items)<1000:break
  DEPTH_HIST.update(at=_t.time(),days=depth_days(rows))
 except Exception as e:print("Depth history read failure:",exception_text(e)[:160])
 return DEPTH_HIST["days"]
async def source_history(now=None):
 # Saved hours for Status, for the days it shows (and one more). Cached 10 minutes.
 import time as _t
 if SRC_HIST_CACHE["rows"] is not None and _t.time()-SRC_HIST_CACHE["at"]<=600:return SRC_HIST_CACHE["rows"]
 rows=[]
 if _sb_ready():
  since=_hour_iso((now or datetime.now(timezone.utc)).replace(minute=0,second=0,microsecond=0)-timedelta(days=STATUS_DAYS+1))
  for page in range(20):
   r=await C.get(s.supabase_url.rstrip("/")+"/rest/v1/"+SRC_HOURLY_TABLE,headers=_sb_headers(),params={"select":"hour,source,readings","hour":"gte."+since,"order":"hour.asc,source.asc","limit":"1000","offset":str(page*1000)})
   r.raise_for_status();items=r.json();rows+=items
   if len(items)<1000:break
 SRC_HIST_CACHE.update(at=_t.time(),rows=rows)
 return rows
async def refresh_after_ingest():
 # Serverless hosts only poll when someone visits. The Pis push every few seconds to a minute, so
 # use those pushes to keep the aggregate snapshots (and the daily bar) going
 # with zero visitors. At most one refresh per staleness window.
 import time as _t
 if A is None:return
 began=_t.monotonic()
 try:
  if quotes_stale():
   async with REFRESH_LOCK:
    if quotes_stale():await asyncio.wait_for(A.refresh(),12)
 except Exception as e:print("Post-ingest refresh failed:",exception_text(e))
 # The sender gives up after 10 seconds. No new job starts once 7 have passed; the next push carries on.
 now=datetime.now(timezone.utc);day_start=now.replace(hour=0,minute=0,second=0,microsecond=0)
 for name,job,limit in (("hourly rollup",lambda:p2p_hourly_maintenance(now),6),("daily rebuild",lambda:p2p_daily_maintenance(day_start,day_start.strftime("%Y-%m-%d"),from_ingest=True),8),("source hourly rollup",lambda:source_hourly_maintenance(now),6),("daily depth",lambda:depth_day_maintenance(now),6),("currency rates",lambda:fx_maintenance(now),7)):
  if _t.monotonic()-began>7:break
  try:await asyncio.wait_for(job(),limit)
  except Exception as e:print("Post-ingest "+name+" skipped:",exception_text(e)[:160])
REFRESH_RETRY={"at":0.0}
async def refresh_if(needed,limit):
 # One refresh at a time. After a failed or slow one, nobody tries again for 10 seconds.
 import time as _t
 go=lambda:_t.monotonic()>=REFRESH_RETRY["at"] and needed()
 try:
  if go():
   async with REFRESH_LOCK:
    if go():await asyncio.wait_for(A.refresh(),limit)
 except Exception as e:REFRESH_RETRY["at"]=_t.monotonic()+10;print("Price refresh failure:",exception_text(e)[:160])
def quotes_stale():
 if A is None or A.last is None:return True
 try:age=(datetime.now(timezone.utc)-datetime.fromisoformat(A.last)).total_seconds()
 except Exception:return True
 # Recompute at most every QUOTES_MAX_AGE seconds. /quotes is CDN-cached for 10 s,
 # so this caps function work while keeping the headline within ~10-20 s of the Pi.
 return age>QUOTES_MAX_AGE
async def polling():
 while True:
  try:
   await refresh_locked();await prune_old_snapshots()
  except Exception as e:print("Polling error:",e)
  await asyncio.sleep(max(5,s.poll_interval_seconds))
@asynccontextmanager
async def lifespan(app):
 global C,C4,CV,A,task,HIST_TASK
 os.makedirs(os.path.dirname(os.path.abspath(s.database_path)),exist_ok=True)
 async with aiosqlite.connect(s.database_path) as db:await db.execute("CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY,pair TEXT,price REAL,timestamp TEXT,source TEXT)");await db.execute("CREATE INDEX IF NOT EXISTS idx_pair_time ON snapshots(pair,timestamp)");await db.execute("CREATE TABLE IF NOT EXISTS candles(timeframe TEXT,ts TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL,source TEXT,PRIMARY KEY(timeframe,ts))");await db.commit()
 C=httpx.AsyncClient(timeout=httpx.Timeout(s.http_timeout_seconds),follow_redirects=True,headers={"User-Agent":USER_AGENT});C4=httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0",retries=2),timeout=TARGET_TIMEOUT,limits=httpx.Limits(max_connections=10,max_keepalive_connections=5),follow_redirects=True,headers={"User-Agent":USER_AGENT});CV=httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0",retries=1),timeout=VENUE_TIMEOUT,limits=httpx.Limits(max_connections=10,max_keepalive_connections=5),follow_redirects=True,headers={"User-Agent":USER_AGENT});A=Aggregator()
 if BISQ_HIST_LOCAL.is_file():await seed_daily_history();HIST_TASK=None
 else:HIST_TASK=asyncio.create_task(seed_daily_history())
 # The price comes only from decentralized venues. No centralized-exchange adapter exists.
 if s.bisq_enabled:A.adapters.append(Bisq())
 if s.basicswap_enabled:A.adapters.append(BasicSwap())
 if s.eigenwallet_enabled:A.adapters.append(Eigenwallet())
 if s.thorchain_enabled:A.adapters.append(ThorChain())
 if s.morphit_enabled:A.adapters.append(Morphit())
 # Haveno comes only from a local RetoSwap client (bridge ingest).

 task=asyncio.create_task(polling());yield;task.cancel()
 try:await task
 except asyncio.CancelledError:pass
 await C.aclose();await C4.aclose();await CV.aclose()
app=FastAPI(title="XMR Price Aggregator",lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)

# ---- Visitor safety -------------------------------------------------------
# Every response gets browser hardening headers. HTML pages get a strict
# Content-Security-Policy: scripts only from this site (inline blocks are
# allowed by exact SHA-256 hash), no frames, no forms, no plugins, network
# requests only back to this site. Nothing third-party loads in a visitor's
# browser, so no CDN ever sees who visits.
SECURITY_HEADERS={
 "Strict-Transport-Security":"max-age=63072000; includeSubDomains",
 "X-Content-Type-Options":"nosniff",
 "X-Frame-Options":"DENY",
 "Referrer-Policy":"no-referrer",
 "Permissions-Policy":"camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(), bluetooth=(), browsing-topics=()",
 "Cross-Origin-Opener-Policy":"same-origin",
 "Cross-Origin-Resource-Policy":"same-origin",
 "X-Permitted-Cross-Domain-Policies":"none",
 "Content-Security-Policy":"default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
}
INLINE_SCRIPT_RE=re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",re.S|re.I)
def page_csp(html):
 hashes=" ".join("'sha256-"+base64.b64encode(hashlib.sha256(m.encode()).digest()).decode()+"'" for m in INLINE_SCRIPT_RE.findall(html))
 return ("default-src 'none'; script-src 'self' "+hashes+"; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
  "connect-src 'self'; manifest-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; "
  "object-src 'none'").replace("script-src 'self' ;","script-src 'self';")
# Pages and files that only change with a deploy. Browsers ask again each time (or after max-age), the CDN answers from its copy, and Vercel drops
# those copies on every deploy, so a crowd or a flood on the main page never reaches the server and a new version still shows at once.
CDN_DAY=", s-maxage=86400, stale-while-revalidate=86400"
PAGE_CACHE="public, max-age=0, must-revalidate"+CDN_DAY
PAGES_BUILT={}
def built_page(name,make):
 """A finished page and its headers, built once per server."""
 if name not in PAGES_BUILT:
  html=make();PAGES_BUILT[name]=(html,page_csp(html))
 return PAGES_BUILT[name]
def safe_html(html,cache="no-cache"):
 return HTMLResponse(html,headers={"Content-Security-Policy":page_csp(html),"Cache-Control":cache})
PREVIEW_DEPLOY=os.environ.get("VERCEL_ENV","")=="preview"  # previews stay viewable at their own address
@app.middleware("http")
async def old_host_redirect(request,call_next):
 # The deployment's *.vercel.app address stays attached so the pushers can post to /api/ingest. Anyone opening it in a browser is sent to the public
 # domain.
 host=(request.headers.get("host") or "").split(":")[0].lower()
 if host.endswith(".vercel.app") and not PREVIEW_DEPLOY and request.method in ("GET","HEAD") and (not request.url.path.startswith("/api/") or request.url.path in OPEN_API_PATHS):
  q=("?"+request.url.query) if request.url.query else ""
  return RedirectResponse("https://www.chartxmr.com"+request.url.path+q,status_code=308)
 return await call_next(request)
# One address per page. Anything extra after "?" would skip the CDN's saved copy and make the server build and send the page again. Such a request is
# sent to the plain address, which the CDN already holds.
OPENAPI_PATH="/api/v1/openapi.json"
OPEN_API_PATHS=("/api/v1/price","/api/v1/status",OPENAPI_PATH)  # readable from any site
CHART_UNITS=("usd","btc")+tuple(c.lower() for c in FX_CODES)
CANDLES_QUERIES={"limit=10000"}|{pre+"unit="+u for pre in ("","limit=10000&") for u in CHART_UNITS}
EMBED_OPTIONS={"unit":CHART_UNITS,"tf":("1d","1w","1m","3m","1y"),"style":("bars","candles")}
STATIC_SUFFIXES=(".png",".jpg",".bin",".ico",".css",".js",".woff2",".svg",".webmanifest")
def clean_query(path,query):
 """The query this path should have. The same string comes back when nothing needs to change."""
 if not query or path==PRICE_FEED_PATH:return query  # the price answer is tiny and comes from memory
 if path=="/candles":
  if query in CANDLES_QUERIES:return query
  unit=next((v.lower() for k,v in parse_qsl(query) if k=="unit" and v.lower() in CHART_UNITS[1:]),None)
  return "limit=10000"+("&unit="+unit if unit else "")
 if path=="/embed":
  given=parse_qsl(query,keep_blank_values=True);keep=[]
  for k,v in given:
   if k in EMBED_OPTIONS and v.lower() in EMBED_OPTIONS[k] and k not in dict(keep):keep.append((k,v))
   # Every accept_terms given must be yes, as on the page itself.
   elif k=="accept_terms" and k not in dict(keep):keep.append((k,"yes" if all(b=="yes" for a,b in given if a==k) else "no"))
  return query if keep==given else urlencode(keep)
 if path.endswith(STATIC_SUFFIXES) and re.fullmatch(r"v=\d{1,2}",query):return query
 return ""
@app.middleware("http")
async def one_address_per_page(request,call_next):
 path,q=request.url.path,request.url.query
 if q and request.method in ("GET","HEAD") and path in PLAIN_PATHS:  # only this site's own pages, so it can never redirect elsewhere
  c=clean_query(path,q)
  if c!=q:return RedirectResponse(path+("?"+c if c else ""),status_code=308,headers={"Cache-Control":"public, max-age=300, s-maxage=86400"})
 return await call_next(request)
@app.middleware("http")
async def security_headers(request,call_next):
 resp=await call_next(request)
 host=(request.headers.get("host") or "").split(":")[0].lower()
 is_onion=host.endswith(".onion")
 for k,v in SECURITY_HEADERS.items():
  if is_onion and k=="Strict-Transport-Security":continue
  # The embeddable chart may be framed by other sites, and the price feed read by them. Nothing else may.
  if request.url.path=="/embed" and k=="X-Frame-Options":continue
  if request.url.path in ("/embed","/logo-mark.png",*OPEN_API_PATHS) and k=="Cross-Origin-Resource-Policy":resp.headers[k]="cross-origin";continue
  if k not in resp.headers:resp.headers[k]=v
 path=request.url.path
 if ONION_URL and not is_onion and request.method in ("GET","HEAD") and 200<=resp.status_code<300 and "text/html" in (resp.headers.get("content-type") or "").lower():
  q=("?"+request.url.query) if request.url.query else ""
  resp.headers["Onion-Location"]=ONION_URL+path+q
 # Public market data is the same for every visitor, so Vercel's CDN serves it from
 # cache: a flood of requests (bots, AI agents, many visitors) mostly hits the
 # edge cache instead of running the app. Ingest/health stay uncached.
 if path=="/api/thorchain/xmr-pool" and resp.status_code==200:resp.headers["Cache-Control"]="public, max-age=0, s-maxage=60, stale-while-revalidate=120"
 elif path==PRICE_FEED_PATH:resp.headers["Access-Control-Allow-Origin"]="*"
 elif path in OPEN_API_PATHS:
  resp.headers["Access-Control-Allow-Origin"]="*"
  if request.method!="OPTIONS":resp.headers["Cache-Control"]=PAGE_CACHE if path==OPENAPI_PATH else "public, max-age=0, s-maxage=15, stale-while-revalidate=15" if resp.status_code==200 else "no-store"
 elif path.startswith("/api/"):resp.headers["Cache-Control"]="no-store"
 elif resp.status_code==404 and request.method in ("GET","HEAD"):resp.headers["Cache-Control"]="public, max-age=60, s-maxage=3600"
 elif path=="/health":resp.headers["Cache-Control"]="public, max-age=0, s-maxage=15"
 elif path=="/quotes" and resp.status_code==200:resp.headers["Cache-Control"]="public, max-age=0, s-maxage=10, stale-while-revalidate=5"
 elif path=="/candles" and resp.headers.get("Cache-Control")!="no-store":resp.headers["Cache-Control"]="public, max-age=0, s-maxage=120, stale-while-revalidate=600"
 if request.method=="HEAD":resp.headers["Vercel-CDN-Cache-Control"]="no-store"  # an answer without a page is never kept as the page
 return resp

# Chart library, served from this site instead of a public CDN. Fetched once per
# server instance from two independent npm mirrors and served only if both
# copies are byte-identical (a single tampered CDN cannot slip code in). The
# SHA-256 is pinned once known; a mismatch then refuses to serve.
LWC_VERSION="5.0.8";LWC_PATH="/vendor/lightweight-charts-"+LWC_VERSION+".js"
LWC_LOCAL=Path(__file__).with_name("static")/("lightweight-charts-"+LWC_VERSION+".js")
LWC_SOURCES=("https://unpkg.com/lightweight-charts@"+LWC_VERSION+"/dist/lightweight-charts.standalone.production.js",
 "https://cdn.jsdelivr.net/npm/lightweight-charts@"+LWC_VERSION+"/dist/lightweight-charts.standalone.production.js")
# SHA-256 of lightweight-charts 5.0.8 standalone build, bundled in static/ and identical on both mirrors. Env var LWC_SHA256 can override.
LWC_PINNED_SHA256=(os.environ.get("LWC_SHA256","").strip().lower() or "bcdca2a528db7c9b386918c99c544bde3eda3f0204ec2d23a64411d4cb4686c9")
LWC_CACHE={"body":None,"sha256":None};LWC_LOCK=asyncio.Lock()
async def chart_library():
 if LWC_CACHE["body"] is not None:return LWC_CACHE["body"]
 async with LWC_LOCK:
  if LWC_CACHE["body"] is not None:return LWC_CACHE["body"]
  if LWC_LOCAL.is_file():
   body=LWC_LOCAL.read_bytes();digest=hashlib.sha256(body).hexdigest()
   if LWC_PINNED_SHA256 and digest!=LWC_PINNED_SHA256:
    print("Bundled chart library hash mismatch",digest);raise HTTPException(status_code=502,detail="Chart library integrity check failed")
   LWC_CACHE["body"]=body;LWC_CACHE["sha256"]=digest
   return body
  async with httpx.AsyncClient(timeout=httpx.Timeout(10.0),follow_redirects=True,headers={"User-Agent":USER_AGENT}) as client:
   results=await asyncio.gather(*(client.get(u) for u in LWC_SOURCES),return_exceptions=True)
  bodies=[r.content for r in results if isinstance(r,httpx.Response) and r.status_code==200 and len(r.content)>50000]
  if not bodies:raise HTTPException(status_code=502,detail="Chart library unavailable")
  if len(bodies)>1 and bodies[0]!=bodies[1]:
   print("Chart library mirrors disagree; refusing to serve");raise HTTPException(status_code=502,detail="Chart library integrity check failed")
  digest=hashlib.sha256(bodies[0]).hexdigest()
  if LWC_PINNED_SHA256 and digest!=LWC_PINNED_SHA256:
   print("Chart library hash mismatch",digest);raise HTTPException(status_code=502,detail="Chart library integrity check failed")
  LWC_CACHE["body"]=bodies[0];LWC_CACHE["sha256"]=digest
  return bodies[0]
@app.get(LWC_PATH,include_in_schema=False)
async def vendor_chart_library():
 body=await chart_library()
 return Response(content=body,media_type="application/javascript; charset=utf-8",headers={"Cache-Control":"public, max-age=31536000, s-maxage=31536000, immutable"})
# Public price feed: the averaged price only, never a source's own price or offers. What it may be
# used for is in pages/developers.html and pages/api-terms.html.
PRICE_FEED_PATH="/api/v1/price"
API_STATUS_PATH="/api/v1/status"
# The version of the price method, given in the API status. tests/test_api_status.py fails when a price rule changes and this doesn't.
METHOD_VERSION="2026-12-30"
PRICE_FEED_NOTICE="Indicative reference only: an average of open offers on decentralized markets. Not a price anyone has agreed to trade at. A few offers can move it. May be wrong, delayed or unavailable. You are responsible for how you use it. Provided as is, without warranty. You agreed to the API Terms by requesting it with accept_terms=yes."
def page_date(name):
 """The "Effective" date printed on a page in pages/, or None."""
 m=re.search(r"Effective ([A-Z][a-z]+ \d{1,2}, \d{4})",(Path(__file__).with_name("pages")/name).read_text())
 return m.group(1) if m else None
def api_terms_updated():
 d=page_date("api-terms.html")
 return datetime.strptime(d,"%B %d, %Y").strftime("%Y-%m-%d") if d else None
API_TERMS_UPDATED=api_terms_updated()
PRICE_FEED_FOOTER={"notice":PRICE_FEED_NOTICE,"credit":"Price by ChartXMR, https://www.chartxmr.com","logo":"https://www.chartxmr.com/logo-mark.png","terms":"https://www.chartxmr.com/api-terms","terms_updated":API_TERMS_UPDATED}
def price_feed_body(a,now=None):
 now=now or datetime.now(timezone.utc);p=a.payload();b=p["benchmark"]
 try:at=datetime.fromisoformat(str(p.get("price_read_at")).replace("Z","+00:00"))
 except Exception:at=None
 # At least two sources that agree behind every price here. The site itself still shows a single source that passes its check. Two alone must be within
 # the 5% check of each other, also when no agreed price is on record.
 def backed(key):
  v=[x for x in (positive_number(c.get(key)) for c in b.get("venue_contributors") or []) if x]
  return len(v)>=3 or (len(v)==2 and min(v)/max(v)>=1-OUTLIER_MAX_DEVIATION-1e-9)
 usd=positive_number(b.get("price")) if backed("price") else None
 btc=positive_number(b.get("price_btc")) if backed("price_btc") else None
 ok=bool(at and -30<=(now-at).total_seconds()<=BRIDGE_FRESHNESS_SECONDS and (usd or btc))
 # Sources of the dollar price; of the bitcoin price when there is no dollar price.
 key="price" if usd else "price_btc"
 return {"asset":"XMR","usd":round(usd,2) if ok and usd else None,"btc":round(btc,8) if ok and btc else None,
  "sources":sorted(src_name(c.get("provider")) for c in b.get("venue_contributors") or [] if positive_number(c.get(key))) if ok else [],
  "converted":converted_prices(usd,b.get("fx")) if ok else None,
  "updated_at":at.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00","Z") if ok else None,
  **PRICE_FEED_FOOTER}
def converted_prices(usd,fx):
 """The dollar price in the bank's other currencies, or None without a dollar price or a rate from the last FX_MAX_AGE_DAYS days."""
 rates=(fx or {}).get("rates")
 return {"prices":{c:fx_round(c,usd*rates[c]) for c in FX_CODES if c in rates},"rates_date":fx["day"],"rates_source":FX_SOURCE} if usd and rates else None
PRICE_FEED_WAIT_SECONDS=8.0  # callers commonly give up after 10
PRICE_FEED_HELD_WAIT_SECONDS=4.0  # with a current price already in hand
def price_feed_cache(body,now=None,late=False):
 # Near the 10-minute limit the answer is not cached, so a cached price is never older than that.
 if body["updated_at"]:
  age=((now or datetime.now(timezone.utc))-datetime.fromisoformat(body["updated_at"].replace("Z","+00:00"))).total_seconds()
  if age>BRIDGE_FRESHNESS_SECONDS-80:return "no-store"
 # An answer without a price, or with one this server could not renew, is kept only briefly: the next one may be better.
 if late or not body["updated_at"]:return "public, max-age=0, s-maxage=10"
 return "public, max-age=10, s-maxage=30, stale-while-revalidate=30"
def price_feed_unavailable():
 # The price could not be worked out, which is not the same as "no price". The empty fields are there so simple callers read null.
 return JSONResponse({"error":"unavailable","asset":"XMR","usd":None,"btc":None,"sources":[],"converted":None,"updated_at":None,**PRICE_FEED_FOOTER},status_code=503,headers={"Cache-Control":"no-store","Retry-After":"30"})
async def price_feed_now():
 """The price API's answer right now, after a refresh if one is due. None when it could not be worked out."""
 try:now_held=price_feed_body(A);held=bool(now_held["updated_at"]) and price_feed_cache(now_held)!="no-store"
 except Exception:held=False
 wait=PRICE_FEED_HELD_WAIT_SECONDS if held else PRICE_FEED_WAIT_SECONDS
 try:await asyncio.wait_for(refresh_if(quotes_stale,wait),wait+.5)
 except asyncio.TimeoutError:pass
 try:body=price_feed_body(A)
 except Exception as e:print("Price feed failure:",exception_text(e)[:160]);return None
 # The refresh failed or was too slow; the last price is still used while its readings are current.
 return None if quotes_stale() and not body["updated_at"] else body
# Times the price API had no dollar price. It gives one while two or more sources agree and the newest reading is under 10 minutes old, so with nothing
# agreed since time t it has none from t + 10 minutes until the next agreed price. That next price saves the stretch, so nothing runs while all is well.
API_OUTAGE_TABLE="xmr_api_outages";API_OUTAGE_DAYS=90
API_OUTAGES={"at":0.0,"rows":None}
def _iso_z(dt):return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00","Z")
async def note_price_back(last_seen,now_iso):
 """Called just before an agreed dollar price is saved. last_seen: when this server last had one (epoch), or None."""
 now=datetime.fromisoformat(now_iso)
 if not _sb_ready() or (last_seen and now.timestamp()-last_seen<=BRIDGE_FRESHNESS_SECONDS):return
 row=(await supabase_last_agreed()).get("usd")  # another server may have had one since
 if not row:return
 start=datetime.fromisoformat(row[1].replace("Z","+00:00"))+timedelta(seconds=BRIDGE_FRESHNESS_SECONDS)
 if (now-start).total_seconds()<60:return
 r=await C.post(s.supabase_url.rstrip("/")+"/rest/v1/"+API_OUTAGE_TABLE+"?on_conflict=started_at",json={"started_at":_iso_z(start),"ended_at":_iso_z(now)},headers=_sb_headers({"Content-Type":"application/json","Prefer":"resolution=ignore-duplicates,return=minimal"}))
 if r.status_code>=400:raise RuntimeError("HTTP "+str(r.status_code)+" "+r.text[:160])
 API_OUTAGES["at"]=0.0
async def api_outages():
 """[{from, to, minutes}] newest first, or None when they can't be read. Cached 5 minutes."""
 import time as _t
 if API_OUTAGES["rows"] is not None and _t.time()-API_OUTAGES["at"]<=300:return API_OUTAGES["rows"]
 if not _sb_ready():return None
 since=_iso_z(datetime.now(timezone.utc)-timedelta(days=API_OUTAGE_DAYS))
 try:
  r=await C.get(s.supabase_url.rstrip("/")+"/rest/v1/"+API_OUTAGE_TABLE,headers=_sb_headers(),params={"select":"started_at,ended_at","ended_at":"gte."+since,"order":"started_at.desc","limit":"200"});r.raise_for_status()
  rows=[]
  for x in r.json():
   a,b=(datetime.fromisoformat(str(x[k]).replace("Z","+00:00")) for k in ("started_at","ended_at"))
   rows.append({"from":_iso_z(a),"to":_iso_z(b),"minutes":max(1,round((b-a).total_seconds()/60))})
 except Exception as e:print("API outage read failure:",exception_text(e)[:160]);return API_OUTAGES["rows"]
 API_OUTAGES.update(at=_t.time(),rows=rows)
 return rows
API_OUTAGES_FROM="2026-12-24"  # first full day with a record of when two or more sources agreed
def api_status_body(feed,outages,total,now=None):
 now=now or datetime.now(timezone.utc);f=feed or {}
 at=datetime.fromisoformat(f["updated_at"].replace("Z","+00:00")) if f.get("updated_at") else None
 return {"status":"ok" if f.get("usd") else "no_price","price_available":{"usd":bool(f.get("usd")),"btc":bool(f.get("btc"))},
  "sources":{"in_price":len(f.get("sources") or []),"total":total},
  "updated_at":f.get("updated_at"),"age_seconds":max(0,round((now-at).total_seconds())) if at else None,"max_age_seconds":BRIDGE_FRESHNESS_SECONDS,
  "method_version":METHOD_VERSION,"outages_from":API_OUTAGES_FROM,"outages":outages,
  "documentation":"https://www.chartxmr.com/developers"}
def sources_total():
 # The four sources, plus THORChain and Morphit while they report.
 return 4+sum(any(x.get("provider")==n for x in A.quotes) for n in ("THORChain","Morphit"))
@app.api_route(API_STATUS_PATH,methods=["GET","HEAD"])
async def api_status():
 # Whether the price API has a price and how fresh it is, for whoever builds on it. No price in it, so nothing to agree to first.
 feed,outages=await asyncio.gather(price_feed_now(),api_outages())
 return JSONResponse(api_status_body(feed,outages,sources_total()))
@app.get(OPENAPI_PATH)
async def openapi_file():return Response((PAGES_DIR/"openapi.json").read_text(),media_type="application/json")
@app.options(OPENAPI_PATH)
@app.options(API_STATUS_PATH)
@app.options(PRICE_FEED_PATH)
async def price_feed_preflight():
 # Browsers ask first when a site adds a header such as Content-Type to its request.
 return Response(status_code=204,headers={"Access-Control-Allow-Methods":"GET, HEAD, OPTIONS","Access-Control-Allow-Headers":"*","Access-Control-Max-Age":"86400","Cache-Control":"public, max-age=86400"})
@app.api_route(PRICE_FEED_PATH,methods=["GET","HEAD"])
async def price_feed(request:Request):
 # Whoever builds with the feed has to say yes to the API Terms first; there is no price without it.
 if set(request.query_params.getlist("accept_terms"))!={"yes"}:
  return JSONResponse({"error":"terms_not_accepted","message":"Read the API Terms at https://www.chartxmr.com/api-terms. If you agree to all of them, add accept_terms=yes to the address. If you do not agree, do not use this API.","terms":"https://www.chartxmr.com/api-terms","terms_updated":API_TERMS_UPDATED},status_code=403,headers={"Cache-Control":"public, max-age=300, s-maxage=3600"})
 body=await price_feed_now()
 if body is None:return price_feed_unavailable()
 return JSONResponse(body,headers={"Cache-Control":price_feed_cache(body,late=quotes_stale())})
@app.api_route("/embed",methods=["GET","HEAD"],response_class=HTMLResponse)
async def embed_page():
 # No frame-ancestors rule at all: "*" would still refuse apps that load pages from their own scheme.
 html,csp=built_page("embed.html",lambda:(PAGES_DIR/"embed.html").read_text())
 return HTMLResponse(html,headers={"Content-Security-Policy":csp.replace("frame-ancestors 'none'; ",""),"Cache-Control":"public, max-age=300"+CDN_DAY})
@app.get("/api-terms",response_class=HTMLResponse)
async def api_terms():return _page("api-terms.html")
@app.get("/developers",response_class=HTMLResponse)
async def developers_page():return _page("developers.html")
@app.get("/quotes")
async def quotes():
 # Serverless hosts (Vercel) can freeze the background poll between requests, so
 # refresh on demand when the last poll is stale. The lock makes concurrent
 # requests share one refresh instead of each hitting every venue.
 await refresh_if(quotes_stale,12)
 if A.last is None:raise HTTPException(status_code=503,detail="Price data is loading",headers={"Cache-Control":"no-store"})
 if not any(c["provider"]=="Haveno" for c in A.contributors):await source_outages()  # for paused_sources(); saved for a minute
 out=A.payload()
 out["notice"]=DATA_NOTICE
 # Lets the price dropdown say "No reading" (BasicSwap answered with no usable book) instead of "Disconnected".
 try:out["basicswap_note"]=await basicswap_note_latest()
 except Exception:out["basicswap_note"]=None
 return out

# The pusher says when BasicSwap answered but its book had no usable price (empty, one-sided, crossed or too wide), so Status can tell that apart from
# "can't reach it". A note carries no price, is stored under its own source name ("BasicSwap note", never read as a reading by the price, chart, Depth
# or Status bars) and only changes the words of BasicSwap's Status row.
HAVENO_NETWORK={"at":0.0,"halted":False}
HAVENO_NETWORK_FRESH_SECONDS=600
def paused_sources():
 # Sources whose own network announced a trading halt (fresh note only; a real reading always wins on the page). The note reaches one server, so the
 # saved outage tells the others.
 import time
 if time.time()-float(HAVENO_NETWORK["at"] or 0)<=HAVENO_NETWORK_FRESH_SECONDS:return ["Haveno"] if HAVENO_NETWORK["halted"] else []
 since=datetime.now(timezone.utc)-timedelta(seconds=HAVENO_NETWORK_FRESH_SECONDS)
 return sorted({x["source"] for x in OUTAGES["rows"] or [] if x.get("reason")=="halted" and (_parse_minute(x.get("last_seen_at")) or since)>since})
BASICSWAP_NOTE_SOURCE="BasicSwap note";BASICSWAP_NOTE_KINDS=("empty","one_sided","crossed","wide")
BASICSWAP_NOTE={"at":None,"kind":None};BASICSWAP_NOTE_CACHE={"at":0.0,"data":None}
async def basicswap_no_offers_note(payload):
 kind=str(payload.get("kind") or "empty")
 if kind not in BASICSWAP_NOTE_KINDS:kind="empty"
 at=ts();BASICSWAP_NOTE.update(at=at,kind=kind);BASICSWAP_NOTE_CACHE.update(at=0.0,data=None)
 if _sb_ready():
  row={"source":BASICSWAP_NOTE_SOURCE,"pair":"XMR/BTC","matched_offers":int(positive_number(payload.get("matched_offers")) or 0),"parsed_price_count":int(positive_number(payload.get("parsed_price_count")) or 0),"metadata":{"ingest_method":"raspberry_pi_pusher","note":"no_offers","kind":kind},"observed_at":at}
  try:r=await C.post(s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots",json=row,headers=_sb_headers({"Content-Type":"application/json","Prefer":"return=minimal"}));r.raise_for_status()
  except Exception as e:print("BasicSwap note save failure:",exception_text(e)[:160])
 return {"status":"noted","provider":"BasicSwap","note":"no_offers","kind":kind}
BASICSWAP_NOTE_MIN={"at":0.0,"data":None}
async def basicswap_note_minutes():
 # Minutes in the last 30 days with a BasicSwap no-offers note (Pi reached BasicSwap, no usable price). Cached 60 s.
 import time as _t
 if BASICSWAP_NOTE_MIN["data"] is not None and _t.time()-BASICSWAP_NOTE_MIN["at"]<=60:return BASICSWAP_NOTE_MIN["data"]
 out=set()
 if _sb_ready():
  since=(datetime.now(timezone.utc)-timedelta(days=30)).isoformat();url=s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots"
  for page in range(10):
   r=await C.get(url,headers=_sb_headers(),params=[("select","observed_at"),("source","eq."+BASICSWAP_NOTE_SOURCE),("observed_at","gte."+since),("order","observed_at.asc"),("limit","1000"),("offset",str(page*1000))])
   r.raise_for_status();items=r.json()
   for it in items:
    m=_parse_minute(it.get("observed_at"))
    if m:out.add(m)
   if len(items)<1000:break
 BASICSWAP_NOTE_MIN.update(at=_t.time(),data=out)
 return out
async def basicswap_note_latest():
 # Newest no-offers note from the last STATUS_FRESH_MINUTES, or None. Cached 15 s.
 import time as _t
 def fresh(n):
  a=cache_age_seconds((n or {}).get("at"))
  return n if a is not None and -30<=a<=BRIDGE_FRESHNESS_SECONDS else None
 if fresh(BASICSWAP_NOTE):return dict(BASICSWAP_NOTE)
 if _t.time()-BASICSWAP_NOTE_CACHE["at"]<=15:return fresh(BASICSWAP_NOTE_CACHE["data"])
 data=None
 if _sb_ready():
  since=(datetime.now(timezone.utc)-timedelta(seconds=BRIDGE_FRESHNESS_SECONDS)).isoformat()
  r=await C.get(s.supabase_url.rstrip("/")+"/rest/v1/xmr_quote_snapshots",headers=_sb_headers(),params={"select":"observed_at,kind:metadata->>kind","source":"eq."+BASICSWAP_NOTE_SOURCE,"metadata->>ingest_method":"eq.raspberry_pi_pusher","observed_at":"gte."+since,"order":"observed_at.desc","limit":"1"})
  r.raise_for_status();rows=r.json()
  if rows:data={"at":rows[0].get("observed_at"),"kind":rows[0].get("kind") if rows[0].get("kind") in BASICSWAP_NOTE_KINDS else "empty"}
 BASICSWAP_NOTE_CACHE.update(at=_t.time(),data=data)
 return fresh(data)
def finite(text):
 # A number a sender wrote as NaN, Infinity or 1e999 is no number. It would also stop /quotes from being written, so it counts as empty.
 v=float(text);return v if math.isfinite(v) else None
async def ingest_json(request):return json.loads(await request.body(),parse_float=finite,parse_constant=lambda name:None)
@app.post("/api/ingest/basicswap")
@app.post("/api/basicswap/ingest")
async def basicswap_ingest(request:Request,x_api_key:str=Header(default="",alias="X-API-Key")):
 if not ingest_authorized(request,x_api_key):raise HTTPException(status_code=401,detail="Unauthorized")
 try:payload=await ingest_json(request)
 except Exception:raise HTTPException(status_code=400,detail="Invalid JSON")
 items=payload if isinstance(payload,list) else payload.get("snapshots") if isinstance(payload,dict) and isinstance(payload.get("snapshots"),list) else [payload] if isinstance(payload,dict) else []
 items=items[:10]  # defensive cap (a real push has 1-2 items)
 if isinstance(payload,dict) and payload.get("note")=="no_offers":return await basicswap_no_offers_note(payload)
 if not items:raise HTTPException(status_code=400,detail="Expected one snapshot or a snapshots array")
 btcusd=None;accepted=[]
 for item in items:
  if not isinstance(item,dict):raise HTTPException(status_code=400,detail="Each snapshot must be an object")
  pair=str(item.get("pair") or "XMR/BTC").upper().replace("-","/")
  books=clean_dollar_books(item.get("dollar_books"))
  if pair in ("XMR/USD","XMRUSD"):
   usd=positive_number(item.get("usd_price"),item.get("price"),item.get("last"))
   if usd is None:raise HTTPException(status_code=400,detail="XMR/USD snapshot requires a positive price")
   if btcusd is None:
    try:btcusd=await btc_usd_reference()
    except Exception:btcusd=None
   # From stablecoin books alone: no BTC price (BTC prices are never converted).
   btc_per_xmr=None if books else (usd/btcusd if btcusd else None)
  else:
   btc_per_xmr=positive_number(item.get("btc_per_xmr"),item.get("btc_per_xmr_price"),item.get("rate"),item.get("price"))
   if btc_per_xmr is None or btc_per_xmr>=100:raise HTTPException(status_code=400,detail="btc_per_xmr must be a positive BTC/XMR price below 100")
   if btcusd is None:
    try:btcusd=await btc_usd_reference()
    except Exception:btcusd=None
   usd=(btc_per_xmr*btcusd) if btcusd else None
   # Next to an XMR/BTC reading, a stablecoin book counts only with >=3 offers per side, so a 2-offer book can't swing the price; with no XMR/BTC reading
   # (branch above) books with 2 per side still count.
   books={n:b for n,b in books.items() if (b.get("bid_count") or 0)>=DOLLAR_BOOK_MIN_WITH_BTC and (b.get("ask_count") or 0)>=DOLLAR_BOOK_MIN_WITH_BTC}
   if books:usd=basicswap_dollar_price(([usd] if usd else [])+[b["mid"] for b in books.values()])
  if usd is not None and (not math.isfinite(usd) or usd<=0 or usd>=1000000000):raise HTTPException(status_code=400,detail="Snapshot price is outside the accepted range")
  offers=int(positive_number(item.get("matched_offers")) or 0);parsed=int(positive_number(item.get("parsed_price_count")) or 0)
  # Single offers are never kept, even if an older pusher still sends a sample.
  received=ts()
  if usd:await store(usd,received,"BasicSwap")
  record={"price":usd,"btc_per_xmr":btc_per_xmr,"bid_btc_per_xmr":positive_number(item.get("bid_btc_per_xmr")),"ask_btc_per_xmr":positive_number(item.get("ask_btc_per_xmr")),"price_basis":("sell_only" if item.get("price_basis")=="sell_only" else None),"matched_offers":offers,"parsed_price_count":parsed,"received_at":received,"btc_usd":btcusd,"liquidity":clean_liquidity(item.get("liquidity")),"dollar_books":books}
  # A failed Supabase save doesn't throw the reading away; this instance still uses it, and the next push is saved as usual.
  try:await supabase_store_basic_swap(record);record["persisted"]=True
  except Exception as e:print("BasicSwap Supabase save failure (reading kept in memory):",exception_text(e)[:200]);record["persisted"]=False
  accepted.append(record)
 last=accepted[-1]
 b_extra={"matched_offers":last["matched_offers"],"parsed_price_count":last["parsed_price_count"],"btc_per_xmr":last["btc_per_xmr"],"native_pair":"XMR/BTC","btc_usd_conversion":btcusd,"source":"Pi bridge","persisted_by_ingest":True,"received_at":last["received_at"],"liquidity":last["liquidity"]}
 for k in ("bid_btc_per_xmr","ask_btc_per_xmr"):
  if last.get(k):b_extra[k]=last[k]
 b_extra.update(sell_only_extra(last))
 if last.get("dollar_books"):b_extra["dollar_books"]=last["dollar_books"]
 q=_bridge_quote("BasicSwap",last["price"],last["btc_per_xmr"],b_extra)
 if A is not None and q:A.pi_basicswap={"received_at":last["received_at"],"quote":q}
 await refresh_after_ingest()
 return {"status":"accepted","provider":"BasicSwap","pair":"XMR/USD" if last["price"] else "XMR/BTC","stored":len(accepted),"persisted":all(r.get("persisted") for r in accepted),"price":last["price"],"btc_per_xmr":last["btc_per_xmr"],"btc_usd":btcusd,"matched_offers":last["matched_offers"]}
@app.post("/api/ingest/eigenwallet")
@app.post("/api/eigenwallet/ingest")
async def eigenwallet_ingest(request:Request,x_api_key:str=Header(default="",alias="X-API-Key")):
 # Mirror of the BasicSwap bridge: the Pi's Eigenwallet poll posts the average
 # of the two lowest non-dust mainnet maker asks here (BTC/XMR).
 if not ingest_authorized(request,x_api_key):raise HTTPException(status_code=401,detail="Unauthorized")
 try:payload=await ingest_json(request)
 except Exception:raise HTTPException(status_code=400,detail="Invalid JSON")
 items=payload if isinstance(payload,list) else payload.get("snapshots") if isinstance(payload,dict) and isinstance(payload.get("snapshots"),list) else [payload] if isinstance(payload,dict) else []
 items=items[:10]  # defensive cap (a real push has 1-2 items)
 if not items:raise HTTPException(status_code=400,detail="Expected one snapshot or a snapshots array")
 btcusd=None;accepted=[];failed=None
 for item in items:
  if not isinstance(item,dict):raise HTTPException(status_code=400,detail="Each snapshot must be an object")
  pair=str(item.get("pair") or "XMR/BTC").upper().replace("-","/")
  if pair in ("XMR/USD","XMRUSD"):
   usd=positive_number(item.get("usd_price"),item.get("price"),item.get("last"))
   if usd is None:raise HTTPException(status_code=400,detail="XMR/USD snapshot requires a positive price")
   if btcusd is None:
    try:btcusd=await btc_usd_reference()
    except Exception:btcusd=None
   btc_per_xmr=usd/btcusd if btcusd else None
  else:
   btc_per_xmr=positive_number(item.get("btc_per_xmr"),item.get("btc_per_xmr_price"),item.get("rate"),item.get("price"))
   if btc_per_xmr is None or btc_per_xmr>=100:raise HTTPException(status_code=400,detail="btc_per_xmr must be a positive BTC/XMR price below 100")
   if btcusd is None:
    try:btcusd=await btc_usd_reference()
    except Exception:btcusd=None
   usd=(btc_per_xmr*btcusd) if btcusd else None
  if usd is not None and (not math.isfinite(usd) or usd<=0 or usd>=1000000000):raise HTTPException(status_code=400,detail="Snapshot price is outside the accepted range")
  makers=int(positive_number(item.get("maker_count"),item.get("matched_offers")) or 0);parsed=int(positive_number(item.get("parsed_price_count")) or 0)
  # Single makers are never kept, even if an older pusher still sends a sample.
  received=ts()
  if usd:await store(usd,received,"Eigenwallet")
  record={"price":usd,"btc_per_xmr":btc_per_xmr,"maker_count":makers,"parsed_price_count":parsed,"received_at":received,"btc_usd":btcusd,"liquidity":clean_liquidity(item.get("liquidity"))}
  # As in ingest_bridge_snapshots: the reading is used here even when the save fails.
  try:await supabase_store_eigenwallet(record)
  except Exception as e:failed=exception_text(e)[:200]
  accepted.append(record)
 last=accepted[-1]
 q=_bridge_quote("Eigenwallet",last["price"],last["btc_per_xmr"],{"maker_count":last["maker_count"],"parsed_price_count":last["parsed_price_count"],"btc_per_xmr":last["btc_per_xmr"],"native_pair":"XMR/BTC","btc_usd_conversion":btcusd,"source":"Pi bridge","persisted_by_ingest":True,"received_at":last["received_at"],"liquidity":last["liquidity"]})
 if A is not None and q:A.pi_eigenwallet={"received_at":last["received_at"],"quote":q}
 if failed:raise HTTPException(status_code=503,detail="Supabase persistence failed: "+failed)
 await refresh_after_ingest()
 return {"status":"accepted","provider":"Eigenwallet","pair":"XMR/USD" if last["price"] else "XMR/BTC","stored":len(accepted),"price":last["price"],"btc_per_xmr":last["btc_per_xmr"],"btc_usd":btcusd,"maker_count":last["maker_count"]}
async def ingest_bridge_snapshots(request,x_api_key,provider,pi_attr):
 # Shared authenticated bridge ingest for the Pi's Haveno and Bisq polls. Same
 # validation, BTC/USD conversion and 503-on-Supabase-failure contract as the
 # BasicSwap/Eigenwallet routes; each accepted item is stored once locally and
 # once durably in Supabase, and pi_<venue> only ever holds ONE displayed quote
 # so a venue can never appear twice in /quotes.
 if not ingest_authorized(request,x_api_key,s.haveno_ingest_key if provider=="Haveno" else None):raise HTTPException(status_code=401,detail="Unauthorized")
 try:payload=await ingest_json(request)
 except Exception:raise HTTPException(status_code=400,detail="Invalid JSON")
 if provider=="Haveno" and isinstance(payload,dict) and payload.get("note")=="network_status":
  # The pusher reads the RetoSwap network alert and says only whether trading is halted. No price; never counted as a reading.
  import time
  HAVENO_NETWORK.update(at=time.time(),halted=bool(payload.get("halted")))
  if HAVENO_NETWORK["halted"]:await note_source_outage("Haveno","halted")
  return {"status":"noted","provider":"Haveno","note":"network_status","halted":HAVENO_NETWORK["halted"]}
 items=payload if isinstance(payload,list) else payload.get("snapshots") if isinstance(payload,dict) and isinstance(payload.get("snapshots"),list) else [payload] if isinstance(payload,dict) else []
 items=items[:10]  # defensive cap (a real push has 1-2 items)
 if not items:raise HTTPException(status_code=400,detail="Expected one snapshot or a snapshots array")
 btcusd=None;accepted=[];implied=None
 if provider=="Bisq":
  v=next((positive_number(i.get("btc_usd_mid")) for i in items if isinstance(i,dict) and i.get("btc_usd_mid") is not None),None)
  node=any(isinstance(i,dict) and isinstance(i.get("details"),dict) and i["details"].get("feed")==BISQ_NODE_FEED for i in items)
  # Bisq is accepted only from the site's own node, never from a push built from Bisq's public data service.
  if not node:
   return {"status":"ignored","provider":"Bisq","reason":"only the site's own Bisq node is accepted"}
  if v and 1000<v<10000000:
   import time
   P2P_BISQ_RATE.update(rate=v,at=time.time(),node=node);P2P_BTCUSD["at"]=0.0;implied=v
 if provider=="Haveno":
  usd_mid=next((positive_number(i.get("usd_price"),i.get("price")) for i in items if isinstance(i,dict) and str(i.get("pair") or "").upper().replace("-","/") in ("XMR/USD","XMRUSD")),None)
  btc_mid=next((positive_number(i.get("btc_per_xmr"),i.get("price")) for i in items if isinstance(i,dict) and str(i.get("pair") or "").upper().replace("-","/")=="XMR/BTC"),None)
  if usd_mid and btc_mid and 0<btc_mid<1:
   implied=usd_mid/btc_mid
   if 1000<implied<10000000:
    import time
    P2P_HAVENO_RATE.update(rate=implied,at=time.time());P2P_BTCUSD["at"]=0.0
   else:implied=None
 for item in items:
  if not isinstance(item,dict):raise HTTPException(status_code=400,detail="Each snapshot must be an object")
  pair=str(item.get("pair") or "XMR/BTC").upper().replace("-","/")
  if pair in ("XMR/USD","XMRUSD"):
   pair="XMR/USD"
   usd=positive_number(item.get("usd_price"),item.get("price"),item.get("last"))
   if usd is None:raise HTTPException(status_code=400,detail="XMR/USD snapshot requires a positive price")
   if btcusd is None:
    try:btcusd=await btc_usd_reference()
    except Exception:btcusd=None
   btc_per_xmr=usd/btcusd if btcusd else None
  else:
   pair="XMR/BTC"
   btc_per_xmr=positive_number(item.get("btc_per_xmr"),item.get("btc_per_xmr_price"),item.get("rate"),item.get("price"))
   if btc_per_xmr is None or btc_per_xmr>=100:raise HTTPException(status_code=400,detail="btc_per_xmr must be a positive BTC/XMR price below 100")
   if btcusd is None:
    try:btcusd=await btc_usd_reference()
    except Exception:btcusd=None
   usd=(btc_per_xmr*btcusd) if btcusd else None
  if usd is not None and (not math.isfinite(usd) or usd<=0 or usd>=1000000000):raise HTTPException(status_code=400,detail="Snapshot price is outside the accepted range")
  counts=int(positive_number(item.get("matched_offers")) or 0);parsed=int(positive_number(item.get("parsed_price_count")) or 0)
  details=dict(item.get("details") if isinstance(item.get("details"),dict) else {})
  for key in ("p2p_btc_usd","p2p_fx"):details.pop(key,None)  # rates the server works out itself; never taken from the sender
  if pair=="XMR/BTC":
   if positive_number(item.get("bid_btc_per_xmr")):details.setdefault("bid_btc_per_xmr",float(item["bid_btc_per_xmr"]))
   elif positive_number(details.get("bid")):details.setdefault("bid_btc_per_xmr",float(details["bid"]))
   if positive_number(item.get("ask_btc_per_xmr")):details.setdefault("ask_btc_per_xmr",float(item["ask_btc_per_xmr"]))
   elif positive_number(details.get("ask")):details.setdefault("ask_btc_per_xmr",float(details["ask"]))
  received=ts()
  if usd:await store(usd,received,provider)
  record={"pair":pair,"price":usd,"btc_per_xmr":btc_per_xmr,"matched_offers":counts,"parsed_price_count":parsed,"details":details,"received_at":received,"btc_usd":btcusd,"liquidity":clean_liquidity(item.get("liquidity"))}
  accepted.append(record)
 # Prefer the USD observation for the live vote; a BTC-only push is still usable.
 primary=next((r for r in accepted if r["pair"]=="XMR/USD"),accepted[-1])
 if implied:primary["details"]={**(primary.get("details") or {}),"p2p_btc_usd":implied}
 # Haveno's BTC value is only ever its own XMR/BTC book; without one it has no
 # BTC value (never USD / BTC-USD), so the BTC price stays conversion-free.
 if provider=="Haveno":primary["btc_per_xmr"]=btc_mid if btc_mid and 0<btc_mid<1 else (primary["btc_per_xmr"] if primary["pair"]=="XMR/BTC" else None)
 # One durable bridge row per push (the displayed observation). Persisting both
 # the USD and BTC item of a Haveno push would let the newer BTC row win the
 # Supabase "latest" read and surface BTC-denominated bid/ask next to a USD price.
 # A failed save still answers 503 so the sender tries again, but this server uses the reading meanwhile.
 failed=None
 try:await supabase_store_bridge(provider,primary)
 except Exception as e:failed=exception_text(e)[:200]
 extra={"btc_per_xmr":primary["btc_per_xmr"],"native_pair":primary["pair"],"btc_usd_conversion":btcusd,"source":"Pi bridge","persisted_by_ingest":True,"received_at":primary["received_at"],"matched_offers":primary["matched_offers"],"parsed_price_count":primary["parsed_price_count"]}
 for key,value in (primary.get("details") or {}).items():
  if key not in ("market_details",) and not key.startswith("fiat_") and isinstance(value,(str,int,float,bool)):
   if primary["pair"]=="XMR/BTC" and key in ("bid","ask"):
    if btcusd and positive_number(value):extra[key]=float(value)*btcusd
    continue
   extra[key]=value
 if primary.get("liquidity"):extra["liquidity"]=primary["liquidity"]
 q=_bridge_quote(provider,primary["price"],primary["btc_per_xmr"],extra)
 if A is not None and q:setattr(A,pi_attr,{"received_at":primary["received_at"],"quote":q})
 if failed:raise HTTPException(status_code=503,detail="Supabase persistence failed: "+failed)
 await refresh_after_ingest()
 return {"status":"accepted","provider":provider,"pair":"XMR/USD" if primary["price"] else "XMR/BTC","stored":len(accepted),"price":primary["price"],"btc_per_xmr":primary["btc_per_xmr"],"btc_usd":btcusd,"matched_offers":primary["matched_offers"]}
@app.post("/api/ingest/haveno")
@app.post("/api/haveno/ingest")
async def haveno_ingest(request:Request,x_api_key:str=Header(default="",alias="X-API-Key")):
 return await ingest_bridge_snapshots(request,x_api_key,"Haveno","pi_haveno")
@app.post("/api/ingest/bisq")
@app.post("/api/bisq/ingest")
async def bisq_ingest(request:Request,x_api_key:str=Header(default="",alias="X-API-Key")):
 return await ingest_bridge_snapshots(request,x_api_key,"Bisq","pi_bisq")
# The history that exists nowhere else, for a copy kept off the database (deploy/backup-history.py). It needs the senders' key, because some of these
# tables hold prices by source. Raw readings are not in it.
BACKUP_TABLES={"xmr_daily_candles":("day",("day",)),"xmr_daily_candles_btc":("day",("day",)),"xmr_hourly_candles":("hour",("hour",)),"xmr_hourly_sources":("hour",("hour","source")),"xmr_daily_depth":("day",("day","source")),"xmr_source_outages":("started_at",("source","started_at")),"xmr_api_outages":("started_at",("started_at",)),"xmr_fx_rates":("day",("day",))}
BACKUP_FIRST_MONTH="2026-12"
def backup_authorized(request,given):
 # Any sending machine can keep the copy, also one that holds only the Haveno key.
 own=s.haveno_ingest_key;theirs=bool(own and given and secrets.compare_digest(given.strip().encode("utf-8","surrogateescape"),own.encode("utf-8")))
 return ingest_authorized(request,given,own if theirs else None)
@app.get("/api/backup")
async def backup_tables(request:Request,x_api_key:str=Header(default="",alias="X-API-Key")):
 if not backup_authorized(request,x_api_key):raise HTTPException(status_code=401,detail="Unauthorized")
 return JSONResponse({"first_month":BACKUP_FIRST_MONTH,"tables":{name:list(key) for name,(_,key) in BACKUP_TABLES.items()}},headers={"Cache-Control":"no-store"})
@app.get("/api/backup/{table}/{month}")
async def backup_month(table:str,month:str,request:Request,x_api_key:str=Header(default="",alias="X-API-Key")):
 # Every row of one table in one UTC month, as saved.
 if not backup_authorized(request,x_api_key):raise HTTPException(status_code=401,detail="Unauthorized")
 if table not in BACKUP_TABLES or not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])",month):raise HTTPException(status_code=404,detail="Not found")
 if not _sb_ready():raise HTTPException(status_code=503,detail="No database")
 at,key=BACKUP_TABLES[table];y,m=int(month[:4]),int(month[5:]);end=f"{y+m//12}-{m%12+1:02d}-01";rows=[]
 try:
  for page in range(40):
   r=await C.get(s.supabase_url.rstrip("/")+"/rest/v1/"+table,headers=_sb_headers(),params=[("select","*"),(at,"gte."+month+"-01"),(at,"lt."+end),("order",",".join(k+".asc" for k in key)),("limit","1000"),("offset",str(page*1000))]);r.raise_for_status()
   items=r.json();rows+=items
   if len(items)<1000:break
  else:raise RuntimeError("too many rows")
 except Exception as e:print("Backup read failure:",exception_text(e)[:160]);raise HTTPException(status_code=503,detail="Could not read the database")
 return JSONResponse({"table":table,"month":month,"key":list(key),"rows":rows},headers={"Cache-Control":"no-store"})
HEALTH_MAX_AGE_SECONDS=300
@app.get("/health")
async def health():
 # For uptime monitors. 503 when no source has reported for 5 minutes (earlier than the 10-minute price cutoff), or when the price API has no dollar price.
 # The price comes first: working it out can bring in newer readings than this server held while it was idle, and those are the ones to judge.
 # A source can still be reporting while the price API has no dollar price, for example with one source left. That is a failure for whoever uses it.
 feed=await price_feed_now();priced=bool(feed and feed["usd"])
 newest=None
 for attr in ("pi_basicswap","pi_eigenwallet","pi_haveno","pi_bisq"):
  rec=getattr(A,attr,None) if A else None
  try:
   t=datetime.fromisoformat(str((rec or {}).get("received_at")).replace("Z","+00:00"))
   if newest is None or t>newest:newest=t
  except Exception:continue
 stale_here=newest is None or (datetime.now(timezone.utc)-newest).total_seconds()>HEALTH_MAX_AGE_SECONDS
 if stale_here and A is not None:
  recs=await asyncio.gather(*(l() for l in (supabase_latest_basic_swap,supabase_latest_eigenwallet,supabase_latest_bisq,supabase_latest_haveno)),return_exceptions=True)
  for rec in recs:
   try:
    if isinstance(rec,dict):
     t=datetime.fromisoformat(str(rec["received_at"]).replace("Z","+00:00"))
     if newest is None or t>newest:newest=t
   except Exception:pass
 age=(datetime.now(timezone.utc)-newest).total_seconds() if newest else None
 stale=age is None or age>HEALTH_MAX_AGE_SECONDS
 body={"status":"stale" if stale else "ok" if priced else "no_price","price":priced,"sources":len(feed["sources"]) if priced else 0,"data_age_seconds":round(age) if age is not None else None,"last_poll":A.last if A else None,"chart_library_sha256":LWC_CACHE["sha256"]}
 return JSONResponse(body,status_code=200 if priced and not stale else 503)
DATA_NOTICE="Runs this site's chart only. Not a data feed: use by other sites, apps or bots requires written permission. For the price feed and embeddable chart see https://www.chartxmr.com/developers. No rights are granted in the data, which comes from third-party sources. Indicative reference only, not an executable price. See https://www.chartxmr.com/terms"
# Short in-memory copy of each unit's full candle list. The CDN caches /candles by
# exact URL, so changing ?limit= or adding junk to the query skips it; without this
# every such request re-read today's snapshots from Supabase. Degraded builds are
# never kept, and each request still slices its own limit.
CANDLES_MEMO={};CANDLES_MEMO_TTL=20.0;CANDLES_MEMO_LOCK=asyncio.Lock()
async def current_price_first():
 # Before today's bar is built, get the current price if this server's own is old (it may have been idle) or
 # from before midnight UTC. If that fails, the bar uses the newest saved prices.
 await refresh_if(lambda:quotes_stale() or A.last[:10]!=ts()[:10],8)
async def _candles_for(unit):
 import time as _t
 hit=CANDLES_MEMO.get(unit)
 if hit and _t.monotonic()-hit[0]<=CANDLES_MEMO_TTL:return hit[1],False
 async with CANDLES_MEMO_LOCK:
  hit=CANDLES_MEMO.get(unit)
  if hit and _t.monotonic()-hit[0]<=CANDLES_MEMO_TTL:return hit[1],False
  await current_price_first()
  CANDLES_DEGRADED.set(False)
  data=await (daily_candles_btc(10000) if unit=="btc" else daily_candles(10000))
  degraded=CANDLES_DEGRADED.get() or len(data)<100
  if degraded:CANDLES_MEMO.pop(unit,None)
  else:CANDLES_MEMO[unit]=(_t.monotonic(),data)
  return data,degraded
@app.get("/candles")
async def candles_endpoint(limit:int=Query(10000,ge=1,le=10000),unit:str=Query("usd",max_length=8)):
 u=unit.upper()
 unit=u.lower() if u in FX_CODES else ("btc" if u=="BTC" else "usd")
 if u in FX_CODES:
  usd,degraded=await _candles_for("usd")
  try:rates=await fx_history(u) if _sb_ready() else []
  except Exception as e:print("Currency history read failure:",exception_text(e)[:160]);rates=[]
  data=convert_bars(usd,rates)[-limit:]
  body={"notice":DATA_NOTICE,"timeframe":"1D","unit":unit,"count":len(data),"candles":data}
  return JSONResponse(body,headers={"Cache-Control":"no-store"} if degraded or not data else None)
 full,degraded=await _candles_for(unit);data=full[-limit:]
 CANDLES_DEGRADED.set(degraded)
 body={"notice":DATA_NOTICE,"timeframe":"1D","unit":unit,"count":len(data),"candles":data}
 # A response without the 2016+ history (failed download) must not be cached.
 # Nor one built while Supabase was unreachable (recent days would be missing).
 if len(full)<100 or CANDLES_DEGRADED.get():return JSONResponse(body,headers={"Cache-Control":"no-store"})
 return JSONResponse(body)  # plain values already; skipping the framework's re-check saves most of the CPU time
# App icons (ChartXMR logo): browser tab, Safari home screen, Chrome/desktop install.
STATIC_DIR=Path(__file__).with_name("static")
ICON_FILES={"/favicon.ico":("favicon.ico","image/x-icon"),"/favicon-16.png":("favicon-16.png","image/png"),"/favicon-32.png":("favicon-32.png","image/png"),"/favicon-48.png":("favicon-48.png","image/png"),
 "/apple-touch-icon.png":("apple-touch-icon.png","image/png"),"/apple-touch-icon-precomposed.png":("apple-touch-icon.png","image/png"),
 "/icon-192.png":("icon-192.png","image/png"),"/icon-512.png":("icon-512.png","image/png"),"/icon-maskable-512.png":("icon-maskable-512.png","image/png"),"/logo-mark.png":("logo-mark.png","image/png"),
 # Preview picture shown when a link to the site is shared.
 "/link-card.png":("link-card.png","image/png"),
 # The blocks in the Support panel: the first picture, and all of them in one file (a count, their sizes, then the JPEGs). Loaded only when it opens.
 "/support-blocks.jpg":("support-blocks.jpg","image/jpeg"),"/support-blocks.bin":("support-blocks.bin","application/octet-stream")}
def _icon_route(path,filename,media):
 async def serve():
  data=(STATIC_DIR/filename).read_bytes()
  return Response(content=data,media_type=media,headers={"Cache-Control":"public, max-age=86400"+CDN_DAY})
 app.add_api_route(path,serve,methods=["GET"],include_in_schema=False)
for _path,(_file,_media) in ICON_FILES.items():_icon_route(_path,_file,_media)
# Self-hosted Geist and Geist Mono (SIL Open Font License, static/fonts/*-OFL-LICENSE.txt). Nothing loads from outside the site.
def _font_route(name):
 async def serve():
  return Response(content=(STATIC_DIR/"fonts"/name).read_bytes(),media_type="font/woff2",headers={"Cache-Control":"public, max-age=31536000, s-maxage=31536000, immutable"})
 app.add_api_route("/fonts/"+name,serve,methods=["GET"],include_in_schema=False)
for _font in ("GeistMono-Regular.woff2","GeistMono-Medium.woff2","Geist-Variable.woff2","Geist-Bold.woff2"):_font_route(_font)
@app.get("/icon.svg",include_in_schema=False)
@app.get("/apple-touch-icon.svg",include_in_schema=False)
async def legacy_icon():
 # Old links pointed at a placeholder SVG; send them to the real icon.
 return Response(status_code=301,headers={"Location":"/icon-192.png?v=12"})
@app.get("/manifest.webmanifest")
async def manifest():
 return Response(content="""{
  "name": "ChartXMR",
  "short_name": "ChartXMR",
  "description": "Monero price & chart from decentralized markets",
  "start_url": "/",
  "scope": "/",
  "display": "standalone",
  "background_color": "#101011",
  "theme_color": "#101011",
  "icons": [
    { "src": "/icon-192.png?v=12", "sizes": "192x192", "type": "image/png", "purpose": "any" },
    { "src": "/icon-512.png?v=12", "sizes": "512x512", "type": "image/png", "purpose": "any" },
    { "src": "/icon-maskable-512.png?v=12", "sizes": "512x512", "type": "image/png", "purpose": "maskable" }
  ]
}""",media_type="application/manifest+json",headers={"Cache-Control":"public, max-age=86400"+CDN_DAY})
@app.get("/",response_class=HTMLResponse)
async def dashboard():
 html,csp=built_page("/",lambda:Path(__file__).with_name("dashboard.html").read_text().replace("__POLICY_VERSION__",policy_version()).replace("__TERMS_DATE__",terms_date()))
 return HTMLResponse(html,headers={"Content-Security-Policy":csp,"Cache-Control":PAGE_CACHE})
# Version of the Terms + Privacy text. Any edit to either page changes it, so every
# visitor sees the agree notice again (no manual version bump to forget).
_POLICY_VER=None
def policy_version():
 global _POLICY_VER
 if _POLICY_VER is None:
  d=Path(__file__).with_name("pages");h=hashlib.sha256()
  for n in ("terms.html","privacy.html"):
   t=(d/n).read_text();h.update(t[t.index("<h1>"):].encode())  # the policy itself; a change to the page header asks nobody to agree again
  _POLICY_VER=h.hexdigest()[:12]
 return _POLICY_VER
def terms_date():
 """The "Effective" date printed on the Terms page, shown in the agree notice."""
 return page_date("terms.html") or "recently"

# Server-rendered no-JS view (/lite) for Tor Browser "Safest" mode and browsers
# with JavaScript disabled. Uses fixed path segments (no query parameters) so
# Vercel's edge cache cannot be busted by arbitrary query strings.
LITE_RANGES=("30d","90d","1y","all")
def _lite_path(unit,rng):
 base="/lite/btc" if unit=="btc" else "/lite"
 return base if rng=="90d" else base+"/"+rng
def _lite_bars(candles,rng):
 valid=[]
 for c in candles or []:
  o,h,l,cl=positive_number(c.get("open")),positive_number(c.get("high")),positive_number(c.get("low")),positive_number(c.get("close"))
  t=str(c.get("ts") or "")[:10]
  if o and h and l and cl and h>=l and len(t)>=7:valid.append({"ts":t,"open":o,"high":max(h,o,cl),"low":min(l,o,cl),"close":cl})
 if rng=="30d":return valid[-30:],"Last 30 days · daily OHLC bars (log scale)"
 if rng=="1y":return valid[-365:],"Last 1 year · daily bars (log scale)"
 if rng=="all":
  by_m={}
  for b in valid:
   mk=b["ts"][:7];cur=by_m.get(mk)
   if not cur:by_m[mk]={"ts":mk,"open":b["open"],"high":b["high"],"low":b["low"],"close":b["close"]}
   else:cur["high"]=max(cur["high"],b["high"]);cur["low"]=min(cur["low"],b["low"]);cur["close"]=b["close"]
  return [by_m[k] for k in sorted(by_m)],"Full history since 2016 · monthly OHLC bars (log scale)"
 return valid[-90:],"Last 90 days · daily OHLC bars (log scale)"
def _lite_svg(bars,unit,esc):
 if not bars:return '<div class="chart-empty">Chart history is loading — refresh in a few seconds.</div>'
 def fmt_ax(v):
  if unit=="btc":return f"{v:.5f}"
  return f"${v:,.0f}" if v>=100 else f"${v:,.2f}" if v>=1 else f"${v:.3f}"
 lo=min(b["low"] for b in bars);hi=max(b["high"] for b in bars)
 llo,lhi=math.log(lo),math.log(hi)
 if lhi-llo<1e-6:llo-=0.05;lhi+=0.05
 else:pad=(lhi-llo)*0.06;llo-=pad;lhi+=pad
 px0,px1,py0,py1=12.0,632.0,16.0,252.0;pw=px1-px0;ph=py1-py0
 to_y=lambda p:py1-((math.log(p)-llo)/(lhi-llo))*ph
 grid=[]
 for i in range(5):
  gv=math.exp(llo+(lhi-llo)*(i/4.0));gy=to_y(gv)
  grid.append(f'<line x1="{px0:.0f}" y1="{gy:.1f}" x2="{px1:.0f}" y2="{gy:.1f}" stroke="#1a1a20" stroke-width="1"/>')
  grid.append(f'<text x="640" y="{gy+4:.1f}" fill="#90909a" font-size="12" font-family="Geist,Geist Mono,ui-monospace,sans-serif">{esc(fmt_ax(gv))}</text>')
 ly=to_y(bars[-1]["close"])
 grid.append(f'<line x1="{px0:.0f}" y1="{ly:.1f}" x2="{px1:.0f}" y2="{ly:.1f}" stroke="#34343d" stroke-dasharray="3,3" stroke-width="1"/>')
 n=len(bars);slot=pw/max(n,1);sw=1.8 if n<=45 else 1.35 if n<=140 else 1.0;segs=[]
 for i,b in enumerate(bars):
  cx=px0+(i+0.5)*slot;yh=to_y(b["high"]);yl=to_y(b["low"])
  segs.append(f"M{cx:.1f},{yh:.1f}V{yl:.1f}")
  if slot>=3.2:
   tk=min(slot*0.45,6.0);yo=to_y(b["open"]);yc=to_y(b["close"])
   segs.append(f"M{cx-tk:.1f},{yo:.1f}H{cx:.1f}M{cx:.1f},{yc:.1f}H{cx+tk:.1f}")
 idxs=sorted({0,n//4,n//2,(3*n)//4,n-1}) if n>=5 else list(range(n))
 dates=[]
 for idx in idxs:
  cx=px0+(idx+0.5)*slot;anc="start" if idx==0 else "end" if idx==n-1 else "middle"
  dates.append(f'<text x="{cx:.1f}" y="275" fill="#85858f" font-size="12" text-anchor="{anc}" font-family="Geist,Geist Mono,ui-monospace,sans-serif">{esc(bars[idx]["ts"])}</text>')
 return (f'<svg viewBox="0 0 720 286" role="img" aria-label="XMR/{unit.upper()} OHLC chart" class="chart-svg">'
  +"".join(grid)+f'<path d="{"".join(segs)}" stroke="#ececef" stroke-width="{sw}" fill="none" stroke-linecap="butt"/>'+"".join(dates)+"</svg>")
def average_equation(vals,fmt,ref):
 # Worked example of the reference, e.g. "(1 + 2 + 3) ÷ 3 = 2".
 v=[float(x) for x in vals]
 if not v:return ""
 if len(v)==1:return f"Only one source: {fmt(v[0])}"
 return f"({' + '.join(fmt(x) for x in v)}) ÷ {len(v)} = {fmt(ref)}"
def _render_lite(q,candles,unit,rng):
 import html as _html
 esc=lambda v:_html.escape(str("" if v is None else v),quote=True)
 fmt_u=lambda v:f"${v:,.2f}" if positive_number(v) else "—"
 fmt_b=lambda v:f"{v:.6f} BTC" if positive_number(v) else "—"
 fmt_p=fmt_b if unit=="btc" else fmt_u
 fmt_xmr=lambda v:None if not positive_number(v) else (f"{v/1000:.1f}k" if v>=1000 else f"{v:.0f}" if v>=100 else f"{v:.1f}")
 b=(q or {}).get("benchmark") or {};quotes=(q or {}).get("quotes") or []
 p_usd=positive_number(b.get("price"));p_btc=positive_number(b.get("price_btc"))
 show_btc=(unit=="btc") or (not p_usd and bool(p_btc))
 headline=fmt_b(p_btc) if unit=="btc" else fmt_u(p_usd)
 headline_html=(f'{p_btc:.6f}<span class="pcur u"> BTC</span>' if positive_number(p_btc) else "—") if unit=="btc" else (f'<span class="pcur">$</span>{p_usd:,.2f}' if positive_number(p_usd) else "—")
 secondary=fmt_u(p_usd) if unit=="btc" else fmt_b(p_btc)
 latest=None
 for raw_ts in [q.get("bridge_latest")]+[((x.get("extra") or {}).get("received_at")) for x in quotes if isinstance(x,dict)]:
  if not raw_ts:continue
  try:
   dt=datetime.fromisoformat(str(raw_ts).replace("Z","+00:00"))
   if latest is None or dt>latest:latest=dt
  except Exception:pass
 delayed=True
 if latest is None:status_txt="Waiting for data"
 else:
  age=max(0,int((datetime.now(timezone.utc)-latest).total_seconds()))
  ago=f"{age}s" if age<120 else f"{age//60} min" if age<7200 else f"{age//3600} h"
  delayed=age>BRIDGE_FRESHNESS_SECONDS
  status_txt=(f"Live · Updated {ago} ago") if not delayed else (f"Feed delayed · last update {ago} ago")
 thor_on=any(isinstance(x,dict) and x.get("provider")=="THORChain" for x in quotes)  # only once its pool qualifies
 thor_pool=(q or {}).get("thorchain_pool")  # its size while it does not count yet
 morph_on=any(isinstance(x,dict) and x.get("provider")=="Morphit" for x in quotes)
 src_list="Bisq, RetoSwap, Eigenwallet, BasicSwap and THORChain" if thor_on else "Bisq, RetoSwap, Eigenwallet and BasicSwap"
 welcome="Serai is planned" if thor_on else "THORChain joins once its pool qualifies, Serai is planned"
 n_all=4+(1 if thor_on else 0)+(1 if morph_on else 0)
 thor_note=" THORChain is read from its public XMR pool: the pool's XMR/BTC ratio, included while the pool holds at least 10 XMR." if thor_on else ""
 if morph_on:thor_note+=" Morphit is read from its public order book: the middle of its fixed-price XMR offers, included while it has at least 3."
 order=["BasicSwap","Bisq","Eigenwallet","Morphit","Haveno","THORChain"]
 all_contrib=sorted((b.get("venue_contributors") or []),key=lambda x:order.index(x.get("provider")) if x.get("provider") in order else 99)
 contrib=[v for v in all_contrib if positive_number(v.get("price_btc"))] if show_btc else [v for v in all_contrib if positive_number(v.get("price"))]
 n_src=len(contrib)
 src_warn=f' <span class="warn-pill">{n_src} of {n_all} sources</span>' if 0<n_src<n_all else ""
 usd_only={v.get("provider"):v for v in all_contrib if not positive_number(v.get("price_btc"))}
 voted={x.get("provider") for x in contrib}
 q_by={str(x.get("provider")):x for x in quotes if isinstance(x,dict)}
 outliers={o.get("provider"):o for o in (b.get("outliers_excluded") or []) if isinstance(o,dict)}
 outliers_btc={o.get("provider"):o for o in (b.get("outliers_excluded_btc") or []) if isinstance(o,dict)}
 bisq_paused=bool(b.get("bisq_paused"))
 vrows=[]
 for v in contrib:
  prov=str(v.get("provider") or "");vp=positive_number(v.get("price"))
  ex=(q_by.get(prov) or {}).get("extra") or {}
  vb=positive_number(v.get("price_btc"),ex.get("btc_per_xmr"))
  nat_pair=v.get("native_pair") or ex.get("native_pair") or ("XMR/USD" if (prov=="Haveno" and vp and not ex.get("btc_usd_conversion")) else "XMR/BTC")
  if show_btc:
   main_txt=fmt_b(vb)
   nat=fmt_u(vp) if vp else ("USD" if nat_pair=="XMR/USD" else "")
   sp=(100*(vb/p_btc-1)) if (vb and p_btc) else None
  else:
   main_txt=fmt_u(vp)
   nat="USD" if nat_pair=="XMR/USD" else (f"{vb:.6f} BTC" if vb else "")
   sp=(100*(vp/p_usd-1)) if (vp and p_usd) else None
  sp_txt=(f"{sp:+.2f}%") if sp is not None else ""
  sub=" · ".join(x for x in (nat,sp_txt) if x)
  vrows.append(f'<tr><td><strong>{esc(src_name(prov))}</strong></td><td class="num">{esc(main_txt)}{f"<small>{esc(sub)}</small>" if sub else ""}</td></tr>')
 for prov in order:
  if prov=="THORChain" and not thor_on and thor_pool:
   what={"filling":f"Its pool holds {pool_xmr_text(thor_pool)} of the {thor_pool['min_xmr']:g} XMR needed to count.","halted":"Trading halted.","closed":"Swaps are not open yet."}.get(thor_pool["state"],"Not included right now.")
   vrows.append(f'<tr class="off"><td><strong>THORChain</strong><small>{esc(what)}</small></td><td class="num">—</td></tr>');continue
  if prov in voted or (prov=="THORChain" and not thor_on) or (prov=="Morphit" and not morph_on):continue
  out_item=outliers_btc.get(prov) if (show_btc and prov in outliers_btc) else outliers.get(prov)
  if out_item:
   op=positive_number(out_item.get("price"))
   disp=fmt_b(op) if (show_btc and op and op<1) else fmt_u(op)
   vrows.append(f'<tr class="off"><td><strong>{esc(src_name(prov))}</strong><small>{LEFT_OUT_WHY.get(out_item.get("reason"),"More than 5% from the median. Left out.")}</small></td><td class="num">{esc(disp)}</td></tr>')
  elif show_btc and prov in usd_only:
   vrows.append(f'<tr class="off"><td><strong>{esc(src_name(prov))}</strong><small>USD offers only right now.</small></td><td class="num">—</td></tr>')
  else:
   why="Paused for now." if (prov=="Bisq" and bisq_paused) else "Not included right now."
   vrows.append(f'<tr class="off"><td><strong>{esc(src_name(prov))}</strong><small>{esc(why)}</small></td><td class="num">—</td></tr>')
 src_table=f'<h2>Price by source</h2><table class="vtable">{"".join(vrows)}</table>' if voted else ""
 p2p_m=b.get("p2p_market") or {};dp_info=p2p_m.get("depth") or {}
 liq_block=""
 d_venues=dp_info.get("venues") or []
 if d_venues:
  lrows=[]
  for dv in d_venues:
   dprov=str(dv.get("provider") or "");is_ao=dv.get("kind")=="ask_only"
   b5=dv.get("bid_xmr_5pct") or 0;a5=dv.get("ask_xmr_5pct") or 0
   bt=dv.get("bid_xmr") or 0;at=dv.get("ask_xmr") or 0
   near=(f"{fmt_xmr(a5) or '0'} XMR ask" if a5>0 else "—") if is_ao else f"{fmt_xmr(b5) or '0'} bid · {fmt_xmr(a5) or '0'} ask"
   meta_bits=[]
   if is_ao:
    mk=dv.get("makers") or 0
    meta_bits.append("stated max swap size · sell-only"+(f" · {mk} makers" if mk else ""))
   else:
    if (bt+at)>0:meta_bits.append("what its pool can trade before its price moves 5%" if dprov=="THORChain" else f"{fmt_xmr(bt+at)} XMR in open offers")
    oc=(dv.get("bid_offers") or 0)+(dv.get("ask_offers") or 0)
    if oc>0:meta_bits.append(f"{oc} offers")
    tsp=dv.get("top_spread_pct")
    if isinstance(tsp,(int,float)):meta_bits.append(f"{tsp:.2f}% spread" if tsp>=0 else f"{abs(tsp):.2f}% overlap")
   sub_l=" · ".join(meta_bits)
   lrows.append(f'<tr><td><strong>{esc(src_name(dprov))}</strong>{f"<small>{esc(sub_l)}</small>" if sub_l else ""}</td><td class="num">{esc(near)}</td></tr>')
  ob_b5=dp_info.get("orderbook_bid_xmr_5pct") or 0;ob_a5=dp_info.get("orderbook_ask_xmr_5pct") or 0
  ob_tot=(dp_info.get("orderbook_bid_xmr") or 0)+(dp_info.get("orderbook_ask_xmr") or 0)
  ob_off=dp_info.get("orderbook_offers") or 0
  has_ao=any(dv.get("kind")=="ask_only" for dv in d_venues)
  ob_note=""
  if ob_b5>0 or ob_a5>0:
   extra_tot=f" ({fmt_xmr(ob_tot)} XMR across {ob_off} open offers total)" if ob_tot>0 and ob_off>0 else ""
   ao_note=" Eigenwallet makers' stated max swap sizes are listed separately below." if has_ao else ""
   ob_note=f'<p><strong>Open offers within 5% of each source’s middle:</strong> {esc(fmt_xmr(ob_b5) or "0")} XMR in buy offers · {esc(fmt_xmr(ob_a5) or "0")} XMR in sell offers{esc(extra_tot)}.{esc(ao_note)}</p>'
  liq_block=f'<div class="dgrp-list"><details class="dsec"><summary>Visible open-offer depth (within 5%)</summary>{ob_note}<table class="vtable"><thead><tr><th>Source</th><th class="num">Within 5%</th></tr></thead><tbody>{"".join(lrows)}</tbody></table><p class="muted">Indicative open-offer amounts read from each source\'s public book (for Eigenwallet, makers\' stated maximum swap size, sell-side only). The same XMR can be listed more than once, so amounts may overlap. Offers are unverified, can be pulled or filled at any time, and may be unavailable. Reference only.</p></details></div>'
 bars,period_label=_lite_bars(candles,rng)
 svg=_lite_svg(bars,unit,esc)
 hi_p=max((x["high"] for x in bars),default=None);lo_p=min((x["low"] for x in bars),default=None)
 stats_line=(f'<div class="cmeta"><span>{esc(period_label)}</span><span>High {esc(fmt_p(hi_p))} · Low {esc(fmt_p(lo_p))}</span></div>') if bars else ""
 cur_url=_lite_path(unit,rng)
 onion_nav=f'<a href="{esc(ONION_URL)}{esc(cur_url)}" rel="noopener">.onion</a>' if ONION_URL else ""
 r_links='<span class="pgrp" role="group" aria-label="Time frame">'+"".join(f'<a href="{_lite_path(unit,r)}" class="pill{" active" if r==rng else ""}">{r.upper()}</a>' for r in LITE_RANGES)+'</span>'
 u_links=(f'<span class="pgrp" role="group" aria-label="Price unit"><a href="{_lite_path("usd",rng)}" class="pill{" active" if unit=="usd" else ""}">USD</a>'
          f'<a href="{_lite_path("btc",rng)}" class="pill{" active" if unit=="btc" else ""}">BTC</a></span>')
 st_cls="idle" if latest is None else ("warn" if delayed else "ok")
 return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#101011">
<link rel="icon" href="/favicon.ico?v=14" sizes="any"><link rel="apple-touch-icon" href="/apple-touch-icon.png?v=12">
<title>ChartXMR · Monero price &amp; chart from decentralized markets (No-JS)</title>
<link rel="stylesheet" href="/pages.css?v=14">
<style>
.top-price{{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:10px;margin:4px 0 14px}}
.big-p{{font-size:clamp(30px,6vw,44px);font-weight:700;letter-spacing:-.04em;color:var(--t-1,#f4f4f5);font-variant-numeric:tabular-nums;line-height:1.08}}
.big-p .pcur{{color:var(--t-2,#a1a1aa);font-weight:500}}
.big-p .pcur.u{{font-size:.66em;letter-spacing:-.01em}}
.big-p.dim{{opacity:.5}}
.sub-p{{color:var(--t-2,#a1a1aa);font-size:14.5px;margin-left:10px;font-variant-numeric:tabular-nums}}
.status{{font-size:12.5px;color:var(--t-2,#a1a1aa);display:flex;align-items:center;gap:6px;flex-wrap:wrap}}
.status-pill{{display:inline-flex;align-items:center;gap:6px;padding:4px 10px 4px 8px;border-radius:999px;font-weight:560;background:rgba(255,255,255,.06);color:var(--t-2,#a1a1aa)}}
.status-pill.ok{{background:rgba(63,174,132,.14);color:#7ee2b8}}
.status-pill.warn{{background:rgba(201,162,39,.16);color:#ecc965}}
.dot{{width:7px;height:7px;border-radius:50%;background:#3fae84;display:inline-block;flex:0 0 auto}}
.status-pill.warn .dot{{background:#d4a72c}}
.status-pill.idle .dot{{background:#666}}
.warn-pill{{display:inline-flex;align-items:center;padding:4px 10px;border-radius:999px;background:rgba(201,162,39,.14);color:#ecc965;font-size:12px;font-weight:620}}
.bar-nav{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:12px 0 10px}}
.pgrp{{display:inline-flex;gap:2px;align-items:center}}
.pill{{display:inline-flex;align-items:center;justify-content:center;min-height:34px;padding:0 12px;border:0;border-radius:6px;background:var(--s-low,#161618);color:var(--t-2,#a1a1aa);text-decoration:none;font-size:12.5px;font-weight:530;transition:border-radius 260ms var(--spring-spatial,ease-out),transform 260ms var(--spring-spatial,ease-out),background-color 180ms var(--spring-effects,ease-out),color 180ms var(--spring-effects,ease-out),font-weight 180ms var(--spring-effects,ease-out)}}
.pgrp .pill:first-child{{border-radius:999px 6px 6px 999px}}
.pgrp .pill:last-child{{border-radius:6px 999px 999px 6px}}
.pgrp .pill:only-child,.pill.refresh{{border-radius:999px}}
.pill:hover{{color:var(--t-1,#f4f4f5);background:var(--s-high,#222225)}}
.pill:active{{border-radius:8px!important;transform:scale(.97)}}
.pill.active{{border-radius:999px!important;color:var(--og,#ff944d);background:var(--s-top,#2a2a2e);font-weight:660}}
.pill.refresh{{margin-left:auto}}
.chart-svg{{display:block;width:100%;height:auto;background:var(--s-low,#161618);border:0;border-radius:16px}}
.chart-empty{{padding:36px 16px;text-align:center;color:var(--t-3,#92929b);background:var(--s-low,#161618);border:0;border-radius:16px;font-size:14px}}
.cmeta{{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;font-size:12.5px;color:var(--t-3,#92929b);margin:8px 2px 22px;font-variant-numeric:tabular-nums}}
.vtable{{display:table;width:100%;border-collapse:separate;border-spacing:0 2px;margin:8px 0 12px;overflow:visible}}
.vtable td,.vtable th{{padding:10px 14px;border:0;background:var(--s-mid,#19191b);vertical-align:baseline}}
.vtable thead th{{background:transparent;padding:4px 14px 6px;color:var(--t-3,#92929b);font-size:12px}}
.vtable td:first-child{{border-radius:4px 0 0 4px;white-space:normal;overflow-wrap:break-word}}
.vtable td:last-child{{border-radius:0 4px 4px 0}}
.vtable tr:first-child td:first-child{{border-radius:14px 0 0 4px}}
.vtable tr:first-child td:last-child{{border-radius:0 14px 4px 0}}
.vtable tr:last-child td:first-child{{border-radius:4px 0 0 14px}}
.vtable tr:last-child td:last-child{{border-radius:0 4px 14px 0}}
.vtable tr:only-child td:first-child{{border-radius:14px 0 0 14px}}
.vtable tr:only-child td:last-child{{border-radius:0 14px 14px 0}}
.vtable td.num,.vtable th.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;color:var(--t-1,#f4f4f5)}}
.vtable small{{display:block;color:var(--t-3,#92929b);font-size:12px;margin-top:2px}}
.vtable tr.off td,.vtable tr.off strong{{color:var(--t-3,#92929b)}}
.eq{{font:12.5px "Geist Mono",ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--t-2,#a1a1aa);margin:8px 0 14px}}
.notice-box{{padding:13px 15px;border:0;border-radius:16px;background:var(--s-mid,#19191b);font-size:13px;color:var(--t-2,#a1a1aa);line-height:1.55;margin:18px 0}}
.notice-box strong{{color:var(--og,#ff944d)}}
.xmr-well{{display:block;margin-top:6px;padding:10px 12px;border-radius:12px;background:var(--s-low,#161618);color:var(--t-1,#f4f4f5);font:12px/1.5 "Geist Mono",ui-monospace,monospace;word-break:break-all;user-select:all;-webkit-user-select:all}}
.dgrp-list{{display:flex;flex-direction:column;gap:2px;margin:8px 0 14px}}
details.dsec{{border:0;border-radius:4px;background:var(--s-mid,#19191b);padding:0 14px;font-size:13.5px;transition:border-radius 320ms var(--spring-spatial,ease-out),margin 320ms var(--spring-spatial,ease-out),background-color 180ms var(--spring-effects,ease-out)}}
.dgrp-list details.dsec:first-child{{border-radius:16px 16px 4px 4px}}
.dgrp-list details.dsec:last-child{{border-radius:4px 4px 16px 16px}}
.dgrp-list details.dsec:only-child{{border-radius:16px}}
details.dsec[open]{{border-radius:16px!important;margin:6px 0}}
.dgrp-list details.dsec:first-child[open]{{margin-top:0}}
.dgrp-list details.dsec:last-child[open]{{margin-bottom:0}}
details.dsec[open]+details.dsec{{border-top-left-radius:12px;border-top-right-radius:12px}}
details.dsec:has(+details.dsec[open]){{border-bottom-left-radius:12px;border-bottom-right-radius:12px}}
details.dsec summary{{cursor:pointer;list-style:none;display:flex;justify-content:space-between;align-items:center;gap:12px;min-height:44px;color:var(--t-1,#f4f4f5);font-weight:580}}
details.dsec summary::-webkit-details-marker{{display:none}}
details.dsec summary::after{{content:"";flex:0 0 auto;width:7px;height:7px;margin-right:3px;border-right:1.5px solid var(--t-3,#92929b);border-bottom:1.5px solid var(--t-3,#92929b);transform:translateY(-2px) rotate(45deg);transition:transform 260ms var(--spring-spatial,ease-out)}}
details.dsec[open]>summary::after{{transform:translateY(2px) rotate(-135deg)}}
details.dsec p{{margin:2px 0 12px;font-size:13px;color:var(--t-2,#a1a1aa)}}
details.dsec .vtable td{{background:var(--s-high,#222225)}}
@media(max-width:420px){{.bar-nav{{gap:5px}}.pill{{padding:0 8px;min-height:32px;font-size:12px}}.vtable td,.vtable th{{padding:9px 10px}}details.dsec{{padding:0 11px}}}}
@media(prefers-reduced-motion:reduce){{.pill,details.dsec,details.dsec summary::after{{transition:none}}.pill:active{{transform:none}}}}
/* Same frame as the chart page. */
.big-p{{font-size:clamp(24px,4vw,30px);font-weight:620;letter-spacing:-.03em}}
.pill,.pgrp .pill:first-child,.pgrp .pill:last-child,.pgrp .pill:only-child,.pill.refresh,.pill.active{{border-radius:0!important;background:none;padding:0 10px;font-size:13px;font-weight:560}}
.pgrp .pill:first-child{{padding-left:0}}.pill.refresh{{padding-right:0}}.pill:hover{{background:none}}.pill.active{{color:var(--og)}}
.pgrp+.pgrp{{margin-left:12px}}
.status-pill,.status-pill.ok,.status-pill.warn,.warn-pill{{background:none;padding:0}}
.chart-svg,.chart-empty,.notice-box,.xmr-well{{background:#141415;border-radius:10px;box-shadow:inset 0 0 0 1px var(--line)}}
.vtable{{border-spacing:0}}.vtable td,.vtable td:first-child,.vtable td:last-child,details.dsec .vtable td{{background:none!important;border-radius:0!important;padding:11px 0;border-bottom:1px solid var(--line)}}.vtable thead th{{padding:4px 0 8px;border-bottom:1px solid var(--line)}}.vtable td.num,.vtable th.num{{padding-left:14px}}
.dgrp-list{{gap:0}}.dgrp-list details.dsec,details.dsec[open]{{background:none;border-radius:0!important;margin:0!important;padding:0;box-shadow:0 1px 0 var(--line)}}
@media(max-width:420px){{.pill,.pgrp .pill:last-child{{padding:0 7px}}.pgrp+.pgrp{{margin-left:4px}}}}
</style></head><body><main>
<nav><a class="home" href="/"><img src="/logo-mark.png?v=12" alt="" width="20" height="21">ChartXMR</a><span><a href="/lite" aria-current="page">No-JS view</a>{onion_nav}<a href="/developers">API</a><a href="/terms">Terms</a><a href="/privacy">Privacy</a><a href="https://x.com/chartxmr" rel="noopener" target="_blank">Contact</a></span><span>© 2026 ChartXMR</span></nav>
<div class="top-price">
  <div><span class="big-p{" dim" if delayed else ""}">{headline_html}</span><span class="sub-p">{esc(secondary)}</span></div>
  <div class="status"><span class="status-pill {st_cls}"><span class="dot"></span><span>{esc(status_txt)}</span></span>{src_warn}</div>
</div>
<div class="bar-nav">{r_links}{u_links}<a href="{cur_url}" class="pill refresh">↻ Refresh</a></div>
{svg}
{stats_line}
{src_table}
<div class="notice-box"><strong>Reference only. Do not trade from this price.</strong> Built only from decentralized sources ({src_list}), so it can differ from exchange prices. A source may be excluded for a period, which changes the price and the chart. An independent service on limited infrastructure, so delays, gaps, outages and errors can happen. Not an exchange or swap service, not an executable price, and not financial advice. By using this site you agree to the <a href="/terms">Terms</a> (updated {terms_date()}).</div>
<p class="muted">The price is an average of the sources that are reporting. The more XMR a source has listed within 5% of the price, the more it counts, up to 40%. With two sources, each counts for half. If a source's listed amount can't be read, all count equally. A source may be excluded for a period, for example when this site loses its connection to it, or when at least three sources are reporting and its price is more than 5% from their median. The price and the candles saved at that time then use the remaining sources.</p>
<p class="muted">With fewer than three sources, each one is compared with the last price that two or more agreed on. If two are more than 5% apart, only the closer one can count. A source that counts on its own, also when three or more are reporting, must be within 10% of that price. Otherwise no price is shown.</p>
<p class="muted">Eigenwallet is read from its makers and its public maker list; Bisq, RetoSwap and BasicSwap from this site's own nodes.{thor_note} This site takes no prices directly from centralized exchanges. People who post offers set their own prices, which can follow exchange prices. Bisq and RetoSwap offers can also be a percentage of a market price, which those networks' own software works out from outside data that includes exchanges.</p>
<p class="muted">Other decentralized markets are welcome: {welcome}, and anyone can suggest a source.</p>
<p class="muted">To learn how a source works, see its own site: <a href="https://basicswapdex.com/docs/user-guides" rel="noopener noreferrer" target="_blank">BasicSwap</a>, <a href="https://bisq.network/getting-started/" rel="noopener noreferrer" target="_blank">Bisq</a>, <a href="https://docs.eigenwallet.org/getting_started/first_swap" rel="noopener noreferrer" target="_blank">Eigenwallet</a>, <a href="https://retoswap.com/" rel="noopener noreferrer" target="_blank">RetoSwap</a>. These are outside sites that ChartXMR does not control, and any site can change without notice. Not affiliated with any source listed.</p>
<p class="muted">ChartXMR is independent and runs its own nodes. Monero donations are voluntary, non-refundable, not tax-deductible, buy no rights or influence, and go toward running and maintaining the project.<span class="xmr-well">85wDBZgSQ5d67aPLAkgDgBUEu4b1voAxjMJEg2qP2owtcRoQ5b6n7VfRKaQW2j9yZJGZnE6Vk36yA1Cqwc1rUbyQ3TSDLsT</span></p>
{liq_block}
<h2>How it works</h2>
<div class="dgrp-list">
<details class="dsec"><summary>How prices are read</summary><p>Each source's price is calculated by this site from the open offers it receives from that source. It is not a price set or published by the source. It is the midpoint between the best buy and best sell offer. Eigenwallet lists only sell offers, so its price is the average of its two lowest and can sit above a midpoint. BasicSwap's price is found the same way when its buy side can't be used. Network fees, swap fees and deposits are not included. Very small offers and offers far from the rest are ignored.</p><table class="vtable"><tr><td><strong>Bisq, Eigenwallet</strong></td><td>XMR/BTC, converted to dollars.</td></tr><tr><td><strong>BasicSwap</strong></td><td>XMR/BTC, converted to dollars. Its USDT0 and USDC offers count too when there are enough of them, and its dollar price is the middle of those readings.</td></tr><tr><td><strong>RetoSwap</strong></td><td>Dollar offers directly: USD, USDT, USDC and DAI. Its XMR/BTC offers set its price in the BTC view and help set the BTC/USD rate.</td></tr><tr><td><strong>THORChain</strong></td><td>XMR/BTC from its pools, converted to dollars, once its XMR pool qualifies.</td></tr></table><p>Prices quoted in BTC are converted with a BTC/USD rate taken from RetoSwap's and Bisq's own offers, ignoring very small ones and any far from the rest. The two are averaged when within 5% of each other; further apart, the one closer to the last rate they agreed on is used. A rate that stands alone, because only one is reporting or the two disagree, affects every converted price, so it is used only within 10% of the last rate used and of the rate in BasicSwap's own offers, when it has dollar offers. Otherwise prices quoted in BTC are left out of the dollar price. A rate older than 30 minutes is never used. Dollar stablecoins count as $1. The result can differ from exchange rates.</p><p>The BTC view is the average of the sources' own BTC prices, with no conversion. The <a href="https://github.com/chartxmr/chartxmr#how-the-reference-is-calculated" rel="noopener" target="_blank">exact rules</a> are published with the source code.</p></details>
<details class="dsec"><summary>Chart history</summary><p>Daily bars from 2016 through November 30, 2026 come from Bisq's public trade history, converted to USD and smoothed, with days far out of line with their neighbours left out. December 1 and 2, 2026 have no bars: the sources and the method were still changing, so the readings from those days are not shown. From December 3, 2026 onward, bars open at the previous close and follow the live price (a sudden jump of more than 20% counts only once it holds for several minutes), using whichever sources were reporting at the time. This site knows of no public archive of these offers, so this history could not be rebuilt later.</p></details>
</div>
<p class="muted" style="margin-top:24px">No ads, no tracking, no accounts, no JavaScript required. No sponsorships, promotions or paid listings. Donations are the only money this site takes, and they never affect the price or which sources are included. Contact: <a href="https://x.com/chartxmr" rel="noopener" target="_blank">@chartxmr on X</a>. <a href="https://github.com/chartxmr/chartxmr" rel="noopener" target="_blank">Source code</a> (AGPL-3.0).</p>
</main></body></html>"""
async def _serve_lite(request:Request,unit:str,rng:str):
 if request.url.query:return RedirectResponse(_lite_path(unit,rng),status_code=308)
 await refresh_if(quotes_stale,12)
 q=A.payload()
 candles,degraded=await _candles_for(unit)
 degraded=degraded or not positive_number((q.get("benchmark") or {}).get("price_btc" if unit=="btc" else "price"))
 cache="no-store" if degraded else "public, max-age=0, s-maxage=15, stale-while-revalidate=30"
 return safe_html(_render_lite(q,candles,unit,rng),cache=cache)
@app.get("/lite",response_class=HTMLResponse)
async def lite_root(request:Request):return await _serve_lite(request,"usd","90d")
@app.get("/lite/{arg1}",response_class=HTMLResponse)
async def lite_one(request:Request,arg1:str):
 a=arg1.lower()
 if a=="btc":return await _serve_lite(request,"btc","90d")
 if a in LITE_RANGES:return await _serve_lite(request,"usd",a)
 return RedirectResponse("/lite",status_code=302)
@app.get("/lite/{arg1}/{arg2}",response_class=HTMLResponse)
async def lite_two(request:Request,arg1:str,arg2:str):
 if arg1.lower()=="btc" and arg2.lower() in LITE_RANGES:return await _serve_lite(request,"btc",arg2.lower())
 return RedirectResponse("/lite",status_code=302)

# Status, counted by minute: a minute counts for a source when it had a usable reading in it. Closed hours come from the hourly archive ("readings",
# kept permanently); the last two hours and the current one are counted straight from the raw readings, so it is current to the minute. Counted from
# STATUS_FROM. It includes this site's own downtime too, so it is a record of readings received, never a rating.
STATUS_FROM="2026-12-06"
STATUS_DAYS=30
# Outages of a source itself. Minutes without a reading inside one are left out of "connected"; every other gap counts against this site.
# The site saves them on its own (note_source_outage). The ones below are from before it did; add one by hand only when the source announced or confirmed it.
SOURCE_OFFLINE={
 "Haveno":(("2026-12-18T21:00:00Z","2026-12-23T14:00:00Z"),),       # RetoSwap halted trading; ended with release v1.15.0-reto, Dec 23 at 14:10 UTC
 "Eigenwallet":(("2026-12-20T18:00:00Z","2026-12-20T23:00:00Z"),),  # maker list down for maintenance
}
OUTAGE_TABLE="xmr_source_outages";OUTAGE_JOIN_MINUTES=15  # reports closer together than this are one outage
OUTAGE_NOTED={};OUTAGES={"at":0.0,"rows":None}
async def note_source_outage(source,reason):
 # Called about once a minute while a source is offline on its own side: RetoSwap's network reports a trading halt, or Eigenwallet's maker list can't be read
 # by the node or by this server. Moves the end of the running outage forward, or starts a new one. Never raises, and never touches the price.
 import time as _t
 if not _sb_ready() or _t.monotonic()-OUTAGE_NOTED.get(source,-1e9)<45:return
 OUTAGE_NOTED[source]=_t.monotonic();now=datetime.now(timezone.utc);url=s.supabase_url.rstrip("/")+"/rest/v1/"+OUTAGE_TABLE;at=_hour_iso(now.replace(microsecond=0))
 async def save():
  r=await C.patch(url,json={"last_seen_at":at},headers=_sb_headers({"Content-Type":"application/json","Prefer":"return=representation"}),params={"source":"eq."+source,"last_seen_at":"gte."+_hour_iso((now-timedelta(minutes=OUTAGE_JOIN_MINUTES)).replace(microsecond=0))})
  r.raise_for_status()
  if not r.json():
   r=await C.post(url,json={"source":source,"started_at":_hour_iso(now.replace(second=0,microsecond=0)),"last_seen_at":at,"reason":reason},headers=_sb_headers({"Content-Type":"application/json","Prefer":"resolution=ignore-duplicates,return=minimal"}));r.raise_for_status()
 try:await asyncio.wait_for(save(),3)
 except Exception as e:print("Source outage save failure:",exception_text(e)[:160])
async def source_outages():
 # Saved outages as {source: [(start, end)]}. Cached 60 s; empty until supabase/source-outages.sql has been run.
 import time as _t
 if OUTAGES["rows"] is None or _t.monotonic()-OUTAGES["at"]>60:
  rows=[]
  if _sb_ready():
   try:
    r=await asyncio.wait_for(C.get(s.supabase_url.rstrip("/")+"/rest/v1/"+OUTAGE_TABLE,headers=_sb_headers(),params={"select":"source,started_at,last_seen_at,reason","order":"started_at.desc","limit":"1000"}),4);r.raise_for_status();rows=r.json()
   except Exception as e:print("Source outage read failure:",exception_text(e)[:160]);rows=OUTAGES["rows"] or []
  OUTAGES.update(at=_t.monotonic(),rows=rows)
 out={}
 for x in OUTAGES["rows"]:
  a,b=_parse_minute(x.get("started_at")),_parse_minute(x.get("last_seen_at"))
  if a and b:out.setdefault(x.get("source"),[]).append((a,b+timedelta(minutes=1)))
 return out
SRC_COLORS={"Bisq":"#5b8def","Haveno":"#a47de0","BasicSwap":"#2fa89c","Eigenwallet":"#c8b46a"}
STATUS_LIVE_HOURS=2
STATUS_LIVE={"at":0.0,"data":None}
async def status_live(now=None):
 # Raw readings from the last STATUS_LIVE_HOURS closed hours plus the current one:
 # {source: {"minutes": set(datetime), "last": datetime|None}}. Cached 15 s.
 import time as _t
 if STATUS_LIVE["data"] is not None and _t.time()-STATUS_LIVE["at"]<=15:return STATUS_LIVE["data"]
 now=now or datetime.now(timezone.utc)
 start=now.replace(minute=0,second=0,microsecond=0)-timedelta(hours=STATUS_LIVE_HOURS)-timedelta(minutes=STATUS_FRESH_MINUTES)
 out={n:{"minutes":set(),"last":None} for n in SRC_NAMES}
 if _sb_ready():
  for h,src,u,b,m in await source_rows_between(start,now+timedelta(minutes=1)):
   d=out[src];d["minutes"].add(m)
   if (u or b) and (d["last"] is None or m>d["last"]):d["last"]=m
 STATUS_LIVE.update(at=_t.time(),data=out)
 return out
def status_coverage(rows,live=None,now=None,notes=None,outages=None):
 now=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
 now_m=now.replace(second=0,microsecond=0);hour0=now_m.replace(minute=0)
 floor=datetime.fromisoformat(STATUS_FROM+"T00:00:00+00:00")
 live=live or {}
 live_from=hour0-timedelta(hours=STATUS_LIVE_HOURS) if live else now_m
 # minutes with a reading per source per hour
 per={n:{} for n in SRC_NAMES}
 for x in rows or []:
  h=_parse_hour(x.get("hour"));n=x.get("source")
  if not h or n not in per or h<floor or h>=live_from:continue
  per[n][h]=max(0,min(60,int(x.get("readings") or 0)))
 # Hours with only no-offers notes from BasicSwap have no saved hourly row (that table needs a price), so count their connected minutes from the notes
 # themselves.
 for h in sorted({m.replace(minute=0) for m in (notes or ())}):
  if floor<=h<live_from and h not in per["BasicSwap"]:per["BasicSwap"][h]=covered_minutes(notes,h,h+timedelta(hours=1))
 for n,d in live.items():
  if n not in per:continue
  ms=d.get("minutes") or set();h=live_from
  while h<now_m:
   e=min(h+timedelta(hours=1),now_m)
   if h>=floor:per[n][h]=covered_minutes(ms,h,e)
   h+=timedelta(hours=1)
 def share(n,a,b):
  a=max(a,floor);total=int((b-a).total_seconds()//60)
  if total<=0:return None,0
  got=sum(v for h,v in per[n].items() if a<=h<b)
  return round(min(100.0,100*got/total),1),total
 # Minutes to leave out, per source and hour: time inside an outage of the source, up to the minutes that had no reading.
 out_min={n:{} for n in SRC_NAMES}
 for n in SRC_NAMES:
  touched={}
  for a,b in [(_parse_hour(a),_parse_hour(b)) for a,b in SOURCE_OFFLINE.get(n,())]+list((outages or {}).get(n,())):
   a=max(a,floor);b=min(b,now_m);h=a.replace(minute=0)
   while h<b:
    x=max(a,h);y=min(b,h+timedelta(hours=1));touched.setdefault(h,set()).update(range(int((x-h).total_seconds()//60),int((y-h).total_seconds()//60)));h+=timedelta(hours=1)
  for h,ms in touched.items():
   m=int((min(h+timedelta(hours=1),now_m)-h).total_seconds()//60);out_min[n][h]=min(len(ms),max(0,m-per[n].get(h,0)))
 def linked(n,a,b):
  # (connected minutes, minutes the source was open) from a to b.
  a=max(a,floor);total=max(0,int((b-a).total_seconds()//60));opn=total-sum(v for h,v in out_min[n].items() if a<=h<b)
  return min(opn,sum(v for h,v in per[n].items() if a<=h<b)),opn
 pct=lambda got,opn:None if opn<=0 else int(1000*got/opn)/10  # rounded down, so 100 means every minute
 out={"from":STATUS_FROM,"windows":{},"connected":{},"days":[],"now":{},"as_of":_hour_iso(now_m)}
 # The figures and the day boxes cover the same days: the last STATUS_DAYS, today included.
 first=max(floor,(now_m-timedelta(days=STATUS_DAYS-1)).replace(hour=0,minute=0))
 tot=[linked(n,first,now_m) for n in SRC_NAMES]
 out["connected"]={**{n:pct(*x) for n,x in zip(SRC_NAMES,tot)},"all":pct(sum(x[0] for x in tot),sum(x[1] for x in tot))}
 for key,delta in (("24h",timedelta(hours=24)),("7d",timedelta(days=7)),("30d",timedelta(days=30))):
  a=(now_m-delta).replace(minute=0)  # whole hours only, so archive hours are never split
  w={n:share(n,a,now_m)[0] for n in SRC_NAMES};w["minutes"]=share(SRC_NAMES[0],a,now_m)[1];out["windows"][key]=w
 d=first
 while d<now_m:
  e=min(d+timedelta(days=1),now_m);row={"day":d.strftime("%Y-%m-%d")}
  for n in SRC_NAMES:row[n]=share(n,d,e)[0]
  row["minutes"]=int((e-d).total_seconds()//60);day={n:linked(n,d,e) for n in SRC_NAMES}
  row["connected"]={n:pct(*x) for n,x in day.items()};row["offline"]={n:row["minutes"]-x[1] for n,x in day.items() if x[1]<row["minutes"]};out["days"].append(row);d+=timedelta(days=1)
 for n in SRC_NAMES:
  last=(live.get(n) or {}).get("last")
  out["now"][n]={"last_seen_s":None if last is None else max(0,int((now-last).total_seconds())-30)}  # minute-level: middle of the minute
 return out
def _price_reading_age(n,q):
 # Age of the reading the price is using right now for source n, however it arrived
 # (the Pi's upload or the site's own read of the source). Display only.
 for x in ((q or {}).get("quotes") or []):
  if not isinstance(x,dict) or str(x.get("provider"))!=n:continue
  ex=x.get("extra") if isinstance(x.get("extra"),dict) else {}
  a=cache_age_seconds(ex.get("supabase_observed_at") or x.get("timestamp"))
  return None if a is None else max(0,int(a))
 return None
def status_now_text(n,cov,q):
 b=(q or {}).get("benchmark") or {}
 inc={str(v.get("provider")) for v in (b.get("venue_contributors") or []) if isinstance(v,dict)}
 left={str(v.get("provider") if isinstance(v,dict) else v):(v.get("reason") if isinstance(v,dict) else None) for v in (b.get("outliers_excluded") or [])}
 age=((cov.get("now") or {}).get(n) or {}).get("last_seen_s")
 # Status always agrees with the price. A source the price is using shows as used, even when its latest reading came from the site's own read.
 if (n in inc or n not in SRC_NAMES) and (age is None or age>BRIDGE_FRESHNESS_SECONDS):
  r=_price_reading_age(n,q)
  if r is not None:age=r
  elif age is None:age=0
 if age is None or age>BRIDGE_FRESHNESS_SECONDS and n not in inc:
  seen="No reading in the last 2 hours" if age is None else ("No reading for "+(f"{age//60} min" if age<5400 else f"{age//3600} h"))
  return seen,"idle"
 seen="Last update under a minute ago" if age<60 else f"Last update {age//60} min ago"
 if n in inc:return seen+" · used in the price","ok"
 if n in left:return seen+(" · left out of the price (too far from the last price two sources agreed on)" if left[n]=="last_agreed" else " · left out of the price (no second source confirms it yet)" if left[n]=="no_agreed" else " · left out of the price (more than 5% from the middle of all sources)"),"warn"
 return seen+" · not in the price right now","warn"
def status_payload(q,cov):
 # THORChain and Morphit are read by the site itself and are listed only while they have a reading.
 own=[n for n in ("THORChain","Morphit") if any(isinstance(x,dict) and x.get("provider")==n and x.get("status")=="ok" for x in ((q or {}).get("quotes") or []))]
 now={n:dict(zip(("text","state"),status_now_text(n,cov,q))) for n in SRC_NAMES+tuple(own)}
 # A no-offers note only explains an idle row (BasicSwap answered, but gave no usable price).
 note=cov.get("basicswap_note")
 if note and now.get("BasicSwap",{}).get("state")=="idle":now["BasicSwap"]["note"]="no_offers";now["BasicSwap"]["note_kind"]=note.get("kind") or "empty"
 # A halt the network announces shows as the source being offline while it lasts.
 for n in set(paused_sources())|set(cov.get("offline_now") or ()):
  if now.get(n,{}).get("state")=="idle":now[n]["offline"]=True
 return {"as_of":cov.get("as_of"),"from":cov.get("from"),"connected":cov.get("connected"),"windows":cov.get("windows"),"days":cov.get("days"),"now":now}
async def _status_data():
 await refresh_if(quotes_stale,12)
 q=A.payload()
 try:rows=await source_history()
 except Exception as e:print("Status read failure:",exception_text(e)[:160]);rows=[]
 try:live=await status_live()
 except Exception as e:print("Status live read failure:",exception_text(e)[:160]);live=None
 try:notes=await basicswap_note_minutes()
 except Exception as e:print("BasicSwap note minutes failure:",exception_text(e)[:160]);notes=None
 outages=await source_outages()
 cov=status_coverage(rows,live,notes=notes,outages=outages)
 cov["offline_now"]=[n for n,x in outages.items() if any(datetime.now(timezone.utc)-b<=timedelta(minutes=5) for a,b in x)]
 try:cov["basicswap_note"]=await basicswap_note_latest()
 except Exception as e:print("BasicSwap note read failure:",exception_text(e)[:160])
 return q,cov
@app.get("/status")
async def status_page():
 # Status lives in the chart's panel; the old page address opens it there.
 return RedirectResponse("/#status",status_code=307)
# One upstream check a minute per server instance, however many requests arrive.
THOR_POOL={"at":0.0,"rec":None,"lock":asyncio.Lock()}
@app.get("/api/thorchain/xmr-pool")
async def thorchain_xmr_pool():
 # Readiness of THORChain's XMR pool, by the same check the price uses. "in_price" says whether it counts right now.
 if not s.thorchain_enabled:raise HTTPException(404,"not enabled")
 import time,thorchain_watch
 async with THOR_POOL["lock"]:
  if THOR_POOL["rec"] is None or time.time()-THOR_POOL["at"]>=60:
   async with httpx.AsyncClient(timeout=httpx.Timeout(8.0),follow_redirects=True,headers={"User-Agent":USER_AGENT}) as client:
    rec=dict(await thorchain_watch.fetch_price(client,[u.strip() for u in s.thornode_url.split(",") if u.strip()],s.thorchain_xmr_asset,s.thorchain_min_xmr))
   rec["in_price"]=bool(rec.get("usable"));rec["checked_at"]=ts()
   THOR_POOL.update(at=time.time(),rec=rec)
  return JSONResponse(THOR_POOL["rec"])
@app.get("/depth/history")
async def depth_history_json():
 # Market depth by day and source, for the site's own chart of it.
 days=await depth_history()
 if days is None:return JSONResponse({"notice":DATA_NOTICE,"days":[]},status_code=503,headers={"Cache-Control":"no-store"})
 if sum(bool(x["xmr"]) for x in days)<DEPTH_HIST_MIN_DAYS:days=[]
 return JSONResponse({"notice":DATA_NOTICE,"days":days},headers={"Cache-Control":"public, max-age=300, s-maxage=600, stale-while-revalidate=600"})
@app.get("/status.json")
async def status_json():
 q,cov=await _status_data()
 return JSONResponse(status_payload(q,cov),headers={"Cache-Control":"public, max-age=0, s-maxage=30, stale-while-revalidate=60"})
# Public information pages. Google Search Console ownership file. Keep it: removing it unverifies the site.
@app.get("/google48c3e6ed6237d80a.html",include_in_schema=False)
async def google_site_verification():return Response(content="google-site-verification: google48c3e6ed6237d80a.html",media_type="text/html",headers={"Cache-Control":"public, max-age=3600"})
PAGES_DIR=Path(__file__).with_name("pages")
def _page(name):
 html,csp=built_page(name,lambda:(PAGES_DIR/name).read_text())
 return HTMLResponse(html,headers={"Content-Security-Policy":csp,"Cache-Control":"public, max-age=300"+CDN_DAY})
@app.get("/robots.txt",include_in_schema=False)
async def robots():
 body="User-agent: *\nAllow: /\nDisallow: /quotes\nDisallow: /candles\nDisallow: /history\nDisallow: /sources/\nDisallow: /pool/\nDisallow: /depth/\nDisallow: /api/\n"
 return Response(content=body,media_type="text/plain",headers={"Cache-Control":"public, max-age=86400"+CDN_DAY})
@app.get("/methodology",response_class=HTMLResponse)
@app.get("/about",response_class=HTMLResponse)
async def methodology():return RedirectResponse("/",status_code=301)
@app.get("/list-venue")
@app.get("/list")
async def list_venue():return RedirectResponse("/terms",status_code=301)
@app.get("/terms",response_class=HTMLResponse)
async def terms():return _page("terms.html")
@app.get("/privacy",response_class=HTMLResponse)
async def privacy():return _page("privacy.html")
@app.get("/pages.css",include_in_schema=False)
async def pages_css():return Response(content=(PAGES_DIR/"pages.css").read_text(),media_type="text/css",headers={"Cache-Control":"public, max-age=86400"+CDN_DAY})
# Uptime monitors and link checkers ask for the headers only (HEAD). Every page answers them as it answers a visit.
for _route in app.routes:
 if "GET" in (getattr(_route,"methods",None) or ()):_route.methods.add("HEAD")
# Every fixed address on the site, for one_address_per_page().
PLAIN_PATHS={r.path for r in app.routes if "GET" in (getattr(r,"methods",None) or ()) and "{" not in r.path and not r.path.startswith("/lite")}
