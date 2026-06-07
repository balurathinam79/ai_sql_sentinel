-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- 003_add_postgresql_snapshot_columns.sql
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- WHY THIS MIGRATION EXISTS
-- ─────────────────────────
-- snapshot_memory_pressure has SQL Server-specific columns for memory grant
-- waits (requested_memory_kb, granted_memory_kb, ideal_memory_kb etc.).
-- These columns are always NULL for PostgreSQL targets because PostgreSQL
-- uses a completely different memory model (no RESOURCE_SEMAPHORE).
--
-- PostgreSQL memory pressure manifests through pg_stat_bgwriter:
--   maxwritten_clean      — bgwriter could not flush dirty buffers fast enough
--                           (> 0 = memory pressure beginning)
--   buffers_backend_fsync — backends had to do their own fsync
--                           (> 0 = severe pressure, fix immediately)
--   memory_pressure_level — derived severity label: NORMAL|MODERATE|HIGH|SEVERE
--
-- Similarly, snapshot_cpu_pressure stores avg_sql_cpu_pct / max_sql_cpu_pct
-- which are always 0 for PostgreSQL (no CPU ring buffer DMV equivalent).
-- PostgreSQL CPU pressure is measured through active session count and
-- autovacuum worker activity.
--
-- Without these columns, historical CPU and memory detectors always return
-- False for PostgreSQL targets because the threshold checks see only 0s.
--
-- SAFETY
-- ──────
-- ADD COLUMN ... NULL never requires a table rewrite in PostgreSQL.
-- Existing SQL Server rows are unaffected — new columns default to NULL.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

BEGIN;

-- ── snapshot_memory_pressure: PostgreSQL bgwriter pressure indicators ────────
ALTER TABLE public.snapshot_memory_pressure
    ADD COLUMN IF NOT EXISTS maxwritten_clean       INTEGER          NULL,
    ADD COLUMN IF NOT EXISTS buffers_backend_fsync  INTEGER          NULL,
    ADD COLUMN IF NOT EXISTS memory_pressure_level  TEXT             NULL;

COMMENT ON COLUMN public.snapshot_memory_pressure.maxwritten_clean IS
    'PostgreSQL: pg_stat_bgwriter.maxwritten_clean. '
    '> 0 = bgwriter could not keep dirty buffers flushed (memory pressure). '
    'NULL for SQL Server targets.';

COMMENT ON COLUMN public.snapshot_memory_pressure.buffers_backend_fsync IS
    'PostgreSQL: pg_stat_bgwriter.buffers_backend_fsync. '
    '> 0 = backends doing their own fsync — severe memory pressure. '
    'NULL for SQL Server targets.';

COMMENT ON COLUMN public.snapshot_memory_pressure.memory_pressure_level IS
    'PostgreSQL: derived from bgwriter stats. '
    'Values: NORMAL | MODERATE | HIGH | SEVERE. '
    'NULL for SQL Server targets.';

-- ── snapshot_cpu_pressure: PostgreSQL active session and autovacuum counts ───
ALTER TABLE public.snapshot_cpu_pressure
    ADD COLUMN IF NOT EXISTS active_session_count      INTEGER  NULL,
    ADD COLUMN IF NOT EXISTS autovacuum_worker_count   INTEGER  NULL;

COMMENT ON COLUMN public.snapshot_cpu_pressure.active_session_count IS
    'PostgreSQL: count of pg_stat_activity sessions in active state '
    'with no wait event (i.e. actively consuming CPU). '
    'NULL for SQL Server targets (avg_sql_cpu_pct is used instead).';

COMMENT ON COLUMN public.snapshot_cpu_pressure.autovacuum_worker_count IS
    'PostgreSQL: count of autovacuum worker backends currently running. '
    'Autovacuum is the primary CPU consumer during table maintenance. '
    'NULL for SQL Server targets.';

-- Record this migration
INSERT INTO public.schema_migrations
    (component_name, version_number, script_name, success_flag)
VALUES
    ('AI_SQL_Analyzer', '003', '003_add_postgresql_snapshot_columns.sql', TRUE)
ON CONFLICT (component_name, version_number) DO NOTHING;

COMMIT;
