-- Supabase migration: durable XMR market-data quote snapshots
-- Run in Supabase SQL Editor. BasicSwap ingestion uses the service-role key server-side only.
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

alter table public.xmr_quote_snapshots enable row level security;
-- No public policies: reads/writes are restricted. Server uses service-role key.
