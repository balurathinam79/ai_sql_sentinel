-- database/postgresql/005_concurrent_issues.sql
-- ─────────────────────────────────────────────────────────────────────────────
-- Migration: add concurrent_issues column to public.incidents
--
-- Purpose:
--   Store the issue types that were firing concurrently at the time each
--   incident was detected. On the next occurrence of the same incident type,
--   find_historical_patterns() can compute which co-occurring issue types
--   appeared most often in the past — surfacing causal patterns like
--   "3 of the last 4 deadlocks also had blocking active at the same time."
--
-- Safe to run multiple times: ADD COLUMN IF NOT EXISTS is idempotent.
-- Works on both SQL Server and PostgreSQL engines (column stored in Neon PG).
--
-- Apply:
--   psql -U opsinsights_admin -d <neon_db> \
--        -f database/postgresql/005_concurrent_issues.sql
-- ─────────────────────────────────────────────────────────────────────────────

-- Add the column if it does not already exist.
-- JSONB stores a JSON array of objects, e.g.:
--   [{"issue_type": "contention_lock_blocking", "job_name": "ETL_Load"},
--    {"issue_type": "memory_pressure",          "job_name": "MEMORY_PRESSURE"}]
-- DEFAULT '[]' ensures existing rows have an empty array, not NULL.
ALTER TABLE public.incidents
    ADD COLUMN IF NOT EXISTS concurrent_issues JSONB NOT NULL DEFAULT '[]';

-- GIN index on the JSONB column allows fast queries like:
--   WHERE concurrent_issues @> '[{"issue_type": "contention_lock_blocking"}]'
-- Used by Query 4 in find_historical_patterns() to count co-occurrence
-- frequencies across past incidents of the same type.
CREATE INDEX IF NOT EXISTS ix_incidents_concurrent_issues
    ON public.incidents USING GIN (concurrent_issues);

-- Record this migration in schema_migrations so validate_incidents_columns()
-- can confirm the column exists without re-running the file.
INSERT INTO public.schema_migrations (component_name, version_number, script_name, notes)
VALUES (
    'AI_SQL_Analyzer',
    '005',
    '005_concurrent_issues.sql',
    'Adds concurrent_issues JSONB column to public.incidents. '
    'Stores issue types co-active at detection time for co-occurrence pattern detection. '
    'Enables find_historical_patterns() Query 4 to surface causal patterns across past incidents.'
)
ON CONFLICT (component_name, version_number) DO NOTHING;
