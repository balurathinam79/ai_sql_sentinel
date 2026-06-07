"""
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
preflight_setup.py — AI_SQL_Analyzer Environment & Schema Preflight
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Validates the environment and applies safe schema migrations BEFORE
detect_issues.py or collect_snapshots.py executes. Prevents runtime failures
by catching every configuration or schema problem up front.

Usage:
    python preflight_setup.py --check-only   # report issues, make no changes
    python preflight_setup.py --apply        # apply pending migrations safely
    python preflight_setup.py --apply --verbose

Called automatically by detect_issues.py unless --skip-preflight is passed.

Exit codes:
    0  All checks passed (or all pending migrations applied successfully)
    1  One or more checks failed — see output for remediation instructions
    2  A migration was attempted but failed — manual intervention required
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sys
import textwrap
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

# ── Third-party (available after pip install -r requirements.txt) ─────────────
try:
    import pyodbc
    import pandas as pd
    from dotenv import load_dotenv
except ImportError as _e:
    print(f"\n❌  Missing dependency: {_e}")
    print("    Run:  pip install -r requirements.txt\n")
    sys.exit(1)

# ── Load .env before anything else ───────────────────────────────────────────
load_dotenv()

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Constants
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

COMPONENT_NAME = "AI_SQL_Analyzer"
MIGRATIONS_DIR = Path(__file__).parent / "database" / "sqlserver"

# POST-MIGRATION: SQL Server migration files are no longer run by preflight.
# All analyzer-owned tables (Incidents, AlertQuality, JobHistory, Snapshot*)
# now live in PostgreSQL. The SQL Server database is read-only evidence source.
# Migration files are archived in database/sqlserver_archive/ for reference.
# preflight now validates the PostgreSQL repository schema instead.
MIGRATION_FILES: list[str] = []   # empty — no SQL Server migrations to apply

# ── Required env vars grouped by feature ─────────────────────────────────────
ENV_REQUIRED_BASE = {
    "DB_SERVER":   "SQL Server host and port (e.g. localhost,1433)",
    "DB_NAME":     "OpsInsights database name",
    "DB_USER":     "Dedicated SQL login (opsinsights_svc — never sa)",
    "DB_PASSWORD": "Password for DB_USER",
}

ENV_REQUIRED_AI = {
    "ANTHROPIC_API_KEY": "Anthropic API key (required unless --no-ai is used)",
    "CLAUDE_MODEL":      "Claude model name (e.g. claude-sonnet-4-20250514)",
}

ENV_REQUIRED_RUNBOOKS = {
    "PG_HOST":     "PostgreSQL host for runbook knowledge base (Neon repository)",
    "PG_PORT":     "PostgreSQL port (default 5432)",
    "PG_DATABASE": "PostgreSQL database name",
    "PG_USER":     "PostgreSQL user (opsinsights_ro)",
    "PG_PASSWORD": "PostgreSQL password",
}

# ── Required env vars when --engine postgresql is used ───────────────────────
# These are checked INSTEAD OF ENV_REQUIRED_BASE (DB_SERVER etc.) for PG targets.
# The Neon repository connection (PG_*) is still required for both engines.
ENV_REQUIRED_PG_MONITORED = {
    "PG_PASSWORD": "Password for the Neon repository connection (always required)",
    "ANTHROPIC_API_KEY": "Anthropic API key (required unless --no-ai)",
}

# ── Required SQL Server permissions (read-only after migration) ───────────────
# POST-MIGRATION: opsinsights_svc only needs VIEW SERVER STATE on SQL Server.
# All INSERT/UPDATE/SELECT on dbo.* tables are no longer required — those
# tables were dropped when the repository moved to PostgreSQL.
# Only VIEW SERVER STATE is checked here (for DMV evidence reads).
REQUIRED_TABLE_PERMISSIONS: list[tuple[str, str, str | None]] = []

# ── SQL Server table existence checks — removed post-migration ────────────────
# These tables no longer exist on SQL Server (moved to PostgreSQL).
REQUIRED_TABLES_BASE: list[str] = []
REQUIRED_TABLES_SNAPSHOTS: list[str] = []

# ── Incidents: required columns ───────────────────────────────────────────────
REQUIRED_INCIDENTS_COLS: set[str] = {
    "created_at", "incident_type", "job_name",
    "current_duration", "baseline_duration",
    "root_cause", "confidence_score",
    "evidence", "recommended_actions", "ai_model",
    "event_start", "event_end",
}

# ── PostgreSQL: required runbooks table columns ───────────────────────────────
# Must match the schema in Postgreql_object.sql and setup_knowledge_base.py.
# retrieval.py queries: SELECT title, content, 1-(embedding<=>%s) FROM runbooks
# WHERE issue_type IN (...)  — so all four columns are load-bearing.
REQUIRED_PG_COLUMNS: set[str] = {"id", "title", "issue_type", "content", "embedding"}

# Runbook issue_type values that MUST exist in the table to serve every detector.
# Sourced from ISSUE_TYPE_TO_RUNBOOK_TYPE in detect_issues.py (flattened).
REQUIRED_RUNBOOK_TYPES: set[str] = {
    # ── SQL Server runbook types ─────────────────────────────────────────
    "job_performance",
    "blocking",
    "data_loading_contention",
    "query_performance",
    "io_performance",
    "plan_regression",
    "deadlock",
    "memory_pressure",
    "cpu_pressure",
    "cdc_log_pressure",
    "long_running_execution",   # D8 — shared across both engines
    "tempdb_pressure",          # D10 SQL Server
    "hot_page_latch_contention", # D14 SQL Server
    "worker_thread_starvation", # D16 SQL Server — THREADPOOL exhaustion
    # ── PostgreSQL runbook types (Phase 2) ───────────────────────────────
    "wal_replication",          # D7 PostgreSQL — WAL replication lag
    "pg_memory_pressure",       # D5 PostgreSQL — bgwriter signals
    "pg_cpu_pressure",          # D6 PostgreSQL — active sessions + autovacuum
    "pg_query_performance",     # D9 PostgreSQL — seq_scan + unused indexes
    "pg_temp_pressure",         # D10 PostgreSQL — work_mem spills
    "pg_io_performance",        # D11 PostgreSQL — cache miss ratio
    "pg_table_bloat",           # D12 PostgreSQL — MVCC dead tuple bloat
    "pg_vacuum_lag",            # D13 PostgreSQL — vacuum lag + XID wraparound
    "pg_horizon_blocker",       # D15 PostgreSQL — stale slots / prepared xacts / MXID
}

# Minimum acceptable runbook row count — zero rows = retrieval always returns []
PG_MIN_RUNBOOK_ROWS = 1


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Data classes
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@dataclass
class CheckResult:
    """Result of a single preflight validation step."""
    name: str
    passed: bool
    message: str
    remediation: str = ""
    warning_only: bool = False   # True = log as warning, not a hard failure


@dataclass
class PreflightReport:
    """Aggregated results of all preflight checks."""
    checks: list[CheckResult] = field(default_factory=list)
    migrations_applied: list[str] = field(default_factory=list)
    migrations_skipped: list[str] = field(default_factory=list)
    migrations_failed: list[str] = field(default_factory=list)

    def add(self, result: CheckResult) -> None:
        self.checks.append(result)

    @property
    def passed(self) -> bool:
        return all(c.passed or c.warning_only for c in self.checks)

    @property
    def hard_failures(self) -> list[CheckResult]:
        return [c for c in self.checks if not c.passed and not c.warning_only]

    @property
    def warnings(self) -> list[CheckResult]:
        return [c for c in self.checks if not c.passed and c.warning_only]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Feature flags
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _feature_enabled(flag: str | None) -> bool:
    """Return True if the feature flag env var is set to true/1/yes (default True if unset)."""
    if flag is None:
        return True
    val = os.getenv(flag, "true").strip().lower()
    return val in ("true", "1", "yes")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Environment validation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def check_env_vars(report: PreflightReport, no_ai: bool = False) -> None:
    """Validate all required environment variables are present and non-empty."""

    def _check_group(group: dict[str, str], label: str, warning_only: bool = False) -> None:
        missing = [k for k, _ in group.items() if not os.getenv(k, "").strip()]
        if not missing:
            report.add(CheckResult(
                name=f"ENV:{label}",
                passed=True,
                message=f"✅  {label} env vars OK ({len(group)} checked)",
            ))
        else:
            lines = "\n".join(f"    {k}  — {group[k]}" for k in missing)
            report.add(CheckResult(
                name=f"ENV:{label}",
                passed=False,
                warning_only=warning_only,
                message=f"{'⚠️' if warning_only else '❌'}  {label}: missing env vars: {missing}",
                remediation=(
                    f"Add the following to your .env file:\n{lines}\n"
                    "Then re-run preflight_setup.py."
                ),
            ))

    _check_group(ENV_REQUIRED_BASE, "SQL Server connection")
    _check_group(
        ENV_REQUIRED_AI,
        "Anthropic AI",
        warning_only=no_ai,   # only a warning if --no-ai mode is used
    )

    # Runbooks / PostgreSQL: warning only (runbook retrieval degrades gracefully)
    _check_group(ENV_REQUIRED_RUNBOOKS, "PostgreSQL runbooks", warning_only=True)

    # Validate DB_USER is not 'sa'
    db_user = os.getenv("DB_USER", "").strip().lower()
    if db_user == "sa":
        report.add(CheckResult(
            name="ENV:DB_USER_SECURITY",
            passed=False,
            message="❌  DB_USER is set to 'sa' — this is a security violation.",
            remediation=(
                "Create a dedicated login with minimum required permissions.\n"
                "Run database/sqlserver/007_security_reference.sql for the correct GRANT statements.\n"
                "Set DB_USER=opsinsights_svc in your .env file."
            ),
        ))
    elif db_user:
        report.add(CheckResult(
            name="ENV:DB_USER_SECURITY",
            passed=True,
            message=f"✅  DB_USER security check OK (not 'sa')",
        ))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Database connectivity
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _build_connection_string() -> str:
    server     = os.getenv("DB_SERVER", "")
    database   = os.getenv("DB_NAME", "")
    user       = os.getenv("DB_USER", "")
    password   = os.getenv("DB_PASSWORD", "")
    encrypt    = os.getenv("DB_ENCRYPT", "yes")
    trust_cert = os.getenv("DB_TRUST_CERT", "no")

    return (
        f"DRIVER={{ODBC Driver 17 for SQL Server}};"
        f"SERVER={server};DATABASE={database};"
        f"UID={user};PWD={password};"
        f"Encrypt={encrypt};TrustServerCertificate={trust_cert};"
        "Connection Timeout=10;"
    )


def _connect() -> pyodbc.Connection:
    return pyodbc.connect(_build_connection_string(), autocommit=False)


def check_db_connectivity(report: PreflightReport) -> Optional[pyodbc.Connection]:
    """Try to open a connection; return it on success, None on failure."""
    try:
        conn = _connect()
        # Quick sanity query
        cursor = conn.cursor()
        cursor.execute("SELECT @@SERVERNAME AS s, DB_NAME() AS d, @@VERSION AS v;")
        row = cursor.fetchone()
        server_name = row[0] or "unknown"
        db_name     = row[1] or "unknown"
        version_str = (row[2] or "")[:80]
        report.add(CheckResult(
            name="DB:CONNECT",
            passed=True,
            message=f"✅  SQL Server connection OK  [{server_name}].[{db_name}]",
        ))
        return conn
    except Exception as e:
        report.add(CheckResult(
            name="DB:CONNECT",
            passed=False,
            message=f"❌  Cannot connect to SQL Server: {type(e).__name__}",
            remediation=(
                "Check the following in your .env:\n"
                "  DB_SERVER    — host,port  (e.g. localhost,1433)\n"
                "  DB_NAME      — OpsInsights (or your database name)\n"
                "  DB_USER      — opsinsights_svc\n"
                "  DB_PASSWORD  — must match the SQL login password\n"
                "  DB_ENCRYPT   — yes\n"
                "  DB_TRUST_CERT — no (set yes only for self-signed certs in dev)\n"
                "\nAlso confirm ODBC Driver 17 for SQL Server is installed."
            ),
        ))
        return None


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Schema version tracking
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _schema_version_table_exists(conn: pyodbc.Connection) -> bool:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM sys.objects "
        "WHERE object_id = OBJECT_ID('dbo.Schema_Migrations') AND type = 'U';"
    )
    return cursor.fetchone() is not None


def _get_applied_migrations(conn: pyodbc.Connection) -> set[str]:
    """Return set of script_name values already recorded as successful."""
    if not _schema_version_table_exists(conn):
        return set()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT script_name FROM dbo.Schema_Migrations "
        "WHERE component_name = ? AND success_flag = 1;",
        (COMPONENT_NAME,),
    )
    return {row[0] for row in cursor.fetchall()}


def _record_migration(
    conn: pyodbc.Connection,
    script_name: str,
    version_number: str,
    checksum: str,
    success: bool,
    notes: str = "",
) -> None:
    """Insert a migration record into Schema_Migrations."""
    if not _schema_version_table_exists(conn):
        return   # bootstrap: table not yet created
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO dbo.Schema_Migrations
            (component_name, version_number, script_name, checksum, success_flag, notes)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (COMPONENT_NAME, version_number, script_name, checksum, 1 if success else 0, notes),
    )
    conn.commit()


def _file_checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Migration execution
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _split_go_batches(sql: str) -> list[str]:
    """Split a SQL script on GO statements (T-SQL batch separator)."""
    batches = []
    current: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip().upper()
        if stripped == "GO":
            batch = "\n".join(current).strip()
            if batch:
                batches.append(batch)
            current = []
        else:
            current.append(line)
    # Last batch with no trailing GO
    final = "\n".join(current).strip()
    if final:
        batches.append(final)
    return batches


def apply_migrations(
    conn: pyodbc.Connection,
    report: PreflightReport,
    verbose: bool = False,
) -> None:
    """
    POST-MIGRATION: SQL Server migration files are no longer applied.
    All analyzer-owned tables live in PostgreSQL. This function is a no-op
    kept for call-site compatibility with run_preflight().

    PostgreSQL schema is validated separately by check_required_tables()
    which calls validate_repository_schema() from repository.py.
    """
    if verbose:
        print("    ℹ️  SQL Server migrations skipped — repository is now PostgreSQL.")
    report.add(CheckResult(
        name="MIGRATIONS:SKIPPED",
        passed=True,
        message=(
            "✅  SQL Server migrations skipped "
            "(all repository tables live in PostgreSQL)"
        ),
    ))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Schema object checks (check-only path)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def check_required_tables(conn: pyodbc.Connection, report: PreflightReport) -> None:
    """
    POST-MIGRATION: SQL Server no longer holds any analyzer-owned tables.
    This function now validates the PostgreSQL repository schema instead of
    checking dbo.* tables on the monitored SQL Server.

    The SQL Server conn argument is kept for signature compatibility but is
    not used — the repository validation opens its own PostgreSQL connection.
    """
    try:
        from AI_SQL_Analyzer.data_sources.repository import validate_repository_schema
        validate_repository_schema()
        report.add(CheckResult(
            name="SCHEMA:TABLES",
            passed=True,
            message="✅  PostgreSQL repository schema check passed: all required tables present.",
        ))
    except RuntimeError as e:
        report.add(CheckResult(
            name="SCHEMA:TABLES",
            passed=False,
            message=str(e),
            remediation=(
                "Run:  psql -U opsinsights_admin -f "
                "database/postgresql/001_repository_schema.sql"
            ),
        ))
    except Exception as e:
        report.add(CheckResult(
            name="SCHEMA:TABLES",
            passed=False,
            warning_only=True,
            message=f"⚠️  Repository schema check failed ({type(e).__name__})",
            remediation="Check PG_HOST, PG_PORT, PG_DATABASE, PG_USER, PG_PASSWORD in .env",
        ))

    # Check that migrations 005 and 006 have been applied (concurrent_issues and ai_analysis_raw).
    try:
        from AI_SQL_Analyzer.data_sources.repository import validate_incidents_columns
        validate_incidents_columns()
        report.add(CheckResult(
            name="SCHEMA:INCIDENTS_COLUMNS",
            passed=True,
            message="✅  incidents.concurrent_issues and ai_analysis_raw columns present (migrations 005 and 006 applied).",
        ))
    except RuntimeError as e:
        report.add(CheckResult(
            name="SCHEMA:INCIDENTS_COLUMNS",
            passed=False,
            warning_only=True,   # Warning only — system degrades gracefully without it
            message=str(e),
            remediation=(
                "Run the missing migration(s):\n"
                "  005: psql -U opsinsights_admin -d <neon_db> "
                "-f database/postgresql/005_concurrent_issues.sql\n"
                "  006: psql -U opsinsights_admin -d <neon_db> "
                "-f database/postgresql/006_ai_analysis_raw.sql"
            ),
        ))


def check_incidents_columns(conn: pyodbc.Connection, report: PreflightReport) -> None:
    """
    POST-MIGRATION: dbo.Incidents no longer exists on SQL Server.
    Column validation is now handled by validate_repository_schema() inside
    check_required_tables(). This function is a no-op kept for call-site
    compatibility with run_preflight().
    """
    pass  # replaced by PostgreSQL repository schema check


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Permission checks
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def check_permissions(conn: pyodbc.Connection, report: PreflightReport) -> None:
    """
    Check SQL Server permissions required after the PostgreSQL migration.

    POST-MIGRATION: opsinsights_svc only needs VIEW SERVER STATE on SQL Server.
    All dbo.* table INSERT/UPDATE permissions have been revoked — those tables
    no longer exist on the monitored SQL Server. Only DMV access is needed.
    """
    cursor = conn.cursor()

    # ── Server-level: VIEW SERVER STATE ──────────────────────────────────────
    try:
        cursor.execute(
            "SELECT HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW SERVER STATE');"
        )
        has_vss = cursor.fetchone()[0]
        if has_vss:
            report.add(CheckResult(
                name="PERM:VIEW_SERVER_STATE",
                passed=True,
                message="✅  VIEW SERVER STATE permission granted (required for DMV reads)",
            ))
        else:
            report.add(CheckResult(
                name="PERM:VIEW_SERVER_STATE",
                passed=False,
                message="❌  Missing VIEW SERVER STATE permission",
                remediation=(
                    "As sysadmin, run:\n"
                    f"    GRANT VIEW SERVER STATE TO [{os.getenv('DB_USER', 'opsinsights_svc')}];\n"
                    "This is the only SQL Server permission required after the PostgreSQL migration."
                ),
            ))
    except Exception:
        report.add(CheckResult(
            name="PERM:VIEW_SERVER_STATE",
            passed=False,
            warning_only=True,
            message="⚠️  Could not check VIEW SERVER STATE (permission check itself failed)",
        ))

    # POST-MIGRATION: no dbo.* table permissions to check — they have been revoked.
    report.add(CheckResult(
        name="PERM:TABLE_PERMISSIONS",
        passed=True,
        message=(
            "✅  SQL Server table permissions — none required "
            "(all repository tables moved to PostgreSQL)"
        ),
    ))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Query Store check
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def check_query_store(conn: pyodbc.Connection, report: PreflightReport) -> None:
    """
    Check whether Query Store is enabled and active on the OpsInsights database.

    Query Store is required for the QueryMetrics table to receive data from
    usp_Ingest_SQLAgent_JobHistory (Part 2 of that procedure). Without it:
      - dbo.QueryMetrics stays empty
      - find_slow_jobs() returns no query-level regression detail
      - get_query_context() returns empty DataFrames
      - job_slowdown and plan_regression detectors still fire, but AI analysis
        receives no supporting query evidence, reducing diagnosis accuracy.

    This check is always a WARNING (never a hard failure) because:
      - Query Store requires ALTER DATABASE rights to enable (sysadmin / db_owner)
      - The system still functions for blocking, deadlock, memory, CPU detectors
      - Some environments deliberately run without Query Store (e.g. read-scale replicas)

    actual_state values from sys.database_query_store_options:
      0 = OFF
      1 = READ_WRITE  ← ideal
      2 = READ_ONLY   ← queryable but not collecting new data
      3 = ERROR       ← Query Store hit its size limit or encountered corruption
    """
    db_name = os.getenv("DB_NAME", "OpsInsights")
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT actual_state, actual_state_desc, "
            "       current_storage_size_mb, max_storage_size_mb, "
            "       readonly_reason "
            "FROM sys.database_query_store_options;"
        )
        row = cursor.fetchone()

        if row is None:
            # sys.database_query_store_options returned no rows — unusual,
            # can happen on very old SQL Server versions (pre-2016)
            report.add(CheckResult(
                name="FEATURE:QUERY_STORE",
                passed=False,
                warning_only=True,
                message=(
                    "⚠️  Could not read sys.database_query_store_options — "
                    "Query Store may not be supported on this SQL Server version "
                    "(requires SQL Server 2016 / compatibility level 130+)."
                ),
                remediation=(
                    "Query Store requires SQL Server 2016 or later.\n"
                    "job_slowdown and plan_regression detectors will have reduced accuracy "
                    "without query-level evidence from dbo.QueryMetrics."
                ),
            ))
            return

        actual_state      = row[0]   # int
        state_desc        = row[1]   # e.g. 'READ_WRITE'
        current_size_mb   = row[2] or 0
        max_size_mb       = row[3] or 0
        readonly_reason   = row[4] or 0

        if actual_state == 1:
            # READ_WRITE — ideal state
            usage_pct = (current_size_mb / max_size_mb * 100) if max_size_mb else 0
            msg = f"✅  Query Store is active (READ_WRITE) — {current_size_mb}MB / {max_size_mb}MB used ({usage_pct:.0f}%)"
            # Warn if storage is getting full (over 80%) — QS transitions to READ_ONLY at 100%
            if usage_pct >= 80:
                report.add(CheckResult(
                    name="FEATURE:QUERY_STORE",
                    passed=False,
                    warning_only=True,
                    message=f"⚠️  Query Store storage is {usage_pct:.0f}% full ({current_size_mb}MB / {max_size_mb}MB).",
                    remediation=(
                        f"Query Store will switch to READ_ONLY at 100%, stopping new data collection.\n"
                        f"Increase storage or purge old data:\n"
                        f"    ALTER DATABASE {db_name} SET QUERY_STORE (MAX_STORAGE_SIZE_MB = 2048);\n"
                        f"    -- or purge old plans:\n"
                        f"    EXEC sp_query_store_flush_db;  -- flushes in-memory to disk first\n"
                        f"    ALTER DATABASE {db_name} SET QUERY_STORE CLEAR;  -- ⚠️ deletes all QS data"
                    ),
                ))
            else:
                report.add(CheckResult(
                    name="FEATURE:QUERY_STORE",
                    passed=True,
                    message=msg,
                ))

        elif actual_state == 2:
            # READ_ONLY — queryable but not collecting new data
            reason_map = {
                1: "size limit reached",
                2: "database is in read-only mode",
                4: "Query Store in error state",
                8: "Query Store in replica mode",
            }
            reason_text = reason_map.get(readonly_reason, f"reason code {readonly_reason}")
            report.add(CheckResult(
                name="FEATURE:QUERY_STORE",
                passed=False,
                warning_only=True,
                message=(
                    f"⚠️  Query Store is READ_ONLY ({reason_text}). "
                    f"Existing data is readable but no new query stats are being collected. "
                    f"QueryMetrics ingestion is stalled."
                ),
                remediation=(
                    f"If size limit was reached, increase storage or clear old data:\n"
                    f"    ALTER DATABASE {db_name} SET QUERY_STORE (MAX_STORAGE_SIZE_MB = 2048);\n"
                    f"Then restore to READ_WRITE:\n"
                    f"    ALTER DATABASE {db_name} SET QUERY_STORE (OPERATION_MODE = READ_WRITE);"
                ),
            ))

        elif actual_state == 3:
            # ERROR state
            report.add(CheckResult(
                name="FEATURE:QUERY_STORE",
                passed=False,
                warning_only=True,
                message=(
                    "⚠️  Query Store is in ERROR state. "
                    "This typically means storage is full or the QS catalog is corrupted. "
                    "No new query metrics are being collected."
                ),
                remediation=(
                    f"Reset Query Store (this clears all existing QS data — review first):\n"
                    f"    ALTER DATABASE {db_name} SET QUERY_STORE CLEAR;\n"
                    f"    ALTER DATABASE {db_name} SET QUERY_STORE (OPERATION_MODE = READ_WRITE);\n"
                    f"Or increase storage limit and allow auto-recovery:\n"
                    f"    ALTER DATABASE {db_name} SET QUERY_STORE (MAX_STORAGE_SIZE_MB = 2048);"
                ),
            ))

        else:
            # actual_state == 0: OFF, or any other unexpected value
            report.add(CheckResult(
                name="FEATURE:QUERY_STORE",
                passed=False,
                warning_only=True,
                message=(
                    f"⚠️  Query Store is OFF on '{db_name}'. "
                    "dbo.QueryMetrics will not be populated. "
                    "job_slowdown and plan_regression detectors will have no query-level evidence."
                ),
                remediation=(
                    f"Enable Query Store as a db_owner or sysadmin:\n\n"
                    f"    ALTER DATABASE {db_name} SET QUERY_STORE = ON;\n"
                    f"    ALTER DATABASE {db_name} SET QUERY_STORE (\n"
                    f"        OPERATION_MODE      = READ_WRITE,\n"
                    f"        MAX_STORAGE_SIZE_MB = 1024,\n"
                    f"        QUERY_CAPTURE_MODE  = AUTO\n"
                    f"    );\n\n"
                    f"After enabling, execute usp_Ingest_SQLAgent_JobHistory to begin collection.\n"
                    f"All other detectors (blocking, deadlock, memory, CPU, CDC) are unaffected."
                ),
            ))

    except Exception as e:
        report.add(CheckResult(
            name="FEATURE:QUERY_STORE",
            passed=False,
            warning_only=True,
            message=f"⚠️  Could not check Query Store status ({type(e).__name__})",
            remediation="Verify the DB_USER login has SELECT on sys.database_query_store_options.",
        ))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# PostgreSQL checks
# All PostgreSQL checks are WARNING-only: the runbook retrieval layer degrades
# gracefully (returns []) when Postgres is unavailable, so the SQL Server
# detection and AI analysis pipeline still runs.  We never hard-fail on PG.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _pg_connect() -> "psycopg2.connection | None":
    """
    Open a PostgreSQL connection using PG_* env vars.
    Returns None (does NOT raise) so callers can treat failure as a warning.
    """
    try:
        import psycopg2  # type: ignore
        host     = os.getenv("PG_HOST", "localhost")
        sslmode  = os.getenv("PG_SSLMODE",
                             "disable" if host in ("localhost", "127.0.0.1") else "require")
        return psycopg2.connect(
            host=host,
            port=int(os.getenv("PG_PORT", "5432")),
            database=os.getenv("PG_DATABASE", "opsinsights_kb"),
            user=os.getenv("PG_USER", "opsinsights_ro"),
            password=os.getenv("PG_PASSWORD", ""),
            sslmode=sslmode,
            connect_timeout=8,
        )
    except Exception:
        return None


def check_repository_schema(pg_conn, report: PreflightReport) -> None:
    """
    Verify all PostgreSQL repository tables exist after the migration.
    Called after check_postgres_connectivity() succeeds.
    POST-MIGRATION: replaces check_required_tables() for SQL Server tables.
    """
    from AI_SQL_Analyzer.data_sources.repository import validate_repository_schema
    try:
        validate_repository_schema()
        report.add(CheckResult(
            passed   = True,
            category = "repository_schema",
            message  = "✅  PostgreSQL repository schema check passed.",
        ))
    except RuntimeError as e:
        report.add(CheckResult(
            passed   = False,
            category = "repository_schema",
            message  = str(e),
            hint     = "Run: psql -U opsinsights_admin -f database/postgresql/001_repository_schema.sql",
            is_hard_failure = True,
        ))


def check_postgres_connectivity(report: PreflightReport) -> "psycopg2.connection | None":
    """
    Try to connect to PostgreSQL.  Always a warning — PG is optional for the
    core detection pipeline (retrieval.py returns [] on failure gracefully).
    Returns the open connection on success so subsequent checks can reuse it,
    or None if the connection failed.
    """
    # Skip entirely if PG credentials are not configured
    pg_host = os.getenv("PG_HOST", "").strip()
    pg_pass = os.getenv("PG_PASSWORD", "").strip()
    if not pg_host or not pg_pass:
        report.add(CheckResult(
            name="PG:CONNECT",
            passed=False,
            warning_only=True,
            message=(
                "⚠️  PostgreSQL not configured (PG_HOST or PG_PASSWORD missing). "
                "Runbook retrieval will be disabled — AI analysis continues without runbooks."
            ),
            remediation=(
                "Add PG_HOST, PG_PORT, PG_DATABASE, PG_USER, PG_PASSWORD to your .env.\n"
                "Then run setup_knowledge_base.py to load runbooks.\n"
                "See Postgreql_object.sql for the full DDL."
            ),
        ))
        return None

    conn = _pg_connect()
    if conn is None:
        report.add(CheckResult(
            name="PG:CONNECT",
            passed=False,
            warning_only=True,
            message=(
                f"⚠️  Cannot connect to PostgreSQL at "
                f"{os.getenv('PG_HOST')}:{os.getenv('PG_PORT','5432')} "
                f"db={os.getenv('PG_DATABASE')}. "
                "Runbook retrieval will be disabled for this run."
            ),
            remediation=(
                "Check PG_HOST, PG_PORT, PG_DATABASE, PG_USER, PG_PASSWORD, PG_SSLMODE.\n"
                "Confirm PostgreSQL is running and the opsinsights_ro login exists.\n"
                "Run:  python setup_knowledge_base.py  to initialise the database."
            ),
        ))
        return None

    try:
        cur = conn.cursor()
        cur.execute("SELECT version();")
        ver = (cur.fetchone()[0] or "")[:60]
        report.add(CheckResult(
            name="PG:CONNECT",
            passed=True,
            message=f"✅  PostgreSQL connection OK  [{ver}]",
        ))
        return conn
    except Exception as e:
        report.add(CheckResult(
            name="PG:CONNECT",
            passed=False,
            warning_only=True,
            message=f"⚠️  PostgreSQL connected but version query failed: {type(e).__name__}",
        ))
        return conn   # still usable for further checks


def check_postgres_pgvector(pg_conn, report: PreflightReport) -> None:
    """
    Verify the pgvector extension is installed.
    Without it the vector(384) column cannot exist and all similarity
    searches will throw a psycopg2.errors.UndefinedObject error.
    """
    try:
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT extversion FROM pg_extension WHERE extname = 'vector';"
        )
        row = cur.fetchone()
        if row:
            report.add(CheckResult(
                name="PG:PGVECTOR",
                passed=True,
                message=f"✅  pgvector extension installed (version {row[0]})",
            ))
        else:
            report.add(CheckResult(
                name="PG:PGVECTOR",
                passed=False,
                warning_only=True,
                message="⚠️  pgvector extension is NOT installed in this database.",
                remediation=(
                    "As a PostgreSQL superuser, run:\n"
                    "    CREATE EXTENSION IF NOT EXISTS vector;\n"
                    "Then re-run setup_knowledge_base.py to create the runbooks table.\n"
                    "pgvector must be installed on the server first:\n"
                    "  Docker:   use pgvector/pgvector image\n"
                    "  Linux:    apt install postgresql-<ver>-pgvector\n"
                    "  Windows:  download from https://github.com/pgvector/pgvector"
                ),
            ))
    except Exception as e:
        report.add(CheckResult(
            name="PG:PGVECTOR",
            passed=False,
            warning_only=True,
            message=f"⚠️  Could not check pgvector extension ({type(e).__name__})",
        ))


def check_postgres_runbooks_table(pg_conn, report: PreflightReport) -> None:
    """
    Verify the runbooks table exists with all required columns, has row data
    for every detector issue_type, and that the opsinsights_ro user can
    SELECT from it (the permission the retrieval code actually uses).

    Checks performed in order:
      1. Table existence
      2. Required columns (id, title, issue_type, content, embedding)
      3. embedding column dimension (must be 384 — matches all-MiniLM-L6-v2)
      4. Row count (zero rows = retrieval always returns nothing)
      5. Coverage of all issue_type values that detectors map to
      6. HNSW or IVFFlat index on embedding (performance, not correctness)
      7. SELECT permission for the connected user
    """
    try:
        cur = pg_conn.cursor()

        # ── 1. Table existence ────────────────────────────────────────────────
        cur.execute(
            "SELECT to_regclass('public.runbooks');"
        )
        exists = cur.fetchone()[0]
        if not exists:
            report.add(CheckResult(
                name="PG:RUNBOOKS_TABLE",
                passed=False,
                warning_only=True,
                message="⚠️  public.runbooks table does not exist in PostgreSQL.",
                remediation=(
                    "Run setup_knowledge_base.py to create the table and load runbooks:\n"
                    "    python setup_knowledge_base.py\n"
                    "Or manually apply Postgreql_object.sql first, then run setup_knowledge_base.py."
                ),
            ))
            return   # no point checking columns / rows if table is absent

        # ── 2. Required columns ───────────────────────────────────────────────
        cur.execute(
            """
            SELECT column_name, data_type, udt_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'runbooks'
            ORDER BY ordinal_position;
            """
        )
        rows = cur.fetchall()
        found_cols = {r[0] for r in rows}
        col_types  = {r[0]: r[2] for r in rows}   # col_name → udt_name

        missing_cols = REQUIRED_PG_COLUMNS - found_cols
        if missing_cols:
            report.add(CheckResult(
                name="PG:RUNBOOKS_TABLE",
                passed=False,
                warning_only=True,
                message=f"⚠️  public.runbooks is missing columns: {sorted(missing_cols)}",
                remediation=(
                    "The table schema is incomplete. Drop and recreate:\n"
                    "    python setup_knowledge_base.py --force\n"
                    "Or apply Postgreql_object.sql to recreate the table manually."
                ),
            ))
            return

        # ── 3. Embedding dimension ────────────────────────────────────────────
        # all-MiniLM-L6-v2 produces 384-dim vectors. If the table was created
        # with a different dimension the cosine similarity operator will throw
        # a "different vector dimensions" error at query time.
        embedding_udt = col_types.get("embedding", "")
        if embedding_udt and embedding_udt != "vector":
            report.add(CheckResult(
                name="PG:RUNBOOKS_EMBEDDING_DIM",
                passed=False,
                warning_only=True,
                message=(
                    f"⚠️  embedding column type is '{embedding_udt}', expected 'vector'. "
                    "pgvector may not be installed or the column was created incorrectly."
                ),
                remediation="Reinstall pgvector and recreate the table: python setup_knowledge_base.py --force",
            ))
        else:
            # Check actual dimension via pg_attribute
            cur.execute(
                """
                SELECT atttypmod
                FROM pg_attribute
                WHERE attrelid = 'public.runbooks'::regclass
                  AND attname = 'embedding';
                """
            )
            dim_row = cur.fetchone()
            if dim_row and dim_row[0] and dim_row[0] != -1:
                actual_dim = dim_row[0]
                if actual_dim != 384:
                    report.add(CheckResult(
                        name="PG:RUNBOOKS_EMBEDDING_DIM",
                        passed=False,
                        warning_only=True,
                        message=(
                            f"⚠️  embedding column dimension is {actual_dim}, expected 384. "
                            "This will cause 'different vector dimensions' errors at query time."
                        ),
                        remediation=(
                            "Recreate the table with the correct dimension:\n"
                            "    python setup_knowledge_base.py --force\n"
                            "The embedding model (all-MiniLM-L6-v2) produces 384-dim vectors."
                        ),
                    ))
                else:
                    report.add(CheckResult(
                        name="PG:RUNBOOKS_EMBEDDING_DIM",
                        passed=True,
                        message="✅  embedding column dimension is 384 (matches all-MiniLM-L6-v2)",
                    ))
            else:
                # atttypmod = -1 means dimension not stored in pg_attribute (older pg/pgvector)
                report.add(CheckResult(
                    name="PG:RUNBOOKS_EMBEDDING_DIM",
                    passed=True,
                    message="✅  embedding column exists (dimension check not available on this version)",
                ))

        # ── 4. Row count ──────────────────────────────────────────────────────
        cur.execute("SELECT COUNT(*) FROM public.runbooks;")
        row_count = cur.fetchone()[0]

        if row_count < PG_MIN_RUNBOOK_ROWS:
            report.add(CheckResult(
                name="PG:RUNBOOKS_ROWS",
                passed=False,
                warning_only=True,
                message=(
                    f"⚠️  public.runbooks has {row_count} row(s) — table is empty or near-empty. "
                    "All runbook retrieval calls will return [] and AI analysis will have no guidance."
                ),
                remediation=(
                    "Load the runbook knowledge base:\n"
                    "    python setup_knowledge_base.py\n"
                    "This embeds and inserts all runbooks for all 10 detector issue types."
                ),
            ))
        else:
            report.add(CheckResult(
                name="PG:RUNBOOKS_ROWS",
                passed=True,
                message=f"✅  public.runbooks has {row_count} runbook(s)",
            ))

        # ── 5. Issue type coverage ────────────────────────────────────────────
        # Every value in REQUIRED_RUNBOOK_TYPES must have at least one runbook row.
        # A missing type means the retrieval filter returns zero rows for that
        # detector — the AI gets no runbook context and diagnosis quality drops.
        cur.execute(
            "SELECT DISTINCT issue_type FROM public.runbooks ORDER BY issue_type;"
        )
        present_types = {r[0] for r in cur.fetchall()}
        missing_types = REQUIRED_RUNBOOK_TYPES - present_types
        orphan_types  = present_types - REQUIRED_RUNBOOK_TYPES

        if missing_types:
            report.add(CheckResult(
                name="PG:RUNBOOKS_COVERAGE",
                passed=False,
                warning_only=True,
                message=(
                    f"⚠️  Runbooks missing for issue_type(s): {sorted(missing_types)}. "
                    "Detectors that map to these types will receive no runbook guidance."
                ),
                remediation=(
                    "Re-run the knowledge base loader to restore all runbooks:\n"
                    "    python setup_knowledge_base.py --force\n"
                    f"Expected types: {sorted(REQUIRED_RUNBOOK_TYPES)}"
                ),
            ))
        else:
            report.add(CheckResult(
                name="PG:RUNBOOKS_COVERAGE",
                passed=True,
                message=f"✅  All {len(REQUIRED_RUNBOOK_TYPES)} runbook issue_types are present",
            ))

        if orphan_types:
            report.add(CheckResult(
                name="PG:RUNBOOKS_ORPHANS",
                passed=False,
                warning_only=True,
                message=(
                    f"⚠️  Runbook issue_type(s) in table not mapped in detect_issues.py: "
                    f"{sorted(orphan_types)}. These runbooks will never be retrieved."
                ),
                remediation=(
                    "Either add the type to ISSUE_TYPE_TO_RUNBOOK_TYPE in detect_issues.py,\n"
                    "or remove the orphaned runbooks from the table."
                ),
            ))

        # ── 6. Vector index ───────────────────────────────────────────────────
        # An HNSW or IVFFlat index on embedding is not required for correctness
        # but is critical for performance at scale (>1000 runbooks).
        cur.execute(
            """
            SELECT indexname, indexdef
            FROM pg_indexes
            WHERE tablename = 'runbooks'
              AND (indexdef ILIKE '%hnsw%' OR indexdef ILIKE '%ivfflat%'
                   OR indexdef ILIKE '%vector%');
            """
        )
        vector_indexes = cur.fetchall()
        if vector_indexes:
            idx_names = [r[0] for r in vector_indexes]
            report.add(CheckResult(
                name="PG:RUNBOOKS_VECTOR_INDEX",
                passed=True,
                message=f"✅  Vector index found on runbooks: {idx_names}",
            ))
        else:
            report.add(CheckResult(
                name="PG:RUNBOOKS_VECTOR_INDEX",
                passed=False,
                warning_only=True,
                message=(
                    "⚠️  No HNSW or IVFFlat vector index found on public.runbooks.embedding. "
                    "Similarity search will use sequential scan — acceptable for <500 rows, "
                    "but slow at scale."
                ),
                remediation=(
                    "Create an HNSW index for fast approximate nearest-neighbour search:\n"
                    "    CREATE INDEX idx_runbooks_embedding_hnsw\n"
                    "        ON public.runbooks USING hnsw (embedding vector_cosine_ops)\n"
                    "        WITH (m = 16, ef_construction = 64);\n"
                    "Requires pgvector 0.5.0+ for HNSW support.\n"
                    "For older pgvector, use IVFFlat:\n"
                    "    CREATE INDEX idx_runbooks_embedding_ivf\n"
                    "        ON public.runbooks USING ivfflat (embedding vector_cosine_ops)\n"
                    "        WITH (lists = 10);"
                ),
            ))

        # ── 7. SELECT permission for current user ─────────────────────────────
        cur.execute(
            "SELECT has_table_privilege(current_user, 'public.runbooks', 'SELECT');"
        )
        has_select = cur.fetchone()[0]
        pg_user = os.getenv("PG_USER", "opsinsights_ro")
        if has_select:
            report.add(CheckResult(
                name="PG:RUNBOOKS_PERMISSION",
                passed=True,
                message=f"✅  PostgreSQL user '{pg_user}' has SELECT on public.runbooks",
            ))
        else:
            report.add(CheckResult(
                name="PG:RUNBOOKS_PERMISSION",
                passed=False,
                warning_only=True,
                message=f"⚠️  PostgreSQL user '{pg_user}' lacks SELECT on public.runbooks.",
                remediation=(
                    f"As opsinsights_admin, run:\n"
                    f"    GRANT SELECT ON TABLE public.runbooks TO {pg_user};\n"
                    "Without this, retrieval will silently return [] for every query."
                ),
            ))

    except Exception as e:
        report.add(CheckResult(
            name="PG:RUNBOOKS_TABLE",
            passed=False,
            warning_only=True,
            message=f"⚠️  PostgreSQL runbooks check failed ({type(e).__name__}: {e})",
            remediation="Run:  python setup_knowledge_base.py  to initialise PostgreSQL.",
        ))


def check_pg_monitor_role(
    monitored_conn,
    report: PreflightReport,
    user: str = "",
) -> None:
    """\n    Verify the monitoring user has access to the critical PostgreSQL system views.\n\n    This is a HARD FAILURE (not warning_only=True) because without pg_monitor\n    or SUPERUSER, every evidence function in postgresql_live.py silently returns\n    an empty DataFrame. All 9 detectors return False. Zero incidents are ever\n    produced. The operator sees a clean run and believes the database is healthy\n    — when the tool is actually completely blind.\n\n    Checks:\n      1. pg_stat_activity SELECT — required by D2/D4/D5/D6/D8/D9/D10/D11\n      2. pg_stat_replication SELECT — required by D7 (WAL replication)\n      3. pg_stat_bgwriter SELECT — required by D5 (memory pressure)\n\n    Called from run_preflight_postgresql() with a connection to the MONITORED\n    PostgreSQL database (NOT the Neon repository). Uses ctx credentials.\n\n    Remediation: GRANT pg_monitor TO <user>;\n    (pg_monitor is a predefined PostgreSQL role available since PG 10 that\n    grants SELECT on all the monitoring views without superuser.)\n    """
    critical_views = [
        ("pg_stat_activity",    "D2/D4/D5/D6/D8/D9/D10/D11 — session evidence"),
        ("pg_stat_bgwriter",    "D5 — memory pressure bgwriter signals"),
        ("pg_stat_replication", "D7 — WAL replication lag"),
        ("pg_statio_user_tables", "D11 — I/O saturation cache miss ratio"),
    ]
    try:
        cur = monitored_conn.cursor()
        failures = []
        for view_name, detector_usage in critical_views:
            try:
                cur.execute(
                    "SELECT has_table_privilege(current_user, %s, 'SELECT');",
                    (view_name,),
                )
                row = cur.fetchone()
                if not row or not row[0]:
                    failures.append((view_name, detector_usage))
            except Exception as e:
                # View may not exist (pg_stat_replication on standby = OK)
                if "does not exist" in str(e).lower():
                    pass  # not an error — view absent = feature not applicable
                else:
                    failures.append((view_name, f"check failed: {e}"))

        if failures:
            view_list = ", ".join(v for v, _ in failures)
            detector_list = "; ".join(f"{v} ({d})" for v, d in failures)
            report.add(CheckResult(
                name="PG_MONITORED:MONITOR_ROLE",
                passed=False,
                warning_only=False,   # HARD FAILURE — blind monitoring is not a warning
                message=(
                    f"❌  Monitoring user [{user or 'monitoring_user'}] lacks SELECT on: {view_list}.\n"
                    f"    All associated detectors will return empty DataFrames silently: "
                    f"{detector_list}"
                ),
                remediation=(
                    f"As a PostgreSQL superuser on the monitored database, run:\n"
                    f"    GRANT pg_monitor TO {user or 'opsinsights_ro'};\n"
                    f"pg_monitor is a predefined role (PostgreSQL 10+) that grants SELECT\n"
                    f"on all monitoring system views without superuser access.\n"
                    f"Alternatively: GRANT SELECT ON pg_stat_activity, pg_stat_bgwriter,\n"
                    f"  pg_stat_replication, pg_statio_user_tables TO {user or 'opsinsights_ro'};"
                ),
            ))
        else:
            report.add(CheckResult(
                name="PG_MONITORED:MONITOR_ROLE",
                passed=True,
                message=(
                    f"✅  pg_monitor role check passed — monitoring user has SELECT "
                    f"on all required system views"
                ),
            ))
    except Exception as e:
        report.add(CheckResult(
            name="PG_MONITORED:MONITOR_ROLE",
            passed=False,
            warning_only=False,
            message=f"❌  Could not check pg_monitor role ({type(e).__name__}: {e})",
            remediation="Ensure the monitoring user can connect to the monitored PostgreSQL database.",
        ))


def check_pg_stat_statements_extension(monitored_conn, report: PreflightReport) -> None:
    """\n    Check whether pg_stat_statements is installed on the monitored database.\n\n    pg_stat_statements is required for D9 signals C and D (plan instability +\n    top resource queries). Without it, D9 still fires on signals A and B\n    (seq scan tables + unused indexes) but has no query-level plan data.\n\n    This is a WARNING only — the system degrades gracefully.\n\n    Remediation: CREATE EXTENSION IF NOT EXISTS pg_stat_statements;\n    (Requires superuser or the pg_stat_statements library loaded in\n    shared_preload_libraries in postgresql.conf, then server restart.)\n    """
    try:
        cur = monitored_conn.cursor()
        cur.execute(
            "SELECT extversion FROM pg_extension WHERE extname = 'pg_stat_statements';"
        )
        row = cur.fetchone()
        if row:
            report.add(CheckResult(
                name="PG_MONITORED:PG_STAT_STATEMENTS",
                passed=True,
                message=f"✅  pg_stat_statements extension installed (version {row[0]})",
            ))
        else:
            report.add(CheckResult(
                name="PG_MONITORED:PG_STAT_STATEMENTS",
                passed=False,
                warning_only=True,   # D9 degrades gracefully — not a hard failure
                message=(
                    "⚠️  pg_stat_statements is NOT installed on the monitored database. "
                    "D9 (query intelligence) will skip plan instability and top-resource signals. "
                    "Seq-scan and unused-index detection still works."
                ),
                remediation=(
                    "As superuser, enable it:\n"
                    "  1. Add to postgresql.conf: shared_preload_libraries = 'pg_stat_statements'\n"
                    "  2. Restart PostgreSQL\n"
                    "  3. CREATE EXTENSION IF NOT EXISTS pg_stat_statements;\n"
                    "Without a restart, the extension cannot be created."
                ),
            ))
    except Exception as e:
        report.add(CheckResult(
            name="PG_MONITORED:PG_STAT_STATEMENTS",
            passed=False,
            warning_only=True,
            message=f"⚠️  Could not check pg_stat_statements ({type(e).__name__})",
        ))


def run_preflight_postgresql(
    ctx,
    report: PreflightReport,
    no_ai: bool = False,
) -> None:
    """\n    Execute all preflight checks for a PostgreSQL monitored target.\n\n    Called from run_preflight() when engine='postgresql'.\n    Does NOT open any SQL Server / pyodbc connections.\n\n    Checks:\n      1. Critical env vars for the PG path (PG_PASSWORD for repository)\n      2. Neon repository connectivity and schema\n      3. Runbook table (pgvector, runbook rows, coverage)\n      4. Monitored target connectivity (using ctx credentials)\n      5. pg_monitor role on the monitored target  ← HARD FAILURE if missing\n      6. pg_stat_statements extension (warning only)\n      7. AI env vars (warning when --no-ai)\n    """
    import psycopg2

    # 1. Neon repository connectivity — PG_PASSWORD is always required
    if not os.getenv("PG_PASSWORD", "").strip():
        report.add(CheckResult(
            name="PG:REPOSITORY_PASSWORD",
            passed=False,
            warning_only=False,
            message="❌  PG_PASSWORD is not set — cannot connect to Neon repository.",
            remediation="Add PG_PASSWORD to .env. This is the Neon repository connection, required for all targets.",
        ))
        return  # Cannot proceed without repository

    # 2. AI env vars
    ai_missing = [k for k in ("ANTHROPIC_API_KEY", "CLAUDE_MODEL")
                  if not os.getenv(k, "").strip()]
    if ai_missing and not no_ai:
        report.add(CheckResult(
            name="ENV:AI_PG_PATH",
            passed=False,
            warning_only=no_ai,
            message=f"{'⚠️' if no_ai else '❌'}  AI env vars missing: {ai_missing}",
            remediation="Add ANTHROPIC_API_KEY and CLAUDE_MODEL to .env, or run with --no-ai.",
        ))
    else:
        report.add(CheckResult(
            name="ENV:AI_PG_PATH",
            passed=True,
            message="✅  AI env vars OK (or --no-ai mode)",
        ))

    # 3. Neon repository + runbooks
    run_postgres_checks(report)

    # 4. Monitored target connectivity
    if ctx is None:
        report.add(CheckResult(
            name="PG_MONITORED:CONNECT",
            passed=False,
            warning_only=False,
            message="❌  No TargetContext available — cannot check monitored PostgreSQL target.",
            remediation="Ensure --engine, --host, --database, --user, --password-env are provided.",
        ))
        return

    host = getattr(ctx, "host", "unknown")
    port = getattr(ctx, "port", 5432)
    database = getattr(ctx, "database", "unknown")
    user = getattr(ctx, "user", "unknown")
    password = getattr(ctx, "password", "")
    sslmode = getattr(ctx, "sslmode", "require")

    monitored_conn = None
    try:
        monitored_conn = psycopg2.connect(
            host=host, port=port, database=database,
            user=user, password=password, sslmode=sslmode,
            connect_timeout=10,
        )
        cur = monitored_conn.cursor()
        cur.execute("SELECT version();")
        ver = (cur.fetchone()[0] or "")[:60]
        report.add(CheckResult(
            name="PG_MONITORED:CONNECT",
            passed=True,
            message=f"✅  Monitored PostgreSQL connected: [{host}:{port}/{database}] [{ver}]",
        ))
    except Exception as e:
        report.add(CheckResult(
            name="PG_MONITORED:CONNECT",
            passed=False,
            warning_only=False,
            message=(
                f"❌  Cannot connect to monitored PostgreSQL: {type(e).__name__}\n"
                f"    Target: host={host} port={port} database={database} user={user}"
            ),
            remediation=(
                "Check --host, --port, --database, --user, --password-env.\n"
                "Confirm the monitoring user exists and the database is reachable.\n"
                "Run: psql -h <host> -p <port> -U <user> -d <database>"
            ),
        ))
        return  # Cannot run role checks without connection

    try:
        # 5. pg_monitor role — HARD FAILURE if missing
        check_pg_monitor_role(monitored_conn, report, user=user)

        # 6. pg_stat_statements — WARNING only
        check_pg_stat_statements_extension(monitored_conn, report)

    finally:
        try:
            monitored_conn.close()
        except Exception:
            pass


def run_postgres_checks(report: PreflightReport) -> None:
    """\n    Orchestrate all PostgreSQL checks.\n    Called from run_preflight() after SQL Server checks complete.\n    Always warning-only — PG failure never blocks detect_issues.py from running.\n    """
    pg_conn = check_postgres_connectivity(report)
    if pg_conn is None:
        return   # connectivity failed — remaining checks would all fail too

    try:
        check_postgres_pgvector(pg_conn, report)
        check_postgres_runbooks_table(pg_conn, report)
    finally:
        try:
            pg_conn.close()
        except Exception:
            pass


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Migration status check (check-only path)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def check_pending_migrations(conn: pyodbc.Connection, report: PreflightReport) -> None:
    """\n    POST-MIGRATION: SQL Server migration tracking is no longer used.\n    Schema migrations are now tracked in public.schema_migrations in PostgreSQL.\n    This function is a no-op kept for call-site compatibility.\n    """
    report.add(CheckResult(
        name="MIGRATIONS:PENDING",
        passed=True,
        message=(
            "✅  SQL Server migration check skipped "
            "(schema migrations tracked in PostgreSQL)"
        ),
    ))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Report rendering
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def print_report(report: PreflightReport, mode: str, verbose: bool = False) -> None:
    width = 70
    print("\n" + "━" * width)
    print(f"  AI_SQL_Analyzer Preflight Report  [{mode.upper()}]")
    print("━" * width)

    for check in report.checks:
        if check.passed or verbose:
            print(f"  {check.message}")
        elif not check.passed:
            print(f"  {check.message}")

    if report.migrations_applied:
        print(f"\n  Migrations applied  : {len(report.migrations_applied)}")
        for m in report.migrations_applied:
            print(f"    ✅  {m}")
    if report.migrations_skipped and verbose:
        print(f"  Migrations skipped  : {len(report.migrations_skipped)}")
    if report.migrations_failed:
        print(f"\n  Migrations FAILED   : {len(report.migrations_failed)}")
        for m in report.migrations_failed:
            print(f"    ❌  {m}")

    print()
    if report.passed:
        print("  🟢  PREFLIGHT PASSED — safe to proceed\n")
    else:
        hard = report.hard_failures
        print(f"  🔴  PREFLIGHT FAILED — {len(hard)} hard failure(s)\n")
        for c in hard:
            print(f"  ── {c.name} ──")
            if c.remediation:
                for line in textwrap.wrap(c.remediation, width=width - 4):
                    print(f"    {line}")
            print()

    warns = report.warnings
    if warns:
        print(f"  ⚠️   {len(warns)} warning(s) (non-blocking):")
        for w in warns:
            print(f"    • {w.message}")
            if w.remediation:
                print(f"      → {w.remediation.splitlines()[0]}")
        print()

    print("━" * width + "\n")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Public API (called by detect_issues.py)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def run_preflight(
    apply: bool = True,
    verbose: bool = False,
    no_ai: bool = False,
    silent_on_pass: bool = False,
    engine: str = "sqlserver",
    ctx=None,
) -> bool:
    """\n    Execute all preflight checks and optionally apply pending migrations.\n\n    Phase 2 change: engine parameter controls which checks run.\n\n    When engine='sqlserver' (default):\n      - Validates SQL Server connectivity, permissions, Query Store.\n      - Validates PostgreSQL repository schema.\n      - Validates runbook table coverage.\n      - Backward compatible — all existing callers work unchanged.\n\n    When engine='postgresql':\n      - Skips ALL pyodbc / SQL Server checks entirely.\n        (DB_SERVER, DB_NAME, DB_USER, DB_PASSWORD are not required.)\n      - Validates PG_PASSWORD (Neon repository — always required).\n      - Validates AI env vars (ANTHROPIC_API_KEY, CLAUDE_MODEL).\n      - Validates Neon repository schema + runbook table.\n      - Connects to the MONITORED PostgreSQL target using ctx credentials.\n      - Checks pg_monitor role (HARD FAILURE — silent blindness otherwise).\n      - Checks pg_stat_statements extension (warning only).\n\n    Args:\n        apply:          If True, apply pending migrations. If False, check-only.\n        verbose:        Print all check results, including passing ones.\n        no_ai:          Treat AI env vars as warnings, not failures.\n        silent_on_pass: Suppress output when all checks pass (for scripted use).\n        engine:         'sqlserver' | 'postgresql' — controls check set.\n        ctx:            TargetContext for PostgreSQL targets (provides monitored\n                        host/port/database/user/password for the role check).\n\n    Returns:\n        True if all hard checks passed, False otherwise.\n    """
    report = PreflightReport()
    mode   = "APPLY" if apply else "CHECK-ONLY"

    if not silent_on_pass or verbose:
        eng_label = f"engine={engine}"
        print(f"\n🔍  AI_SQL_Analyzer preflight [{mode}] [{eng_label}] starting...\n")

    # ── PostgreSQL target path — no SQL Server checks ─────────────────────────
    if engine == "postgresql":
        run_preflight_postgresql(ctx, report, no_ai=no_ai)
        if not silent_on_pass or not report.passed or verbose:
            print_report(report, mode, verbose)
        return report.passed

    # ── SQL Server target path (existing behaviour) ───────────────────────────

    # 1. Environment variables
    check_env_vars(report, no_ai=no_ai)

    # 2. Database connectivity (abort remaining DB checks if connection fails)
    conn = check_db_connectivity(report)
    if conn is None:
        print_report(report, mode, verbose)
        return False

    try:
        # 3. Apply or check migrations
        if apply:
            apply_migrations(conn, report, verbose=verbose)
        else:
            check_pending_migrations(conn, report)

        # 4. Schema object validation
        check_required_tables(conn, report)
        check_incidents_columns(conn, report)

        # 5. Permission validation
        check_permissions(conn, report)

        # 6. Feature checks (warnings only — never block startup)
        check_query_store(conn, report)

    finally:
        conn.close()

    # 7. PostgreSQL repository + runbook checks (warning-only)
    run_postgres_checks(report)

    if not silent_on_pass or not report.passed or verbose:
        print_report(report, mode, verbose)

    return report.passed


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# CLI entry point
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="AI_SQL_Analyzer preflight: validate environment and apply schema migrations",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\n        Examples:\n          python preflight_setup.py --check-only       # report issues, no changes\n          python preflight_setup.py --apply            # apply pending migrations\n          python preflight_setup.py --apply --verbose  # verbose apply\n          python preflight_setup.py --check-only --no-ai  # skip AI key requirement\n        """),
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        default=False,
        help="Validate configuration and report issues without making any changes",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply pending schema migrations and validate environment",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        default=False,
        help="Print all check results including passing ones",
    )
    parser.add_argument(
        "--no-ai",
        action="store_true",
        default=False,
        help="Treat missing AI/Anthropic env vars as warnings, not failures",
    )
    args = parser.parse_args()

    if not args.check_only and not args.apply:
        parser.print_help()
        print("\n⚠️  Specify --check-only or --apply\n")
        sys.exit(1)

    if args.check_only and args.apply:
        print("⚠️  --check-only and --apply are mutually exclusive.\n")
        sys.exit(1)

    success = run_preflight(
        apply=args.apply,
        verbose=args.verbose,
        no_ai=args.no_ai,
        silent_on_pass=False,
    )

    sys.exit(0 if success else 1)
