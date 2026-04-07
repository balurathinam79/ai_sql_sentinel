-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- SECURITY_login.sql
-- Run this ONCE in SSMS as sysadmin to create the dedicated OpsInsights login.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- BEFORE RUNNING: Replace <STRONG_PASSWORD_HERE> with a real password.
-- Generate one: python -c "import secrets; print(secrets.token_urlsafe(20))"
-- Store that password in .env as DB_PASSWORD.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

USE [master];
GO

-- Step 1: Create the login
IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'opsinsights_svc')
BEGIN
    CREATE LOGIN [opsinsights_svc]
        WITH PASSWORD     = N'<STRONG_PASSWORD_HERE>',
             CHECK_POLICY = ON;
    PRINT 'Created login opsinsights_svc';
END
ELSE
    PRINT 'Login opsinsights_svc already exists';
GO

-- Step 2: Grant DMV read access (blocking, memory, CPU evidence)
GRANT VIEW SERVER STATE TO [opsinsights_svc];
PRINT 'Granted VIEW SERVER STATE';
GO

-- Step 3: SQL Agent job history access (read-only)
USE [msdb];
GO
IF NOT EXISTS (SELECT 1 FROM msdb.sys.database_principals WHERE name = N'opsinsights_svc')
    CREATE USER [opsinsights_svc] FOR LOGIN [opsinsights_svc];
GO
EXEC msdb.dbo.sp_addrolemember N'SQLAgentReaderRole', N'opsinsights_svc';
PRINT 'Granted SQLAgentReaderRole in msdb';
GO

-- Step 4: OpsInsights database permissions
USE [OpsInsights];
GO
IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'opsinsights_svc')
    CREATE USER [opsinsights_svc] FOR LOGIN [opsinsights_svc];
GO

GRANT SELECT ON OBJECT::dbo.JobHistory             TO [opsinsights_svc];
GRANT SELECT ON OBJECT::dbo.QueryMetrics           TO [opsinsights_svc];
GRANT SELECT ON OBJECT::dbo.Incidents              TO [opsinsights_svc];
GRANT SELECT ON OBJECT::dbo.IngestionWatermark     TO [opsinsights_svc];
GRANT SELECT ON OBJECT::dbo.SnapshotBlocking       TO [opsinsights_svc];
GRANT SELECT ON OBJECT::dbo.SnapshotDeadlocks      TO [opsinsights_svc];
GRANT SELECT ON OBJECT::dbo.SnapshotMemoryPressure TO [opsinsights_svc];
GRANT SELECT ON OBJECT::dbo.SnapshotCpuPressure    TO [opsinsights_svc];
GRANT SELECT ON OBJECT::dbo.SnapshotCdcLogPressure TO [opsinsights_svc];

GRANT INSERT ON OBJECT::dbo.Incidents              TO [opsinsights_svc];
GRANT INSERT ON OBJECT::dbo.SnapshotBlocking       TO [opsinsights_svc];
GRANT INSERT ON OBJECT::dbo.SnapshotDeadlocks      TO [opsinsights_svc];
GRANT INSERT ON OBJECT::dbo.SnapshotMemoryPressure TO [opsinsights_svc];
GRANT INSERT ON OBJECT::dbo.SnapshotCpuPressure    TO [opsinsights_svc];
GRANT INSERT ON OBJECT::dbo.SnapshotCdcLogPressure TO [opsinsights_svc];

GRANT UPDATE ON OBJECT::dbo.IngestionWatermark TO [opsinsights_svc];
GRANT INSERT ON OBJECT::dbo.IngestionWatermark TO [opsinsights_svc];
GRANT EXECUTE ON OBJECT::dbo.usp_Ingest_SQLAgent_JobHistory TO [opsinsights_svc];
GRANT VIEW DATABASE STATE TO [opsinsights_svc];

GRANT CREATE TABLE TO [opsinsights_svc];
GRANT ALTER ON SCHEMA::dbo TO [opsinsights_svc];
GRANT CREATE PROCEDURE TO [opsinsights_svc];
GRANT SELECT, INSERT, UPDATE ON dbo.Schema_Migrations TO [opsinsights_svc];

PRINT 'All OpsInsights permissions granted to opsinsights_svc';
GO
