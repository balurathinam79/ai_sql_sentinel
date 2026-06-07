-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- 004_create_snapshot_replication_lag.sql
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- WHY A SEPARATE TABLE (not snapshot_cdc_log_pressure)
-- ──────────────────────────────────────────────────────
-- PostgreSQL WAL replication lag is the D7 equivalent for PostgreSQL targets.
-- However it is semantically different from SQL Server CDC log pressure:
--
--   CDC log pressure (SQL Server D7):
--     - CDC scan sessions stuck or idle
--     - Transaction log write latency (avg_write_ms)
--     - Source: sys.dm_cdc_log_scan_sessions, sys.dm_io_virtual_file_stats
--
--   WAL replication lag (PostgreSQL D7 equivalent):
--     - Replica lag in bytes and seconds
--     - Inactive replication slots retaining WAL (disk fill risk)
--     - Synchronous replicas blocking primary commits
--     - Source: pg_stat_replication, pg_replication_slots, pg_stat_wal_receiver
--
-- Using snapshot_cdc_log_pressure for PostgreSQL would require:
--   - 90%+ of columns to be NULL (wrong data model)
--   - Misuse of column semantics (max_avg_write_ms for lag bytes?)
--   - Confusion for anyone reading the data
--
-- A dedicated table stores the correct WAL replication metrics with proper
-- column names and comments. SQL Server CDC snapshots are unaffected.
--
-- WHAT GETS COLLECTED (by collect_snapshots.py for PG targets)
-- ─────────────────────────────────────────────────────────────
-- From pg_stat_replication (primary only — empty if no replicas):
--   replica_name, replication_state, sync_state,
--   replay_lag_bytes, replay_lag_seconds
--
-- From pg_replication_slots:
--   slot_name, slot_active, retained_wal_bytes, slot_health
--
-- Server-level scalars (one set per snapshot, stored on every row):
--   max_lag_bytes, max_lag_seconds, has_sync_replica,
--   inactive_slot_count, replica_count
--
-- DETECTION THRESHOLDS (in postgresql_live.py)
-- ──────────────────────────────────────────────
--   max_lag_bytes   > 1_073_741_824 (1 GB)   → fire
--   max_lag_seconds > 300            (5 min)  → fire
--   inactive slot retaining > 104_857_600 (100 MB) → fire (disk fill risk)
--   has_sync_replica AND max_lag_seconds > 30 → fire (blocking commits)
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

BEGIN;

CREATE TABLE IF NOT EXISTS public.snapshot_replication_lag (
    id                      BIGSERIAL           PRIMARY KEY,
    target_id               INTEGER             NOT NULL
                                REFERENCES public.monitored_targets(target_id)
                                ON DELETE CASCADE,
    snapshot_time           TIMESTAMPTZ         NOT NULL,

    -- ── Per-replica lag (one row per replica, NULL if no replicas) ──────────
    replica_name            TEXT                NULL,   -- application_name
    replica_host            TEXT                NULL,   -- client_addr (sanitized)
    replication_state       TEXT                NULL,   -- streaming|catchup|backup
    sync_state              TEXT                NULL,   -- sync|async|quorum|potential
    replay_lag_bytes        BIGINT              NULL,   -- bytes behind primary
    replay_lag_seconds      DOUBLE PRECISION    NULL,   -- seconds behind primary

    -- ── Replication slot health (NULL if no slots) ──────────────────────────
    slot_name               TEXT                NULL,
    slot_active             BOOLEAN             NULL,
    retained_wal_bytes      BIGINT              NULL,   -- WAL retained by this slot
    slot_health             TEXT                NULL,   -- OK | WARNING | CRITICAL

    -- ── Server-level summary (repeated on every row for easy aggregation) ───
    -- These are scalars across all replicas/slots for this snapshot.
    max_lag_bytes           BIGINT              NULL,   -- worst replica lag in bytes
    max_lag_seconds         DOUBLE PRECISION    NULL,   -- worst replica lag in seconds
    has_sync_replica        BOOLEAN             NULL,   -- TRUE if any sync replica exists
    inactive_slot_count     INTEGER             NULL,   -- slots not actively consuming WAL
    replica_count           INTEGER             NULL    -- total replica count (0 if none)
);

COMMENT ON TABLE public.snapshot_replication_lag IS
    'PostgreSQL WAL replication lag snapshots. '
    'Collected by collect_snapshots.py for engine_type=postgresql targets. '
    'SQL Server CDC snapshots use snapshot_cdc_log_pressure (separate table).';

-- Index for efficient target+date queries (used by historical replay)
CREATE INDEX IF NOT EXISTS ix_snapshot_replication_target_time
    ON public.snapshot_replication_lag (target_id, snapshot_time DESC);

-- Index for detecting inactive slots across all targets
CREATE INDEX IF NOT EXISTS ix_snapshot_replication_inactive_slots
    ON public.snapshot_replication_lag (target_id, snapshot_time DESC)
    WHERE slot_active = FALSE AND retained_wal_bytes IS NOT NULL;

-- Record this migration
INSERT INTO public.schema_migrations
    (component_name, version_number, script_name, success_flag)
VALUES
    ('AI_SQL_Analyzer', '004', '004_create_snapshot_replication_lag.sql', TRUE)
ON CONFLICT (component_name, version_number) DO NOTHING;

COMMIT;
