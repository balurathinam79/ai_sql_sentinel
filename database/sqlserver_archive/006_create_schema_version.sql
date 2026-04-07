-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Migration 006: Create dbo.Schema_Migrations
-- This table tracks which migrations have been applied.
-- It is the FIRST thing preflight_setup.py creates (bootstrap migration).
-- Safe: idempotent
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
IF OBJECT_ID('dbo.Schema_Migrations', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.Schema_Migrations (
        id              INT IDENTITY(1,1) NOT NULL
            CONSTRAINT PK_SchemaVersion PRIMARY KEY CLUSTERED,
        component_name  VARCHAR(100)  NOT NULL,   -- e.g. 'AI_SQL_Analyzer'
        version_number  VARCHAR(20)   NOT NULL,   -- e.g. '006'
        applied_at      DATETIME2(7)  NOT NULL
            CONSTRAINT DF_SchemaVersion_applied_at DEFAULT SYSUTCDATETIME(),
        applied_by      NVARCHAR(128) NOT NULL    -- SYSTEM_USER at time of apply
            CONSTRAINT DF_SchemaVersion_applied_by DEFAULT SYSTEM_USER,
        script_name     VARCHAR(260)  NOT NULL,   -- filename, e.g. '006_schema_version.sql'
        checksum        VARCHAR(64)   NULL,       -- SHA-256 of script content (optional)
        success_flag    BIT           NOT NULL
            CONSTRAINT DF_SchemaVersion_success DEFAULT 1,
        notes           NVARCHAR(500) NULL
    );

    CREATE NONCLUSTERED INDEX IX_SchemaVersion_component_version
        ON dbo.Schema_Migrations (component_name, version_number);

    PRINT 'Created dbo.Schema_Migrations';
END
ELSE
    PRINT 'dbo.Schema_Migrations already exists — skipped';
GO
