-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Migration 004: Add event_start / event_end to dbo.Incidents (if absent)
-- Safe: additive only — no existing data touched
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- event_start: when the underlying SQL event began (deadlock time, job start, etc.)
IF NOT EXISTS (
    SELECT 1 FROM sys.columns
    WHERE object_id = OBJECT_ID('dbo.Incidents') AND name = 'event_start'
)
BEGIN
    ALTER TABLE dbo.Incidents ADD event_start DATETIME2(7) NULL;
    PRINT 'Added event_start to dbo.Incidents';
END
ELSE
    PRINT 'event_start already exists — skipped';
GO

-- event_end: when the event ended (job completion, lock release, etc.)
IF NOT EXISTS (
    SELECT 1 FROM sys.columns
    WHERE object_id = OBJECT_ID('dbo.Incidents') AND name = 'event_end'
)
BEGIN
    ALTER TABLE dbo.Incidents ADD event_end DATETIME2(7) NULL;
    PRINT 'Added event_end to dbo.Incidents';
END
ELSE
    PRINT 'event_end already exists — skipped';
GO

-- Index for temporal correlation queries (find_historical_patterns, correlate_issues_by_time)
IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE object_id = OBJECT_ID('dbo.Incidents') AND name = 'IX_Incidents_event_start'
)
BEGIN
    CREATE NONCLUSTERED INDEX IX_Incidents_event_start
        ON dbo.Incidents (event_start DESC)
        WHERE event_start IS NOT NULL;
    PRINT 'Created IX_Incidents_event_start';
END
ELSE
    PRINT 'IX_Incidents_event_start already exists — skipped';
GO
