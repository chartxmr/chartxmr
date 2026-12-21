-- ChartXMR: Permanent daily P2P XMR/BTC candles (December 2026)
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once.
-- Mirrors xmr_daily_candles so closed XMR/BTC daily bars survive 30-day
-- pruning of raw xmr_quote_snapshots. Service-role only; RLS forced.

begin;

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

alter table public.xmr_daily_candles_btc enable row level security;
alter table public.xmr_daily_candles_btc force row level security;

do $$
declare p record;
begin
  for p in select policyname from pg_policies
           where schemaname = 'public' and tablename = 'xmr_daily_candles_btc'
  loop
    execute format('drop policy %I on public.xmr_daily_candles_btc', p.policyname);
  end loop;
end $$;

revoke all on table public.xmr_daily_candles_btc from anon, authenticated;
grant select, insert, update, delete on table public.xmr_daily_candles_btc to service_role;

commit;
