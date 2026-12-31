# ChartXMR

Live site: https://www.chartxmr.com

> **Official site and code:** chartxmr.com and this repository are the only official ones. Copies run by others are not reviewed or endorsed, and may have been changed. ChartXMR has no app to install and never asks for a wallet seed, private key or password.

One Monero price, in USD and BTC (and converted to 29 other currencies), averaged from decentralized markets. Today those are **Bisq, RetoSwap (a Haveno network), Eigenwallet and BasicSwap**. THORChain joins once its XMR pool qualifies, Serai is planned, and [other markets are welcome](CONTRIBUTING.md#suggesting-a-source).

ChartXMR takes no prices directly from centralized exchanges. The offers it reads are not isolated from them, though (see [Common questions](#common-questions)). The price is worked out from open offers on decentralized markets. It can differ from prices elsewhere and isn't meant to match them.

No ads, no tracking, no accounts, and nothing loaded from other sites. [`/lite`](https://www.chartxmr.com/lite) works without JavaScript, for Tor Browser's Safest setting. The site is paid for by its maintainer and optional donations. No sponsorships, promotions or paid listings. Donations are the only money this site takes, and they never affect the price or which sources are included.

## Use it on your site
Free for any website, wallet or app, with no key and no sign-up. Full documentation: [chartxmr.com/developers](https://www.chartxmr.com/developers).

Both need `accept_terms=yes`, which means you have read and agree to all of the [API Terms](https://www.chartxmr.com/api-terms).

**Price API** (averaged USD and BTC price, plus 29 ECB-converted currencies):

```sh
curl "https://www.chartxmr.com/api/v1/price?accept_terms=yes"
```

**Embeddable chart:**

```html
<iframe src="https://www.chartxmr.com/embed?accept_terms=yes" title="Monero price chart by ChartXMR" width="100%" height="420" style="border:0" loading="lazy"></iframe>
```

It is a reference price, not one anyone has agreed to trade at. Credit ChartXMR with a link. Whoever uses it is responsible for that use, and ChartXMR is not liable for it.

This project is built with the help of AI coding tools. The maintainer directs the work and decides what is published, and the price rules are covered by automated tests.

## Scope
Indicative reference only. The price is not executable. ChartXMR is not an exchange, broker, swap, trading, custody or trade-routing service and does not execute transactions. Sources are markets whose offers can be read without an invite or a partnership. See the site's Terms and Privacy pages in `pages/`.

## How it runs

```text
Raspberry Pi (own nodes)                                Vercel (cloud)                 Browser
-----------------------------------------------         ------------------------       ---------
BasicSwap node  (127.0.0.1)       --\                    app.py (FastAPI)
Haveno daemon   (local gRPC)      ---> basicswap_pusher  /api/ingest/*  -> aggregate --> /quotes, /candles
Eigenwallet makers (through Tor)  --/                    Supabase (market data only)    dashboard.html
Bisq statsnode  (own node, no DAO) --> bisq_node_reader
```

Three of the four venues are read from ChartXMR's own nodes, which run on Raspberry Pi computers. Eigenwallet's makers are found at its public rendezvous points and asked for their quotes, as its own app does; its public maker list is the fallback.

| Venue | Where the Pi reads it | Pushed to |
|---|---|---|
| BasicSwap | Local BasicSwap node, `http://127.0.0.1:12700/json/offers` | `/api/ingest/basicswap` |
| Haveno (RetoSwap network) | Local `haveno-daemon`, full offer book over its gRPC API on 127.0.0.1 ([haveno_book.py](haveno_book.py), [deploy/haveno/](deploy/haveno/)) | `/api/ingest/haveno` |
| Bisq | Own Bisq statsnode (v1.10.13, DAO data skipped so it fits in Pi memory), read from its offer/trade dumps ([deploy/bisq-node/](deploy/bisq-node/)) | `/api/ingest/bisq` |
| Eigenwallet | The makers themselves, through Tor (`eigenwallet_makers.py`); fallback: `https://api.eigenwallet.org/api/list` | `/api/ingest/eigenwallet` |

- `basicswap_pusher.py` reads Eigenwallet about every 30 seconds (`POLL_INTERVAL_SECONDS=30` on the Pi) and BasicSwap at most every 60. Haveno is read from its local daemon every 10 seconds and sent when its price changes, otherwise about every 45 seconds. Venues are read one at a time. One failing venue never skips the others. Its old public-Bisq poll (markets.bisq.network) is off by default, and the site accepts Bisq only from the own node; when the node isn't reporting, Bisq is left out.
- `deploy/bisq-node/bisq_node_reader.py` reads the Bisq node's data and sends it when the price changes (at least 10 seconds apart), otherwise about every 45 seconds. It sends nothing if the node's data is stale.
- Every push is authenticated with the shared ingest key (`Authorization: Bearer` or `X-API-Key`).
- The Vercel app aggregates the pushes, stores market data in Supabase, and serves the dashboard.

Venues can share a machine, so one outage can remove several together. The site then shows that fewer sources are reporting, and computes the reference from whatever is still reporting.

## How the reference is calculated
The About panel on the site has the full, user-facing explanation. In short:

| Source | Offers used for the dollar price | Price in the BTC view |
|---|---|---|
| Bisq | XMR/BTC, converted | its XMR/BTC offers |
| Eigenwallet | XMR/BTC (sell offers only), converted | its XMR/BTC offers |
| BasicSwap | XMR/BTC, converted, plus USDT0 and USDC when each has at least 3 offers per side; the median of those readings | its XMR/BTC offers |
| RetoSwap (Haveno) | USD, USDT, USDC and DAI; the median of the markets that qualify | its XMR/BTC offers |
| THORChain (not live yet) | its XMR and BTC pools as XMR/BTC, converted | the same pool ratio |

Each source's price is this project's own calculation from the open offers it receives. It is not a price set or published by the source.

Each dollar stablecoin counts as $1. "Converted" means multiplied by the BTC/USD rate described below.

- **Per venue:** the midpoint of best bid and best sell, used only with a two-sided book (up to 5% overlap tolerated, where the best buy is above the best sell; best buy and best sell at most 10% apart, the same limit for BasicSwap, Bisq and each Haveno market). When BasicSwap's best buy and best sell are more than 10% apart, or it has no buys, its price is the average of its two lowest sell offers, so it stays in. BasicSwap's USD price also counts its XMR/USDT0 (Stable) and XMR/USDC (Arc) books (BasicSwap 0.19.4+), each stablecoin = $1, by the Haveno dollar-market rule: a book needs ≥2 offers per side (≥3 per side when BasicSwap also has an XMR/BTC reading) and best buy/sell ≤10% apart, books >15% from the median of BasicSwap's books are dropped, and its USD price is the median of the rest (XMR/BTC converted with the BTC/USD rate counts as one book; two books → their average). Its BTC price is its XMR/BTC reading only; with no usable XMR/BTC book it reports USD only. Eigenwallet lists only asks, so it uses the average of its two lowest maker asks, ignoring dust-size makers (< 0.005 BTC max swap when ≥2 larger makers exist). Makers quoting a max swap of 0 (no XMR available) or running a version below 5.0.0 (which Eigenwallet's own app treats as incompatible) are left out entirely. All four sources ignore offers more than 50% from that source's middle (when ≥3 offers remain); Bisq, Haveno and BasicSwap also ignore offers under 0.5 XMR (when ≥2 larger offers remain on that side), and an offer under 0.1 XMR never counts while a larger one is on its side.
- **THORChain:** read on the site's server from a public THORNode (`THORNODE_URL`, comma-separated fallbacks; default Liquify gateway, then thornode.thorchain.network, then api.redacted.money). Its XMR pool joins the price only while its status is `Available`, it holds at least 10 XMR (`THORCHAIN_MIN_XMR`), and THORChain reports trading open on both the Monero and Bitcoin chains. Price: XMR/BTC = (pool RUNE ÷ pool XMR) ÷ (BTC pool RUNE ÷ BTC pool BTC), converted to USD with the same BTC/USD rate as the other BTC sources; the 5% outlier check applies like any other source. It is a pool priced partly by arbitrage, not posted offers: once it counts, its part of Market depth is how much XMR the pool can buy or sell before its own price has moved that far. Until it qualifies it has no price here; the source list shows it as "Coming soon", and once there is a pool, how much XMR it holds out of the 10 (`thorchain_pool` in `/quotes`, checked every 15 seconds while the site is in use). `/api/thorchain/xmr-pool` shows its current status.
- **Outliers:** with three or more venues reporting, a venue more than 5% from the median is left out (checked independently in USD and BTC). If that leaves only one, it counts on its own, by the rule below.
- **Fewer than three venues:** a median can't show which one is wrong, so the check is the last price that two or more venues agreed on (`checked_sources()` in `app.py`). Two venues up to 5% apart both count; further apart, only the one closer to that price can count. A venue that counts on its own, either way or as the only one left of three or more, must be within 10% of it; otherwise there is no price. With no agreed price on record, one venue alone, or venues that all disagree, give no price. A price set by one venue never becomes the last agreed price, so it can't be walked away from it step by step. USD and BTC are checked separately. The price API (and so the embedded chart's live price) is stricter: it gives a price only when at least two venues count and, with exactly two, only when they are within 5% of each other.
- **A failed read is not a missing venue:** if the server can't read a venue's saved reading, or is paused partway through a round, that round gives no price. The last price stays, with its own time, until the next round.
- **Reference:** a weighted average of the remaining venues (`weighted_price()` in `app.py`). A venue's weight is its share of all the XMR listed, buy and sell together, within 5% of the venues' plain average. No venue gets more than 40%; what is over goes to the others by size. With two venues each counts for half, and if the listed amount of any venue can't be read, all count equally. The weights are worked out again each time the price is, separately for USD and BTC, and `/quotes` lists them (`weight`, `weight_btc`). Before December 30, 2026 every venue counted equally, and bars saved until then keep that price. A venue with no fresh reading in the last 10 minutes is left out. Saved candles keep the price as recorded, so a day when a venue was down reflects only the venues that were reporting.
- **Status:** the footer's Status panel shows connected minutes divided by the minutes a source was open, over the last 30 days (UTC, today included; the record starts Dec 6, 2026), for each source and for all of them together (minutes are added up, not percentages). A minute counts when a reading from the last 10 minutes was held. Outages of a source itself are saved in `xmr_source_outages` while they last: RetoSwap's network reports a trading halt, or Eigenwallet's maker list gives no answer, a server error or an empty list to both the node and the site. Earlier ones are listed in `SOURCE_OFFLINE` in `app.py`. Only minutes without a reading inside an outage are left out. Every other gap counts. `/status.json` carries the same figures (`connected`) and the plain record of the last 24 hours, 7 days and 30 days with nothing left out (`windows`).
- **BTC/USD conversion:** two readings of decentralized markets, each the median of its last 10 minutes: the rate implied by Haveno's own offers (USD price ÷ BTC price; its XMR/BTC book needs ≥2 offers per side) and the BTC/USD offers read by the site's own Bisq node (the middle of its median buy and median sell, with ≥3 offers per side, ignoring offers more than 50% from the book's middle when ≥3 remain and offers under 0.005 BTC when ≥3 larger ones remain on that side). Averaged when within 5% of each other; further apart, the one closer to the last rate the two agreed on (with none on record, neither). With only one of the two, or one kept because they disagree, its rate is used only within 10% of the last rate used (up to 24 hours old) and of the rate in BasicSwap's own offers (dollar price ÷ BTC price), when it has dollar offers; after an hour without a used rate, BasicSwap's offers alone decide. If it fails, BTC-priced readings count in BTC only. With neither in 10 minutes, the latest reading within 30 minutes, under the same check; never older. BTC-priced readings are converted with the current rate each time the price is worked out, so every source uses the same one. No exchange rate is used. If no BTC/USD rate is available, pure XMR/BTC ingest and the BTC chart continue running without interruption.
- **Currencies:** the price is worked out in USD and BTC only. The other 29 are the dollar price times the European Central Bank's daily reference rate (`xmr_fx_rates`, read once per working day; the last rate stays over weekends and holidays, for up to 10 days). A daily bar uses that day's rate. Nothing from a converted price reaches the price itself.
- **BTC view:** the average of the venues' own XMR/BTC prices, with its own checks (the same rules). A venue without a dollar price, or left out of the dollar price, still counts here. It is never converted from dollars; when no venue has a BTC price, none is shown.
- **Hourly archive:** each source's median price per UTC hour, and the number of minutes that had a reading, are saved in `xmr_hourly_sources` (from Dec 3 2026; Bisq only from the site's own node). Status is worked out from the minutes. The prices are not shown on the site.
- **Chart history:** daily bars from 2016 through November 30, 2026 come from Bisq's public trade history (converted with Bisq's own BTC/USD trades) and are bundled permanently in `static/bisq-history.json` (SHA-256 verified, zero runtime dependency on `markets.bisq.network`). The site also recorded readings on December 1 and 2, 2026, while its sources and method were still changing; those are not shown. From December 3, 2026 each daily bar opens at the previous close and tracks the high, low and close of the live four-venue price (a reading more than 20% from that day's median counts only when it holds, meaning it is within 20% of the median of the readings up to 15 minutes either side, with at least 10 of them; closed days require ≥20 UTC hours of coverage). These bars are recorded live, one day at a time. No public archive of these offers is known, so this history could not be rebuilt later.

## Common questions

**Is this really independent of exchanges?** Not fully, and it doesn't claim to be. ChartXMR's own code never asks an exchange for a price. The offers it reads are posted by people and by automated sellers, and their prices can follow exchange prices. Eigenwallet's maker software can take a market price from a feed such as Kraken's and add a markup. Bisq and Haveno let users price an offer as a percentage of a market rate, and the Bisq and Haveno software that ChartXMR's nodes run fetches that rate from those networks' own price servers, which draw on exchanges. Those offers are counted like any other. The chart shows what people are asking and bidding on decentralized markets. It doesn't claim that those prices form in isolation.

**Is ChartXMR itself decentralized?** No. The markets it reads are. The site is one website run by one operator, so you are trusting its nodes and its code. The code is public so the method can be checked.

**Why is the price different from an exchange?** It is worked out from different offers. One source is sell-only, books can be thin, and dollar prices depend on a BTC/USD rate that also comes from decentralized offers.

**How is Eigenwallet priced without buy offers?** The two lowest sell offers are averaged. Makers with nothing to sell, an incompatible version, a very small limit (when at least two larger makers exist) or a price more than 50% from the maker median are left out. Being sell-only, its price can sit above a midpoint, which can raise the average.

**What is Market depth measured from?** The price, the same number as on the chart. The price averages the sources, so some offers to sell can be below it and some offers to buy above it; those are better than any price in the first row and are counted there. Buy offers are on the left and sell offers on the right, in rows of 0.5%, closest to the price at the top: the distance is in the middle, the same for both sides. Tapping a row shows its price range and each source's part. All bars share one scale. Eigenwallet lists XMR only for sale, and its sizes are maximums, not fixed offers. Once THORChain counts, its part is how much XMR its pool can buy or sell before the pool's own price has moved that far, before fees.

**Is the Market depth total real liquidity?** It is what is listed, not a guarantee. Eigenwallet's part is each maker's largest single swap, the same XMR may be listed on more than one source or against more than one coin (RetoSwap lets one maker back up to 15 offers with the same funds), and this site doesn't verify that an offer can be filled.

**What if someone posts a fake offer?** Offers under 0.5 XMR and offers far from the rest are ignored when enough others remain, a tiny offer never counts beside a larger one, a book that is too wide or overlaps by more than 5% isn't used, and with three or more sources a source more than 5% from the median is left out. A source that counts on its own must also be close to the last price that two sources agreed on. Listing more XMR gives a source more weight, but never more than 40% (half with two sources). These rules are meant to limit manipulation. They can't rule it out: these markets can be small, and a few offers can still move the price.

**How is a THORChain pool priced?** A pool has no offers. It holds two coins, and its price is the ratio between them, so ChartXMR divides RUNE per XMR by RUNE per BTC. A small pool can be moved by a small trade until traders correct it, which is why the pool must hold at least 10 XMR before it counts. The pool leaves the price when trading is halted, and the 5% check applies to it like any other source.

**What is the weakest point?** The BTC/USD rate. Most sources quote XMR in BTC, and the rate comes from RetoSwap's and Bisq's offers. When only one of them reports, or they disagree and one is kept, an error in that rate moves every converted dollar price together, and comparing the sources can't reveal it. Such a rate must be within 10% of the last one used and of BasicSwap's own dollar offers, when it has any, so a smaller error can still pass. The BTC view is not affected.

**Does every source count the same?** No. A source counts by how much XMR it has listed near the price, so a small book moves the price less than a large one. The 40% limit keeps one large book from deciding the price. Listed is not the same as filled: amounts can't be verified, and Eigenwallet's are maximums.

## Files
- `app.py`: FastAPI app with venue adapters, aggregator, daily candles, Supabase persistence, endpoints and security headers.
- `dashboard.html`: the chart (TradingView Lightweight Charts, served from this site) and About panel.
- `pages/`: Terms, Privacy, API Terms, API and embed pages.
- `basicswap_pusher.py`, `haveno_book.py`: Pi-side pusher and Haveno gRPC reader (`haveno_grpc/` stubs are generated on the Pi, not committed).
- **Chart tools (in the browser only):** zones, trend channels, measurements, Fibonacci retracements and extensions (worked out on the log scale), a magnet that places points on wick tips, and moving averages of the closing price at any length from 2 to 1,000 bars, kept separately for each time frame and drawn in blue, from light for the shortest to dark for the longest. They use the bars on screen, never change the price, and stay on the visitor's device.
- **Depth view:** each source's Pi summary also carries XMR per 0.25% slice of distance from that source's middle, out to 12% (`bid_buckets`/`ask_buckets`), plus its best buy and sell as offsets (offers ≥0.5 XMR when ≥2 exist). Besides these totals, one highest buy and one lowest sell offer (price and XMR amount only) leave the Pi for BTC and for US dollars, from offers of 1 XMR or more within 5% of the source's own price (`top`); no other single offer does. The site shows the highest buy and lowest sell across the sources in the price, read in the last 3 minutes and within 5% of the price, from BTC offers only: dollar offers are a separate market with its own payment methods and prices (`benchmark.top_offers`). They set no price, and the two can overlap because the sources are separate markets. Open offers in every currency and of every size are counted, not only the BTC and dollar offers that set the price: government currencies are converted with the European Central Bank's daily reference rates (read by the Pi every 6 hours), and any other coin is placed from the middle of its own offers, so it is left out when it has only buyers or only sellers, or no usable middle. The site lines the slices up against the price in 0.5% rows out to 5%, buys below it and sells above it (a sell below the price or a buy above it goes in the first row) (`benchmark.depth`), for sources in the price, and shows them in the Depth view. Eigenwallet sizes are each maker's largest single swap, which Eigenwallet's maker software limits to the XMR the maker has available ("up to"); they are measured from Eigenwallet's own price (its two lowest asks), since it has no middle. A THORChain pool has no offers: `pool_liquidity()` in `thorchain_watch.py` works out how much XMR it trades per slice from the pool's size. Nothing here feeds the price.
- `deploy/`: Pi setup scripts and systemd units (BasicSwap check, Haveno, Bisq node, Tor outbound proxy, and read-only Tor v3 `.onion` Hidden Service in `deploy/onion/`).
- `static/`: icons, bundled TradingView Lightweight Charts (SHA-256 verified), and bundled pre-launch Bisq daily history (`bisq-history.json`).
- `deploy/backup-candles.py`: saves a daily copy of the site's own candles from the public `/candles` address (no key needed; `--install` runs it every day).
- `deploy/backup-history.py`: saves a daily copy of every permanent table (bars, hourly prices by source, daily Market depth, outage records) on a machine that already sends prices, with the key it already has (`sudo`, `--install` runs it every day). A copy with fewer rows never replaces a fuller one.
- `supabase/`: SQL for source outages (`source-outages.sql`), times without a price (`api-outages.sql`), daily Market depth by source (`daily-depth.sql`), the bank's daily rates (`currency-rates.sql`), the snapshot, permanent 1-hour candle (`hourly-candles.sql`), and permanent daily-candle tables (row-level security forced, service-role only).
- `vercel.json`, `api/index.py`: Vercel entry point and the edge rule that refuses break-in probes.
- `.github/workflows/price-alarm.yml`: checks `/health` and fails when there is no price, which GitHub reports to the repository's owner. It is scheduled every 10 minutes, but GitHub can start scheduled runs hours late, so use an uptime monitor on `/health` for quick alerts.
- `tests/`: price-math tests. Run `python3 -m pytest -q` (after `pip install -r requirements.txt pytest`) before changing any price rule.
- `CONTRIBUTING.md`, `SECURITY.md`, `TRADEMARKS.md`, `THIRD_PARTY_NOTICES.md`: contributing, reporting a security problem, name and logo, third-party licenses.

## Endpoints
- `/`: interactive dashboard
- `/lite` (`/lite/{30d,90d,1y,all}`, `/lite/btc/{30d,90d,1y,all}`): server-rendered no-JS SVG view for Tor Browser "Safest" mode
- `/quotes`: current venue quotes, reference, and spread / open-offer depth summary
- `/candles?unit=usd|btc|eur|...`: daily candles; a converted unit starts at the bank's first rate for it
- `/depth/history`: Market depth by day and source, the middle of each day's readings, once 30 days are saved that count offers in every currency (empty until then)
- `/health`: for uptime monitors. 200 while the price API has a dollar price and a reading under 5 minutes old, otherwise 503
- `/api/v1/price`: public price feed, the averaged price only (USD, BTC, the dollar price in other currencies, source names, time)
- `/api/v1/status`: whether the price API has a price, how old it is, how many sources are in it, the version of the method, and past times without a price
- `/api/v1/openapi.json`: both addresses described for software (OpenAPI 3.1, `pages/openapi.json`)
- `/embed` (`?unit=usd|btc|eur|...&tf=1d|1w|1m|3m|1y&style=bars|candles`): chart that other sites may embed
- `/developers`: how to use either one, and what the price is and isn't
- `/terms`, `/privacy`
- `/api/backup`, `/api/backup/{table}/{month}`: the permanent tables, for the backup script only (needs the ingest key)
- `POST /api/ingest/{basicswap,eigenwallet,haveno,bisq}`: authenticated Pi ingest (aliases `/api/<venue>/ingest`)

`/api/v1/price` and `/embed` are open to other sites and apps under the API Terms, and `/api/v1/status` to anyone. The other read endpoints exist to run this site's chart and are not offered as a public data feed.

## Configuration
Cloud (Vercel environment): `BASICSWAP_INGEST_KEY` (long random secret), optional `HAVENO_INGEST_KEY` (a second secret: once set, `/api/ingest/haveno` takes only that one, so the machine that sends Haveno can't send any other source; put the same value in that machine's `HAVENO_INGEST_KEY`, or in its `BASICSWAP_INGEST_KEY` if Haveno is all it sends), `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SITE_URL`, and optional `ONION_URL` (emits `Onion-Location` on HTML pages for Tor Browser). See [.env.example](.env.example).

Pi: `INGEST_URL` and the same `BASICSWAP_INGEST_KEY`, plus `HAVENO_GRPC` / `HAVENO_API_PASSWORD` for the Haveno daemon and `POLL_INTERVAL_SECONDS`. Keep keys in root-only environment files, never in the repository. Never expose the local BasicSwap or Haveno API ports publicly. More detail is in [BASICSWAP_PUSHER.md](BASICSWAP_PUSHER.md) and the scripts in `deploy/`.

`requirements.txt` holds the exact version of every package, so a deploy never picks up a new release by itself. The packages needed directly, and why `opentelemetry-api` stays below 1.46, are in `requirements.in`.

**Floods.** The main page and every other fixed page are served from the CDN's copy, which is replaced on each deploy. Every page has one address. A made-up query (`/candles?x=1`) is redirected to the plain one, which the CDN already holds, so it can't make the server build and send the page again (`clean_query()` in `app.py`). `vercel.json` refuses common break-in probes such as `/wp-admin` and `/.env` before they reach the server.

## Running your own copy
You can run a modified copy under the license below. Before you publish it:

- Replace the name, logo, icons, donation address and contact, and write your own Terms and Privacy pages.
- Set `SITE_URL` to your own address, so your requests to other services don't identify themselves as ChartXMR, and remove the Google verification route in `app.py`.
- Use your own database and ingest key, and your own nodes or sources. Don't use chartxmr.com's endpoints as your data source.
- Link to your version's source code where users can find it, keep the existing copyright and license notices, and state that you changed the code and when. AGPL-3.0 requires this.
- Follow the terms of any source you read and the laws that apply to you, including financial, privacy, tax and sanctions rules. You are responsible for your own copy.

A new copy starts with the bundled Bisq history only; ChartXMR's recorded bars from December 3, 2026 are not in this repository.

## Contact
[@chartxmr on X](https://x.com/chartxmr).

## License
The code is licensed under the [GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0-only). If you run a modified version for others over a network, the license requires you to offer them its source code. There is no warranty.

**Use the code at your own risk.** To the fullest extent the law allows, the creator and contributors of ChartXMR are not liable for anything that you or anyone else does with this code, or for any loss, damage or claim that comes from copying, changing, running, sharing or selling it. Sections 15 and 16 of the license set out the full terms.

ChartXMR shows prices for reference only. Nothing in this repository is financial, legal or tax advice, and nothing here places trades or holds funds.

The ChartXMR name and logo (`static/logo-mark.png`, `static/link-card.png`, the `static/icon-*`, `static/favicon*` and `static/apple-touch-icon.png` files) are not covered by that license; see [TRADEMARKS.md](TRADEMARKS.md). Third-party components keep their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

ChartXMR is not affiliated with the Monero Project or any source it reads.

## Status
Beta. Live since early December 2026. Venue availability, offer parsing and the calculation can change or be wrong; treat every figure as an estimate and validate before relying on it.
