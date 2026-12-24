-- ChartXMR: Supabase hardening + permanent daily candles
-- Paste the whole file into Supabase -> SQL Editor -> Run. Safe to run more than once.
-- The website talks to Supabase only with the service-role key, server-side.
-- Nobody using the public anon key can read or write these tables after this.

begin;

-- 1. Snapshot table (already exists; kept here so a fresh project also works)
create extension if not exists pgcrypto;
create table if not exists public.xmr_quote_snapshots (
  id uuid primary key default gen_random_uuid(),
  source text not null,
  pair text not null,
  price_btc_per_xmr numeric(30,16),
  price_usd_per_xmr numeric(30,10),
  btc_usd numeric(30,10),
  matched_offers integer not null default 0 check (matched_offers >= 0),
  parsed_price_count integer not null default 0 check (parsed_price_count >= 0),
  metadata jsonb not null default '{}'::jsonb,
  observed_at timestamptz not null default now(),
  inserted_at timestamptz not null default now()
);
create index if not exists xmr_quote_snapshots_source_observed_idx
  on public.xmr_quote_snapshots (source, observed_at desc);
create index if not exists xmr_quote_snapshots_pair_observed_idx
  on public.xmr_quote_snapshots (pair, observed_at desc);

-- 2. Permanent daily candles (one row per UTC day, written by the site)
create table if not exists public.xmr_daily_candles (
  day date primary key,
  open numeric(30,10) not null check (open > 0),
  high numeric(30,10) not null check (high > 0),
  low numeric(30,10) not null check (low > 0),
  close numeric(30,10) not null check (close > 0),
  first_at timestamptz,
  last_at timestamptz,
  snapshot_count integer not null default 0,
  source text not null default 'p2p',
  updated_at timestamptz not null default now(),
  check (low <= high)
);

create table if not exists public.xmr_daily_candles_btc (
  day date primary key,
  open numeric(30,16) not null check (open > 0),
  high numeric(30,16) not null check (high > 0),
  low numeric(30,16) not null check (low > 0),
  close numeric(30,16) not null check (close > 0),
  first_at timestamptz,
  last_at timestamptz,
  snapshot_count integer not null default 0,
  source text not null default 'p2p',
  updated_at timestamptz not null default now(),
  check (low <= high)
);

-- 3. Lock all tables down: RLS on and forced, no policies, no anon/authenticated access.
alter table public.xmr_quote_snapshots enable row level security;
alter table public.xmr_quote_snapshots force row level security;
alter table public.xmr_daily_candles enable row level security;
alter table public.xmr_daily_candles force row level security;
alter table public.xmr_daily_candles_btc enable row level security;
alter table public.xmr_daily_candles_btc force row level security;

-- Remove any policy that may have been added on these tables (they should have none).
do $$
declare p record;
begin
  for p in select policyname, tablename from pg_policies
           where schemaname = 'public' and tablename in ('xmr_quote_snapshots','xmr_daily_candles','xmr_daily_candles_btc')
  loop
    execute format('drop policy %I on public.%I', p.policyname, p.tablename);
  end loop;
end $$;

revoke all on table public.xmr_quote_snapshots from anon, authenticated;
revoke all on table public.xmr_daily_candles from anon, authenticated;
revoke all on table public.xmr_daily_candles_btc from anon, authenticated;
grant select, insert, update, delete on table public.xmr_quote_snapshots to service_role;
grant select, insert, update, delete on table public.xmr_daily_candles to service_role;
grant select, insert, update, delete on table public.xmr_daily_candles_btc to service_role;

commit;

-- 4. Optional housekeeping: raw snapshots older than 14 days are no longer needed
--    (closed days live in xmr_daily_candles). The site prunes them itself; this is only for doing it by hand.
-- delete from public.xmr_quote_snapshots where observed_at < now() - interval '14 days';

-- 5. Check: every table in the public schema and whether RLS is on.
--    Anything showing rls_enabled = false is readable with the public anon key.
select c.relname as table_name, c.relrowsecurity as rls_enabled, c.relforcerowsecurity as rls_forced,
       (select count(*) from pg_policies p where p.schemaname = 'public' and p.tablename = c.relname) as policies
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relkind = 'r'
order by rls_enabled, table_name;

-- Index for the daily cleanup (DELETE ... WHERE observed_at < cutoff)
create index if not exists xmr_quote_snapshots_observed_idx
  on public.xmr_quote_snapshots (observed_at);
