-- ChartXMR: permanent per-source hourly prices (Dec 2026)
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once.
-- One row per UTC hour per source (median of that hour's Pi readings, USD and
-- BTC). Feeds the chart's source overlay and the spread history in About, and
-- survives the 14-day pruning of raw xmr_quote_snapshots. The site fills it in
-- automatically (backfilling from Dec 3 2026 over the first ~30 minutes).
-- Service-role only; RLS forced.

begin;

create table if not exists public.xmr_hourly_sources (
  hour timestamptz not null,
  source text not null check (source in ('Bisq','Haveno','BasicSwap','Eigenwallet')),
  price_usd numeric(30,10) check (price_usd > 0),
  price_btc numeric(30,16) check (price_btc > 0),
  readings integer not null default 0,
  updated_at timestamptz not null default now(),
  primary key (hour, source),
  check (price_usd is not null or price_btc is not null)
);

alter table public.xmr_hourly_sources enable row level security;
alter table public.xmr_hourly_sources force row level security;

do $$
declare p record;
begin
  for p in select policyname from pg_policies
           where schemaname = 'public' and tablename = 'xmr_hourly_sources'
  loop
    execute format('drop policy %I on public.xmr_hourly_sources', p.policyname);
  end loop;
end $$;

revoke all on table public.xmr_hourly_sources from anon, authenticated;
grant select, insert, update, delete on table public.xmr_hourly_sources to service_role;

commit;
