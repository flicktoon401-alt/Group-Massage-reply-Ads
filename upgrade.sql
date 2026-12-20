-- Existing bot: run once in Supabase SQL Editor. Existing settings are preserved.
alter table public.bot_settings
  add column if not exists reply_enabled boolean not null default false,
  add column if not exists reply_text text,
  add column if not exists reply_interval_seconds integer not null default 30 check (reply_interval_seconds >= 30),
  add column if not exists reply_groups jsonb not null default '{}'::jsonb;
notify pgrst, 'reload schema';
