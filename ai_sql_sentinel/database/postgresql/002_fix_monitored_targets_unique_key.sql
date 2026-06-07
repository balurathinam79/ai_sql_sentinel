-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- 002_fix_monitored_targets_unique_key.sql
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- WHY THIS MIGRATION EXISTS
-- ─────────────────────────
-- The original unique constraint UNIQUE (host_or_endpoint, database_name)
-- has two collision problems:
--
--   Problem 1 — Engine collision:
--     A PostgreSQL server at pg-host with database 'analytics' and a SQL Server
--     at pg-host with database 'analytics' share the same host+db — the second
--     registration silently overwrites the first via ON CONFLICT DO UPDATE,
--     corrupting all snapshot and incident history for the first target.
--
--   Problem 2 — Named instance collision:
--     Two SQL Server named instances on the same physical host
--     (e.g. PROD\INSTANCE1 and PROD\INSTANCE2) share the same host component
--     once the port is stripped, causing false uniqueness collisions.
--
-- THE FIX
-- ────────
-- Replace the 2-column constraint with a 4-column constraint that is the
-- true natural key of a monitored database endpoint:
--
--   engine_type + host_or_endpoint + port + database_name
--
-- This allows:
--   - Same host, different engine (sqlserver:1433 vs postgresql:5432)
--   - Same host, different database (ClientA vs ClientB on sqlserver-prod)
--   - Same host, different port (two PG instances on different ports)
--
-- SAFETY
-- ──────
-- Safe on existing data: existing rows will not violate the new constraint
-- unless there are genuine duplicates (engine+host+port+database all matching),
-- which would indicate a data integrity problem already present.
--
-- Run as opsinsights_admin on the Neon repository.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

BEGIN;

-- Drop the old 2-column constraint
ALTER TABLE public.monitored_targets
    DROP CONSTRAINT IF EXISTS uq_monitored_targets_host_db;

-- Add the correct 4-column natural key constraint
ALTER TABLE public.monitored_targets
    ADD CONSTRAINT uq_monitored_targets_engine_host_port_db
    UNIQUE (engine_type, host_or_endpoint, port, database_name);

-- Record this migration
INSERT INTO public.schema_migrations
    (component_name, version_number, script_name, success_flag)
VALUES
    ('AI_SQL_Analyzer', '002', '002_fix_monitored_targets_unique_key.sql', TRUE)
ON CONFLICT (component_name, version_number) DO NOTHING;

COMMIT;

-- Verification query (run separately to confirm):
-- SELECT constraint_name, constraint_type
-- FROM information_schema.table_constraints
-- WHERE table_name = 'monitored_targets'
--   AND constraint_type = 'UNIQUE';
-- Expected: uq_monitored_targets_engine_host_port_db
