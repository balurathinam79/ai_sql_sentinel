-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Migration 005: Add supporting indexes (all guarded — safe to re-run)
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- dbo.Incidents: cross-incident memory lookup (fetch_recent_incidents_for_job)
IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE object_id = OBJECT_ID('dbo.Incidents') AND name = 'IX_Incidents_job_created_at'
)
BEGIN
    CREATE NONCLUSTERED INDEX IX_Incidents_job_created_at
        ON dbo.Incidents (job_name, created_at DESC)
        INCLUDE (incident_type, root_cause, confidence_score);
    PRINT 'Created IX_Incidents_job_created_at';
END
ELSE
    PRINT 'IX_Incidents_job_created_at already exists — skipped';
GO

-- dbo.JobHistory: job baseline calculation (find_slow_jobs, find_trending_jobs)
IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE object_id = OBJECT_ID('dbo.JobHistory') AND name = 'IX_JobHistory_job_run_date'
)
    AND OBJECT_ID('dbo.JobHistory', 'U') IS NOT NULL
BEGIN
    CREATE NONCLUSTERED INDEX IX_JobHistory_job_run_date
        ON dbo.JobHistory (job_name, run_date DESC)
        INCLUDE (duration_seconds, status);
    PRINT 'Created IX_JobHistory_job_run_date';
END
GO

-- dbo.QueryMetrics: query regression lookups (get_query_context)
IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE object_id = OBJECT_ID('dbo.QueryMetrics') AND name = 'IX_QueryMetrics_query_exec'
)
    AND OBJECT_ID('dbo.QueryMetrics', 'U') IS NOT NULL
BEGIN
    CREATE NONCLUSTERED INDEX IX_QueryMetrics_query_exec
        ON dbo.QueryMetrics (query_id, execution_time DESC)
        INCLUDE (duration_ms, cpu_ms, reads, plan_id);
    PRINT 'Created IX_QueryMetrics_query_exec';
END
GO
