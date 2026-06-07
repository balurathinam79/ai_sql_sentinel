-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- PostgreSQL Repository Schema — AI SQL Analyzer
-- Migration 001: Full repository schema
--
-- OWNERSHIP MODEL
-- ───────────────
-- Every table here is ANALYZER-OWNED — data produced by or for the tool.
-- Monitored SQL Server databases become READ-ONLY evidence sources only.
-- No analyzer table will be created or written inside a monitored database
-- after this migration.
--
-- TARGET_ID CONVENTION (Phase 1)
-- ────────────────────────────────
-- Phase 1 supports one monitored target, registered automatically from .env
-- at startup. Every table carries target_id so the schema is multi-target-ready
-- for Phase 2 when monitored_targets becomes a full control-plane registry.
--
-- SAFE TO RE-RUN — all DDL uses CREATE TABLE IF NOT EXISTS / IF NOT EXISTS guards.
-- RUN AS: opsinsights_admin
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- ── Extensions ────────────────────────────────────────────────────────────────
CREATE EXTENSION IF NOT EXISTS vector;   -- pgvector: runbook embeddings (already exists)


-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- CONTROL PLANE
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- ── monitored_targets ─────────────────────────────────────────────────────────
-- Single source of truth for every monitored system.
-- Phase 1: one row, auto-registered from .env on startup.
-- Phase 2: full multi-target registry.
CREATE TABLE IF NOT EXISTS public.monitored_targets (
    target_id               SERIAL          PRIMARY KEY,
    target_name             TEXT            NOT NULL,
    engine_type             TEXT            NOT NULL DEFAULT 'sqlserver'
                                CHECK (engine_type IN ('sqlserver', 'postgresql', 'mysql')),
    host_or_endpoint        TEXT            NOT NULL,
    port                    INTEGER         NOT NULL DEFAULT 1433,
    database_name           TEXT            NOT NULL,
    instance_name           TEXT            NULL,
    auth_mode               TEXT            NOT NULL DEFAULT 'sql'
                                CHECK (auth_mode IN ('sql', 'windows', 'azuread')),
    is_active               BOOLEAN         NOT NULL DEFAULT TRUE,
    environment             TEXT            NOT NULL DEFAULT 'prod'
                                CHECK (environment IN ('prod', 'stage', 'dev', 'test')),
    -- Capability flags — Phase 2 will use these for routing
    supports_query_history      BOOLEAN     NOT NULL DEFAULT TRUE,
    supports_agent_jobs         BOOLEAN     NOT NULL DEFAULT TRUE,
    supports_deadlock_capture   BOOLEAN     NOT NULL DEFAULT TRUE,
    supports_snapshot_persistence BOOLEAN   NOT NULL DEFAULT TRUE,
    supports_cdc                BOOLEAN     NOT NULL DEFAULT FALSE,
    default_timezone            TEXT        NOT NULL DEFAULT 'UTC',
    last_successful_collection_at TIMESTAMPTZ NULL,
    last_error_at               TIMESTAMPTZ NULL,
    notes                       TEXT        NULL,
    created_at              TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_monitored_targets_host_db UNIQUE (host_or_endpoint, database_name)
);

-- ── schema_migrations ─────────────────────────────────────────────────────────
-- Tracks which repository migrations have been applied.
-- Replaces dbo.Schema_Migrations (SQL Server side).
CREATE TABLE IF NOT EXISTS public.schema_migrations (
    id              SERIAL          PRIMARY KEY,
    component_name  TEXT            NOT NULL DEFAULT 'AI_SQL_Analyzer',
    version_number  TEXT            NOT NULL,
    applied_at      TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    applied_by      TEXT            NOT NULL DEFAULT CURRENT_USER,
    script_name     TEXT            NOT NULL,
    checksum        TEXT            NULL,
    success_flag    BOOLEAN         NOT NULL DEFAULT TRUE,
    notes           TEXT            NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_schema_migrations_component_version
    ON public.schema_migrations (component_name, version_number);


-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- OPERATIONAL PERSISTENCE
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- ── incidents ─────────────────────────────────────────────────────────────────
-- AI-generated diagnoses. Replaces dbo.Incidents.
CREATE TABLE IF NOT EXISTS public.incidents (
    id                  BIGSERIAL       PRIMARY KEY,
    target_id           INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    created_at          TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    incident_type       TEXT            NOT NULL,
    job_name            TEXT            NULL,
    current_duration    DOUBLE PRECISION NULL,
    baseline_duration   DOUBLE PRECISION NULL,
    root_cause          TEXT            NULL,
    confidence_score    DOUBLE PRECISION NULL,
    evidence            TEXT            NULL,   -- JSON array as text
    recommended_actions TEXT            NULL,   -- JSON array as text
    ai_model            TEXT            NULL,
    event_start         TIMESTAMPTZ     NULL,
    event_end           TIMESTAMPTZ     NULL
);
CREATE INDEX IF NOT EXISTS ix_incidents_target_job_created
    ON public.incidents (target_id, job_name, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_incidents_event_start
    ON public.incidents (event_start DESC)
    WHERE event_start IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_incidents_type_created
    ON public.incidents (incident_type, created_at DESC);

-- ── alert_quality ─────────────────────────────────────────────────────────────
-- Suppression audit trail + operator feedback. Replaces dbo.AlertQuality.
CREATE TABLE IF NOT EXISTS public.alert_quality (
    id                  BIGSERIAL       PRIMARY KEY,
    target_id           INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    recorded_at         TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    incident_id         BIGINT          NULL REFERENCES public.incidents(id) ON DELETE SET NULL,
    issue_type          TEXT            NOT NULL,
    job_name            TEXT            NULL,
    action              TEXT            NOT NULL
                            CHECK (action IN ('fired', 'suppressed', 'acknowledged', 'false_positive')),
    suppression_reason  TEXT            NULL,
    severity_score      INTEGER         NULL,
    confidence_score    DOUBLE PRECISION NULL,
    operator_feedback   TEXT            NULL
                            CHECK (operator_feedback IN ('true_positive', 'false_positive', 'noise')
                                   OR operator_feedback IS NULL),
    feedback_notes      TEXT            NULL,
    created_by          TEXT            NULL DEFAULT CURRENT_USER
);
CREATE INDEX IF NOT EXISTS ix_alert_quality_issue_action_date
    ON public.alert_quality (issue_type, action, recorded_at DESC);
CREATE INDEX IF NOT EXISTS ix_alert_quality_incident_id
    ON public.alert_quality (incident_id)
    WHERE incident_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_alert_quality_target_date
    ON public.alert_quality (target_id, recorded_at DESC);

-- ── ingestion_watermarks ──────────────────────────────────────────────────────
-- Tracks per-source collection progress. Replaces dbo.IngestionWatermark.
CREATE TABLE IF NOT EXISTS public.ingestion_watermarks (
    target_id               INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    source_name             TEXT            NOT NULL,
    last_ingested_at        TIMESTAMPTZ     NOT NULL,
    updated_at              TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    PRIMARY KEY (target_id, source_name)
);


-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- HISTORICAL EVIDENCE (ingested from monitored sources)
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- ── job_history ───────────────────────────────────────────────────────────────
-- SQL Agent job completions ingested from msdb. Replaces dbo.JobHistory.
-- run_end_date is a generated column — equivalent to SQL Server's PERSISTED computed column.
CREATE TABLE IF NOT EXISTS public.job_history (
    id                  BIGSERIAL       PRIMARY KEY,
    target_id           INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    job_name            TEXT            NOT NULL,
    run_date            TIMESTAMPTZ     NOT NULL,
    run_end_date        TIMESTAMPTZ     GENERATED ALWAYS AS
                            (run_date + (duration_seconds * INTERVAL '1 second')) STORED,
    duration_seconds    INTEGER         NOT NULL,
    status              TEXT            NOT NULL,
    instance_id         BIGINT          NOT NULL,
    CONSTRAINT uq_job_history_target_instance UNIQUE (target_id, instance_id)
);
CREATE INDEX IF NOT EXISTS ix_job_history_target_job_run
    ON public.job_history (target_id, job_name, run_date DESC);

-- ── query_metrics ─────────────────────────────────────────────────────────────
-- Query Store execution stats. Replaces dbo.QueryMetrics.
CREATE TABLE IF NOT EXISTS public.query_metrics (
    id                  BIGSERIAL       PRIMARY KEY,
    target_id           INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    query_id            BIGINT          NOT NULL,
    execution_time      TIMESTAMPTZ     NOT NULL,
    duration_ms         DOUBLE PRECISION NOT NULL,
    cpu_ms              DOUBLE PRECISION NOT NULL,
    reads               BIGINT          NOT NULL,
    plan_id             BIGINT          NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_query_metrics_target_query_exec
    ON public.query_metrics (target_id, query_id, execution_time DESC);

-- ── snapshot_blocking ─────────────────────────────────────────────────────────
-- Replaces dbo.SnapshotBlocking.
CREATE TABLE IF NOT EXISTS public.snapshot_blocking (
    id                  BIGSERIAL       PRIMARY KEY,
    target_id           INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    snapshot_time       TIMESTAMPTZ     NOT NULL,
    session_id          INTEGER         NOT NULL,
    blocking_session_id INTEGER         NOT NULL,
    wait_type           TEXT            NULL,
    wait_time           BIGINT          NULL,
    status              TEXT            NULL,
    command             TEXT            NULL,
    db_name             TEXT            NULL,
    login_name          TEXT            NULL,
    host_name           TEXT            NULL,
    program_name        TEXT            NULL
);
CREATE INDEX IF NOT EXISTS ix_snapshot_blocking_target_time
    ON public.snapshot_blocking (target_id, snapshot_time DESC)
    INCLUDE (session_id, blocking_session_id, wait_type, wait_time);

-- ── snapshot_deadlocks ────────────────────────────────────────────────────────
-- Replaces dbo.SnapshotDeadlocks.
CREATE TABLE IF NOT EXISTS public.snapshot_deadlocks (
    id                  BIGSERIAL       PRIMARY KEY,
    target_id           INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    snapshot_time       TIMESTAMPTZ     NOT NULL,
    deadlock_time       TIMESTAMPTZ     NOT NULL,
    victim_process_id   TEXT            NULL,
    deadlock_graph      TEXT            NULL,
    contested_object    TEXT            NULL,
    db_name             TEXT            NULL,
    CONSTRAINT uq_snapshot_deadlocks_target_time UNIQUE (target_id, deadlock_time)
);
CREATE INDEX IF NOT EXISTS ix_snapshot_deadlocks_target_time
    ON public.snapshot_deadlocks (target_id, snapshot_time DESC);

-- ── snapshot_memory_pressure ──────────────────────────────────────────────────
-- Replaces dbo.SnapshotMemoryPressure.
CREATE TABLE IF NOT EXISTS public.snapshot_memory_pressure (
    id                      BIGSERIAL       PRIMARY KEY,
    target_id               INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    snapshot_time           TIMESTAMPTZ     NOT NULL,
    server_memory_pct       INTEGER         NULL,
    available_physical_kb   BIGINT          NULL,
    session_id              INTEGER         NULL,
    wait_type               TEXT            NULL,
    wait_time               BIGINT          NULL,
    total_elapsed_time      BIGINT          NULL,
    cpu_time                BIGINT          NULL,
    requested_memory_kb     BIGINT          NULL,
    granted_memory_kb       BIGINT          NULL,
    required_memory_kb      BIGINT          NULL,
    used_memory_kb          BIGINT          NULL,
    ideal_memory_kb         BIGINT          NULL,
    login_name              TEXT            NULL,
    host_name               TEXT            NULL,
    program_name            TEXT            NULL,
    db_name                 TEXT            NULL,
    avg_grant_ms            BIGINT          NULL
);
CREATE INDEX IF NOT EXISTS ix_snapshot_memory_target_time
    ON public.snapshot_memory_pressure (target_id, snapshot_time DESC);

-- ── snapshot_cpu_pressure ─────────────────────────────────────────────────────
-- Replaces dbo.SnapshotCpuPressure.
CREATE TABLE IF NOT EXISTS public.snapshot_cpu_pressure (
    id                  BIGSERIAL       PRIMARY KEY,
    target_id           INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    snapshot_time       TIMESTAMPTZ     NOT NULL,
    avg_sql_cpu_pct     DOUBLE PRECISION NULL,
    max_sql_cpu_pct     DOUBLE PRECISION NULL,
    cpu_samples         INTEGER         NULL,
    session_id          INTEGER         NULL,
    wait_type           TEXT            NULL,
    wait_time           BIGINT          NULL,
    cpu_time            BIGINT          NULL,
    total_elapsed_time  BIGINT          NULL,
    logical_reads       BIGINT          NULL,
    login_name          TEXT            NULL,
    host_name           TEXT            NULL,
    program_name        TEXT            NULL,
    db_name             TEXT            NULL
);
CREATE INDEX IF NOT EXISTS ix_snapshot_cpu_target_time
    ON public.snapshot_cpu_pressure (target_id, snapshot_time DESC);

-- ── snapshot_cdc_log_pressure ─────────────────────────────────────────────────
-- Replaces dbo.SnapshotCdcLogPressure.
CREATE TABLE IF NOT EXISTS public.snapshot_cdc_log_pressure (
    id                      BIGSERIAL       PRIMARY KEY,
    target_id               INTEGER         NOT NULL REFERENCES public.monitored_targets(target_id),
    snapshot_time           TIMESTAMPTZ     NOT NULL,
    max_avg_write_ms        DOUBLE PRECISION NULL,
    top_stall_db            TEXT            NULL,
    scan_start_time         TIMESTAMPTZ     NULL,
    scan_end_time           TIMESTAMPTZ     NULL,
    scan_duration_seconds   INTEGER         NULL,
    command_count           INTEGER         NULL,
    tran_count              INTEGER         NULL,
    scan_status             TEXT            NULL
                                CHECK (scan_status IN
                                    ('STUCK_ACTIVE','STUCK_COMPLETED','IDLE_HOLDING','NORMAL')
                                    OR scan_status IS NULL)
);
CREATE INDEX IF NOT EXISTS ix_snapshot_cdc_target_time
    ON public.snapshot_cdc_log_pressure (target_id, snapshot_time DESC);
CREATE INDEX IF NOT EXISTS ix_snapshot_cdc_status_time
    ON public.snapshot_cdc_log_pressure (scan_status, snapshot_time DESC)
    WHERE scan_status IN ('STUCK_ACTIVE','STUCK_COMPLETED','IDLE_HOLDING');


-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- KNOWLEDGE BASE (runbooks table already exists — no change)
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- public.runbooks created by Postgreql_object.sql — preserved unchanged.


-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- PERMISSIONS
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- opsinsights_admin: full control
GRANT ALL ON ALL TABLES    IN SCHEMA public TO opsinsights_admin;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO opsinsights_admin;

-- opsinsights_svc: runtime read/write for detect_issues.py and collect_snapshots.py
GRANT SELECT, INSERT, UPDATE ON public.monitored_targets          TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.incidents                  TO opsinsights_svc;
GRANT SELECT, INSERT, UPDATE ON public.alert_quality              TO opsinsights_svc;
GRANT SELECT, INSERT, UPDATE ON public.ingestion_watermarks       TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.job_history                TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.query_metrics              TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.snapshot_blocking          TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.snapshot_deadlocks         TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.snapshot_memory_pressure   TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.snapshot_cpu_pressure      TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.snapshot_cdc_log_pressure  TO opsinsights_svc;
GRANT SELECT, INSERT         ON public.schema_migrations          TO opsinsights_svc;
GRANT SELECT                 ON public.runbooks                   TO opsinsights_svc;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO opsinsights_svc;

-- opsinsights_ro: read-only (used by detect_issues.py for runbook retrieval)
GRANT SELECT ON ALL TABLES IN SCHEMA public TO opsinsights_ro;

-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Record this migration
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
INSERT INTO public.schema_migrations (component_name, version_number, script_name, notes)
VALUES (
    'AI_SQL_Analyzer', '001',
    '001_repository_schema.sql',
    'Moves all analyzer-owned tables from SQL Server to PostgreSQL. '
    'Monitored SQL Server databases are now read-only evidence sources.'
)
ON CONFLICT (component_name, version_number) DO NOTHING;
