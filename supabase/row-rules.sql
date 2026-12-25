-- ChartXMR: which rows the snapshot and hourly tables accept
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once. No data is changed.
--  * a reading needs a dollar price or a bitcoin price (either is enough);
--  * BasicSwap's no-offers notes ('BasicSwap note') and saved Offer pool totals
--    ('pool day') carry no price;
--  * THORChain, Serai and Morphit are accepted next to the four sources in use.
begin;
alter table public.xmr_quote_snapshots alter column price_usd_per_xmr drop not null;
alter table public.xmr_quote_snapshots alter column price_btc_per_xmr drop not null;
alter table public.xmr_quote_snapshots drop constraint if exists xmr_quote_snapshots_source_check;
alter table public.xmr_quote_snapshots add constraint xmr_quote_snapshots_source_check
  check (lower(source) in ('bisq','eigenwallet','haveno','basicswap','thorchain','serai','morphit','aggregate','pool day','basicswap note')) not valid;
alter table public.xmr_quote_snapshots drop constraint if exists xmr_quote_snapshots_usd_required;
alter table public.xmr_quote_snapshots drop constraint if exists xmr_quote_snapshots_price_required;
alter table public.xmr_quote_snapshots add constraint xmr_quote_snapshots_price_required
  check (price_usd_per_xmr is not null or price_btc_per_xmr is not null or lower(source) in ('pool day','basicswap note')) not valid;
alter table public.xmr_hourly_sources drop constraint if exists xmr_hourly_sources_source_check;
alter table public.xmr_hourly_sources add constraint xmr_hourly_sources_source_check
  check (source in ('Bisq','Haveno','BasicSwap','Eigenwallet','THORChain','Serai','Morphit')) not valid;
commit;
