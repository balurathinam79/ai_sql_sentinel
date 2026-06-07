-- database/postgresql/006_ai_analysis_raw.sql
-- ─────────────────────────────────────────────────────────────────────────────
-- Migration: add ai_analysis_raw column to public.incidents
--
-- Purpose:
--   Preserve the complete model response text for each incident so DBAs can:
--     1. Review the full AI reasoning across repeated incidents of the same type
--     2. Check whether diagnoses and recommended actions are consistent
--     3. Use accumulated high-confidence incidents as source material when
--        authoring or improving runbooks — manually, not automatically
--
-- Safety note:
--   The text stored here is the model's OUTPUT, not the prompt input.
--   Sanitization (login hashing, hostname redaction, server identifier masking)
--   happens in build_ai_context() BEFORE the LLM call. The model response
--   therefore reflects only already-sanitized evidence — no raw PII is stored.
--
-- Usage (DBA review query):
--   SELECT incident_type, job_name, created_at, confidence_score,
--          root_cause, ai_analysis_raw
--   FROM public.incidents
--   WHERE incident_type = 'cdc_log_pressure'
--     AND confidence_score >= 0.80
--     AND created_at >= NOW() - INTERVAL '90 days'
--   ORDER BY created_at DESC;
--
-- Safe to run multiple times: ADD COLUMN IF NOT EXISTS is idempotent.
--
-- Apply:
--   psql -U opsinsights_admin -d <neon_db> \
--        -f database/postgresql/006_ai_analysis_raw.sql
-- ─────────────────────────────────────────────────────────────────────────────

ALTER TABLE public.incidents
    ADD COLUMN IF NOT EXISTS ai_analysis_raw TEXT;

-- Record migration
INSERT INTO public.schema_migrations (component_name, version_number, script_name, notes)
VALUES (
    'AI_SQL_Analyzer',
    '006',
    '006_ai_analysis_raw.sql',
    'Adds ai_analysis_raw TEXT to public.incidents. '
    'Stores the complete model response for DBA review and future runbook improvement. '
    'Text is the model OUTPUT after sanitized evidence was passed as input — no raw PII.'
)
ON CONFLICT (component_name, version_number) DO NOTHING;
