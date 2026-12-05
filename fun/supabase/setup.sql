-- Run this once in Supabase: Dashboard > SQL Editor > New query > paste > Run.
-- It creates the one table Tailor uses. Row Level Security is turned on with
-- no rules, so only your secret key (used by the app on your Mac) can read it.

create table if not exists public.tailor_docs (
  key text primary key,
  data jsonb not null,
  updated_at timestamptz not null default now()
);

alter table public.tailor_docs enable row level security;

grant all on table public.tailor_docs to service_role;
