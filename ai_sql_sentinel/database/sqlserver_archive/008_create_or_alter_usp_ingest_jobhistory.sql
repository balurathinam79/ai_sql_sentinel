-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Migration 008: Create or update usp_Ingest_SQLAgent_JobHistory
--
-- Safe:  CREATE OR ALTER is idempotent — safe to re-run on every deployment.
--        The procedure itself guards against Azure SQL Database (EngineEdition 5)
--        and gracefully skips the Query Store section when QS is not enabled.
--
-- What it does:
--   Part 1 — Ingests SQL Agent job completions from msdb.dbo.sysjobhistory
--             into dbo.JobHistory using instance_id as natural dedup key.
--             Advances the 'SQLAgentJobHistory' watermark.
--
--   Part 2 — Ingests query execution stats from sys.query_store_* views
--             into dbo.QueryMetrics. Skips entirely (with PRINT notice) when
--             Query Store is not enabled on the OpsInsights database.
--             Advances the 'QueryStoreMetrics' watermark.
--
-- Query Store note:
--   Query Store must be enabled on the OpsInsights database for Part 2 to run.
--   If it is not enabled, Part 1 still runs normally and a clear message is
--   printed. Enable with:
--       ALTER DATABASE OpsInsights SET QUERY_STORE = ON;
--       ALTER DATABASE OpsInsights SET QUERY_STORE (
--           OPERATION_MODE = READ_WRITE,
--           MAX_STORAGE_SIZE_MB = 1024,
--           QUERY_CAPTURE_MODE = AUTO
--       );
--   preflight_setup.py will warn about this automatically.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

CREATE OR ALTER PROCEDURE [dbo].[usp_Ingest_SQLAgent_JobHistory]
AS
BEGIN
    SET NOCOUNT ON;

    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    -- Engine Guard: Azure SQL Database does not support msdb cross-db queries
    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    IF SERVERPROPERTY('EngineEdition') = 5  -- Azure SQL Database
    BEGIN
        RAISERROR(
            'This procedure requires SQL Server Agent (on-prem or Managed Instance). 
             Azure SQL Database does not support msdb cross-database queries.',
            16, 1
        );
        RETURN;
    END

    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    -- Watermark Initialization
    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    DECLARE @last_job DATETIME2(0);

    SELECT @last_job = last_ingested_datetime
    FROM   dbo.IngestionWatermark
    WHERE  source_name = 'SQLAgentJobHistory';

    -- Seed on first run: look back 7 days to capture recent history
    IF @last_job IS NULL
    BEGIN
        SET @last_job = DATEADD(DAY, -7, SYSUTCDATETIME());
        IF NOT EXISTS (SELECT 1 FROM dbo.IngestionWatermark WHERE source_name = 'SQLAgentJobHistory')
            INSERT INTO dbo.IngestionWatermark (source_name, last_ingested_datetime)
            VALUES ('SQLAgentJobHistory', @last_job);
    END

    -- Separate watermark for Query Store to avoid double-insert conflicts
    DECLARE @last_qs DATETIME2(0);

    SELECT @last_qs = last_ingested_datetime
    FROM   dbo.IngestionWatermark
    WHERE  source_name = 'QueryStoreMetrics';

    IF @last_qs IS NULL
    BEGIN
        SET @last_qs = DATEADD(DAY, -7, SYSUTCDATETIME());
        IF NOT EXISTS (SELECT 1 FROM dbo.IngestionWatermark WHERE source_name = 'QueryStoreMetrics')
            INSERT INTO dbo.IngestionWatermark (source_name, last_ingested_datetime)
            VALUES ('QueryStoreMetrics', @last_qs);
    END

    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    -- Part 1: Ingest JobHistory from msdb
    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    ;WITH src AS
    (
        SELECT
            h.instance_id,
            j.name  AS job_name,
            CAST(msdb.dbo.agent_datetime(h.run_date, h.run_time) AS DATETIME2(7)) AS run_date,
            (h.run_duration / 10000) * 3600
                + ((h.run_duration % 10000) / 100) * 60
                + (h.run_duration % 100) AS duration_seconds,
            CASE h.run_status
                WHEN 0 THEN 'Failed'
                WHEN 1 THEN 'Succeeded'
                WHEN 2 THEN 'Retry'
                WHEN 3 THEN 'Canceled'
                WHEN 4 THEN 'In Progress'
                ELSE       'Unknown'
            END AS status
        FROM msdb.dbo.sysjobhistory h
        JOIN msdb.dbo.sysjobs       j ON j.job_id = h.job_id
        WHERE h.step_id = 0   -- job-level completion only, not individual steps
          AND msdb.dbo.agent_datetime(h.run_date, h.run_time) > @last_job
    )
    INSERT INTO dbo.JobHistory (instance_id, job_name, run_date, duration_seconds, status)
    SELECT s.instance_id, s.job_name, s.run_date, s.duration_seconds, s.status
    FROM   src s
    WHERE  NOT EXISTS (
        SELECT 1 FROM dbo.JobHistory t WHERE t.instance_id = s.instance_id
    );

    DECLARE @job_rows_inserted INT = @@ROWCOUNT;

    -- Advance JobHistory watermark (only rows newer than previous watermark)
    DECLARE @new_last_job DATETIME2(0);
    SELECT  @new_last_job = ISNULL(CAST(MAX(run_date) AS DATETIME2(0)), @last_job)
    FROM    dbo.JobHistory
    WHERE   run_date > @last_job;

    UPDATE dbo.IngestionWatermark
    SET    last_ingested_datetime = @new_last_job
    WHERE  source_name = 'SQLAgentJobHistory';

    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    -- Part 2: Ingest QueryMetrics from Query Store
    --
    -- Query Store guard: check actual_state before touching sys.query_store_*
    -- views.  When QS is OFF the views still exist but return no rows and
    -- actual_state = 0 (OFF) or 3 (ERROR).  We skip rather than insert zeros.
    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    DECLARE @qs_state     TINYINT;
    DECLARE @qs_state_desc NVARCHAR(60);
    DECLARE @qs_rows_inserted INT = 0;

    SELECT  @qs_state      = actual_state,
            @qs_state_desc = actual_state_desc
    FROM    sys.database_query_store_options;

    IF @qs_state IN (1, 2)   -- 1 = READ_WRITE, 2 = READ_ONLY (still queryable)
    BEGIN
        INSERT INTO dbo.QueryMetrics (query_id, execution_time, duration_ms, cpu_ms, reads, plan_id)
        SELECT
            q.query_id,
            rs.last_execution_time,
            rs.avg_duration / 1000.0  AS duration_ms,   -- microseconds → milliseconds
            rs.avg_cpu_time / 1000.0  AS cpu_ms,
            rs.avg_logical_io_reads   AS reads,
            p.plan_id
        FROM sys.query_store_query         q
        JOIN sys.query_store_plan          p  ON q.query_id = p.query_id
        JOIN sys.query_store_runtime_stats rs ON p.plan_id  = rs.plan_id
        WHERE rs.last_execution_time > @last_qs
          AND NOT EXISTS (
              SELECT 1 FROM dbo.QueryMetrics t
              WHERE  t.query_id       = q.query_id
                AND  t.plan_id        = p.plan_id
                AND  t.execution_time = rs.last_execution_time
          );

        SET @qs_rows_inserted = @@ROWCOUNT;

        -- Advance QueryMetrics watermark
        DECLARE @new_last_qs DATETIME2(0);
        SELECT  @new_last_qs = ISNULL(CAST(MAX(execution_time) AS DATETIME2(0)), @last_qs)
        FROM    dbo.QueryMetrics
        WHERE   execution_time > @last_qs;

        UPDATE dbo.IngestionWatermark
        SET    last_ingested_datetime = @new_last_qs
        WHERE  source_name = 'QueryStoreMetrics';
    END
    ELSE
    BEGIN
        -- Query Store not active: print a clear notice so scheduled job logs
        -- show exactly why QueryMetrics were not populated.
        PRINT '⚠  Query Store is not enabled or is in an error state on this database.';
        PRINT '   Current state: ' + ISNULL(@qs_state_desc, 'UNKNOWN');
        PRINT '   QueryMetrics will be empty until Query Store is activated.';
        PRINT '   To enable, run as a db_owner or sysadmin:';
        PRINT '       ALTER DATABASE ' + DB_NAME() + ' SET QUERY_STORE = ON;';
        PRINT '       ALTER DATABASE ' + DB_NAME() + ' SET QUERY_STORE (';
        PRINT '           OPERATION_MODE    = READ_WRITE,';
        PRINT '           MAX_STORAGE_SIZE_MB = 1024,';
        PRINT '           QUERY_CAPTURE_MODE = AUTO';
        PRINT '       );';
        PRINT '   After enabling, re-run this procedure to begin data collection.';
        PRINT '   job_slowdown and plan_regression detectors require QueryMetrics data.';
    END

    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    -- Summary
    -- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    PRINT '✓ JobHistory:   ' + CAST(@job_rows_inserted AS VARCHAR) + ' row(s) inserted';
    PRINT '✓ QueryMetrics: ' + CAST(@qs_rows_inserted  AS VARCHAR) + ' row(s) inserted';
END
GO
