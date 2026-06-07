-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- cleanup_snapshots.sql — PostgreSQL version
-- POST-MIGRATION: all snapshot + incident tables now live in PostgreSQL.
-- 
-- Purpose  : Purge repository data beyond retention windows.
-- Schedule : Daily at 2am (pg_cron, cron job, or SQL Agent CmdExec)
-- Replaces : The T-SQL batched DELETE version that ran against SQL Server.
--
-- Equivalent Python call (recommended):
--   from AI_SQL_Analyzer.data_sources.repository import purge_old_snapshots
--   purge_old_snapshots(target_id, snapshot_retention_days=30, incident_retention_days=90)
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- Connect as opsinsights_admin before running this file.
-- Replace :target_id below with the numeric target_id from public.monitored_targets.

\set retention_days 30
\set incidents_days 90
\set target_id      1

\echo 'OpsInsights Repository Cleanup'
\echo 'Retention: ' :retention_days ' days (snapshots),  ' :incidents_days ' days (incidents)'

DELETE FROM public.snapshot_blocking
WHERE target_id    = :target_id
  AND snapshot_time < NOW() AT TIME ZONE 'UTC' - (:retention_days * INTERVAL '1 day');

DELETE FROM public.snapshot_deadlocks
WHERE target_id   = :target_id
  AND deadlock_time < NOW() AT TIME ZONE 'UTC' - (:retention_days * INTERVAL '1 day');

DELETE FROM public.snapshot_memory_pressure
WHERE target_id    = :target_id
  AND snapshot_time < NOW() AT TIME ZONE 'UTC' - (:retention_days * INTERVAL '1 day');

DELETE FROM public.snapshot_cpu_pressure
WHERE target_id    = :target_id
  AND snapshot_time < NOW() AT TIME ZONE 'UTC' - (:retention_days * INTERVAL '1 day');

DELETE FROM public.snapshot_cdc_log_pressure
WHERE target_id    = :target_id
  AND snapshot_time < NOW() AT TIME ZONE 'UTC' - (:retention_days * INTERVAL '1 day');

DELETE FROM public.incidents
WHERE target_id  = :target_id
  AND created_at < NOW() AT TIME ZONE 'UTC' - (:incidents_days * INTERVAL '1 day');

\echo 'Cleanup complete'
