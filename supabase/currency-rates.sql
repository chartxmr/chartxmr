-- ChartXMR: the European Central Bank's daily reference rates
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once. Only adds a table.
-- One row per working day: how much of each currency one euro was. The site fills it in (the past from the bank's own history file, from July 2016).
-- Used to show the one dollar price in other currencies. Service-role only; RLS forced.
begin;
create table if not exists public.xmr_fx_rates (
  day date primary key,
  rates jsonb not null check (jsonb_typeof(rates) = 'object' and rates ? 'USD'),
  updated_at timestamptz not null default now()
);
alter table public.xmr_fx_rates enable row level security;
alter table public.xmr_fx_rates force row level security;
revoke all on table public.xmr_fx_rates from anon, authenticated;
grant select, insert, update, delete on table public.xmr_fx_rates to service_role;
commit;
