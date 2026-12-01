-- Roll the Supabase schema back to the version committed on `feat_service_method`
-- at commit 7b3c0bd ("chore(client): update zamels config"), the branch Render deploys.
-- This is NOT the schema on `main`, which is older.
--
-- Undoes everything the newer supabase/schema.sql adds:
--   * notification_groups table          (dashboard alert recipients, Slack channels)
--   * delta_runs table                   (latest delta-indexing result per site)
--   * site_configs.delta, delta_cron, delta_max_duration_minutes columns
--   * 'enrichment' as an allowed site_configs.app value
--
-- Before anything is dropped, the affected data is copied into rollback_backup_* tables,
-- so you can roll forward again later without retyping recipients or delta settings
-- (see "Rolling forward again" at the bottom).
--
-- Usage: deploy/switch to the old branch, then paste this whole file into the Supabase
-- SQL Editor and run it. It runs in one transaction: if any statement fails, nothing changes.
-- It is safe to run twice.

begin;

-- 1. Back up data that the rollback removes or changes. -----------------------------

-- Each backup is taken only while the newer schema is still present, so running this
-- file a second time never overwrites a good backup with already-rolled-back data.
do $$
begin
    if exists (select 1 from information_schema.columns
               where table_schema = 'public' and table_name = 'site_configs' and column_name = 'delta') then
        drop table if exists public.rollback_backup_site_configs;
        create table public.rollback_backup_site_configs as table public.site_configs;
    end if;
    if to_regclass('public.notification_groups') is not null then
        drop table if exists public.rollback_backup_notification_groups;
        create table public.rollback_backup_notification_groups as table public.notification_groups;
    end if;
    if to_regclass('public.delta_runs') is not null then
        drop table if exists public.rollback_backup_delta_runs;
        create table public.rollback_backup_delta_runs as table public.delta_runs;
    end if;
end $$;

-- Backups get the same lock-down as the real tables: no browser access.
do $$
begin
    if to_regclass('public.rollback_backup_site_configs') is not null then
        execute 'alter table public.rollback_backup_site_configs enable row level security';
    end if;
    if to_regclass('public.rollback_backup_notification_groups') is not null then
        execute 'alter table public.rollback_backup_notification_groups enable row level security';
    end if;
    if to_regclass('public.rollback_backup_delta_runs') is not null then
        execute 'alter table public.rollback_backup_delta_runs enable row level security';
    end if;
end $$;

-- 2. Remove the new tables. ------------------------------------------------------------

drop table if exists public.delta_runs;
drop table if exists public.notification_groups;

-- 3. Remove the delta columns from site_configs. ---------------------------------------

alter table public.site_configs drop column if exists delta;
alter table public.site_configs drop column if exists delta_cron;
alter table public.site_configs drop column if exists delta_max_duration_minutes;

-- 4. Restore the old app check (shopify, bigcommerce only). ----------------------------
-- The old code rejects 'enrichment', so dashboard-added enrichment sites are removed
-- here (they are kept in rollback_backup_site_configs). Enrichment rows in the CSV are
-- not affected by this script; remove them from the CSV on the old branch.

delete from public.site_configs where app not in ('shopify', 'bigcommerce');
alter table public.site_configs drop constraint if exists site_configs_app_check;
alter table public.site_configs add constraint site_configs_app_check
    check (app in ('shopify', 'bigcommerce'));

commit;

-- Rolling forward again ------------------------------------------------------------------
-- 1. Switch back to the new branch and run supabase/schema.sql.
-- 2. Optionally restore the backed-up settings by running the statements below.
--
-- insert into public.notification_groups (group_key, email_recipients, slack_recipients, slack_channels, updated_at)
--     select group_key, email_recipients, slack_recipients, slack_channels, updated_at
--     from public.rollback_backup_notification_groups
--     on conflict (group_key) do nothing;
--
-- insert into public.site_configs (region, site_key, cron, max_duration_minutes, version, app, is_enabled,
--                                  created_at, delta, delta_cron, delta_max_duration_minutes)
--     select region, site_key, cron, max_duration_minutes, version, app, is_enabled,
--            created_at, delta, delta_cron, delta_max_duration_minutes
--     from public.rollback_backup_site_configs
--     on conflict (region, site_key) do update set
--         delta = excluded.delta,
--         delta_cron = excluded.delta_cron,
--         delta_max_duration_minutes = excluded.delta_max_duration_minutes;
--
-- insert into public.delta_runs (region, site_key, version, app, checked_at, state, status_url,
--                                scheduled_time, latest_entry, alert_sent, alert_episode_key, error_message)
--     select region, site_key, version, app, checked_at, state, status_url,
--            scheduled_time, latest_entry, alert_sent, alert_episode_key, error_message
--     from public.rollback_backup_delta_runs
--     on conflict (region, site_key) do nothing;
--
-- 3. When you no longer need them:
-- drop table public.rollback_backup_site_configs;
-- drop table public.rollback_backup_notification_groups;
-- drop table public.rollback_backup_delta_runs;
