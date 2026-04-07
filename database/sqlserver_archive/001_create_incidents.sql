-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Migration 001: Create dbo.Incidents
-- Safe: idempotent CREATE (IF OBJECT_ID guard), never drops data
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
IF OBJECT_ID('dbo.Incidents', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.Incidents (
        id                  INT IDENTITY(1,1) NOT NULL
            CONSTRAINT PK_Incidents PRIMARY KEY CLUSTERED,
        created_at          DATETIME2(7) NOT NULL
            CONSTRAINT DF_Incidents_created_at DEFAULT SYSUTCDATETIME(),
        incident_type       VARCHAR(100)     NOT NULL,
        job_name            VARCHAR(200)     NULL,
        current_duration    FLOAT            NULL,
        baseline_duration   FLOAT            NULL,
        root_cause          NVARCHAR(500)    NULL,
        confidence_score    FLOAT            NULL,
        evidence            NVARCHAR(MAX)    NULL,
        recommended_actions NVARCHAR(MAX)    NULL,
        ai_model            VARCHAR(100)     NULL,
        event_start         DATETIME2(7)     NULL,
        event_end           DATETIME2(7)     NULL
    );

    CREATE NONCLUSTERED INDEX IX_Incidents_job_created_at
        ON dbo.Incidents (job_name, created_at DESC);

    CREATE NONCLUSTERED INDEX IX_Incidents_event_start
        ON dbo.Incidents (event_start DESC)
        WHERE event_start IS NOT NULL;

    PRINT 'Created dbo.Incidents';
END
ELSE
    PRINT 'dbo.Incidents already exists — skipped';
GO
