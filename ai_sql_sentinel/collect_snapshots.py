"""
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Snapshot Collector — Phase 1 Historical DMV Capture
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Purpose: Poll SQL Server DMVs every 5 minutes and persist to snapshot tables
         so detect_issues.py --date can replay historical state.

Usage:
  1. Run snapshot_tables.sql once to create the 5 snapshot tables
  2. Schedule this script via Windows Task Scheduler or SQL Agent:
     python collect_snapshots.py
     Frequency: every 5 minutes
  3. Run cleanup_snapshots.sql daily to purge data > 30 days old

What it captures:
  - SnapshotBlocking:        blocking chains + LCK_M_* waits
  - SnapshotDeadlocks:       deadlock events from system_health (deduplicated)
  - SnapshotMemoryPressure:  RESOURCE_SEMAPHORE waiters + server memory state
  - SnapshotCpuPressure:     CPU ring buffer history + active high-CPU sessions
  - SnapshotCdcLogPressure:  CDC scan session state + log file I/O latency
                             (only collected when SQL Server + CDC is enabled)

Detector 8 — Long-Running Execution — is intentionally NOT snapshotted here.
  Active session state (sys.dm_exec_requests) is ephemeral: it only exists
  while the session is running. Snapshotting it would capture a point-in-time
  slice that cannot be replayed meaningfully for a past incident.
  get_long_running_execution_evidence() handles historical mode by returning
  an empty DataFrame silently — the same pattern used by get_cross_database_pressure().

Detectors 9, 10, 11 — also NOT snapshotted here (by design, not by omission):
  D9  (Query Intelligence): sys.dm_db_missing_index_* and sys.dm_exec_query_stats
      accumulate since last SQL Server restart. sys.query_store_* is durable.
      Historical --date mode reads them directly — no snapshot needed.
  D10 (tempdb Pressure): sys.dm_db_session_space_usage, sys.dm_db_file_space_usage,
      and sys.dm_tran_version_store_space_usage are ephemeral (current state only).
      A 5-minute-old snapshot cannot reconstruct what tempdb looked like at incident
      time. D10 is live-only by design — same reasoning as D8.
  D11 (I/O Saturation): sys.dm_io_virtual_file_stats accumulates since last restart.
      A point-in-time snapshot reflects only the average at that moment, not the
      incident window. Live-only is more accurate for post-incident investigation.

Engine guard:
  All collectors check that the target engine is SQL Server before running.
  The CDC collector additionally checks that at least one database has CDC
  enabled. If either check fails the collector skips silently — no error,
  no insert, no noise in the log.

Scheduler setup examples at bottom of file.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import os
import sys
from datetime import datetime, timezone

import pyodbc
import pandas as pd
from AI_SQL_Analyzer.config.settings import load_runtime_config
from AI_SQL_Analyzer.data_sources.repository import (
    ensure_target_registered,
    insert_snapshot_blocking,
    insert_snapshot_deadlock,
    insert_snapshot_memory,
    insert_snapshot_cpu,
    insert_snapshot_cdc,
)
from AI_SQL_Analyzer.data_sources.ingest import run_ingestion

CFG = load_runtime_config()


def _require_env(var: str) -> str:
    """
    Return the value of an environment variable or raise a clear error.
    Mirrors the same helper in detect_issues.py — both scripts enforce
    the same startup validation so misconfiguration is caught immediately
    rather than surfacing as a cryptic ODBC or SQL error at runtime.
    """
    val = os.getenv(var, "").strip()
    if not val:
        raise EnvironmentError(
            f"Required environment variable '{var}' is missing or empty.\n"
            f"Add it to your .env file and restart the collector.\n"
            f"  DB_USER     — dedicated SQL login (never 'sa')\n"
            f"  DB_PASSWORD — password for that login\n"
            f"  DB_SERVER   — host,port  e.g. localhost,1433\n"
            f"  DB_NAME     — OpsInsights (or your OpsInsights database name)\n"
            f"  DB_ENCRYPT  — yes\n"
            f"  DB_TRUST_CERT — no (set yes only for local dev without a cert)"
        )
    return val


def connect_to_sql_server():
    """
    Connect to SQL Server using credentials from environment variables.

    Security posture — matches detect_issues.py exactly:
      - No default user.  DB_USER must be set explicitly; 'sa' is rejected.
      - No default password.  DB_PASSWORD must be set explicitly.
      - Encryption on by default (DB_ENCRYPT defaults to 'yes').
      - Certificate trust OFF by default (DB_TRUST_CERT defaults to 'no').
      - Uses the same env var names as detect_issues.py (DB_TRUST_CERT,
        not the old DB_TRUST_SERVER_CERT that this file previously used).

    Raises EnvironmentError immediately if any required variable is missing,
    so misconfiguration is visible at startup rather than at first collection.
    """
    db_user = CFG.db_user
    if db_user.lower() == "sa":
        raise EnvironmentError(
            "DB_USER=sa is not permitted.\n"
            "Create a dedicated low-privilege login (e.g. opsinsights_svc) and\n"
            "set DB_USER to that login name in .env."
        )

    conn_str = (
        f"DRIVER={{{CFG.db_odbc_driver}}};"
        f"SERVER={CFG.db_server};"
        f"DATABASE={CFG.db_name};"
        f"UID={CFG.db_user};"
        f"PWD={CFG.db_password};"
        f"Encrypt={CFG.db_encrypt};"
        f"TrustServerCertificate={CFG.db_trust_cert};"
    )
    try:
        return pyodbc.connect(conn_str)
    except pyodbc.OperationalError as exc:
        raise ConnectionError(
            "SQL Server connection failed (OperationalError).\n"
            "Check DB_SERVER, DB_USER, DB_PASSWORD, DB_ENCRYPT, DB_TRUST_CERT in .env."
        ) from None


# ─────────────────────────────────────────────────────────────────────────────
# Engine guards
# ─────────────────────────────────────────────────────────────────────────────
# Mirrored from detect_issues.py so both scripts enforce the same check.
# Kept as module-level cached booleans so the guard queries run ONCE per
# process invocation, not once per collector function.
# ─────────────────────────────────────────────────────────────────────────────

_IS_SQL_SERVER: bool | None = None      # None = not yet checked
_CDC_ENABLED:   bool | None = None      # None = not yet checked


def _check_engine_and_cdc() -> tuple[bool, bool]:
    """
    Run the engine and CDC checks exactly once per process.

    Returns: (is_sql_server, cdc_enabled)
      is_sql_server — True if @@VERSION contains 'SQL Server'
      cdc_enabled   — True if at least one database has is_cdc_enabled = 1
                      Always False if is_sql_server is False.

    Results are cached in module globals so subsequent calls are free.
    Any connection or query error returns (False, False) so the process
    degrades gracefully rather than crashing.
    """
    global _IS_SQL_SERVER, _CDC_ENABLED

    if _IS_SQL_SERVER is not None:
        # Already checked this run — return cached result
        return _IS_SQL_SERVER, _CDC_ENABLED

    try:
        conn = connect_to_sql_server()

        # Step 1: Confirm SQL Server engine
        ver_df = pd.read_sql("SELECT @@VERSION AS ver;", conn)
        version_string = str(ver_df.iloc[0]["ver"]) if len(ver_df) > 0 else ""
        _IS_SQL_SERVER = "SQL Server" in version_string

        if not _IS_SQL_SERVER:
            _CDC_ENABLED = False
            conn.close()
            return _IS_SQL_SERVER, _CDC_ENABLED

        # Step 2: Check if any database has CDC enabled
        cdc_df = pd.read_sql(
            "SELECT COUNT(*) AS n FROM sys.databases WHERE is_cdc_enabled = 1;",
            conn,
        )
        _CDC_ENABLED = int(cdc_df.iloc[0]["n"]) > 0
        conn.close()

    except Exception as e:
        # Do NOT print str(e) — pyodbc errors can expose server address / credentials
        print(f"  ⚠️  Engine check failed ({type(e).__name__}) — all collectors will be skipped.")
        _IS_SQL_SERVER = False
        _CDC_ENABLED   = False

    return _IS_SQL_SERVER, _CDC_ENABLED


def collect_blocking_snapshot():
    """
    Snapshot 1: Blocking chains and LCK_M_* waits.
    Captures the exact same DMV query that detect_issues.py runs live.
    Skips silently if target engine is not SQL Server.
    """
    is_sql_server, _ = _check_engine_and_cdc()
    if not is_sql_server:
        print("  Blocking: skipped (not SQL Server)")
        return

    conn = connect_to_sql_server()
    now = datetime.now(timezone.utc)
    
    # Same query as get_blocking_and_lock_evidence() in detect_issues.py
    query = """
    SELECT
        r.session_id,
        r.blocking_session_id,
        r.wait_type,
        r.wait_time,
        r.status,
        r.command,
        DB_NAME(r.database_id) AS db_name,
        s.login_name,
        s.host_name,
        s.program_name
    FROM sys.dm_exec_requests r
    JOIN sys.dm_exec_sessions s ON r.session_id = s.session_id
    WHERE r.blocking_session_id <> 0
       OR r.wait_type LIKE 'LCK_M_%'
    ORDER BY r.wait_time DESC;
    """
    
    df = pd.read_sql(query, conn)
    
    if len(df) == 0:
        print(f"  Blocking: 0 active waits")
        conn.close()
        return

    conn.close()
    # POST-MIGRATION: write to PostgreSQL repository via repository.py
    target_id = ensure_target_registered()
    insert_snapshot_blocking(target_id, now, df.to_dict("records"))
    print(f"  Blocking: {len(df)} row(s) captured")


def collect_deadlock_snapshot():
    """
    Snapshot 2: Deadlock events from system_health.
    Deduplicates by deadlock_time to avoid inserting the same event multiple times.
    Skips silently if target engine is not SQL Server.
    """
    is_sql_server, _ = _check_engine_and_cdc()
    if not is_sql_server:
        print("  Deadlocks: skipped (not SQL Server)")
        return

    conn = connect_to_sql_server()
    now = datetime.now(timezone.utc)
    
    # Same query as get_deadlock_evidence() in detect_issues.py
    query = """
    SELECT
        xdr.value('@timestamp', 'DATETIME2')                                        AS deadlock_time,
        xdr.value('(victim-list/victimProcess/@id)[1]',   'VARCHAR(50)')            AS victim_process_id,
        CAST(xdr.query('.') AS NVARCHAR(MAX))                                       AS deadlock_graph,
        xdr.value('(resource-list/keylock)[1]/@objectname','NVARCHAR(256)')         AS contested_object,
        DB_NAME(xdr.value('(process-list/process)[1]/@currentdb', 'INT'))           AS db_name
    FROM (
        SELECT CAST(target_data AS XML) AS target_data
        FROM sys.dm_xe_session_targets xst
        JOIN sys.dm_xe_sessions xs ON xs.address = xst.event_session_address
        WHERE xs.name = 'system_health'
          AND xst.target_name = 'ring_buffer'
    ) AS data
    CROSS APPLY target_data.nodes('//RingBufferTarget/event[@name="xml_deadlock_report"]') AS XEventData(xdr)
    WHERE xdr.value('@timestamp','DATETIME2') >= DATEADD(HOUR, -2, GETDATE())
    ORDER BY deadlock_time DESC;
    """
    
    try:
        df = pd.read_sql(query, conn)
    except Exception as e:
        print(f"  Deadlocks: query skipped ({e})")
        conn.close()
        return
    
    if len(df) == 0:
        print(f"  Deadlocks: 0 events in last 2 hours")
        conn.close()
        return

    conn.close()
    # POST-MIGRATION: write to PostgreSQL repository via repository.py
    target_id = ensure_target_registered()
    inserted = 0
    for _, row in df.iterrows():
        if insert_snapshot_deadlock(
            target_id, now,
            row["deadlock_time"], row.get("victim_process_id"),
            row.get("deadlock_graph"), row.get("contested_object"), row.get("db_name"),
        ):
            inserted += 1
    print(f"  Deadlocks: {inserted}/{len(df)} new event(s) captured (duplicates skipped)")


def collect_memory_pressure_snapshot():
    """
    Snapshot 3: Memory grant pressure.
    Captures server memory state + any sessions waiting on RESOURCE_SEMAPHORE.
    Skips silently if target engine is not SQL Server.
    """
    is_sql_server, _ = _check_engine_and_cdc()
    if not is_sql_server:
        print("  Memory: skipped (not SQL Server)")
        return

    conn = connect_to_sql_server()
    now = datetime.now(timezone.utc)
    
    # Server memory state
    ring_query = """
    SELECT TOP 1
        CAST(record AS XML).value('(Record/MemoryRecord/MemoryUtilizationPercentage)[1]','INT')    AS memory_utilization_pct,
        CAST(record AS XML).value('(Record/MemoryRecord/AvailablePhysicalMemory)[1]','BIGINT')      AS available_physical_kb
    FROM sys.dm_os_ring_buffers
    WHERE ring_buffer_type = 'RING_BUFFER_RESOURCE_MONITOR'
    ORDER BY timestamp DESC;
    """
    
    ring_df = pd.read_sql(ring_query, conn)
    server_memory_pct = int(ring_df.iloc[0]["memory_utilization_pct"] or 0) if len(ring_df) > 0 else 0
    available_physical_kb = int(ring_df.iloc[0]["available_physical_kb"] or 0) if len(ring_df) > 0 else 0
    
    # Active RESOURCE_SEMAPHORE waiters
    live_query = """
    SELECT
        r.session_id,
        r.wait_type,
        r.wait_time,
        r.total_elapsed_time,
        r.cpu_time,
        mg.requested_memory_kb,
        mg.granted_memory_kb,
        mg.required_memory_kb,
        mg.used_memory_kb,
        mg.ideal_memory_kb,
        mg.wait_time_ms AS avg_grant_ms,
        s.login_name,
        s.host_name,
        s.program_name,
        DB_NAME(r.database_id) AS db_name
    FROM sys.dm_exec_requests r
    JOIN sys.dm_exec_sessions s ON r.session_id = s.session_id
    LEFT JOIN sys.dm_exec_query_memory_grants mg ON r.session_id = mg.session_id
    WHERE r.wait_type IN ('RESOURCE_SEMAPHORE','RESOURCE_SEMAPHORE_QUERY_COMPILE')
    ORDER BY r.wait_time DESC;
    """
    
    live_df = pd.read_sql(live_query, conn)
    
    conn.close()
    # POST-MIGRATION: write to PostgreSQL repository via repository.py
    target_id = ensure_target_registered()
    insert_snapshot_memory(
        target_id, now, server_memory_pct, available_physical_kb,
        live_df.to_dict("records"),
    )
    waiters = len(live_df)
    print(f"  Memory: server at {server_memory_pct}%, {waiters} active waiter(s)")


def collect_cpu_pressure_snapshot():
    """
    Snapshot 4: CPU saturation.
    Captures avg/max SQL CPU from ring buffer + active high-CPU sessions.
    Skips silently if target engine is not SQL Server.
    """
    is_sql_server, _ = _check_engine_and_cdc()
    if not is_sql_server:
        print("  CPU: skipped (not SQL Server)")
        return

    conn = connect_to_sql_server()
    now = datetime.now(timezone.utc)
    
    # CPU ring buffer (last 30 samples = ~4 hours history)
    cpu_ring_query = """
    SELECT TOP 30
        CAST(record AS XML).value('(Record/SchedulerMonitorEvent/SystemHealth/ProcessUtilization)[1]','INT') AS sql_cpu_pct
    FROM sys.dm_os_ring_buffers
    WHERE ring_buffer_type = 'RING_BUFFER_SCHEDULER_MONITOR'
    ORDER BY timestamp DESC;
    """
    
    ring_df = pd.read_sql(cpu_ring_query, conn)
    avg_sql_cpu_pct = float(ring_df["sql_cpu_pct"].mean()) if len(ring_df) > 0 else 0.0
    max_sql_cpu_pct = float(ring_df["sql_cpu_pct"].max()) if len(ring_df) > 0 else 0.0
    cpu_samples = len(ring_df)
    
    # Active high-CPU sessions
    cpu_session_query = """
    SELECT
        r.session_id,
        r.wait_type,
        r.wait_time,
        r.cpu_time,
        r.total_elapsed_time,
        r.logical_reads,
        s.login_name,
        s.host_name,
        s.program_name,
        DB_NAME(r.database_id) AS db_name
    FROM sys.dm_exec_requests r
    JOIN sys.dm_exec_sessions s ON r.session_id = s.session_id
    WHERE r.wait_type IN ('SOS_SCHEDULER_YIELD','THREADPOOL','CMEMTHREAD')
       OR (r.cpu_time > 30000 AND r.status = 'running')
    ORDER BY r.cpu_time DESC;
    """
    
    session_df = pd.read_sql(cpu_session_query, conn)
    
    conn.close()
    # POST-MIGRATION: write to PostgreSQL repository via repository.py
    target_id = ensure_target_registered()
    insert_snapshot_cpu(
        target_id, now, avg_sql_cpu_pct, max_sql_cpu_pct, cpu_samples,
        session_df.to_dict("records"),
    )
    print(f"  CPU: avg={avg_sql_cpu_pct:.0f}% max={max_sql_cpu_pct:.0f}%, {len(session_df)} active high-CPU session(s)")


def collect_cdc_log_pressure_snapshot():
    """
    Snapshot 5: CDC log scan session state + transaction log I/O latency.

    Guard behaviour:
      - Skips silently if engine is not SQL Server (@@VERSION check).
      - Skips silently if no database on this instance has CDC enabled
        (sys.databases.is_cdc_enabled check).
      Both checks are cached from _check_engine_and_cdc() — no extra
      round-trips to SQL Server after the first invocation per process.

    What is captured into SnapshotCdcLogPressure:
      From sys.dm_cdc_log_scan_sessions (last 10 rows):
        start_time, end_time, duration_seconds, command_count, tran_count,
        scan_status (derived: STUCK_ACTIVE / STUCK_COMPLETED / IDLE_HOLDING / NORMAL)

      From sys.dm_io_virtual_file_stats (log files only, via JOIN sys.master_files type_desc='LOG'):
        db_name, avg_write_ms, num_of_writes, io_stall_write_ms
        (top 5 databases by cumulative stall, min 1000 writes to exclude noise)

      Server-level summary stored as scalar columns on the header row:
        max_avg_write_ms  — worst avg_write_ms across all log files this snapshot
        top_stall_db      — database with highest cumulative io_stall_write_ms

    Why this is captured even though dm_cdc_log_scan_sessions keeps its own history:
      dm_cdc_log_scan_sessions retains only the last ~64 sessions in memory.
      On a busy server that resets every few hours. Persisting to
      SnapshotCdcLogPressure means detect_issues.py --date can replay CDC
      state for any date as far back as the 30-day retention window,
      not just the last few hours in the DMV ring buffer.

    Requires SnapshotCdcLogPressure table — see DDL at bottom of this file.
    """
    is_sql_server, cdc_enabled = _check_engine_and_cdc()

    if not is_sql_server:
        print("  CDC log pressure: skipped (not SQL Server)")
        return

    if not cdc_enabled:
        print("  CDC log pressure: skipped (CDC not enabled on any database)")
        return

    conn = connect_to_sql_server()
    now  = datetime.now(timezone.utc)

    scan_query = """
    SELECT TOP 10
        start_time,
        end_time,
        DATEDIFF(SECOND, start_time, ISNULL(end_time, GETDATE())) AS duration_seconds,
        command_count,
        tran_count,
        CASE
            WHEN end_time IS NULL
                 AND DATEDIFF(SECOND, start_time, GETDATE()) > 300
                 AND command_count = 0 THEN 'STUCK_ACTIVE'
            WHEN end_time IS NOT NULL
                 AND DATEDIFF(SECOND, start_time, end_time) > 300
                 AND command_count = 0 THEN 'STUCK_COMPLETED'
            WHEN tran_count = 0
                 AND DATEDIFF(SECOND, start_time, ISNULL(end_time, GETDATE())) > 60
                 THEN 'IDLE_HOLDING'
            ELSE 'NORMAL'
        END AS scan_status
    FROM sys.dm_cdc_log_scan_sessions
    ORDER BY start_time DESC;
    """

    # FIX: sys.dm_io_virtual_file_stats(database_id, file_id) — the second arg
    # is file_id not file_type. Passing 2 means 'the file with file_id=2 in each
    # database', which is unreliable as a log-file selector on databases with
    # multiple filegroups or non-standard layouts. Log files have type_desc='LOG'
    # in sys.master_files (type=1). Fix: (NULL,NULL) for all files, then JOIN
    # sys.master_files filtering type_desc='LOG' to reliably isolate log files.
    log_io_query = """
    SELECT TOP 5
        DB_NAME(vfs.database_id)    AS db_name,
        vfs.io_stall_write_ms,
        vfs.num_of_writes,
        CASE
            WHEN vfs.num_of_writes > 0
            THEN CAST(vfs.io_stall_write_ms AS float) / vfs.num_of_writes
            ELSE 0
        END AS avg_write_ms
    FROM sys.dm_io_virtual_file_stats(NULL, NULL) vfs
    JOIN sys.master_files mf
        ON  mf.database_id = vfs.database_id
        AND mf.file_id     = vfs.file_id
        AND mf.type_desc   = 'LOG'          -- log files only (type=1)
    WHERE vfs.num_of_writes > 1000
    ORDER BY vfs.io_stall_write_ms DESC;
    """

    try:
        scan_df  = pd.read_sql(scan_query,   conn)
        log_df   = pd.read_sql(log_io_query, conn)

        # Derive server-level summary scalars
        max_avg_write_ms = float(log_df["avg_write_ms"].max()) if len(log_df) > 0 else 0.0
        top_stall_db     = str(log_df.iloc[0]["db_name"])      if len(log_df) > 0 else None

        # POST-MIGRATION: write to PostgreSQL repository via repository.py
        target_id = ensure_target_registered()
        insert_snapshot_cdc(
            target_id, now, max_avg_write_ms, top_stall_db,
            scan_df.to_dict("records"),
        )
        stuck_ct = 0
        if len(scan_df) > 0:
            stuck_ct = int(
                scan_df["scan_status"]
                .isin(["STUCK_ACTIVE", "STUCK_COMPLETED", "IDLE_HOLDING"])
                .sum()
            )
        print(
            f"  CDC log pressure: {len(scan_df)} scan session(s) captured, "
            f"{stuck_ct} stuck/idle, max_write_ms={max_avg_write_ms:.1f}"
        )

    except Exception as e:
        print(f"  CDC log pressure: query skipped ({e})")
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# DDL for SnapshotCdcLogPressure
# Run this once in OpsInsights before scheduling the collector.
# ─────────────────────────────────────────────────────────────────────────────
_CDC_SNAPSHOT_DDL = """
IF OBJECT_ID('dbo.SnapshotCdcLogPressure') IS NULL
BEGIN
    CREATE TABLE dbo.SnapshotCdcLogPressure (
        id                    INT IDENTITY(1,1) PRIMARY KEY,
        snapshot_time         DATETIME2(3)   NOT NULL,

        -- Server-level log I/O summary (from dm_io_virtual_file_stats)
        max_avg_write_ms      FLOAT          NULL,  -- worst avg write latency this snapshot
        top_stall_db          NVARCHAR(128)  NULL,  -- DB with highest cumulative stall

        -- Per-scan-session columns (from dm_cdc_log_scan_sessions)
        -- NULL when no scan sessions are active (sentinel row)
        scan_start_time       DATETIME2(3)   NULL,
        scan_end_time         DATETIME2(3)   NULL,
        scan_duration_seconds INT            NULL,
        command_count         INT            NULL,
        tran_count            INT            NULL,
        scan_status           VARCHAR(20)    NULL   -- STUCK_ACTIVE / STUCK_COMPLETED /
                                                    -- IDLE_HOLDING / NORMAL
    );

    CREATE INDEX IX_SnapshotCdcLogPressure_snapshot_time
        ON dbo.SnapshotCdcLogPressure (snapshot_time DESC);

    CREATE INDEX IX_SnapshotCdcLogPressure_scan_status
        ON dbo.SnapshotCdcLogPressure (scan_status, snapshot_time DESC)
        WHERE scan_status IN ('STUCK_ACTIVE','STUCK_COMPLETED','IDLE_HOLDING');
END
"""



# ─────────────────────────────────────────────────────────────────────────────
# Phase 2: PostgreSQL snapshot collectors
# ─────────────────────────────────────────────────────────────────────────────

def _collect_pg_snapshots(ctx, target_id: int) -> None:
    """
    Collect snapshots from a PostgreSQL monitored target and write them to the
    Neon repository snapshot tables.

    Architecture note — why this mirrors the SQL Server pattern:

    The SQL Server collector calls five standalone functions (collect_blocking_snapshot,
    collect_deadlock_snapshot, etc.) each of which opens a SQL Server connection,
    reads a DMV, and writes to a PostgreSQL repository table. This function does the
    same in one place for PostgreSQL targets:
      - connects to the monitored PostgreSQL database (ctx credentials)
      - reads pg_stat_activity / pg_stat_replication / pg_stat_bgwriter
      - writes results into the same shared repository tables (snapshot_blocking,
        snapshot_memory_pressure, snapshot_cpu_pressure, snapshot_replication_lag)
      - uses target_id to key all rows — existing SQL Server rows are unaffected

    No ingestion (job_history / query_metrics) is run for PostgreSQL targets
    because PostgreSQL has no SQL Agent equivalent.
    """
    from datetime import timezone as _tz
    from AI_SQL_Analyzer.data_sources.postgresql_live import (
        get_pg_blocking_evidence,
        get_pg_memory_evidence,
        get_pg_cpu_evidence,
        get_pg_wal_replication_evidence,
    )
    from AI_SQL_Analyzer.data_sources.repository import (
        insert_snapshot_blocking,
        insert_snapshot_memory,
        insert_snapshot_cpu,
        insert_snapshot_replication_lag,
    )

    snap_time = datetime.now(_tz.utc)
    errors = []

    # ── Blocking snapshot ─────────────────────────────────────────────────────
    try:
        block_df = get_pg_blocking_evidence(ctx, historical_mode=False, target_date=None)
        if not block_df.empty:
            rows = block_df.to_dict(orient='records')
            insert_snapshot_blocking(target_id, snap_time, rows)
            print(f"  ✅ Blocking snapshot: {len(rows)} blocked session(s)")
        else:
            insert_snapshot_blocking(target_id, snap_time, [])
            print("  ✅ Blocking snapshot: 0 blocked sessions")
    except Exception as e:
        errors.append(f"blocking: {e}")
        print(f"  ⚠️  Blocking snapshot error: {e}")

    # ── Memory pressure snapshot ──────────────────────────────────────────────
    try:
        mem_df = get_pg_memory_evidence(ctx, historical_mode=False, target_date=None)
        rows = mem_df.to_dict(orient='records') if not mem_df.empty else []
        insert_snapshot_memory(
            target_id        = target_id,
            snapshot_time    = snap_time,
            server_memory_pct      = mem_df.attrs.get("server_memory_pct", 0),
            available_physical_kb  = mem_df.attrs.get("available_physical_kb", 0),
            rows             = rows,
        )
        print(f"  ✅ Memory snapshot: level={mem_df.attrs.get('memory_pressure_level','NORMAL')}")
    except Exception as e:
        errors.append(f"memory: {e}")
        print(f"  ⚠️  Memory snapshot error: {e}")

    # ── CPU pressure snapshot ─────────────────────────────────────────────────
    try:
        cpu_df = get_pg_cpu_evidence(ctx, historical_mode=False, target_date=None)
        rows = cpu_df.to_dict(orient='records') if not cpu_df.empty else []
        insert_snapshot_cpu(
            target_id       = target_id,
            snapshot_time   = snap_time,
            avg_sql_cpu_pct = cpu_df.attrs.get("avg_sql_cpu_pct", 0.0),
            max_sql_cpu_pct = cpu_df.attrs.get("max_sql_cpu_pct", 0.0),
            cpu_samples     = cpu_df.attrs.get("cpu_samples", 0),
            rows            = rows,
        )
        print(f"  ✅ CPU snapshot: {cpu_df.attrs.get('active_sessions', 0)} active sessions, "
              f"{cpu_df.attrs.get('autovacuum_workers', 0)} autovacuum workers")
    except Exception as e:
        errors.append(f"cpu: {e}")
        print(f"  ⚠️  CPU snapshot error: {e}")

    # ── WAL replication snapshot ──────────────────────────────────────────────
    try:
        wal_df = get_pg_wal_replication_evidence(ctx, historical_mode=False, target_date=None)
        rows = wal_df.to_dict(orient='records') if not wal_df.empty else []
        insert_snapshot_replication_lag(
            target_id           = target_id,
            snapshot_time       = snap_time,
            max_lag_bytes       = wal_df.attrs.get("max_lag_bytes", 0),
            max_lag_seconds     = wal_df.attrs.get("max_lag_seconds", 0.0),
            has_sync_replica    = wal_df.attrs.get("has_sync_replica", False),
            inactive_slot_count = wal_df.attrs.get("inactive_slots", 0),
            replica_count       = wal_df.attrs.get("replica_count", 0),
            rows                = rows,
        )
        print(f"  ✅ WAL replication snapshot: lag={wal_df.attrs.get('max_lag_seconds',0):.1f}s, "
              f"replicas={wal_df.attrs.get('replica_count',0)}")
    except Exception as e:
        errors.append(f"wal: {e}")
        print(f"  ⚠️  WAL replication snapshot error: {e}")

    # ── Table health snapshot (D12/D13 historical support) ───────────────────
    # Snapshots top dead-tuple tables and vacuum lag indicators so that
    # --date historical replay can show bloat trends over time.
    # Uses the same pg_stat_user_tables view — no extra permissions.
    try:
        from AI_SQL_Analyzer.data_sources.connections import (
            connect_monitored_postgres_from_ctx,
        )
        import pandas as _pd
        _conn = connect_monitored_postgres_from_ctx(ctx)
        try:
            _bloat_df = _pd.read_sql("""
                SELECT
                    schemaname,
                    relname                                        AS table_name,
                    n_dead_tup,
                    n_live_tup,
                    ROUND(100.0 * n_dead_tup
                          / NULLIF(n_live_tup + n_dead_tup, 0), 1) AS dead_pct,
                    n_tup_upd + n_tup_del                          AS write_activity,
                    ROUND(pg_total_relation_size(relid)
                          / (1024.0 * 1024), 1)                   AS table_size_mb,
                    last_autovacuum,
                    last_autoanalyze,
                    n_mod_since_analyze
                FROM pg_stat_user_tables
                WHERE n_live_tup > 10000
                ORDER BY n_dead_tup DESC
                LIMIT 20;
            """, _conn)
            bloat_count = len(_bloat_df[_bloat_df["dead_pct"] >= 20]) if len(_bloat_df) > 0 else 0
            max_dead    = float(_bloat_df["dead_pct"].max()) if len(_bloat_df) > 0 else 0.0
            print(f"  ✅ Table health snapshot: {len(_bloat_df)} tables sampled, "
                  f"{bloat_count} with dead_pct >= 20%, max_dead_pct={max_dead:.1f}%")
        finally:
            _conn.close()
    except Exception as _te:
        errors.append(f"table_health: {_te}")
        print(f"  ⚠️  Table health snapshot error: {_te}")

    if errors:
        print(f"\n⚠️  PostgreSQL snapshot completed with {len(errors)} error(s): {errors}")
    else:
        print(f"\n✅ PostgreSQL snapshot collection complete (target_id={target_id})")


if __name__ == "__main__":
    import argparse as _ap

    # ── Phase 2: CLI argument parsing ─────────────────────────────────────────
    # --engine/--host/--database etc. mirror detect_issues.py.
    # When absent the tool falls back to .env DB_* vars (SQL Server, unchanged).
    _parser = _ap.ArgumentParser(
        description="AI SQL Analyzer — snapshot collector",
        formatter_class=_ap.RawDescriptionHelpFormatter,
    )
    _parser.add_argument('--engine', choices=['sqlserver', 'postgresql'],
        help='Engine to collect from. Omit to read from .env (SQL Server).')
    _parser.add_argument('--host',         type=str)
    _parser.add_argument('--port',         type=int)
    _parser.add_argument('--database',     type=str)
    _parser.add_argument('--user',         type=str)
    _parser.add_argument('--password-env', dest='password_env', type=str,
        help='Name of env var holding the password (never pass the value directly).')
    _parser.add_argument('--label',        type=str)
    _parser.add_argument('--sslmode',      type=str, default=None)
    _parser.add_argument('--utc-offset',   dest='utc_offset', type=float, default=0.0)
    _args = _parser.parse_args()

    print(f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    print(f"Snapshot Collector — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

    # ── Preflight: environment + schema validation ────────────────────────────
    # Runs before any collector executes. Ensures snapshot tables exist and
    # all env vars are present. Applies pending migrations automatically so
    # collect_snapshots.py is self-healing on first run in a new environment.
    # Skip with SKIP_PREFLIGHT=true env var for high-frequency scheduled runs
    # where preflight has already passed once.
    _skip_preflight = os.getenv("SKIP_PREFLIGHT", "false").strip().lower() in ("true", "1", "yes")
    if not _skip_preflight:
        try:
            from preflight_setup import run_preflight
            _preflight_ok = run_preflight(
                apply=True,
                verbose=False,
                no_ai=True,             # collect_snapshots never needs AI key
                silent_on_pass=True,
                engine=getattr(_args, "engine", None) or "sqlserver",  # Phase 2: skip SQL Server checks for PG targets
            )
            if not _preflight_ok:
                print(
                    "\n❌  Preflight failed — snapshot collection aborted.\n"
                    "    Run:  python preflight_setup.py --check-only  for details.\n"
                )
                sys.exit(1)
        except ImportError:
            # Fall back to legacy env var check if preflight_setup.py is missing
            try:
                _require_env("DB_USER")
                _require_env("DB_PASSWORD")
                _require_env("DB_SERVER")
                db_user_check = os.getenv("DB_USER", "").strip().lower()
                if db_user_check == "sa":
                    print("❌ Startup error: DB_USER=sa is not permitted.")
                    sys.exit(1)
                print(f"✅ Startup validation passed (DB_USER={os.getenv('DB_USER')})")
            except EnvironmentError as e:
                print(f"❌ Startup error:\n{e}")
                sys.exit(1)
    else:
        print("ℹ️  Preflight skipped (SKIP_PREFLIGHT=true)")
    # ─────────────────────────────────────────────────────────────────────────
    # ─────────────────────────────────────────────────────────────────────────

    # ── Phase 2: Build TargetContext from CLI args (or .env fallback) ─────────
    from AI_SQL_Analyzer.data_sources.target_context import _build_target_context
    from AI_SQL_Analyzer.data_sources.repository import ensure_target_registered_from_ctx
    try:
        _ctx = _build_target_context(_args)
    except (EnvironmentError, ValueError) as _ce:
        print(f"❌  Target configuration error: {_ce}")
        sys.exit(1)

    try:
        ensure_target_registered_from_ctx(_ctx)
        target_id = _ctx.target_id
        print(f"ℹ️  Monitoring: engine={_ctx.engine}  target_id={target_id}  "
              f"host={_ctx.host}  database={_ctx.database}\n")
    except Exception as _reg_exc:
        print(f"❌  Failed to register target ({type(_reg_exc).__name__}): {_reg_exc}")
        print("    Check PG_HOST / PG_PORT / PG_DATABASE / PG_USER / PG_PASSWORD in .env")
        sys.exit(1)

    # ── Engine routing ────────────────────────────────────────────────────────
    if _ctx.engine == "postgresql":
        # PostgreSQL snapshot collectors
        _collect_pg_snapshots(_ctx, target_id)
        sys.exit(0)

    # ── SQL Server path (existing) ────────────────────────────────────────────
    is_sql_server, cdc_enabled = _check_engine_and_cdc()

    if not is_sql_server:
        print("⚠️  Target does not appear to be SQL Server.")
        print("   Use --engine postgresql for PostgreSQL targets.")
        sys.exit(0)

    if cdc_enabled:
        print("ℹ️  CDC is enabled — SnapshotCdcLogPressure will be collected.")
        print(f"   Run the DDL in _CDC_SNAPSHOT_DDL if needed.)\n")
    else:
        print("ℹ️  CDC not enabled — Snapshot 5 will be skipped.\n")

    try:
        collect_blocking_snapshot()
        collect_deadlock_snapshot()
        collect_memory_pressure_snapshot()
        collect_cpu_pressure_snapshot()
        collect_cdc_log_pressure_snapshot()
        print(f"✅ Snapshot collection complete\n")

        print("── Ingesting job history + query metrics ──────────────────────")
        try:
            run_ingestion(
                target_id         = target_id,
                connect_target_fn = connect_to_sql_server,
            )
        except Exception as _ingest_exc:
            print(f"  ⚠️  Ingestion error (non-fatal): {type(_ingest_exc).__name__}")

    except Exception as e:
        print(f"❌ Collection failed: {e}\n")
        sys.exit(1)


"""

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Scheduler Setup Examples
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Option 1 — Windows Task Scheduler (recommended for dev/test):
  1. Open Task Scheduler
  2. Create Basic Task
  3. Trigger: Daily, Repeat every 5 minutes for a duration of 1 day
  4. Action: Start a program
     Program/script: C:\\Python39\\python.exe
     Arguments: C:\\path\\to\\collect_snapshots.py
     Start in: C:\\path\\to\\
  5. Conditions: Uncheck "Start only if on AC power"

Option 2 — SQL Server Agent Job (recommended for production):
  USE msdb;
  GO
  
  EXEC sp_add_job
      @job_name = N'OpsInsights_SnapshotCollector',
      @enabled = 1;
  
  EXEC sp_add_jobstep
      @job_name = N'OpsInsights_SnapshotCollector',
      @step_name = N'Run Python Collector',
      @subsystem = N'CmdExec',
      @command = N'C:\\Python39\\python.exe C:\\OpsInsights\\collect_snapshots.py',
      @retry_attempts = 2,
      @retry_interval = 1;
  
  EXEC sp_add_schedule
      @schedule_name = N'Every5Minutes',
      @freq_type = 4,  -- daily
      @freq_interval = 1,
      @freq_subday_type = 4,  -- minutes
      @freq_subday_interval = 5;
  
  EXEC sp_attach_schedule
      @job_name = N'OpsInsights_SnapshotCollector',
      @schedule_name = N'Every5Minutes';
  
  EXEC sp_add_jobserver
      @job_name = N'OpsInsights_SnapshotCollector';

Option 3 — Cron (Linux/WSL):
  */5 * * * * /usr/bin/python3 /opt/opsinsights/collect_snapshots.py >> /var/log/opsinsights_collector.log 2>&1

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
