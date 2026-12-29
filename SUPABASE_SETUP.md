# Supabase persistence setup

1. In Supabase SQL Editor, run:
   - `supabase/hardening-2026-12.sql` (creates `xmr_quote_snapshots`, `xmr_daily_candles`, and `xmr_daily_candles_btc` with forced RLS, service-role only)
   - `supabase/source-hourly.sql` (permanent hourly record per source: its price, and the minutes that had a reading, used for Status; the site fills it in automatically)
   - `supabase/currency-rates.sql` (the European Central Bank's daily rates, used to show the price in other currencies; the site fills it in automatically)
   - `supabase/fx-daily-candles.sql` (no longer used)
   - `supabase/hourly-candles.sql` (creates permanent 1-hour USD + BTC archive `xmr_hourly_candles` with forced RLS and backfills closed hours since `2026-12-03`)
   - `supabase/source-outages.sql` (outages of a source itself, left out of the Status figure; the site fills it in automatically)
   - `supabase/api-outages.sql` (times the price API had no dollar price, shown in `/api/v1/status`; the site fills it in automatically)
   - `supabase/daily-depth.sql` (Market depth by day and source, the middle of each day's readings; the site fills it in automatically)
   - `supabase/row-rules.sql` (which rows the tables accept: a dollar or bitcoin price, or a note without one; run it after the files above)
   - `supabase/lockdown-defaults-2026-12.sql` (removes public access from everything else in the database)
2. In Vercel Project Settings → Environment Variables, set:
   - `SUPABASE_URL`: your project URL
   - `SUPABASE_SERVICE_ROLE_KEY`: the service-role secret (server-side only; never put it in browser code or Pi pusher config).
3. Redeploy Vercel after adding the environment variables.
4. The pusher and Bisq node reader continue to use `BASICSWAP_INGEST_KEY` (see README for a separate Haveno key). On each accepted snapshot (`/api/ingest/{basicswap,eigenwallet,haveno,bisq}`) the Vercel endpoint writes the quote to its temporary SQLite cache and inserts a durable row into `public.xmr_quote_snapshots`. If a Supabase write fails, the server still uses the reading; Eigenwallet, Haveno and Bisq return HTTP 503 so the pusher sends it again; BasicSwap returns 200 with `persisted: false`, keeps the reading in memory, and its next push is saved as usual.

Rows retain the BTC/XMR price, converted USD price, decentralized BTC/USD conversion rate, offer counts and metadata. `observed_at` is the timestamp received by the API. Do not expose the service-role key to clients.

Automatic retention: once per UTC day (`p2p_daily_maintenance()`), closed daily bars (`xmr_daily_candles`, `xmr_daily_candles_btc`) and closed 1-hour bars (`xmr_hourly_candles`) are finalized, and raw `xmr_quote_snapshots` rows older than 14 days are automatically pruned.

Backup: `deploy/backup-history.py` saves every permanent table as one JSON file per table and month, on a machine that already sends prices. To load a file back, paste its `rows` list into the SQL Editor in place of `[...]`; rows that are already there stay as they are:

```sql
insert into public.xmr_daily_candles
select * from jsonb_populate_recordset(null::public.xmr_daily_candles, '[...]'::jsonb)
on conflict do nothing;
```
