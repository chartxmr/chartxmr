-- ChartXMR: Permanent 1-hour (1H) P2P candles + BTC daily candles (December 2026)
-- Paste this whole file into Supabase -> SQL Editor -> Run. Safe to run more than once.
--
-- What this does:
--   1. Ensures xmr_daily_candles_btc exists (idempotent, if not already created).
--   2. Creates xmr_hourly_candles (1-hour USD + BTC OHLC bars, ~1.3 MB/year) so
--      intraday P2P history (1H / 4H / 12H) is preserved permanently before raw
--      xmr_quote_snapshots older than 14 days are pruned.
--   3. Forces Row-Level Security (service_role only; zero public anon access).
--   4. Backfills all closed UTC hours since 2026-12-03 00:00 UTC from existing
--      aggregate snapshots (with a 20% daily median outlier filter).

begin;

-- 1. Permanent daily P2P XMR/BTC candles (idempotent)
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

-- 2. Permanent 1-hour P2P candles (USD + BTC in one compact row per UTC hour)
create table if not exists public.xmr_hourly_candles (
  hour timestamptz primary key,
  open numeric(30,10) check (open is null or open > 0),
  high numeric(30,10) check (high is null or high > 0),
  low numeric(30,10) check (low is null or low > 0),
  close numeric(30,10) check (close is null or close > 0),
  open_btc numeric(30,16) check (open_btc is null or open_btc > 0),
  high_btc numeric(30,16) check (high_btc is null or high_btc > 0),
  low_btc numeric(30,16) check (low_btc is null or low_btc > 0),
  close_btc numeric(30,16) check (close_btc is null or close_btc > 0),
  first_at timestamptz,
  last_at timestamptz,
  snapshot_count integer not null default 0 check (snapshot_count >= 0),
  source text not null default 'p2p',
  updated_at timestamptz not null default now(),
  check (open is not null or open_btc is not null),
  check (low is null or high is null or low <= high),
  check (low_btc is null or high_btc is null or low_btc <= high_btc)
);

-- 3. Lock down RLS: service-role only, zero anon/authenticated access
alter table public.xmr_daily_candles_btc enable row level security;
alter table public.xmr_daily_candles_btc force row level security;
alter table public.xmr_hourly_candles enable row level security;
alter table public.xmr_hourly_candles force row level security;

do $$
declare p record;
begin
  for p in select policyname, tablename from pg_policies
           where schemaname = 'public' and tablename in ('xmr_daily_candles_btc', 'xmr_hourly_candles')
  loop
    execute format('drop policy %I on public.%I', p.policyname, p.tablename);
  end loop;
end $$;

revoke all on table public.xmr_daily_candles_btc from anon, authenticated;
revoke all on table public.xmr_hourly_candles from anon, authenticated;
grant select, insert, update, delete on table public.xmr_daily_candles_btc to service_role;
grant select, insert, update, delete on table public.xmr_hourly_candles to service_role;

-- 4. Backfill all closed UTC hours from 2026-12-03 00:00 UTC up to the current hour
with raw as (
  select
    observed_at,
    (observed_at at time zone 'utc')::date as d,
    date_trunc('hour', observed_at at time zone 'utc') at time zone 'utc' as hr,
    case when price_usd_per_xmr > 0 then price_usd_per_xmr::numeric(30,10) end as u,
    case when price_btc_per_xmr > 0 and price_btc_per_xmr < 1 then price_btc_per_xmr::numeric(30,16) end as b
  from public.xmr_quote_snapshots
  where source = 'aggregate'
    and observed_at >= '2026-12-03T00:00:00Z'::timestamptz
    and observed_at < date_trunc('hour', now())
),
day_med as (
  select
    d,
    percentile_cont(0.5) within group (order by u) as med_u,
    percentile_cont(0.5) within group (order by b) as med_b
  from raw
  group by d
),
clean as (
  select
    r.observed_at,
    r.hr,
    case when r.u is not null and m.med_u is not null and r.u between m.med_u * 0.8 and m.med_u * 1.2 then r.u end as u,
    case when r.b is not null and m.med_b is not null and r.b between m.med_b * 0.8 and m.med_b * 1.2 then r.b end as b
  from raw r
  join day_med m using (d)
),
hr_raw as (
  select
    hr,
    (array_agg(u order by observed_at asc) filter (where u is not null))[1] as u_first,
    max(u) as u_high,
    min(u) as u_low,
    (array_agg(u order by observed_at desc) filter (where u is not null))[1] as u_close,
    (array_agg(b order by observed_at asc) filter (where b is not null))[1] as b_first,
    max(b) as b_high,
    min(b) as b_low,
    (array_agg(b order by observed_at desc) filter (where b is not null))[1] as b_close,
    min(observed_at) as first_at,
    max(observed_at) as last_at,
    count(*) filter (where u is not null or b is not null) as n
  from clean
  where u is not null or b is not null
  group by hr
),
hr_joined as (
  select
    hr,
    coalesce(lag(u_close) over (order by hr), u_first) as u_open,
    u_high, u_low, u_close,
    coalesce(lag(b_close) over (order by hr), b_first) as b_open,
    b_high, b_low, b_close,
    first_at, last_at, n
  from hr_raw
)
insert into public.xmr_hourly_candles (
  hour, open, high, low, close,
  open_btc, high_btc, low_btc, close_btc,
  first_at, last_at, snapshot_count, source, updated_at
)
select
  hr,
  u_open,
  case when u_high is not null then greatest(u_high, u_open) end,
  case when u_low is not null then least(u_low, u_open) end,
  u_close,
  b_open,
  case when b_high is not null then greatest(b_high, b_open) end,
  case when b_low is not null then least(b_low, b_open) end,
  b_close,
  first_at, last_at, n, 'p2p', now()
from hr_joined
on conflict (hour) do nothing;

commit;

-- 5. Verification summary (printed after Run)
select
  (select count(*) from public.xmr_hourly_candles) as hourly_bars_saved,
  (select min(hour) from public.xmr_hourly_candles) as earliest_hour_utc,
  (select max(hour) from public.xmr_hourly_candles) as latest_hour_utc,
  (select bool_and(c.relrowsecurity and c.relforcerowsecurity)
   from pg_class c join pg_namespace n on n.oid = c.relnamespace
   where n.nspname = 'public' and c.relname in ('xmr_quote_snapshots','xmr_daily_candles','xmr_daily_candles_btc','xmr_hourly_candles')) as all_tables_rls_forced;
