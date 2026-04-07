-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Migration 002: Create dbo.JobHistory and dbo.QueryMetrics (if absent)
-- Safe: guarded by OBJECT_ID checks — never overwrites existing tables
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
IF OBJECT_ID('dbo.JobHistory', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.JobHistory (
        job_id            INT IDENTITY(1,1) NOT NULL
            CONSTRAINT PK_JobHistory PRIMARY KEY CLUSTERED,
        job_name          VARCHAR(200) NOT NULL,
        run_date          DATETIME2(7) NOT NULL,
        duration_seconds  INT          NOT NULL,
        status            VARCHAR(20)  NOT NULL,
        instance_id       INT          NOT NULL,
        run_end_date      AS (DATEADD(SECOND, ISNULL(duration_seconds, 0), run_date)) PERSISTED,
        CONSTRAINT UQ_JobHistory_instance_id UNIQUE NONCLUSTERED (instance_id)
    );

    CREATE NONCLUSTERED INDEX IX_JobHistory_job_run_date
        ON dbo.JobHistory (job_name, run_date DESC);

    PRINT 'Created dbo.JobHistory';
END
ELSE
    PRINT 'dbo.JobHistory already exists — skipped';
GO

IF OBJECT_ID('dbo.QueryMetrics', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.QueryMetrics (
        query_id        INT          NOT NULL,
        execution_time  DATETIME2(7) NOT NULL,
        duration_ms     INT          NOT NULL,
        cpu_ms          INT          NOT NULL,
        reads           BIGINT       NOT NULL,
        plan_id         INT          NOT NULL
    );

    CREATE NONCLUSTERED INDEX IX_QueryMetrics_query_exec
        ON dbo.QueryMetrics (query_id, execution_time DESC);

    PRINT 'Created dbo.QueryMetrics';
END
ELSE
    PRINT 'dbo.QueryMetrics already exists — skipped';
GO

IF OBJECT_ID('dbo.IngestionWatermark', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.IngestionWatermark (
        source_name              SYSNAME      NOT NULL
            CONSTRAINT PK_IngestionWatermark PRIMARY KEY CLUSTERED,
        last_ingested_datetime   DATETIME2(0) NOT NULL
    );
    PRINT 'Created dbo.IngestionWatermark';
END
ELSE
    PRINT 'dbo.IngestionWatermark already exists — skipped';
GO
