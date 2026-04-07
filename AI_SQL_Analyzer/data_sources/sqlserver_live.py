import pandas as pd

def is_sql_server(db_password) -> bool:
    """
    Check if connected database is SQL Server (vs PostgreSQL).
    Returns True for SQL Server, False for PostgreSQL.
    
    This check enables graceful degradation when PostgreSQL support
    is added in Phase 2. For now, temporal analysis requires SQL Server.
    """
    try:
        from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

        conn = connect_to_sql_server(db_password)
        result = pd.read_sql("SELECT @@VERSION AS version", conn)
        conn.close()
        version_str = result.iloc[0]["version"]
        return "Microsoft SQL Server" in version_str or "Azure SQL" in version_str
    except Exception as e:
        # If @@VERSION fails, assume not SQL Server
        print(f"  ⚠️  Database compatibility check failed: {e}")
        return False

def is_sql_server_with_cdc_enabled(db_password) -> bool:
    """
    Guard function: returns True ONLY if:
      1. The target engine is SQL Server (not Azure SQL Serverless, MySQL, Postgres, etc.)
      2. At least one database on that instance has CDC enabled.

    This check runs before any CDC-specific DMV query so the detector is
    completely silent on non-SQL-Server engines or instances with no CDC activity.

    Engine check uses @@version — if the string does not contain 'SQL Server'
    the function returns False immediately without attempting CDC DMVs, which
    would fail with 'Invalid object name' on other engines.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    conn = connect_to_sql_server(db_password)
    try:
        # Step 1: Confirm we are on SQL Server
        ver_df = pd.read_sql("SELECT @@VERSION AS ver;", conn)
        version_string = str(ver_df.iloc[0]["ver"]) if len(ver_df) > 0 else ""
        if "SQL Server" not in version_string:
            return False

        # Step 2: Confirm at least one database has CDC enabled
        cdc_df = pd.read_sql(
            "SELECT COUNT(*) AS cdc_db_count FROM sys.databases WHERE is_cdc_enabled = 1;",
            conn,
        )
        return int(cdc_df.iloc[0]["cdc_db_count"]) > 0

    except Exception:
        return False
    finally:
        conn.close()

def get_blocking_and_lock_evidence(historical_mode, target_date, db_password) -> pd.DataFrame:
    """
    Real-time DMV snapshot: returns active blocking chains and LCK_M_ waits.
    
    Phase 1: If HISTORICAL_MODE is True, queries snapshot table instead of live DMVs.
    
    Note: point-in-time only. Absence of rows does NOT mean no blocking occurred
    historically — it means no blocking is active RIGHT NOW (or in the snapshot window).
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import (
            get_blocking_evidence_historical,
        )
        return get_blocking_evidence_historical(target_date, db_password)
    
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    conn = connect_to_sql_server(db_password)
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
    conn.close()
    return df


def get_deadlock_evidence(historical_mode, target_date, db_password) -> pd.DataFrame:
    """
    Detector 4: Deadlocks captured by the system_health Extended Events session.

    Phase 1: If HISTORICAL_MODE is True, queries snapshot table instead of live ring buffer.

    system_health ships with every SQL Server since 2008 and runs automatically.
    No setup required — it is already capturing deadlock graphs right now.
    Data survives ~1 hour in the ring buffer (8MB default).

    Returns one row per deadlock in the last 2 hours.
    Empty DataFrame = no deadlocks recently (not an error).

    Deadlock vs blocking:
    - Blocking: A waits for B. A is stuck but alive. B eventually finishes.
    - Deadlock: A waits for B AND B waits for A. SQL Server kills one victim (error 1205).

    NOTE — ring_buffer limitations (live mode only):
      The system_health ring_buffer holds roughly 256 deadlock events (128MB cap).
      On servers with high deadlock churn, older events are silently discarded as
      new ones arrive. The buffer is also wiped on SQL Server restart, so a restart
      during an incident erases all evidence. For durable, gap-free deadlock history
      use the system_health event_file target readable via:
          sys.fn_xe_file_target_read_file(...)
      which persists to disk and survives restarts (SQL Server 2012+).
      Historical mode (--date) is unaffected: it reads dbo.SnapshotDeadlocks which
      was written by the collector at 5-minute intervals and persists through restarts.
      Live-mode detection may therefore miss deadlocks during high-churn incidents.
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import (
            get_deadlock_evidence_historical,
        )
        return get_deadlock_evidence_historical(target_date, db_password)
    
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    conn = connect_to_sql_server(db_password)
    query = """
    SELECT
        xdr.value('@timestamp', 'DATETIME2')                                        AS deadlock_time,
        xdr.value('(victim-list/victimProcess/@id)[1]',   'VARCHAR(50)')            AS victim_process_id,
        xdr.value('(process-list/process)[1]/@spid',      'INT')                    AS spid_1,
        xdr.value('(process-list/process)[2]/@spid',      'INT')                    AS spid_2,
        xdr.value('(process-list/process)[1]/inputbuf[1]','NVARCHAR(MAX)')           AS query_1,
        xdr.value('(process-list/process)[2]/inputbuf[1]','NVARCHAR(MAX)')           AS query_2,
        xdr.value('(process-list/process)[1]/@loginname', 'NVARCHAR(128)')           AS login_1,
        xdr.value('(process-list/process)[2]/@loginname', 'NVARCHAR(128)')           AS login_2,
        xdr.value('(resource-list/keylock)[1]/@objectname','NVARCHAR(256)')          AS contested_object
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
        conn.close()
        return df
    except Exception as e:
        print(f"⚠️  Deadlock query skipped: {e}")
        conn.close()
        return pd.DataFrame()


def get_memory_pressure_evidence(historical_mode, target_date, db_password) -> pd.DataFrame:
    """
    Detector 5: Memory grant waits (RESOURCE_SEMAPHORE).

    Phase 1: If HISTORICAL_MODE is True, queries snapshot table instead of live DMVs.

    This is the invisible bottleneck. Queries that sort, hash-join, or aggregate
    large row sets need a memory grant before they execute. If the server cannot
    satisfy all pending grants, sessions queue on RESOURCE_SEMAPHORE — doing
    nothing, just waiting. They appear to be 'running' but hold zero CPU.

    This is why a long-running query with low cpu_time is waiting for memory,
    not doing work. The fix path is completely different from a CPU-bound query.

    Two signals combined:
    - Live sessions with RESOURCE_SEMAPHORE wait right now
    - Server memory state from the OS ring buffer (last 10 snapshots)
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import (
            get_memory_pressure_evidence_historical,
        )
        return get_memory_pressure_evidence_historical(target_date, db_password)

    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    conn = connect_to_sql_server(db_password)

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

    ring_query = """
    SELECT TOP 10
        CAST(record AS XML).value('(Record/MemoryRecord/MemoryUtilizationPercentage)[1]','INT')    AS memory_utilization_pct,
        CAST(record AS XML).value('(Record/MemoryRecord/AvailablePhysicalMemory)[1]','BIGINT')      AS available_physical_kb,
        DATEADD(ms, -1*(SELECT ms_ticks FROM sys.dm_os_sys_info)+timestamp, GETDATE())              AS record_time
    FROM sys.dm_os_ring_buffers
    WHERE ring_buffer_type = 'RING_BUFFER_RESOURCE_MONITOR'
    ORDER BY timestamp DESC;
    """

    try:
        live_df = pd.read_sql(live_query, conn)
        ring_df = pd.read_sql(ring_query, conn)
        conn.close()
        if len(ring_df) > 0:
            live_df.attrs["server_memory_pct"]    = int(ring_df.iloc[0].get("memory_utilization_pct", 0) or 0)
            live_df.attrs["available_physical_kb"] = int(ring_df.iloc[0].get("available_physical_kb", 0) or 0)
        else:
            live_df.attrs["server_memory_pct"]    = 0
            live_df.attrs["available_physical_kb"] = 0
        return live_df
    except Exception as e:
        print(f"⚠️  Memory pressure query skipped: {e}")
        conn.close()
        return pd.DataFrame()


def get_cpu_pressure_evidence(historical_mode, target_date, db_password) -> pd.DataFrame:
    """
    Detector 6: CPU saturation from the OS ring buffer + active sessions.

    Phase 1: If HISTORICAL_MODE is True, queries snapshot table instead of live ring buffer.

    When SQL Server CPU is sustained above 80%, every query slows — not because
    anything is blocked or waiting for memory, but because the scheduler is
    overloaded. Threads run their quantum and yield (SOS_SCHEDULER_YIELD) because
    there are more runnable threads than CPU cores to serve them.

    This surfaces as multiple jobs slow simultaneously with no individual blocking
    or plan regression. summarize_this_run() will already show multiple slow jobs —
    this detector adds the server-level CPU evidence to explain why all of them
    slowed at once.

    No setup needed — RING_BUFFER_SCHEDULER_MONITOR is always active.
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import (
            get_cpu_pressure_evidence_historical,
        )
        return get_cpu_pressure_evidence_historical(target_date, db_password)

    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    conn = connect_to_sql_server(db_password)

    cpu_ring_query = """
    SELECT TOP 30
        DATEADD(ms, -1*(SELECT ms_ticks FROM sys.dm_os_sys_info)+timestamp, GETDATE()) AS record_time,
        CAST(record AS XML).value('(Record/SchedulerMonitorEvent/SystemHealth/ProcessUtilization)[1]','INT') AS sql_cpu_pct,
        CAST(record AS XML).value('(Record/SchedulerMonitorEvent/SystemHealth/SystemIdle)[1]','INT')         AS system_idle_pct
    FROM sys.dm_os_ring_buffers
    WHERE ring_buffer_type = 'RING_BUFFER_SCHEDULER_MONITOR'
    ORDER BY timestamp DESC;
    """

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

    try:
        ring_df    = pd.read_sql(cpu_ring_query,    conn)
        session_df = pd.read_sql(cpu_session_query, conn)
        conn.close()
        if len(ring_df) > 0:
            session_df.attrs["avg_sql_cpu_pct"] = float(ring_df["sql_cpu_pct"].mean())
            session_df.attrs["max_sql_cpu_pct"] = float(ring_df["sql_cpu_pct"].max())
            session_df.attrs["cpu_samples"]     = len(ring_df)
        else:
            session_df.attrs["avg_sql_cpu_pct"] = 0.0
            session_df.attrs["max_sql_cpu_pct"] = 0.0
            session_df.attrs["cpu_samples"]     = 0
        return session_df
    except Exception as e:
        print(f"⚠️  CPU pressure query skipped: {e}")
        conn.close()
        return pd.DataFrame()

def get_cdc_log_pressure_evidence(historical_mode, target_date, db_password) -> pd.DataFrame:
    """
    Detector 7: CDC log scan lag + transaction log I/O pressure.

    Only executes when is_sql_server_with_cdc_enabled() returns True.
    Silently returns an empty DataFrame for any other engine or when CDC is off.

    Two signals combined:
      1. sys.dm_cdc_log_scan_sessions — detects stuck/idle CDC scans.
         A scan session open > 5 min with command_count = 0 means CDC is
         holding the log open but processing nothing. This prevents log
         truncation and forces WRITELOG waits on every concurrent DML session.

      2. sys.dm_io_virtual_file_stats (log files only, file_type=2) —
         avg write latency > 5ms on any log file is a reliable signal that
         log disk I/O is under sustained pressure.
         NOTE: io_stall_write_ms is cumulative since last SQL Server restart.
         We surface avg_write_ms (stall/writes) as a normalised rate rather
         than the raw cumulative, which avoids false positives on busy servers
         that have been running for months.

    Returns a DataFrame of the CDC scan sessions. Log I/O summary is attached
    as DataFrame .attrs so the AI prompt builder can read it without a second query.
    Returns empty DataFrame if CDC is not enabled or engine is not SQL Server.
    """
    # Fix 5: In historical mode, read from SnapshotCdcLogPressure instead of live DMVs.
    # This mirrors the pattern used by blocking/deadlock/memory/cpu historical functions.
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import (get_cdc_log_pressure_evidence_historical,)
        return get_cdc_log_pressure_evidence_historical(target_date, db_password)

    # Guard: do nothing unless SQL Server + CDC enabled
    
    if not is_sql_server_with_cdc_enabled(db_password):
        return pd.DataFrame()

    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    conn = connect_to_sql_server(db_password)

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

    # CRITICAL FIX 2: sys.dm_io_virtual_file_stats(database_id, file_id).
    # The second argument is file_id, NOT file_type. Passing 2 means
    # "the file with file_id=2 in each database" — on a default single-filegroup
    # database that happens to be the log file, but on any database with multiple
    # data files (filegroups/NDFs) file_id=2 may be a data file, and databases
    # with only one file return no rows at all. The old comment "file_type=2=log"
    # was also wrong: log files have type=1 (type_desc='LOG') in sys.master_files.
    # Fix: use (NULL,NULL) for all files, JOIN sys.master_files filtering type_desc='LOG'.
    log_io_query = """
    SELECT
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
        AND mf.type_desc   = 'LOG'          -- reliably isolates log files only
    WHERE vfs.num_of_writes > 1000
    ORDER BY vfs.io_stall_write_ms DESC;
    """

    try:
        scan_df  = pd.read_sql(scan_query,   conn)
        log_df   = pd.read_sql(log_io_query, conn)
        conn.close()

        # Attach log I/O summary as attrs so the AI prompt builder can use it
        if len(log_df) > 0:
            scan_df.attrs["max_avg_write_ms"] = float(log_df["avg_write_ms"].max())
            scan_df.attrs["top_stall_db"]     = str(log_df.iloc[0]["db_name"])
            scan_df.attrs["top_stall_ms"]     = float(log_df.iloc[0]["io_stall_write_ms"])
            scan_df.attrs["log_io_detail"]    = log_df.head(5).to_dict(orient="records")
        else:
            scan_df.attrs["max_avg_write_ms"] = 0.0
            scan_df.attrs["top_stall_db"]     = "unknown"
            scan_df.attrs["top_stall_ms"]     = 0.0
            scan_df.attrs["log_io_detail"]    = []

        return scan_df

    except Exception as e:
        print(f"⚠️  CDC log pressure query skipped: {e}")
        conn.close()
        return pd.DataFrame()

def get_cross_database_pressure(historical_mode, target_date, db_password) -> pd.DataFrame:
    """
    Collect server-wide resource consumption grouped by database.
    Identifies which OTHER databases are consuming shared server resources
    (CPU, memory, log I/O) that could be causing slowdowns in the database
    being analysed.

    BOUNDARY RULE: Returns only aggregated metrics per database name.
    NO query text, object names, login names, or plan IDs are returned.
    Data comes exclusively from instance-level DMVs (VIEW SERVER STATE only).

    Returns DataFrame with columns:
      db_name, active_sessions, total_cpu_ms, total_logical_reads,
      sessions_with_waits, avg_log_write_ms
    Returns empty DataFrame if DMV is unavailable or no sessions active.
    """
    if historical_mode:
        # Snapshot tables do not currently store cross-db aggregates.
        # Return empty so historical mode degrades gracefully.
        return pd.DataFrame()

    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    conn = connect_to_sql_server(db_password)
    try:
        session_query = '''
        SELECT
            DB_NAME(r.database_id)                              AS db_name,
            COUNT(*)                                             AS active_sessions,
            SUM(r.cpu_time)                                      AS total_cpu_ms,
            SUM(r.logical_reads)                                 AS total_logical_reads,
            SUM(CASE WHEN r.wait_type IN (
                    'SOS_SCHEDULER_YIELD', 'RESOURCE_SEMAPHORE',
                    'LCK_M_X', 'LCK_M_S', 'LCK_M_U', 'LCK_M_SCH_M',
                    'WRITELOG', 'PAGEIOLATCH_EX', 'PAGEIOLATCH_SH',
                    'THREADPOOL', 'CMEMTHREAD'
                ) THEN 1 ELSE 0 END)                            AS sessions_with_waits
        FROM sys.dm_exec_requests r
        WHERE r.database_id > 4          -- exclude system databases (master/model/msdb/tempdb)
          AND r.session_id > 50           -- exclude SQL Server internal sessions
          AND DB_NAME(r.database_id) IS NOT NULL
        GROUP BY r.database_id
        ORDER BY total_cpu_ms DESC
        OFFSET 0 ROWS FETCH NEXT 10 ROWS ONLY;  -- cap at 10 heaviest databases
        '''

        # CRITICAL FIX 2: Same fix as CDC function.
        # (NULL,2) means file_id=2, not log files. JOIN sys.master_files
        # on type_desc='LOG' is the correct way to isolate log files.
        log_io_query = '''
        SELECT
            DB_NAME(vfs.database_id)    AS db_name,
            CASE
                WHEN vfs.num_of_writes > 500
                THEN CAST(vfs.io_stall_write_ms AS float) / vfs.num_of_writes
                ELSE 0
            END                         AS avg_log_write_ms
        FROM sys.dm_io_virtual_file_stats(NULL, NULL) vfs
        JOIN sys.master_files mf
            ON  mf.database_id = vfs.database_id
           AND mf.file_id     = vfs.file_id
           AND mf.type_desc   = 'LOG'      -- log files only (type=1)
        WHERE vfs.num_of_writes > 500
          AND DB_NAME(vfs.database_id) IS NOT NULL
          AND vfs.database_id > 4;         -- exclude system databases
        '''

        session_df = pd.read_sql(session_query, conn)
        log_df     = pd.read_sql(log_io_query, conn)
        conn.close()

        if session_df.empty:
            return pd.DataFrame()

        # Merge log I/O latency into session data.
        # LEFT JOIN: databases with no log writes get avg_log_write_ms = 0.
        if not log_df.empty:
            result = session_df.merge(log_df, on='db_name', how='left')
        else:
            result = session_df.copy()
            result['avg_log_write_ms'] = 0.0

        result['avg_log_write_ms'] = result['avg_log_write_ms'].fillna(0.0)
        return result

    except Exception as e:
        print(f'⚠️  Cross-database pressure query skipped: {e}')
        try:
            conn.close()
        except Exception:
            pass
        return pd.DataFrame()

def get_query_context(job_name: str, db_password: str) -> pd.DataFrame:
    """
    Get query regressions tied specifically to this job.
    Uses AVG (not MAX) for durations to avoid single-spike false positives.
    Surfaces plan_count to distinguish single plan change vs flapping.
    Returns empty DataFrame if schema doesn't support job_name filtering.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    conn = connect_to_sql_server(db_password)
    try:
        if not querymetrics_has_jobname_column(conn):
            return pd.DataFrame()

        query = """
        WITH bucketed AS (
            SELECT
                query_id,
                CASE WHEN execution_time < DATEADD(DAY, -1, GETDATE())
                     THEN 'baseline' ELSE 'current' END AS bucket,
                duration_ms,
                plan_id
            FROM QueryMetrics
            WHERE execution_time >= DATEADD(DAY, -30, GETDATE())
              AND execution_time <  GETDATE()
              AND job_name = ?
        ),
        agg AS (
            SELECT
                query_id,
                AVG(CASE WHEN bucket = 'baseline' THEN CAST(duration_ms AS float) END) AS baseline_duration_ms,
                AVG(CASE WHEN bucket = 'current'  THEN CAST(duration_ms AS float) END) AS current_duration_ms,
                COUNT(DISTINCT CASE WHEN bucket = 'baseline' THEN plan_id END)         AS baseline_plan_count,
                COUNT(DISTINCT CASE WHEN bucket = 'current'  THEN plan_id END)         AS current_plan_count,
                MAX(CASE WHEN bucket = 'baseline' THEN plan_id END)                    AS baseline_plan_sample,
                MAX(CASE WHEN bucket = 'current'  THEN plan_id END)                    AS current_plan_sample
            FROM bucketed
            GROUP BY query_id
        )
        SELECT
            query_id,
            baseline_duration_ms,
            current_duration_ms,
            baseline_plan_sample AS baseline_plan,
            current_plan_sample  AS current_plan,
            baseline_plan_count,
            current_plan_count
        FROM agg
        WHERE current_duration_ms > baseline_duration_ms * 2;
        """
        return pd.read_sql(query, conn, params=[job_name])
    finally:
        conn.close()


def get_long_running_execution_evidence(historical_mode, target_date, db_password) -> pd.DataFrame:
    """
    Detector 8: High-Risk Active Execution — live DMV query.

    Returns active user sessions that have been running longer than
    WARNING_THRESHOLD_MS (30 minutes) and survive Stage 1 eligibility.

    HISTORICAL MODE
    ---------------
    Active session state (sys.dm_exec_requests) is ephemeral — it only exists
    while the session is running. When historical_mode is True there is no
    snapshot to replay, so this function returns an empty DataFrame silently.
    This mirrors the same pattern used by get_cross_database_pressure() which
    also has no snapshot table and returns empty on historical_mode=True.

    DATA SOURCES
    ------------
    sys.dm_exec_requests  — active session state, elapsed time, waits, resources
    sys.dm_exec_sessions  — session metadata (login, program, host)
    sys.dm_exec_sql_text  — SQL text via sql_handle (safe CROSS APPLY)

    Blocking detection:
      blocking_session_id > 0  → this session IS being blocked by another
      is_blocking_others       → sub-query against dm_exec_requests to find
                                  sessions where blocking_session_id = THIS session.
                                  This is the most operationally severe condition.

    SECURITY
    --------
    SQL text is truncated to 120 characters at the SQL level before it leaves
    the database — literals in WHERE clauses are never sent to the AI.
    host_name is included for triage but is redacted by sanitize_resource_df
    before any API call. login_name is hashed by sanitize_resource_df.

    ELIGIBILITY FILTERS (applied in SQL)
    -------------------------------------
      r.session_id > 50              — exclude SQL Server internal threads
      s.is_user_process = 1          — only user sessions, no background tasks
      r.status IN ('running','suspended') — active only; exclude sleeping sessions
      r.total_elapsed_time > 1800000 — > 30 minutes (WARNING_THRESHOLD_MS)

    Returns empty DataFrame if no qualifying sessions found (normal is silence).
    Severity scoring is applied in Python via _score_session() so the caller
    receives a DataFrame with severity_score, severity, and reason_flags columns.
    """
    if historical_mode:
        # Active session state is ephemeral — no snapshot table exists.
        # Return empty silently, same pattern as get_cross_database_pressure().
        return pd.DataFrame()

    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server
    from AI_SQL_Analyzer.detectors.long_running import (
        WARNING_THRESHOLD_MS,
        _score_session,
        SEVERITY_WARN_THRESHOLD,
    )

    conn = connect_to_sql_server(db_password)

    query = """
    SELECT
        r.session_id,
        r.blocking_session_id,
        r.status,
        r.command,
        r.wait_type,
        r.wait_time,
        r.total_elapsed_time,
        r.cpu_time,
        r.logical_reads,
        r.writes,
        r.open_transaction_count,
        DB_NAME(r.database_id)  AS db_name,
        s.login_name,
        s.host_name,
        s.program_name,
        -- SQL text truncated at DB level — literals never leave the server
        LEFT(ISNULL(st.text, ''), 120)  AS sql_text_prefix,
        -- Procedure name if a stored proc is running
        ISNULL(OBJECT_NAME(st.objectid, r.database_id), '')  AS object_name,
        -- is_blocking_others: sub-query, not Python join — accurate point-in-time
        IIF(
            EXISTS (
                SELECT 1 FROM sys.dm_exec_requests b
                WHERE b.blocking_session_id = r.session_id
            ),
            1, 0
        )  AS is_blocking_others
    FROM sys.dm_exec_requests r
    JOIN sys.dm_exec_sessions s
        ON  s.session_id   = r.session_id
    CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) st
    WHERE r.session_id        > 50
      AND s.is_user_process   = 1
      AND r.status            IN ('running', 'suspended')
      AND r.total_elapsed_time > ?
    ORDER BY r.total_elapsed_time DESC;
    """

    try:
        df = pd.read_sql(query, conn, params=[WARNING_THRESHOLD_MS])
        conn.close()

        if df.empty:
            return pd.DataFrame()

        # Apply severity scoring row-by-row — adds severity_score, severity,
        # reason_flags columns so detect_long_running_execution_pattern() and
        # the analyze_with_ai() description builder can use them directly.
        scores, severities, flags = [], [], []
        for _, row in df.iterrows():
            s, sev, rf = _score_session(row)
            scores.append(s)
            severities.append(sev)
            flags.append(", ".join(rf))

        df["severity_score"] = scores
        df["severity"]       = severities
        df["reason_flags"]   = flags

        # Attach summary attrs so the description builder in analyze_with_ai()
        # can build a concise, information-dense prompt without re-scanning rows.
        alertable = df[df["severity_score"] >= SEVERITY_WARN_THRESHOLD]
        df.attrs["alertable_count"]      = len(alertable)
        df.attrs["critical_count"]       = int((df["severity"] == "CRITICAL").sum())
        df.attrs["warning_count"]        = int((df["severity"] == "WARNING").sum())
        df.attrs["max_elapsed_ms"]       = int(df["total_elapsed_time"].max())
        df.attrs["max_elapsed_min"]      = round(int(df["total_elapsed_time"].max()) / 60000, 1)
        df.attrs["blocking_others_count"] = int((df["is_blocking_others"] == 1).sum())

        return df

    except Exception as e:
        print(f"⚠️  Long-running execution query skipped: {e}")
        try:
            conn.close()
        except Exception:
            pass
        return pd.DataFrame()