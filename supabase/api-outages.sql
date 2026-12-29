-- ChartXMR: times the price API had no dollar price
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once. Only adds a table.
-- One row per stretch, saved by the site when the price comes back. Shown in /api/v1/status.
-- Service-role only; RLS forced.
begin;
create table if not exists public.xmr_api_outages (
  started_at timestamptz primary key,
  ended_at timestamptz not null,
  check (ended_at > started_at)
);
alter table public.xmr_api_outages enable row level security;
alter table public.xmr_api_outages force row level security;
revoke all on table public.xmr_api_outages from anon, authenticated;
grant select, insert, update, delete on table public.xmr_api_outages to service_role;
commit;
