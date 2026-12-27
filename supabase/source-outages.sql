-- ChartXMR: outages of a source itself, saved by the site
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once.
-- One row per outage. Status leaves time inside one out of the connection figure when there was no reading.
-- Service-role only; RLS forced.

begin;

create table if not exists public.xmr_source_outages (
  source text not null check (source in ('Bisq','Haveno','BasicSwap','Eigenwallet','THORChain','Serai','Morphit')),
  started_at timestamptz not null,
  last_seen_at timestamptz not null,
  reason text not null check (reason in ('halted','unavailable')),
  primary key (source, started_at),
  check (last_seen_at >= started_at)
);

alter table public.xmr_source_outages enable row level security;
alter table public.xmr_source_outages force row level security;

revoke all on table public.xmr_source_outages from anon, authenticated;
grant select, insert, update, delete on table public.xmr_source_outages to service_role;

commit;
