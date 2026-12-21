-- ChartXMR: Supabase default-access lockdown (December 11 2026)
-- Paste into Supabase -> SQL Editor -> Run. Safe to run more than once.
-- The site reaches Supabase only server-side with the service-role key, so the
-- public anon/authenticated roles need nothing. Each table file already locks
-- its own table; this closes the gaps around them:
--  * any table, view, sequence or function created later in "public" starts with
--    no anon/authenticated access (Supabase grants it by default otherwise);
--  * existing sequences and functions in "public" lose anon/authenticated access;
--  * RLS is turned on and forced for every existing table in "public".
-- It changes nothing for the service role, so the site keeps working.

begin;

alter default privileges in schema public revoke all on tables from anon, authenticated;
alter default privileges in schema public revoke all on sequences from anon, authenticated;
alter default privileges in schema public revoke all on functions from anon, authenticated, public;

revoke all on all tables in schema public from anon, authenticated;
revoke all on all sequences in schema public from anon, authenticated;
revoke execute on all functions in schema public from anon, authenticated, public;
grant execute on all functions in schema public to service_role;
alter default privileges in schema public grant execute on functions to service_role;

do $$
declare t record;
begin
  for t in select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
           where n.nspname = 'public' and c.relkind in ('r','p')
  loop
    execute format('alter table public.%I enable row level security', t.relname);
    execute format('alter table public.%I force row level security', t.relname);
  end loop;
end $$;

commit;

-- Check: every table should show rls_enabled = true and anon_can_read = false.
select c.relname as table_name, c.relrowsecurity as rls_enabled,
       has_table_privilege('anon', c.oid, 'select') as anon_can_read
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relkind in ('r','p','v','m')
order by table_name;
