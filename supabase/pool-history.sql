-- Lets xmr_quote_snapshots hold two kinds of rows that carry no price: the Offer pool's
-- daily totals ('pool day') and BasicSwap's no-offers notes ('BasicSwap note').
-- Only needed on a database whose table limits source names or requires price_usd_per_xmr.
-- Every other row still needs a dollar price. No data is changed. Safe to run again.
begin;
alter table public.xmr_quote_snapshots alter column price_usd_per_xmr drop not null;
alter table public.xmr_quote_snapshots drop constraint if exists xmr_quote_snapshots_source_check;
alter table public.xmr_quote_snapshots add constraint xmr_quote_snapshots_source_check
  check (lower(source) in ('bisq','eigenwallet','haveno','basicswap','aggregate','pool day','basicswap note')) not valid;
alter table public.xmr_quote_snapshots drop constraint if exists xmr_quote_snapshots_usd_required;
alter table public.xmr_quote_snapshots add constraint xmr_quote_snapshots_usd_required
  check (price_usd_per_xmr is not null or lower(source) in ('pool day','basicswap note')) not valid;
commit;
