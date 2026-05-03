"""
AI_SQL_Analyzer/ai/prompts.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
AI prompt builder — dual-engine (SQL Server + PostgreSQL).

PHASE 2 CHANGE
──────────────
build_ai_context() now accepts engine='sqlserver'|'postgresql'.

The function branches on engine at three points:
  1. Persona + diagnostic rules + reasoning order (engine-specific vocabulary)
  2. Resource pressure evidence section (SQL Server DMV names vs PG system views)
  3. Output requirements (both engines produce identical JSON schema)

The evidence sections (blocking sessions, server context, runbooks, temporal
coherence, query-level regression) are engine-neutral — they operate on
column names that postgresql_live.py and sqlserver_live.py both produce
with identical naming, so no branching is needed there.

DESIGN PRINCIPLE
────────────────
The AI receives the correct expert persona BEFORE seeing any evidence.
If the persona is wrong the AI interprets correct evidence through the
wrong lens and produces wrong recommendations. This is the highest-leverage
point in the entire pipeline — one wrong line here corrupts every incident
regardless of how good the detection evidence is.

SQL Server persona: RESOURCE_SEMAPHORE, SOS_SCHEDULER_YIELD, sp_cdc_scan,
  dbo.*, sys.dm_exec_*, DBCC, trace flags, Query Store, tempdb data files.

PostgreSQL persona: pg_stat_activity, bgwriter, autovacuum, WAL replication,
  pg_stat_statements, pg_locks, work_mem, VACUUM ANALYZE, pg_stat_bgwriter,
  EXPLAIN (ANALYZE BUFFERS), CREATE INDEX CONCURRENTLY.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import os
import pandas as pd

from AI_SQL_Analyzer.ai.sanitization import sanitize_server_context


# ── Engine-specific persona and diagnostic rules ──────────────────────────────

def _sqlserver_persona() -> str:
    return (
        "You are a senior SQL Server performance engineer and production DBA.\n"
        "Diagnose real database incidents using evidence only — never invent causes.\n"
        "Think like an on-call DBA responsible for uptime and query performance.\n\n"
    )


def _postgresql_persona() -> str:
    return (
        "You are a senior PostgreSQL DBA and performance engineer.\n"
        "Diagnose real PostgreSQL database incidents using evidence only — "
        "never invent causes.\n"
        "Think like an on-call PostgreSQL DBA responsible for uptime and query "
        "performance.\n"
        "All recommended actions must be concrete, executable PostgreSQL steps.\n"
        "Do NOT suggest SQL Server-specific tools (sp_cdc_scan, DBCC, sys.dm_exec_*, "
        "dbo.*, trace flags, tempdb files, Query Store, RESOURCE_SEMAPHORE, "
        "SOS_SCHEDULER_YIELD) — those do not exist in PostgreSQL.\n\n"
    )


def _sqlserver_diagnostic_rules() -> str:
    return (
        "DIAGNOSTIC RULES:\n"
        "- Prioritize objective signals: duration change, plan change, blocking, wait types.\n"
        "- If blocking/lock waits exist, treat contention as the primary hypothesis first.\n"
        "- If plan_id changed with duration increase → plan regression or stale stats.\n"
        "- If multiple plan variants (current_plan_count > 1) → parameter sniffing.\n"
        "- If duration increased with no plan change → resource contention or data growth.\n"
        "- If multiple jobs are slow simultaneously → consider shared server-level cause.\n"
        "- If same job recurs in memory → this is a pattern, not a one-off. Say so.\n"
        "- If wait_type = RESOURCE_SEMAPHORE → query is waiting for memory grant "
        "(not CPU, not lock).\n"
        "  Low cpu_time + high elapsed_time = memory starvation signature.\n"
        "- If wait_type = SOS_SCHEDULER_YIELD + avg SQL CPU > 80% → CPU saturation.\n"
        "  All queries slow simultaneously — server-level, not query-level cause.\n"
        "- If deadlock present → circular lock dependency. One session was killed "
        "(error 1205).\n"
        "  Fix the table access ORDER in both transactions, not just the victim.\n"
        "- If issue_type = cdc_log_pressure → CDC scan is holding the transaction log open.\n"
        "  WRITELOG waits on all sessions are a symptom, not the root cause.\n"
        "  Check sp_cdc_scan @maxtrans/@maxscans tuning and log disk I/O throughput.\n"
        "  A scan_status of STUCK_ACTIVE with command_count=0 is the primary signal.\n"
        "- If issue_type = tempdb_pressure → tempdb is the shared resource under strain.\n"
        "  Signal A (spill): sort/hash exceeded memory grant. Fix: UPDATE STATISTICS;\n"
        "    CREATE INDEX; or OPTION(OPTIMIZE FOR UNKNOWN) to avoid bad estimates.\n"
        "  Signal A (version store >= 10,000MB): long snapshot transaction blocking cleanup.\n"
        "    Find and kill it: SELECT session_id, elapsed_time_seconds\n"
        "    FROM sys.dm_tran_active_snapshot_database_transactions\n"
        "    ORDER BY elapsed_time_seconds DESC;\n"
        "  Signal B (PAGELATCH on '2:*'): allocation page contention.\n"
        "    Fix: add tempdb data files — one per CPU core up to 8, all equal size.\n"
        "    IMPORTANT: PAGELATCH (no IO) ≠ PAGEIOLATCH. Different fix entirely.\n"
        "  Signal C (file capacity >= 85%): tempdb data file near maximum configured size.\n"
        "    URGENT: check autogrowth settings and available disk space immediately.\n"
        "    ALTER DATABASE tempdb MODIFY FILE (NAME='tempdev', SIZE=<new_size>MB);\n"
        "    Error 1101/1105 will fire if the next allocation cannot be satisfied.\n"
        "  Signal D (net accumulation): session holding tempdb space without active spill.\n"
        "    Likely cause: open cursor, undropped temp table, or abandoned ETL process.\n"
        "    Identify via session_id in evidence and check: DBCC INPUTBUFFER(session_id).\n"
        "    Terminate if confirmed idle: KILL session_id (with DBA approval).\n"
        "- Do NOT suggest actions not supported by observed signals.\n"
        "- Recommended actions must be concrete, executable SQL Server DBA steps.\n"
        "- If issue_type = query_intelligence (Signal A — missing index):\n"
        "  * Check cardinality_warning field in the evidence FIRST.\n"
        "    If it starts with 'YES — low cardinality': DO NOT recommend adding\n"
        "    the index as-is. Low-cardinality columns (status, gender, boolean\n"
        "    flags, type codes) have few distinct values. SQL Server's optimizer\n"
        "    will often choose a table scan over such an index because it is not\n"
        "    selective enough. Instead recommend one of:\n"
        "    a. Composite index with a high-selectivity column as the leading key.\n"
        "    b. Rewrite the query to filter on a high-cardinality column first.\n"
        "    c. Filtered/partial index covering only the specific value needed:\n"
        "       CREATE INDEX idx_<t>_active ON <t> (<col>) WHERE status='ACTIVE';\n"
        "  * Check table_row_count. The detector already suppresses tables < 1,000\n"
        "    rows. If a table appears, it has >= 1,000 rows.\n"
        "  * Scope boundary: DO NOT recommend fillfactor, compression (ROW/PAGE),\n"
        "    or columnstore indexes unless the evidence explicitly shows the\n"
        "    relevant write/read patterns. This tool is a performance detector,\n"
        "    not a full index design advisor. Stick to: add the missing index\n"
        "    (if high selectivity confirmed) or rewrite the query.\n"
        "- If issue_type = query_intelligence (Signal E — stale statistics):\n"
        "  * Signal E fires when modification_counter >= 10% of table rows AND\n"
        "    statistics were not updated in the last 24 hours.\n"
        "  * Stale statistics cause wrong cardinality estimates → SQL Server\n"
        "    chooses wrong join order, wrong memory grants, wrong index vs scan.\n"
        "  * This is CHEAPER to fix than adding an index and should be checked first.\n"
        "  * Fix: UPDATE STATISTICS <table> WITH FULLSCAN;  (preferred on skewed data)\n"
        "         Or: EXEC sp_updatestats;  (updates all stale stats in one call)\n"
        "  * Check no_recompute column — if True, auto-update is disabled on this stat.\n"
        "    Fix: ALTER INDEX ALL ON <table> REBUILD; or drop and recreate the statistic.\n"
        "  * Do NOT recommend adding indexes to fix a stale statistics issue.\n"
        "    The plan regression is from wrong estimates, not from missing indexes.\n"
        "- If issue_type = query_intelligence (Signal F — implicit conversion):\n"
        "  * Signal F fires when sys.query_store_plan XML contains a PlanAffectingConvert\n"
        "    warning (ConvertIssue attribute present) with >= 10 executions in 7 days.\n"
        "  * An implicit conversion means SQL Server cannot use an index seek because\n"
        "    the column data type and the parameter/literal data type do not match.\n"
        "    The optimizer converts every row to compare — this forces a full table scan\n"
        "    regardless of how many indexes exist on that column.\n"
        "  * DO NOT recommend adding an index to fix an implicit conversion.\n"
        "    Adding an index will NOT help — the scan is forced by the type mismatch.\n"
        "  * Fix requires data type alignment:\n"
        "    a. Change the column data type to match the parameter.\n"
        "    b. Change the parameter data type in application code to match the column.\n"
        "    c. Add an explicit CAST in the WHERE clause only as a temporary measure\n"
        "       (this still causes a scan but documents the mismatch explicitly).\n"
        "  * Common mismatches: VARCHAR column vs NVARCHAR parameter (Unicode),\n"
        "    INT column vs VARCHAR parameter, DATE column vs DATETIME parameter.\n"
        "- If SERVER CONTEXT section is present: check if another database has\n"
        "  significantly higher cpu_ms or logical_reads than the job's database.\n"
        "  If yes, the root cause is EXTERNAL to this database — say so explicitly\n"
        "  and direct the recommended action to that database, not this one.\n"
        "- If avg_log_write_ms > 10 in any database in SERVER CONTEXT: shared log\n"
        "  disk is saturated. WRITELOG waits in this database are a symptom,\n"
        "  not a cause. The fix is the high-write-volume database, not this job.\n\n"
        "REASONING ORDER:\n"
        "1. What changed vs baseline? (duration, plan, data volume)\n"
        "2. Is blocking or lock contention the cause?\n"
        "3. Is memory grant starvation (RESOURCE_SEMAPHORE) the cause?\n"
        "4. Is CPU saturation (SOS_SCHEDULER_YIELD, high avg CPU) the cause?\n"
        "5. Is CDC log scan lag holding the log open (WRITELOG pressure)?\n"
        "6. Is an OTHER DATABASE causing shared server resource pressure?\n"
        "7. Is this a plan regression or parameter sniffing?\n"
        "8. Is this data growth / missing index?\n"
        "9. Is this a recurring pattern (check memory)?\n"
        "10. What is the fastest safe first action?\n\n"
    )


def _postgresql_diagnostic_rules(issue_type: str) -> str:
    """
    PostgreSQL-specific diagnostic rules. issue_type is used to add targeted
    signal guidance for the specific detector that fired.
    """
    base = (
        "DIAGNOSTIC RULES (PostgreSQL):\n"
        "- All evidence comes from PostgreSQL system views: pg_stat_activity, "
        "pg_stat_bgwriter, pg_stat_replication, pg_replication_slots, "
        "pg_statio_user_tables, pg_stat_statements, pg_locks.\n"
        "- If wait_event_type='Lock' in pg_stat_activity → lock contention. "
        "Find the blocker via pg_blocking_pids(). Check pg_locks for contested relation.\n"
        "- If wait_event_type='BufferPin' or 'IO' → I/O or shared_buffers pressure. "
        "Check pg_stat_bgwriter.maxwritten_clean and buffers_backend_fsync.\n"
        "- If maxwritten_clean > 0 → bgwriter cannot flush dirty buffers fast enough. "
        "Increase bgwriter_lru_maxpages or shared_buffers.\n"
        "- If buffers_backend_fsync > 0 → SEVERE: backends flushing their own pages. "
        "Increase shared_buffers or checkpoint_completion_target immediately.\n"
        "- If autovacuum workers count is high → table bloat or dead tuple accumulation. "
        "Run VACUUM ANALYZE on the affected tables. Check autovacuum cost delay settings.\n"
        "- If active_sessions count is high with no wait events → CPU saturation. "
        "Find top queries via pg_stat_statements ordered by total_exec_time.\n"
        "- If WAL replication lag > 300s or inactive replication slot → "
        "replica is falling behind or slot is retaining WAL on disk (disk fill risk). "
        "Check pg_stat_replication.replay_lag and pg_replication_slots.retained_wal_bytes.\n"
        "- If state = 'idle in transaction' in pg_stat_activity → session holding locks "
        "with zero CPU. This is more dangerous than an active long-running session. "
        "Find the open transaction and COMMIT or ROLLBACK it.\n"
        "- If temp_bytes > 0 in pg_stat_activity → work_mem too small. "
        "Query is spilling sort/hash to disk. Increase work_mem for that session "
        "or add an index to eliminate the sort.\n"
        "- If seq_scan >> index_scan on a large table → missing index. "
        "EXPLAIN (ANALYZE BUFFERS) the query. Create index CONCURRENTLY if confirmed.\n"
        "- Do NOT suggest actions not supported by observed signals.\n"
        "- Recommended actions must be executable PostgreSQL DBA steps (SQL or "
        "postgresql.conf changes with RELOAD or restart requirements stated).\n"
        "- If SERVER CONTEXT shows another database consuming much more "
        "active_sessions or sessions_with_waits → root cause may be external. "
        "Investigate that database first.\n\n"
    )

    # Add issue-type specific rules
    specific = ""
    if issue_type == "cdc_log_pressure":  # WAL replication for PG
        specific = (
            "WAL REPLICATION SPECIFIC RULES:\n"
            "- replay_lag_bytes > 1 GB → replica seriously behind. Check network and "
            "replica server load.\n"
            "- replay_lag_seconds > 300 → 5+ minute lag. If sync replica: primary commits "
            "are blocked. Urgent.\n"
            "- inactive replication slot → slot retaining WAL files on disk. If the "
            "connected replica is gone, DROP REPLICATION SLOT to prevent disk fill.\n"
            "- has_sync_replica = True AND lag > 30s → primary is waiting for replica "
            "ACK on every commit. Synchronous replication is the bottleneck.\n"
            "- Check: SELECT * FROM pg_replication_slots WHERE active = false;\n"
            "- Check: SELECT * FROM pg_stat_replication;\n\n"
        )
    elif issue_type == "memory_pressure":
        specific = (
            "POSTGRESQL MEMORY PRESSURE SPECIFIC RULES:\n"
            "- maxwritten_clean is the PRIMARY signal. A non-zero value means "
            "shared_buffers is undersized relative to the write rate.\n"
            "- buffers_backend_fsync > 0 is CRITICAL — do not normalize this.\n"
            "- RESOURCE_SEMAPHORE does not exist in PostgreSQL — do not mention it.\n"
            "- shared_buffers should be 25-40% of total RAM. "
            "effective_cache_size should be 50-75% of RAM.\n"
            "- work_mem affects per-sort/hash operation. Too large * many sessions = "
            "OOM. Too small = temp file spills.\n\n"
        )
    elif issue_type == "cpu_pressure":
        specific = (
            "POSTGRESQL CPU PRESSURE SPECIFIC RULES:\n"
            "- SOS_SCHEDULER_YIELD and CPU ring buffer do not exist in PostgreSQL.\n"
            "- CPU pressure is inferred from active_sessions count (no wait event = on CPU) "
            "and autovacuum_worker_count.\n"
            "- High autovacuum worker count with table bloat → "
            "tune autovacuum_vacuum_cost_delay (lower = faster vacuum, more CPU).\n"
            "- If autovacuum_vacuum_scale_factor is too low on high-churn tables → "
            "autovacuum triggers too often. Raise threshold for those tables.\n"
            "- Find top CPU consumers: SELECT query, calls, total_exec_time, "
            "mean_exec_time FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 10;\n\n"
        )
    elif issue_type == "deadlock":
        specific = (
            "POSTGRESQL LOCK CHAIN SPECIFIC RULES:\n"
            "- PostgreSQL uses lock-chain detection (mutual blocking), not SQL Server "
            "deadlock history capture.\n"
            "- Error 1205 does not exist in PostgreSQL. PostgreSQL raises "
            "ERROR: deadlock detected (SQLSTATE 40P01) when it resolves a deadlock.\n"
            "- The contested_object field shows the relation (table/index) being contended.\n"
            "- Fix: ensure transactions acquire locks in a consistent order across all "
            "code paths. Use SELECT ... FOR UPDATE NOWAIT or FOR UPDATE SKIP LOCKED "
            "to avoid deadlocks in concurrent workloads.\n"
            "- Check: SELECT locktype, relation::regclass, mode, granted, pid FROM "
            "pg_locks WHERE NOT granted;\n\n"
        )
    elif issue_type == "long_running_execution":
        specific = (
            "POSTGRESQL LONG-RUNNING EXECUTION SPECIFIC RULES:\n"
            "- state = 'idle in transaction' is MORE dangerous than 'active' — "
            "it holds all acquired locks with zero CPU. Find and terminate it first.\n"
            "- Use pg_terminate_backend(pid) to safely terminate a session "
            "(sends SIGTERM, session gets error, transaction rolls back).\n"
            "- Use pg_cancel_backend(pid) for a softer cancel (waits for safe point).\n"
            "- Check lock holders: SELECT pid, query, state, wait_event_type, "
            "now() - xact_start AS txn_age FROM pg_stat_activity "
            "WHERE state != 'idle' ORDER BY txn_age DESC;\n\n"
        )

    return (
        "REASONING ORDER (PostgreSQL):\n"
        "1. Is this a blocking / lock wait problem? (check pg_blocking_pids output)\n"
        "2. Is this a WAL replication issue? (lag, inactive slots)\n"
        "3. Is this bgwriter/shared_buffers memory pressure?\n"
        "4. Is this autovacuum or table bloat driving CPU?\n"
        "5. Is this a missing index (high seq_scan ratio)?\n"
        "6. Is this work_mem too small causing temp file spills?\n"
        "7. Is this an idle-in-transaction session holding locks?\n"
        "8. Is another database causing shared server pressure?\n"
        "9. Is this a recurring pattern?\n"
        "10. What is the fastest safe first action?\n\n"
        + base
        + specific
    )


# ── Resource evidence sections — engine-branched ─────────────────────────────

def _build_resource_section_sqlserver(
    issue_type: str,
    resource_df: pd.DataFrame,
) -> str:
    """Build the resource pressure evidence section for SQL Server incidents."""
    if resource_df is None or len(resource_df) == 0:
        return ""

    ctx = ""
    if issue_type == "deadlock":
        ctx += f"\nDEADLOCK EVENTS ({len(resource_df)} in last 2 hours):\n"
        for _, r in resource_df.head(5).iterrows():
            ctx += (
                f"  time={str(r.get('deadlock_time',''))[:19]}  "
                f"victim_pid={r.get('victim_process_id')}  "
                f"spid1={r.get('spid_1')} vs spid2={r.get('spid_2')}  "
                f"object={r.get('contested_object')}\n"
                f"    query1: {str(r.get('query_1',''))[:200]}\n"
                f"    query2: {str(r.get('query_2',''))[:200]}\n"
            )

    elif issue_type == "memory_pressure":
        mem_pct = resource_df.attrs.get("server_memory_pct", 0)
        avail   = resource_df.attrs.get("available_physical_kb", 0)
        ctx += (
            f"\nMEMORY PRESSURE — server at {mem_pct}%, "
            f"available={avail//1024}MB\n"
            f"Sessions waiting for memory grants ({len(resource_df)}):\n"
        )
        for _, r in resource_df.head(5).iterrows():
            ctx += (
                f"  session={r.get('session_id')}  "
                f"wait={r.get('wait_type')}  wait_ms={r.get('wait_time')}  "
                f"cpu_ms={r.get('cpu_time')}  elapsed_ms={r.get('total_elapsed_time')}  "
                f"requested_kb={r.get('requested_memory_kb')}  "
                f"granted_kb={r.get('granted_memory_kb')}\n"
            )
        ctx += (
            "  NOTE: cpu_time << elapsed_time = waiting not working. "
            "Fix is memory/statistics, not query tuning.\n"
        )

    elif issue_type == "cpu_pressure":
        avg = resource_df.attrs.get("avg_sql_cpu_pct", 0)
        mx  = resource_df.attrs.get("max_sql_cpu_pct", 0)
        ctx += (
            f"\nCPU PRESSURE — SQL Server avg={avg:.0f}% max={mx:.0f}% "
            f"(across {resource_df.attrs.get('cpu_samples', 0)} samples)\n"
            f"High-CPU sessions ({len(resource_df)}):\n"
        )
        for _, r in resource_df.head(5).iterrows():
            ctx += (
                f"  session={r.get('session_id')}  "
                f"wait={r.get('wait_type')}  "
                f"cpu_ms={r.get('cpu_time')}  "
                f"elapsed_ms={r.get('total_elapsed_time')}  "
                f"logical_reads={r.get('logical_reads')}\n"
            )
        ctx += (
            "  NOTE: cpu_time ~= elapsed_time = genuinely working hard. "
            "Find the top consumer — missing index or table scan is typical cause.\n"
        )

    elif issue_type == "cdc_log_pressure":
        max_ms   = resource_df.attrs.get("max_avg_write_ms", 0.0)
        top_db   = resource_df.attrs.get("top_stall_db", "unknown")
        top_stall = resource_df.attrs.get("top_stall_ms", 0.0)
        log_detail = resource_df.attrs.get("log_io_detail", [])
        stuck_sessions = pd.DataFrame()
        if "scan_status" in resource_df.columns:
            stuck_sessions = resource_df[
                resource_df["scan_status"].isin(
                    ["STUCK_ACTIVE", "STUCK_COMPLETED", "IDLE_HOLDING"]
                )
            ]
        ctx += (
            f"\nCDC LOG PRESSURE — log write latency {max_ms:.1f}ms avg "
            f"(threshold: 5ms), top stall db='{top_db}' "
            f"cumulative_stall={top_stall/1000:.0f}s\n"
            f"CDC scan sessions ({len(resource_df)} total, "
            f"{len(stuck_sessions)} stuck/idle):\n"
        )
        for _, r in resource_df.head(5).iterrows():
            ctx += (
                f"  start={str(r.get('start_time',''))[:19]}  "
                f"end={str(r.get('end_time',''))[:19]}  "
                f"duration={r.get('duration_seconds')}s  "
                f"commands={r.get('command_count')}  "
                f"transactions={r.get('tran_count')}  "
                f"status={r.get('scan_status')}\n"
            )
        if log_detail:
            ctx += "Top log file I/O stalls:\n"
            for row in log_detail:
                ctx += (
                    f"  db={row.get('db_name')}  "
                    f"avg_write_ms={row.get('avg_write_ms', 0):.1f}  "
                    f"total_writes={row.get('num_of_writes')}  "
                    f"cumulative_stall_ms={row.get('io_stall_write_ms')}\n"
                )
        ctx += (
            "  NOTE: A CDC scan open for minutes with 0 commands holds the log "
            "open — prevents truncation, cascades WRITELOG waits to ALL sessions "
            "writing to this instance. Fix path: check CDC latency, "
            "sp_cdc_scan @maxtrans/@maxscans tuning, or log disk throughput.\n"
        )

    elif issue_type == "tempdb_pressure":
        vs_mb          = resource_df.attrs.get("version_store_mb", 0)
        session_count  = resource_df.attrs.get("session_count", 0)
        pagelatch_count= resource_df.attrs.get("pagelatch_count", 0)
        file_pct_max   = resource_df.attrs.get("file_pct_max", 0.0)
        file_count     = resource_df.attrs.get("file_space_count", 0)
        net_count      = resource_df.attrs.get("net_growth_count", 0)

        ctx += "\nTEMPDB PRESSURE — evidence summary:\n"

        # Signal A — spill sessions
        spill_rows = resource_df[resource_df.get("total_tempdb_mb", pd.Series(dtype=float)).notna()] \
            if "total_tempdb_mb" in resource_df.columns else pd.DataFrame()
        if session_count > 0:
            ctx += f"  Signal A — Sort/hash spill: {session_count} session(s) using >=500MB\n"
            for _, r in resource_df[resource_df.get("total_tempdb_mb", pd.Series(dtype=float)).fillna(0) > 0].head(3).iterrows() \
                    if "total_tempdb_mb" in resource_df.columns else []:
                ctx += (
                    f"    session={r.get('session_id')}  "
                    f"total_tempdb_mb={r.get('total_tempdb_mb')}  "
                    f"internal_obj_mb={r.get('internal_obj_mb')}  "
                    f"user_obj_mb={r.get('user_obj_mb')}  "
                    f"wait={r.get('wait_type')}  elapsed_ms={r.get('elapsed_ms')}  "
                    f"db={r.get('database_name')}\n"
                )

        if vs_mb >= 10_000:
            ctx += (
                f"  Signal A — Version store: {vs_mb:,}MB "
                f"(threshold 10,000MB) — snapshot isolation cleanup blocked.\n"
                f"    Find long-running snapshot transaction:\n"
                f"    SELECT session_id, elapsed_time_seconds, transaction_begin_time\n"
                f"    FROM sys.dm_tran_active_snapshot_database_transactions\n"
                f"    ORDER BY elapsed_time_seconds DESC;\n"
            )

        # Signal B — PAGELATCH
        if pagelatch_count >= 3:
            ctx += f"  Signal B — Allocation contention: {pagelatch_count} session(s) on PAGELATCH_EX/UP (wait_resource '2:*')\n"
            for _, r in resource_df[resource_df.get("wait_resource", pd.Series(dtype=str)).str.startswith("2:", na=False)].head(3).iterrows() \
                    if "wait_resource" in resource_df.columns else []:
                ctx += (
                    f"    session={r.get('session_id')}  "
                    f"wait={r.get('wait_type')}  wait_ms={r.get('wait_time')}  "
                    f"resource={r.get('wait_resource')}\n"
                )

        # Signal C — file capacity
        if file_count > 0:
            ctx += (
                f"  Signal C — File capacity: {file_count} data file(s) >={file_pct_max:.1f}% used\n"
            )
            for _, r in resource_df[resource_df.get("pct_used", pd.Series(dtype=float)).fillna(0) > 0].head(4).iterrows() \
                    if "pct_used" in resource_df.columns else []:
                ctx += (
                    f"    file='{r.get('file_name')}'  "
                    f"size_mb={r.get('size_mb')}  used_mb={r.get('used_mb')}  "
                    f"free_mb={r.get('free_mb')}  pct_used={r.get('pct_used')}%\n"
                )
            ctx += (
                "    RISK: if autogrowth is disabled or disk is full, next allocation\n"
                "    fails with error 1101 or 1105 — ALL writes to tempdb will fail.\n"
                "    Check: EXEC tempdb..sp_spaceused; and disk free space immediately.\n"
            )

        # Signal D — net growth
        if net_count > 0:
            ctx += (
                f"  Signal D — Net accumulation: {net_count} session(s) holding >=100MB net\n"
            )
            for _, r in resource_df[resource_df.get("net_tempdb_mb", pd.Series(dtype=float)).fillna(0) >= 100].head(3).iterrows() \
                    if "net_tempdb_mb" in resource_df.columns else []:
                ctx += (
                    f"    session={r.get('session_id')}  "
                    f"net_tempdb_mb={r.get('net_tempdb_mb')}  "
                    f"user_obj_alloc_mb={r.get('user_obj_alloc_mb')}  "
                    f"internal_obj_alloc_mb={r.get('internal_obj_alloc_mb')}  "
                    f"status={r.get('session_status')}  "
                    f"elapsed_sec={r.get('elapsed_sec')}  "
                    f"db={r.get('database_name')}\n"
                )
            ctx += (
                "    NOTE: net accumulation without active spill = session holding\n"
                "    space it allocated but has not released. Common causes:\n"
                "    open cursor, global temp table (#table not dropped), ETL that\n"
                "    creates staging tables and abandons them mid-process.\n"
            )

    elif issue_type == "query_intelligence":
        # Signal E — stale statistics
        stale_rows = resource_df[
            resource_df.get("mod_pct", pd.Series(dtype=float)).fillna(0) > 0
        ] if "mod_pct" in resource_df.columns else pd.DataFrame()
        if len(stale_rows) > 0:
            ctx += f"\nQUERY INTELLIGENCE — Signal E: STALE STATISTICS ({len(stale_rows)} object(s)):\n"
            for _, r in stale_rows.head(5).iterrows():
                ctx += (
                    f"  table='{r.get('table_name')}'  "
                    f"stats='{r.get('stats_name')}'  "
                    f"rows={int(r.get('table_rows', 0)):,}  "
                    f"mod_pct={r.get('mod_pct', 0):.1f}%  "
                    f"hours_since_update={r.get('hours_since_update')}  "
                    f"no_recompute={r.get('no_recompute')}\n"
                )
            ctx += (
                "  FIX: UPDATE STATISTICS <table> WITH FULLSCAN;\n"
                "  Or for all tables: EXEC sp_updatestats;\n"
                "  IMPORTANT: Do NOT add an index to fix stale statistics.\n"
                "  The plan regression is from wrong cardinality, not missing coverage.\n"
            )

        # Signal F — implicit conversions
        conv_rows = resource_df[
            resource_df.get("convert_issue", pd.Series(dtype=str)).notna()
        ] if "convert_issue" in resource_df.columns else pd.DataFrame()
        if len(conv_rows) > 0:
            ctx += f"\nQUERY INTELLIGENCE — Signal F: IMPLICIT CONVERSION WARNINGS ({len(conv_rows)} query/queries):\n"
            for _, r in conv_rows.head(5).iterrows():
                ctx += (
                    f"  query_id={r.get('query_id')}  "
                    f"plan_id={r.get('plan_id')}  "
                    f"convert_issue='{r.get('convert_issue')}'  "
                    f"executions={r.get('execution_count')}  "
                    f"avg_logical_reads={r.get('avg_logical_reads')}\n"
                    f"  query: {str(r.get('query_text', ''))[:200]}\n"
                )
            ctx += (
                "  CRITICAL: Adding an index will NOT fix an implicit conversion.\n"
                "  The type mismatch forces a full table scan on every execution.\n"
                "  Fix requires aligning the column data type with the parameter:\n"
                "  - VARCHAR vs NVARCHAR: fix by adding N prefix to string literals\n"
                "    or changing column to NVARCHAR to match application.\n"
                "  - INT vs VARCHAR: fix column or parameter to use consistent type.\n"
                "  - DATE vs DATETIME: use explicit CAST in WHERE clause temporarily;\n"
                "    long-term fix is schema or application change.\n"
            )

    return ctx


def _build_resource_section_postgresql(
    issue_type: str,
    resource_df: pd.DataFrame,
) -> str:
    """
    Build the resource pressure evidence section for PostgreSQL incidents.
    Uses PostgreSQL system view column names and PostgreSQL signal vocabulary.
    """
    if resource_df is None or len(resource_df) == 0:
        return ""

    ctx = ""

    if issue_type == "deadlock":
        mutual = resource_df.attrs.get("mutual_waits", len(resource_df))
        max_wait = resource_df.attrs.get("max_wait_seconds", 0.0)
        ctx += (
            f"\nPOSTGRESQL LOCK CHAIN — {mutual} mutual lock wait(s) detected.\n"
            f"Max wait: {max_wait:.0f}s. Sessions blocking each other (potential deadlock):\n"
        )
        for _, r in resource_df.head(5).iterrows():
            ctx += (
                f"  time={str(r.get('deadlock_time',''))[:19]}  "
                f"blocked_pid={r.get('victim_process_id')}  "
                f"blocking_pid={r.get('spid_2')}  "
                f"contested_relation={r.get('contested_object')}  "
                f"db={r.get('db_name')}\n"
                f"  blocked_query: {str(r.get('query_1',''))[:150]}\n"
                f"  blocking_query: {str(r.get('query_2',''))[:150]}\n"
                f"  blocked_waiting={r.get('waiting_seconds', 0):.0f}s  "
                f"blocker_holding={r.get('holding_seconds', 0):.0f}s\n"
            )
        ctx += (
            "  NOTE: Fix by ensuring transactions acquire locks in consistent order "
            "across all code paths. Use SELECT ... FOR UPDATE to make locking explicit.\n"
        )

    elif issue_type == "memory_pressure":
        maxwritten = resource_df.attrs.get("maxwritten_clean", 0)
        fsync_ct   = resource_df.attrs.get("buffers_backend_fsync", 0)
        level      = resource_df.attrs.get("memory_pressure_level", "MODERATE")
        ctx += (
            f"\nPOSTGRESQL MEMORY PRESSURE — level={level}\n"
            f"bgwriter signals: maxwritten_clean={maxwritten}  "
            f"buffers_backend_fsync={fsync_ct}\n"
            f"Sessions in BufferPin/IO wait ({len(resource_df)}):\n"
        )
        for _, r in resource_df.head(5).iterrows():
            ctx += (
                f"  pid={r.get('session_id')}  "
                f"wait={r.get('wait_type')}  "
                f"wait_ms={r.get('wait_time')}  "
                f"db={r.get('db_name')}  "
                f"login={r.get('login_name')}\n"
            )
        if fsync_ct > 0:
            ctx += (
                "  ⚠️  CRITICAL: buffers_backend_fsync > 0. Backends doing their own "
                "fsync — severe I/O pressure. Increase shared_buffers or "
                "checkpoint_completion_target IMMEDIATELY.\n"
            )
        elif maxwritten > 0:
            ctx += (
                "  NOTE: maxwritten_clean > 0 means bgwriter cannot flush dirty "
                "buffers fast enough. Increase bgwriter_lru_maxpages or shared_buffers.\n"
            )

    elif issue_type == "cpu_pressure":
        active  = resource_df.attrs.get("active_sessions", len(resource_df))
        autovac = resource_df.attrs.get("autovacuum_workers", 0)
        ctx += (
            f"\nPOSTGRESQL CPU PRESSURE — {active} session(s) actively on CPU, "
            f"{autovac} autovacuum worker(s) running.\n"
            f"Active sessions (no wait event = consuming CPU):\n"
        )
        for _, r in resource_df.head(5).iterrows():
            ctx += (
                f"  pid={r.get('session_id')}  "
                f"backend={r.get('command')}  "
                f"db={r.get('db_name')}  "
                f"elapsed_ms={r.get('wait_time')}  "
                f"login={r.get('login_name')}\n"
            )
        if autovac > 2:
            ctx += (
                f"  NOTE: {autovac} autovacuum workers running simultaneously. "
                "Check for table bloat. Consider tuning autovacuum_vacuum_cost_delay "
                "and autovacuum_max_workers.\n"
            )

    elif issue_type == "cdc_log_pressure":
        # For PostgreSQL this is WAL replication lag
        lag_bytes   = resource_df.attrs.get("max_lag_bytes", 0)
        lag_secs    = resource_df.attrs.get("max_lag_seconds", 0.0)
        inactive    = resource_df.attrs.get("inactive_slots", 0)
        sync_rep    = resource_df.attrs.get("has_sync_replica", False)
        replica_ct  = resource_df.attrs.get("replica_count", 0)
        ctx += (
            f"\nWAL REPLICATION LAG — max_lag={lag_bytes/1_000_000:.1f}MB / "
            f"{lag_secs:.0f}s  replicas={replica_ct}  "
            f"inactive_slots={inactive}  has_sync_replica={sync_rep}\n"
        )
        if "replica_name" in resource_df.columns:
            for _, r in resource_df.dropna(subset=["replica_name"]).head(5).iterrows():
                ctx += (
                    f"  replica={r.get('replica_name')}  "
                    f"state={r.get('replication_state')}  "
                    f"sync={r.get('sync_state')}  "
                    f"lag_bytes={r.get('replay_lag_bytes')}  "
                    f"lag_s={r.get('replay_lag_seconds', 0):.0f}\n"
                )
        if "slot_name" in resource_df.columns:
            slots = resource_df.dropna(subset=["slot_name"])
            inactive_slots = slots[slots.get("slot_active", pd.Series(dtype=bool)) == False] if "slot_active" in slots.columns else pd.DataFrame()
            if len(inactive_slots) > 0:
                ctx += f"  Inactive replication slots retaining WAL:\n"
                for _, r in inactive_slots.head(3).iterrows():
                    ctx += (
                        f"    slot={r.get('slot_name')}  "
                        f"retained_wal={r.get('retained_wal_bytes', 0)/1_000_000:.1f}MB  "
                        f"health={r.get('slot_health')}\n"
                    )
        if inactive > 0:
            ctx += (
                "  ⚠️  DISK FILL RISK: Inactive slot(s) retaining WAL indefinitely. "
                "If the replica is gone: DROP REPLICATION SLOT '<name>';\n"
            )
        if sync_rep and lag_secs > 30:
            ctx += (
                "  ⚠️  COMMIT BLOCKING: Synchronous replica is lagging. "
                "Primary commits wait for replica ACK. "
                "Consider switching to asynchronous or investigating replica health.\n"
            )

    return ctx


# ── Main entry point ──────────────────────────────────────────────────────────

def build_ai_context(
    *,
    SANITIZE_SENSITIVE_FIELDS: bool,
    issue_type: str,
    job_name: str,
    current: float,
    baseline: float,
    pct_slower: float,
    query_data: pd.DataFrame,
    block_df: pd.DataFrame,
    job_memory_summary: str,
    run_context_summary: str,
    resource_df: pd.DataFrame,
    blocking_timing_note: str,
    correlation_context: str,
    pattern_context: str,
    server_context: pd.DataFrame,
    runbooks: list,
    issue_description: str = "",
    engine: str = "sqlserver",          # Phase 2: engine type
) -> str:
    """
    Build the complete AI diagnostic prompt.

    Parameters
    ──────────
    engine : 'sqlserver' | 'postgresql'
             Controls persona, diagnostic rules, resource evidence vocabulary,
             and recommended action framing. Defaults to 'sqlserver' for
             backward compatibility with all existing callers.

    All other parameters are unchanged from the original signature.
    """
    is_pg = (engine == "postgresql")

    # ── Persona and diagnostic rules ─────────────────────────────────────────
    context = _postgresql_persona() if is_pg else _sqlserver_persona()

    if SANITIZE_SENSITIVE_FIELDS:
        context += (
            "NOTE: Sensitive metadata (login names, host names) has been anonymized "
            "for security.\n"
            "user_XXXXXXXX = consistent hash of actual login. "
            "host_[REDACTED] = actual hostname masked.\n\n"
        )

    context += (
        _postgresql_diagnostic_rules(issue_type)
        if is_pg
        else _sqlserver_diagnostic_rules()
    )

    # ── Incident summary ──────────────────────────────────────────────────────
    context += (
        "INCIDENT SUMMARY:\n"
        f"{(issue_description.strip() or f'Issue type={issue_type}. Job={job_name}. Current={current:.0f}s Baseline={baseline:.0f}s ({pct_slower:.0f}% slower).')}\n\n"
        f"Job Name: {job_name}\n"
        f"Current Duration: {current:.0f}s\n"
        f"Baseline Duration: {baseline:.0f}s\n"
        f"Regression: {pct_slower:.0f}% slower\n"
    )

    # ── Temporal coherence analysis ───────────────────────────────────────────
    if blocking_timing_note or correlation_context or pattern_context:
        context += (
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "TEMPORAL COHERENCE ANALYSIS\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        )
        if blocking_timing_note:
            context += f"Blocking timing verdict:\n{blocking_timing_note}\n\n"
        if correlation_context:
            context += f"{correlation_context}\n\n"
        if pattern_context:
            context += f"Historical patterns:\n{pattern_context}\n\n"

    context += (
        "\nCRITICAL TEMPORAL RULE:\n"
        "- Only treat blocking/waits as causal if they occurred DURING the job window.\n"
        "- If timing note says 'post-event' or 'unrelated', the blocking is NOT the cause.\n"
        "- If multiple issues are marked concurrent, consider if one caused the others.\n"
        "- If historical pattern shows recurrence, this is NOT a one-time event — emphasize this.\n"
        "- If time-of-day pattern exists, check for scheduled workload conflicts.\n"
        "- CO-OCCURRENCE PATTERN (if present above): shows which issue types appeared alongside\n"
        "  past occurrences of this same incident type. A high co-occurrence rate (e.g. 3/4 times)\n"
        "  is strong historical evidence of a causal relationship — weight it heavily when forming\n"
        "  your root_cause and recommended_actions.\n\n"
    )

    # ── Query-level regression detail (SQL Server only — PG has pg_stat_statements) ──
    if not is_pg and query_data is not None and len(query_data) > 0:
        context += "\nQuery-level regression detail:\n"
        for _, row in query_data.iterrows():
            bp = row.get("baseline_plan_count", 1)
            cp = row.get("current_plan_count",  1)
            context += (
                f"  Query {row['query_id']}:\n"
                f"    Duration: {row['baseline_duration_ms']:.0f}ms → {row['current_duration_ms']:.0f}ms\n"
                f"    Plan ID:  {row['baseline_plan']} → {row['current_plan']}\n"
                f"    Plan stability: {bp} baseline variant(s), {cp} current variant(s)"
                + (" ← POSSIBLE PARAMETER SNIFFING\n" if cp > 1 else "\n")
            )

    # ── Blocking session list (engine-neutral column names) ───────────────────
    if block_df is not None and len(block_df) > 0:
        context += "\nReal-time blocking/lock-wait (session snapshot):\n"

        # Cross-database blocking detection
        if "db_name" in block_df.columns:
            session_db: dict[int, str] = {}
            for _, r in block_df.iterrows():
                sid = r.get("session_id")
                db = r.get("db_name", "unknown")
                if sid is None or str(sid).strip() == "":
                    continue
                try:
                    session_db[int(sid)] = str(db)
                except Exception:
                    continue

            cross_db_pairs: list[str] = []
            for _, r in block_df.iterrows():
                blocker_id = r.get("blocking_session_id")
                blocked_db = str(r.get("db_name", "unknown"))
                try:
                    blocker_int = int(blocker_id) if blocker_id is not None else 0
                except Exception:
                    continue
                if blocker_int > 0:
                    blocker_db = session_db.get(blocker_int, "unknown")
                    if blocker_db not in ("unknown", blocked_db):
                        pair = (
                            f"  CROSS-DB BLOCK: session {blocker_int} "
                            f"in [{blocker_db}] is blocking "
                            f"session {r.get('session_id')} in [{blocked_db}]"
                        )
                        if pair not in cross_db_pairs:
                            cross_db_pairs.append(pair)

            if cross_db_pairs:
                context += "⚠️  CROSS-DATABASE BLOCKING DETECTED:\n"
                for pair in cross_db_pairs:
                    context += pair + "\n"
                context += (
                    "  The root cause lock holder is in a DIFFERENT database "
                    "than the one being analysed.\n"
                    "  Investigate the blocking session's database, not this job's database.\n\n"
                )

        for _, r in block_df.head(8).iterrows():
            context += (
                f"  session={r.get('session_id')} db={r.get('db_name', '?')} "
                f"blocked_by={r.get('blocking_session_id')} "
                f"wait={r.get('wait_type')} wait_ms={r.get('wait_time')} "
                f"login={r.get('login_name')} "
                f"host={r.get('host_name')} "
                f"program={r.get('program_name')}\n"
            )
    else:
        context += "\nReal-time blocking/lock-wait: none active at snapshot time.\n"

    # ── Resource pressure section — engine-branched ───────────────────────────
    if is_pg:
        context += _build_resource_section_postgresql(issue_type, resource_df)
    else:
        context += _build_resource_section_sqlserver(issue_type, resource_df)

    # ── Cross-database server pressure context ────────────────────────────────
    if server_context is not None and not server_context.empty:
        safe_ctx = sanitize_server_context(server_context)
        if not safe_ctx.empty:
            analyzed_db = os.getenv("DB_NAME", "OpsInsights") if not is_pg else ""
            context += (
                "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "SERVER CONTEXT — Resource consumption by database on this instance\n"
                "(Aggregated metrics only — no query text or schema details.)\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            )
            for _, row in safe_ctx.iterrows():
                db     = str(row.get("db_name", "unknown"))
                marker = " ← THIS JOB's DATABASE" if (db == analyzed_db and analyzed_db) else ""
                context += (
                    f"  db={db}{marker}\n"
                    f"    sessions={row.get('active_sessions', 0)}  "
                    f"cpu_ms={row.get('total_cpu_ms', 0):,}  "
                    f"logical_reads={row.get('total_logical_reads', 0):,}  "
                    f"sessions_with_significant_waits={row.get('sessions_with_waits', 0)}  "
                    f"avg_log_write_ms={row.get('avg_log_write_ms', 0.0):.1f}\n"
                )
            if is_pg:
                context += (
                    "\nNOTE: If another database shows significantly higher active_sessions "
                    "or sessions_with_waits, the root cause may be external to the "
                    "database under analysis.\n"
                )
            else:
                context += (
                    "\nNOTE: If another database shows cpu_ms or logical_reads orders of "
                    "magnitude larger than this job's database, the root cause is likely "
                    "external. If avg_log_write_ms > 10 in any database, the shared log "
                    "disk is saturated — WRITELOG waits here are a downstream symptom.\n"
                )

    # ── Runbooks ──────────────────────────────────────────────────────────────
    if runbooks:
        context += "\nRELEVANT RUNBOOKS (from your knowledge base):\n"
        for rb in runbooks:
            context += f"\n--- {rb['title']} (similarity: {rb['similarity']:.2f}) ---\n"
            context += rb["content"].strip() + "\n"
    else:
        context += "\nRELEVANT RUNBOOKS: none retrieved above similarity threshold.\n"

    # ── Output requirements ───────────────────────────────────────────────────
    context += (
        "\nOUTPUT REQUIREMENTS:\n"
        "- root_cause: specific, evidence-based string (not generic)\n"
        "- confidence: float 0-1 reflecting actual certainty\n"
        "- evidence: JSON array of strings citing observed signals only\n"
        "- recommended_actions: JSON array of executable DBA steps\n"
        "- Return RAW JSON ONLY. No markdown, no backticks, no ```json fences.\n\n"
        "Respond ONLY in JSON with keys: root_cause, confidence, evidence, recommended_actions.\n"
    )
    return context
