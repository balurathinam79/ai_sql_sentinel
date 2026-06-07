-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Migration 003: Create snapshot tables for historical DMV replay
-- Safe: all tables guarded by OBJECT_ID checks
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- ── SnapshotBlocking ──────────────────────────────────────────────────────────
IF OBJECT_ID('dbo.SnapshotBlocking', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.SnapshotBlocking (
        id                    BIGINT IDENTITY(1,1) PRIMARY KEY,
        snapshot_time         DATETIME2(3) NOT NULL,
        session_id            INT          NOT NULL,
        blocking_session_id   INT          NOT NULL,
        wait_type             VARCHAR(60)  NULL,
        wait_time             BIGINT       NULL,
        status                VARCHAR(30)  NULL,
        command               VARCHAR(32)  NULL,
        db_name               NVARCHAR(128) NULL,
        login_name            NVARCHAR(128) NULL,
        host_name             NVARCHAR(128) NULL,
        program_name          NVARCHAR(128) NULL
    );
    CREATE NONCLUSTERED INDEX IX_SnapshotBlocking_snapshot_time
        ON dbo.SnapshotBlocking (snapshot_time DESC)
        INCLUDE (session_id, blocking_session_id, wait_type, wait_time);
    PRINT 'Created dbo.SnapshotBlocking';
END
ELSE
    PRINT 'dbo.SnapshotBlocking already exists — skipped';
GO

-- ── SnapshotDeadlocks ─────────────────────────────────────────────────────────
IF OBJECT_ID('dbo.SnapshotDeadlocks', 'U') IS NULL
BEGIN
     CREATE TABLE dbo.SnapshotDeadlocks (
        id                 INT IDENTITY(1,1) PRIMARY KEY,
        snapshot_time      DATETIME2(3)   NOT NULL,
        deadlock_time      DATETIME2(3)   NOT NULL,
        victim_process_id  VARCHAR(50)    NULL,
        deadlock_graph     NVARCHAR(MAX)  NULL,
        contested_object   NVARCHAR(256)  NULL,
        db_name            NVARCHAR(128)  NULL
    );

    CREATE UNIQUE INDEX UX_SnapshotDeadlocks_deadlock_time
        ON dbo.SnapshotDeadlocks (deadlock_time);

    CREATE INDEX IX_SnapshotDeadlocks_snapshot_time
        ON dbo.SnapshotDeadlocks (snapshot_time DESC);
    PRINT 'Created dbo.SnapshotDeadlocks';
END
ELSE
    PRINT 'dbo.SnapshotDeadlocks already exists — skipped';
GO

-- ── SnapshotMemoryPressure ────────────────────────────────────────────────────
IF OBJECT_ID('dbo.SnapshotMemoryPressure', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.SnapshotMemoryPressure (
        [id] [bigint] IDENTITY(1,1) NOT NULL,
		[snapshot_time] [datetime2](3) NOT NULL,
		[server_memory_pct] [int] NULL,
		[available_physical_kb] [bigint] NULL,
		[session_id] [int] NULL,
		[wait_type] [varchar](60) NULL,
		[wait_time] [bigint] NULL,
		[total_elapsed_time] [bigint] NULL,
		[cpu_time] [bigint] NULL,
		[requested_memory_kb] [bigint] NULL,
		[granted_memory_kb] [bigint] NULL,
		[required_memory_kb] [bigint] NULL,
		[used_memory_kb] [bigint] NULL,
		[ideal_memory_kb] [bigint] NULL,
		[login_name] [nvarchar](128) NULL,
		[host_name] [nvarchar](128) NULL,
		[program_name] [nvarchar](128) NULL,
		[db_name] [nvarchar](128) NULL,
		[avg_grant_ms] bigint NULL,
	PRIMARY KEY CLUSTERED 
	(
		[id] ASC
	)WITH (PAD_INDEX = OFF, STATISTICS_NORECOMPUTE = OFF, IGNORE_DUP_KEY = OFF, ALLOW_ROW_LOCKS = ON, ALLOW_PAGE_LOCKS = ON, OPTIMIZE_FOR_SEQUENTIAL_KEY = OFF) ON [PRIMARY]
	) ON [PRIMARY];
    CREATE NONCLUSTERED INDEX IX_SnapshotMemoryPressure_snapshot_time
        ON dbo.SnapshotMemoryPressure (snapshot_time DESC);
    PRINT 'Created dbo.SnapshotMemoryPressure';
END
ELSE
    PRINT 'dbo.SnapshotMemoryPressure already exists — skipped';
GO

-- ── SnapshotCpuPressure ───────────────────────────────────────────────────────
IF OBJECT_ID('dbo.SnapshotCpuPressure', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.SnapshotCpuPressure (
        [id] [bigint] IDENTITY(1,1) NOT NULL,
		[snapshot_time] [datetime2](3) NOT NULL,
		[avg_sql_cpu_pct] [float] NULL,
		[max_sql_cpu_pct] [float] NULL,
		[cpu_samples] [int] NULL,
		[session_id] [int] NULL,
		[wait_type] [varchar](60) NULL,
		[wait_time] [bigint] NULL,
		[cpu_time] [bigint] NULL,
		[total_elapsed_time] [bigint] NULL,
		[logical_reads] [bigint] NULL,
		[login_name] [nvarchar](128) NULL,
		[host_name] [nvarchar](128) NULL,
		[program_name] [nvarchar](128) NULL,
		[db_name] [nvarchar](128) NULL,
	PRIMARY KEY CLUSTERED 
	(
		[id] ASC
	)WITH (PAD_INDEX = OFF, STATISTICS_NORECOMPUTE = OFF, IGNORE_DUP_KEY = OFF, ALLOW_ROW_LOCKS = ON, ALLOW_PAGE_LOCKS = ON, OPTIMIZE_FOR_SEQUENTIAL_KEY = OFF) ON [PRIMARY]
	) ON [PRIMARY];
    CREATE NONCLUSTERED INDEX IX_SnapshotCpuPressure_snapshot_time
        ON dbo.SnapshotCpuPressure (snapshot_time DESC);
    PRINT 'Created dbo.SnapshotCpuPressure';
END
ELSE
    PRINT 'dbo.SnapshotCpuPressure already exists — skipped';
GO

-- ── SnapshotCdcLogPressure ────────────────────────────────────────────────────
IF OBJECT_ID('dbo.SnapshotCdcLogPressure', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.SnapshotCdcLogPressure (
        [id] [int] IDENTITY(1,1) NOT NULL,
		[snapshot_time] [datetime2](3) NOT NULL,
		[max_avg_write_ms] [float] NULL,
		[top_stall_db] [nvarchar](128) NULL,
		[scan_start_time] [datetime2](3) NULL,
		[scan_end_time] [datetime2](3) NULL,
		[scan_duration_seconds] [int] NULL,
		[command_count] [int] NULL,
		[tran_count] [int] NULL,
		[scan_status] [varchar](20) NULL,
	PRIMARY KEY CLUSTERED 
	(
		[id] ASC
	)WITH (PAD_INDEX = OFF, STATISTICS_NORECOMPUTE = OFF, IGNORE_DUP_KEY = OFF, ALLOW_ROW_LOCKS = ON, ALLOW_PAGE_LOCKS = ON, OPTIMIZE_FOR_SEQUENTIAL_KEY = OFF) ON [PRIMARY]
	) ON [PRIMARY];
    CREATE NONCLUSTERED INDEX IX_SnapshotCdcLogPressure_snapshot_time
        ON dbo.SnapshotCdcLogPressure (snapshot_time DESC);
    PRINT 'Created dbo.SnapshotCdcLogPressure';
END
ELSE
    PRINT 'dbo.SnapshotCdcLogPressure already exists — skipped';
GO
