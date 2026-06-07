-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- database/sqlserver/009_create_alert_quality.sql
-- AI SQL Analyzer — Phase 1 & 2: Alert Quality Tracking
--
-- Creates dbo.AlertQuality — the audit trail for every suppression decision
-- and every fired alert.  Provides the data source for --quality-report.
--
-- Safe to run multiple times (all DDL is idempotent).
-- Run as db_owner or sysadmin against the OpsInsights database.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- ── Create table if it does not exist ────────────────────────────────────────
IF OBJECT_ID('dbo.AlertQuality', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.AlertQuality (
        id                  INT IDENTITY(1,1)   NOT NULL
            CONSTRAINT PK_AlertQuality PRIMARY KEY CLUSTERED,

        -- When this row was recorded (UTC)
        recorded_at         DATETIME2(7)        NOT NULL
            CONSTRAINT DF_AlertQuality_recorded_at DEFAULT SYSUTCDATETIME(),

        -- Link back to dbo.Incidents for fired alerts.
        -- NULL for suppressed events (they never reach dbo.Incidents).
        incident_id         INT                 NULL
            CONSTRAINT FK_AlertQuality_Incidents
                FOREIGN KEY REFERENCES dbo.Incidents(Incident_id)
                ON DELETE SET NULL,

        -- Which detector fired (or was suppressed)
        issue_type          VARCHAR(100)        NOT NULL,

        -- Job name or synthetic name (e.g. DEADLOCK_EVENT)
        job_name            VARCHAR(200)        NULL,

        -- What happened to this alert
        -- 'fired'       — passed suppression check, sent to AI, stored in Incidents
        -- 'suppressed'  — stopped by a suppression rule before AI call
        -- 'acknowledged'— operator has reviewed this alert (future use)
        -- 'false_positive' — shortcut: same as fired + operator_feedback=false_positive
        action              VARCHAR(20)         NOT NULL
            CONSTRAINT CK_AlertQuality_action
                CHECK (action IN ('fired', 'suppressed', 'acknowledged', 'false_positive')),

        -- Populated when action='suppressed' — which rule triggered
        -- e.g. "cooldown | job=Daily_ETL | last_fired=2026-03-13 05:12 | 87min ago"
        suppression_reason  VARCHAR(500)        NULL,

        -- D8 severity score at time of evaluation (NULL for other detectors)
        severity_score      INT                 NULL,

        -- AI confidence score from the stored incident (populated for action='fired')
        confidence_score    FLOAT               NULL,

        -- Operator feedback — populated via feedback.py or direct UPDATE
        operator_feedback   VARCHAR(20)         NULL
            CONSTRAINT CK_AlertQuality_feedback
                CHECK (operator_feedback IN ('true_positive', 'false_positive', 'noise') OR operator_feedback IS NULL),

        -- Free-text notes from the operator
        feedback_notes      NVARCHAR(500)       NULL,

        -- Audit fields
        created_by          VARCHAR(100)        NULL
            CONSTRAINT DF_AlertQuality_created_by DEFAULT SYSTEM_USER
    );
    PRINT 'Created dbo.AlertQuality';
END
ELSE
    PRINT 'dbo.AlertQuality already exists — skipping CREATE TABLE';
GO

-- ── Indexes ────────────────────────────────────────────────────────────────
-- Supports: quality report queries (issue_type, action, date range)
IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE object_id = OBJECT_ID('dbo.AlertQuality')
      AND name = 'IX_AlertQuality_IssueType_Action_Date'
)
BEGIN
    CREATE NONCLUSTERED INDEX IX_AlertQuality_IssueType_Action_Date
        ON dbo.AlertQuality (issue_type, action, recorded_at DESC)
        INCLUDE (confidence_score, operator_feedback);
    PRINT 'Created index IX_AlertQuality_IssueType_Action_Date';
END
GO

-- Supports: feedback lookups by incident_id
IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE object_id = OBJECT_ID('dbo.AlertQuality')
      AND name = 'IX_AlertQuality_IncidentId'
)
BEGIN
    CREATE NONCLUSTERED INDEX IX_AlertQuality_IncidentId
        ON dbo.AlertQuality (incident_id)
        WHERE incident_id IS NOT NULL;
    PRINT 'Created index IX_AlertQuality_IncidentId';
END
GO

-- ── Grant permissions to opsinsights_svc ──────────────────────────────────
-- detect_issues.py (and quality modules) run as opsinsights_svc.
-- It needs INSERT (to record fired/suppressed rows) and SELECT (for metrics).
-- It does NOT need UPDATE (feedback.py also runs as opsinsights_svc and uses UPDATE).
IF EXISTS (SELECT 1 FROM sys.database_principals WHERE name = 'opsinsights_svc')
BEGIN
    GRANT SELECT ON dbo.AlertQuality TO opsinsights_svc;
    GRANT INSERT ON dbo.AlertQuality TO opsinsights_svc;
    GRANT UPDATE ON dbo.AlertQuality TO opsinsights_svc;
    PRINT 'Granted SELECT, INSERT, UPDATE on dbo.AlertQuality to opsinsights_svc';
END
ELSE
    PRINT 'opsinsights_svc login not found — run SECURITY_login.sql first';
GO

-- ── Verification query ────────────────────────────────────────────────────
-- Run this as opsinsights_svc to confirm all permissions are in place:
--
-- SELECT
--     'SELECT dbo.AlertQuality'  AS permission_name,
--     HAS_PERMS_BY_NAME('dbo.AlertQuality', 'OBJECT', 'SELECT') AS has_permission
-- UNION ALL
-- SELECT 'INSERT dbo.AlertQuality',
--     HAS_PERMS_BY_NAME('dbo.AlertQuality', 'OBJECT', 'INSERT')
-- UNION ALL
-- SELECT 'UPDATE dbo.AlertQuality',
--     HAS_PERMS_BY_NAME('dbo.AlertQuality', 'OBJECT', 'UPDATE');
-- ── End of 009_create_alert_quality.sql ───────────────────────────────────
