-- ChartXMR: permanent daily bars in other currencies (not used while the site offers USD and BTC only)
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once.
-- Each bar = the combined USD price x the currency rate stored with it, so
-- closed days survive the 14-day pruning of raw xmr_quote_snapshots.
-- Service-role only; RLS forced. Until this runs, the site rebuilds closed
-- days from the raw readings it still has (the last 14 days).

begin;

create table if not exists public.xmr_daily_candles_fx (
  currency text not null check (currency ~ '^[A-Z]{3}$'),
  day date not null,
  open numeric(30,10) not null check (open > 0),
  high numeric(30,10) not null check (high > 0),
  low numeric(30,10) not null check (low > 0),
  close numeric(30,10) not null check (close > 0),
  first_at timestamptz,
  last_at timestamptz,
  snapshot_count integer not null default 0,
  source text not null default 'p2p',
  updated_at timestamptz not null default now(),
  primary key (currency, day),
  check (low <= high)
);

alter table public.xmr_daily_candles_fx enable row level security;
alter table public.xmr_daily_candles_fx force row level security;

do $$
declare p record;
begin
  for p in select policyname from pg_policies
           where schemaname = 'public' and tablename = 'xmr_daily_candles_fx'
  loop
    execute format('drop policy %I on public.xmr_daily_candles_fx', p.policyname);
  end loop;
end $$;

revoke all on table public.xmr_daily_candles_fx from anon, authenticated;
grant select, insert, update, delete on table public.xmr_daily_candles_fx to service_role;

commit;
