# Raspberry Pi venue pusher

This project polls four zero-auth XMR venues from a Raspberry Pi: a local **BasicSwap** node, a local **Haveno** (RetoSwap) daemon over gRPC, the **Eigenwallet** makers, and an own no-DAO **Bisq** statsnode (`deploy/bisq-node/bisq_node_reader.py`). It pushes normalized XMR/USD and XMR/BTC snapshots to the cloud-hosted dashboard. The cloud converts BTC-denominated snapshots to USD using a decentralized BTC/USD rate: Haveno's implied rate and the own Bisq node's BTC/USD book, each a 10-minute median, averaged when within 5% (else the one closer to the last rate they agreed on), one alone or kept when they disagree used only within 10% of the last rate used and of BasicSwap's own dollar offers when it has any, never older than 30 minutes. No centralized exchanges are used. Snapshots are stored in Supabase.

Each venue is polled and pushed independently: one slow or broken upstream never skips the others, and every venue appears **exactly once** in `/quotes` (`pi_<venue>` in the cloud always holds a single displayed quote).

## Configure the cloud backend
Set **`BASICSWAP_INGEST_KEY`** to a long random secret (at least 32 random bytes). Keep it private. The backend accepts authenticated snapshots at:

```text
POST /api/ingest/basicswap
POST /api/ingest/eigenwallet
POST /api/ingest/haveno
POST /api/ingest/bisq
```

Authentication is accepted as either:

```http
Authorization: Bearer <BASICSWAP_INGEST_KEY>
```

or:

```http
X-API-Key: <BASICSWAP_INGEST_KEY>
```

The older `POST /api/basicswap/ingest`, `POST /api/eigenwallet/ingest`, `POST /api/haveno/ingest` and `POST /api/bisq/ingest` paths remain available as aliases. The direct localhost BasicSwap adapter stays disabled by default for cloud deployments (`BASICSWAP_ENABLED=false`).

## Configure the Raspberry Pi
1. Copy `basicswap_pusher.py` onto the Pi and install the project requirements (`pip install -r requirements.txt`), which include `httpx`.
2. Set the environment variables, replacing the values:
   ```bash
   export INGEST_URL="https://YOUR-SITE.example"
   export BASICSWAP_INGEST_KEY="THE-SAME-SECRET-AS-CLOUD"

   # Optional:
   export BASICSWAP_URL="http://127.0.0.1:12700/json/offers"
   export EIGENWALLET_URL="https://api.eigenwallet.org/api/list"
   export EIGENWALLET_ENABLED=true
   export HAVENO_ENABLED=true
   export POLL_INTERVAL_SECONDS=60
   ```
   `INGEST_URL` may be either the base site URL or a full ingest endpoint; the pusher trims any known ingest path and appends the per-venue path (`/api/ingest/basicswap`, `/api/ingest/eigenwallet`, `/api/ingest/haveno`, `/api/ingest/bisq`). Set any `<VENUE>_ENABLED=0` to skip that venue.
3. Run it:
   ```bash
   python3 basicswap_pusher.py
   ```

The pusher polls every 60 seconds with a 10-second timeout (local BasicSwap reads wait up to 90 seconds, since the node can be slow after a restart), follows redirects only to HTTPS on the same site, and logs one line per attempt per venue. An empty order book (`[]`), expired/revoked offers, an all-testnet registry, a one-sided Bisq book, unavailable Haveno tickers, and temporary local or cloud errors are logged and retried on the next interval without crashing. A failure on one venue never skips the others.

## Optional systemd unit
Adjust the paths and user, then install:

```ini
[Unit]
Description=BasicSwap XMR price pusher
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/chartxmr
EnvironmentFile=/home/pi/chartxmr/.env.pusher
ExecStart=/home/pi/chartxmr/.venv/bin/python /home/pi/chartxmr/basicswap_pusher.py
Restart=on-failure
RestartSec=10
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

Put `INGEST_URL` and `BASICSWAP_INGEST_KEY` in `.env.pusher` with restrictive permissions:

```bash
chmod 600 ~/chartxmr/.env.pusher
```

## How offers are normalized
BasicSwap's `/json/offers` endpoint returns a JSON array. Each offer has `coin_from`, `coin_to`, and `rate`, where `rate` is the amount of `coin_to` per one `coin_from`.

- Maker sends XMR, receives BTC: `rate` is already BTC/XMR. The offer is treated as an ask.
- Maker sends BTC, receives XMR: `rate` is XMR/BTC and is inverted to BTC/XMR. The offer is treated as a bid.
- `amount_from`/`amount_to` are used as a fallback when `rate` is missing.
- Expired and revoked offers are ignored.
- Only offers whose coins are exactly Monero/XMR and Bitcoin/BTC/XBT count; other pairs (for example Bitcoin Cash) are skipped.

The pusher applies the shared book rule (`book_rule()`): offers >50% from the book median (when ≥3 remain) and offers <0.5 XMR (when ≥2 larger remain on that side) are ignored, as are offers <0.1 XMR when any larger one remains on that side; a two-sided book with ≤5% overlap and best buy/sell at most 10% apart (`MAX_BOOK_WIDTH`) is required. For BasicSwap only, a book wider than that or with no buys left falls back to the average of its two lowest sell offers (same far/small filters; `price_basis: "sell_only"`; the source row shows no label, and About explains the rule); a crossed book is still skipped. When BasicSwap answers but its book gives no usable price (empty, one-sided, crossed or too wide) and no stablecoin book fills in, the pusher posts a price-free note (`{"note":"no_offers","kind":...}`) to the same endpoint; the cloud stores it as source `BasicSwap note` (never read as a reading) and /status.json marks BasicSwap's idle row with `note: "no_offers"`, so Status can tell an empty book from a lost connection. A read that times out or errors sends nothing, so the last good reading stands until it is 10 minutes old. BasicSwap also reports its own trouble as `{"error": ...}` inside an answer marked OK; that counts as a failed read, never as an empty book. The pusher also reads BasicSwap's XMR/USDT0 (Stable) and XMR/USDC (Arc) books (BasicSwap 0.19.4+, coins added with `bsx-addcoin stable` / `bsx-addcoin arc`; filtered POSTs with tickers `USDT0_STABLE` / `USDC_ARC`, `limit` 500, 8 s timeout, asked at most every 5 minutes (`BASICSWAP_DOLLAR_EVERY_SECONDS`, cached, never older than 15 minutes); any error leaves XMR/BTC untouched; if BasicSwap ignores the coin filter they turn off until restart; `BASICSWAP_DOLLAR_BOOKS=false` turns them off). A stablecoin book (each coin = $1) is sent as `dollar_books` only with ≥2 offers per side after the same filters and ≤10% wide (the cloud counts it next to an XMR/BTC reading only with ≥3 per side); the XMR/BTC fields are unchanged. The cloud takes BasicSwap's USD price as the median of its XMR/BTC reading (converted) and these books after dropping any >15% from their median (two books → average); its BTC price stays XMR/BTC only. With no XMR/BTC reading the pusher sends `XMR/USD` from the books alone, with no BTC price. `deploy/basicswap-books.sh` (read-only) shows each book. Every `liquidity` summary (all sources, built by `book_liquidity()`) also has `bucket_step_pct` 0.25, `bid_buckets`/`ask_buckets` (48 slices of XMR by distance from that book's middle) and `best_bid_off`/`best_ask_off`; Haveno and BasicSwap add their books' slices together. Display only (depth view), never used in the price. The cloud converts BTC/XMR to USD with a decentralized BTC/USD rate: Haveno's implied rate and the site's own Bisq node BTC/USD (middle of the median buy and median sell, ≥3 per side, ignoring offers >50% from the book's middle when ≥3 remain and offers <0.005 BTC when ≥3 larger remain on that side), each a 10-min median, averaged when within 5% (else the one closer to the last rate they agreed on); else the latest reading within 30 minutes, never older; no CEX feeds. If no BTC/USD rate is available, the cloud still accepts and aggregates BTC-only snapshots so the XMR/BTC reference and BTC candles continue uninterrupted. BasicSwap's local API port should never be exposed publicly.

## What the listed amounts are used for
Each summary carries how much XMR is listed at each distance from the source's own price. The site uses these totals for Market depth and for how much a source counts in the price: its share of the XMR listed within 5%, up to 40% (see "Reference" in the README).

It also carries the source's highest buy and lowest sell offer, one each for BTC and for US dollars where it has them: the price and the XMR amount, from offers of 1 XMR or more within 5% of the source's own price. Nothing about who posted an offer is sent. They are shown on the chart page and set no price.

## How Eigenwallet makers are found
`eigenwallet_makers.py` does what Eigenwallet's app does: it asks the app's default rendezvous points which makers are registered, connects to each maker and asks for its quote (price, smallest and largest swap) and version. Makers on the public list are asked too. A quote request carries no data, and nothing is reserved or traded. Everything goes through Tor, so it needs `tor` and `python3-cryptography`:

```bash
sudo apt install tor python3-cryptography
python3 eigenwallet_makers.py   # looks once and prints what it finds; sends nothing
```

A maker is asked about every 90 seconds, one with nothing to sell every 10 minutes, and one that doesn't answer less and less often. A maker that stops answering is dropped after 5 minutes. Without Tor, or when no maker answers, the public list is used as it is. `EIGENWALLET_DIRECT=false` turns this off.

## How Eigenwallet makers are normalized
Makers' own answers use the same units and pass the same rule. The public registry at `https://api.eigenwallet.org/api/list` returns a JSON array of makers. Each entry has `testnet`, `price` (satoshis per XMR) and swap limits.

- Makers with `testnet: true` (or `network` of `testnet`/`stagenet`) are skipped.
- Makers quoting `maxSwapAmount: 0` are skipped (no XMR available; Eigenwallet's app shows them as out of liquidity), and so are makers whose `version` is below 5.0.0 (the app treats those as incompatible). A missing field is not a reason to skip.
- `price` is divided by `1e8` to get BTC per XMR; an explicit `price_btc_per_xmr` or `price_unit` of `BTC/XMR` is respected.
- Makers more than 50% away from the maker median are ignored when at least three makers remain (meant to keep mistyped or spoofed entries out of the price and the stated capacity).
- Makers with `maxSwapAmount < 500,000` sats (0.005 BTC) are ignored when at least two larger makers exist.
- The venue quote is the **average of the two lowest asks**, since the registry lists only sellers.

## How Haveno books are normalized
Haveno is read exclusively from a local RetoSwap `haveno-daemon` over gRPC on `127.0.0.1` (`haveno_book.py`, `deploy/haveno/setup-haveno.sh`). The third-party `haveno.markets` ticker is not used. To run RetoSwap on its own machine, copy the existing `basicswap-pusher.service` to that machine's home folder and run `deploy/haveno/setup-sender.sh`: it installs a `haveno-pusher` service that sends Haveno only (`BASICSWAP_ENABLED=false`, `EIGENWALLET_ENABLED=false`).

- Offers >50% from the book median (when ≥3 remain) and offers <0.5 XMR (when ≥2 larger remain on that side) are ignored, as are offers <0.1 XMR when any larger one remains on that side. A book whose best buy is more than 5% above its best sell is skipped, as for Bisq and BasicSwap; the sides are always read as RetoSwap labels them.
- Haveno's `XMR/USD` price is the median of qualifying two-sided dollar markets (`USD`, `USDT-ERC20`, `USDT-TRC20`, `USDC-ERC20`, `DAI-ERC20`, each requiring ≥2 offers per side, best buy and best sell at most 10% apart (`MAX_BOOK_WIDTH`, shared with BasicSwap and Bisq) and within 15% of the median). Its `XMR/BTC` midpoint also needs ≥2 offers per side and the same 10% limit, because it sets the BTC/USD rate used for every BTC-priced source.
- Open-offer XMR liquidity (`within 5%` and total book) is summed across every valid two-sided Haveno market (qualifying dollar books + `XMR/BTC`), skipping any book that overlaps by more than 5%. Every other RetoSwap and BasicSwap market is then added to the depth slices only: thin dollar and BTC markets by the source's own price, government currencies by the European Central Bank's daily reference rates, other coins by the middle of their own offers.

## How Bisq offers are normalized
Bisq is read only from the site's own no-DAO `bisq-statsnode` (`deploy/bisq-node/bisq_node_reader.py`), using the same shared `book_rule()` (>50% far-offer filter, <0.5 XMR and <0.1 XMR small-offer filters, two-sided book with ≤5% overlap). The pusher's old `markets.bisq.network` poll is off by default (`BISQ_ENABLED` defaults to false) and the site ignores any Bisq push not tagged `feed=bisq-node`. When the node isn't reporting, Bisq is simply left out of the price.

The cloud stores all four bridge sources durably in Supabase (`source` = `BasicSwap` / `Eigenwallet` / `Haveno` / `Bisq`, `metadata.ingest_method` = `raspberry_pi_pusher`) and re-uses the last accepted quote for up to 600 seconds, so the same outlier rejection, fresh-vs-cached gating and `00:00 UTC` candle rules apply to Pi-pushed data as to the public adapters. A bridge quote is `persisted_by_ingest: true`, so it feeds the fresh benchmark and today's candle but never creates a duplicate aggregate snapshot.

## THORChain

THORChain is not read by the Pi. The site's server reads THORChain's public XMR pool and adds it to the price once the pool is `Available` and holds at least 10 XMR (XMR/BTC from the pool's RUNE ratio divided by the BTC pool's RUNE ratio; USD with the shared BTC/USD rate; usual 5% outlier check). Nothing needs to change on the Pi.
