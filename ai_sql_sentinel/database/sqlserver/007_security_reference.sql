-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- POST-MIGRATION NOTE (read before running this file)
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- After the PostgreSQL repository migration, the SQL Server login (DB_USER /
-- opsinsights_svc) is a READ-ONLY evidence source account.  The only SQL Server
-- permission it needs is VIEW SERVER STATE.
--
-- The database-level GRANTs below (INSERT on dbo.Incidents, dbo.AlertQuality,
-- etc.) are NO LONGER REQUIRED because those tables no longer exist in the
-- monitored SQL Server database — they live in PostgreSQL.
--
-- This file is preserved for historical reference and rollback purposes only.
-- The archive copy is in database/sqlserver_archive/007_security_reference.sql.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- MINIMUM REQUIRED after migration:
-- GRANT VIEW SERVER STATE TO [opsinsights_svc];

-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Migration 007: Security permissions reference
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- This file is NOT executed by preflight_setup.py.
-- It documents the permissions that preflight CHECKS FOR but cannot grant
-- automatically (because granting server-level permissions requires sysadmin).
--
-- Run these manually as a sysadmin before first deployment, or verify
-- via preflight_setup.py --check-only to see what is missing.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- ── Required server-level permissions ────────────────────────────────────────
-- VIEW SERVER STATE is needed for DMV queries (sys.dm_exec_requests, ring buffers, etc.)
-- Must be granted by sysadmin; cannot be auto-applied.

GRANT VIEW SERVER STATE TO [opsinsights_svc];
GO

-- ── Required database-level permissions ──────────────────────────────────────
USE OpsInsights;
GO

-- Core: incident detection and storage
GRANT SELECT, INSERT ON dbo.Incidents         TO [opsinsights_svc];
GRANT SELECT, INSERT ON dbo.JobHistory        TO [opsinsights_svc];
GRANT SELECT          ON dbo.QueryMetrics     TO [opsinsights_svc];
GRANT SELECT, INSERT  ON dbo.IngestionWatermark TO [opsinsights_svc];

-- Historical snapshots (only needed if FEATURE_SNAPSHOTS=true)
GRANT SELECT, INSERT ON dbo.SnapshotBlocking       TO [opsinsights_svc];
GRANT SELECT, INSERT ON dbo.SnapshotDeadlocks      TO [opsinsights_svc];
GRANT SELECT, INSERT ON dbo.SnapshotMemoryPressure TO [opsinsights_svc];
GRANT SELECT, INSERT ON dbo.SnapshotCpuPressure    TO [opsinsights_svc];
GRANT SELECT, INSERT ON dbo.SnapshotCdcLogPressure TO [opsinsights_svc];

-- Schema version tracking
GRANT SELECT, INSERT ON dbo.Schema_Migrations TO [opsinsights_svc];
GO

-- ── Stored procedure execute permissions ─────────────────────────────────────
-- If using the usp_Ingest_SQLAgent_JobHistory stored procedure:
GRANT EXECUTE ON dbo.usp_Ingest_SQLAgent_JobHistory TO [opsinsights_svc];
GO

-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- preflight_setup.py checks the following permissions at runtime:
--
--  SERVER-LEVEL (via fn_my_permissions / HAS_PERMS_BY_NAME):
--    VIEW SERVER STATE
--
--  DATABASE-LEVEL:
--    SELECT on dbo.Incidents
--    INSERT on dbo.Incidents
--    SELECT on dbo.JobHistory
--    SELECT on dbo.SnapshotBlocking      (if FEATURE_SNAPSHOTS=true)
--    SELECT on dbo.SnapshotDeadlocks     (if FEATURE_SNAPSHOTS=true)
--    SELECT on dbo.SnapshotMemoryPressure (if FEATURE_SNAPSHOTS=true)
--    SELECT on dbo.SnapshotCpuPressure   (if FEATURE_SNAPSHOTS=true)
--    SELECT on dbo.SnapshotCdcLogPressure (if FEATURE_SNAPSHOTS=true)
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
