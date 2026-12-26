-- ChartXMR: permanent hourly bars of the combined price (USD and BTC)
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once. Existing tables are only read.
-- An archive: the chart does not show these. The site adds every new hour by itself.
--  * Hours that still have raw readings get full open, high, low and close (a reading more than 20% from its day's median is left out).
--  * Older hours, back to December 3, 2026, use the average of each source's median price for that hour (sources within 5% of the middle one).
-- If Supabase offers to enable RLS, choose to run without it: that is about the temporary tables, and this script locks the one that stays.
begin;
create table if not exists public.xmr_hourly_candles (
  hour timestamptz primary key,
  open numeric(30,10), high numeric(30,10), low numeric(30,10), close numeric(30,10),
  open_btc numeric(30,16), high_btc numeric(30,16), low_btc numeric(30,16), close_btc numeric(30,16),
  first_at timestamptz, last_at timestamptz,
  snapshot_count integer not null default 0,
  source text not null default 'p2p',
  updated_at timestamptz not null default now(),
  check (open is not null or open_btc is not null)
);
alter table public.xmr_hourly_candles enable row level security;
alter table public.xmr_hourly_candles force row level security;
revoke all on table public.xmr_hourly_candles from anon, authenticated;
grant select, insert, update, delete on table public.xmr_hourly_candles to service_role;

create temp table r on commit drop as
  select observed_at t, date_trunc('hour', observed_at, 'UTC') hr, date_trunc('day', observed_at, 'UTC') d,
    price_usd_per_xmr::float8 u, price_btc_per_xmr::float8 b
  from public.xmr_quote_snapshots
  where source = 'aggregate' and observed_at >= '2026-12-03T00:00:00Z' and observed_at < date_trunc('hour', now());
create temp table dm on commit drop as
  select d, percentile_cont(0.5) within group (order by u) mu, percentile_cont(0.5) within group (order by b) mb from r group by d;
analyze r;
analyze dm;
create temp table h on commit drop as
  select hr, (array_agg(u order by t) filter (where u > 0))[1] uo, max(u) uh, min(u) ul,
    (array_agg(u order by t desc) filter (where u > 0))[1] uc,
    (array_agg(b order by t) filter (where b > 0))[1] bo, max(b) bh, min(b) bl,
    (array_agg(b order by t desc) filter (where b > 0))[1] bc,
    min(t) f, max(t) l, count(*)::int n, 'p2p' src
  from (select t, hr, case when u between mu * 0.8 and mu * 1.2 then u end u,
      case when b between mb * 0.8 and mb * 1.2 then b end b from r join dm using (d)) c
  where u > 0 or b > 0 group by hr;
create temp table o on commit drop as
  select hour hr, price_usd::float8 u, price_btc::float8 b from public.xmr_hourly_sources
  where hour >= '2026-12-03T00:00:00Z' and hour < coalesce((select min(hr) from h), date_trunc('hour', now()));
create temp table om on commit drop as
  select hr, percentile_cont(0.5) within group (order by u) mu, percentile_cont(0.5) within group (order by b) mb from o group by hr;
analyze o;
analyze om;
insert into h
  select hr, p, p, p, p, q, q, q, q, hr, hr + interval '59 minutes', 0, 'hourly medians'
  from (select hr, avg(u) filter (where u between mu * 0.95 and mu * 1.05) p,
      avg(b) filter (where b between mb * 0.95 and mb * 1.05) q from o join om using (hr) group by hr) x
  where p > 0 or q > 0;
insert into public.xmr_hourly_candles
  (hour, open, high, low, close, open_btc, high_btc, low_btc, close_btc, first_at, last_at, snapshot_count, source)
select hr, u0, greatest(uh, u0), least(ul, u0), uc, b0, greatest(bh, b0), least(bl, b0), bc, f, l, n, src
from (select *, coalesce(lag(uc) over (order by hr), uo) u0, coalesce(lag(bc) over (order by hr), bo) b0 from h) j
on conflict (hour) do nothing;
commit;

select count(*) hours_saved, min(hour) first_hour, max(hour) last_hour,
  count(*) filter (where source = 'p2p') full_detail, min(hour) filter (where source = 'p2p') full_detail_from
from public.xmr_hourly_candles;
