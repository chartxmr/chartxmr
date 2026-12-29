-- ChartXMR: Market depth by day and source, kept permanently
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once. Only adds a table.
-- One row per UTC day per source: the middle (median) of that day's readings of the XMR listed within 5% of the price,
-- and in how many hours of the day the source was in the price. A source with no reading has no row; it is never saved as 0.
-- basis: which offers were counted.
--   all       offers in every currency (from Dec 29 2026)
--   mixed     Dec 28 2026, the day the change was made
--   usd_btc   offers in US dollars and bitcoin (Dec 15 to 27 2026)
--   total     the same offers, one total per day, measured from the middle of the best offers (Dec 12 to 14 2026)
-- Service-role only; RLS forced.
begin;
create table if not exists public.xmr_daily_depth (
  day date not null,
  source text not null check (length(source) between 1 and 40),
  bid_xmr numeric(18,4) check (bid_xmr >= 0),
  ask_xmr numeric(18,4) check (ask_xmr >= 0),
  total_xmr numeric(18,4) not null check (total_xmr >= 0),
  readings integer check (readings > 0),
  hours integer check (hours between 1 and 24),
  basis text not null check (basis in ('all','mixed','usd_btc','total')),
  updated_at timestamptz not null default now(),
  primary key (day, source)
);
alter table public.xmr_daily_depth enable row level security;
alter table public.xmr_daily_depth force row level security;
revoke all on table public.xmr_daily_depth from anon, authenticated;
grant select, insert, update, delete on table public.xmr_daily_depth to service_role;
commit;
