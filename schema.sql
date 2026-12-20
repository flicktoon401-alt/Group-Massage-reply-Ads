-- Supabase > SQL Editor me run karo
create table if not exists bot_settings (
  id int primary key,
  group_target text,
  message text,
  interval_seconds int not null default 40,
  enabled boolean not null default false
);

insert into bot_settings (id) values (1) on conflict (id) do nothing;

-- Sirf service_role key se access hoga (RLS on, koi public policy nahi)
alter table bot_settings enable row level security;

-- Auto mute / auto leave features ke liye (purane project me bhi run karna hai)
alter table bot_settings
  add column if not exists auto_mute boolean not null default true,
  add column if not exists auto_leave boolean not null default false,
  add column if not exists leave_days int not null default 7,
  add column if not exists keep_list text not null default '';

grant usage on schema public to service_role;
grant select, insert, update, delete on public.bot_settings to service_role;
notify pgrst, 'reload schema';
-- Existing bot: run once in Supabase SQL Editor. Existing settings are preserved.
alter table public.bot_settings
  add column if not exists reply_enabled boolean not null default false,
  add column if not exists reply_text text,
  add column if not exists reply_interval_seconds integer not null default 30 check (reply_interval_seconds >= 30),
  add column if not exists reply_groups jsonb not null default '{}'::jsonb;
notify pgrst, 'reload schema';
