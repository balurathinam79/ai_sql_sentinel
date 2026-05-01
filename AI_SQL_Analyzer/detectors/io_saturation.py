"""
AI_SQL_Analyzer/detectors/io_saturation.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detector 11: Storage I/O Saturation (Data Files)

WHAT THIS DETECTOR CATCHES
---------------------------
When the storage for SQL Server data files is saturated — failing disk,
overloaded SAN, undersized storage tier — every read and write slows. ALL
queries slow simultaneously. None of D1–D10 catches data file I/O saturation.

TWO SIGNALS
-----------
Signal A — Data file stall times above threshold
  sys.dm_io_virtual_file_stats accumulates stall times since the last SQL
  Server restart. Only user database data files (type=0, db_id > 4) are
  checked — log files are D7's domain, tempdb is D10's domain.

Signal B — Active PAGEIOLATCH waiters on data pages
  Sessions currently waiting on PAGEIOLATCH_EX or PAGEIOLATCH_SH on user
  database data pages confirm storage I/O pressure is happening right now.

WHAT IT DOES NOT DUPLICATE
---------------------------
  D7 (cdc_log_pressure): log files only, CDC-specific.
  D10 (tempdb_pressure): PAGELATCH on tempdb allocation pages ('2:*').
    D11 is PAGEIOLATCH on user data pages (db_id > 4) — different DMV,
    different wait prefix (PAGEIOLATCH vs PAGELATCH), different fix.

THRESHOLDS
----------
  READ_STALL_MS_THRESHOLD      = 20   ms avg read stall per IO
  WRITE_STALL_MS_THRESHOLD     = 20   ms avg write stall per IO
  PAGEIOLATCH_WAITER_THRESHOLD = 5    concurrent PAGEIOLATCH waiters
  MIN_IO_COUNT                 = 100  minimum IOs for a meaningful average
"""

from __future__ import annotations

import pandas as pd

READ_STALL_MS_THRESHOLD      = 20
WRITE_STALL_MS_THRESHOLD     = 20
PAGEIOLATCH_WAITER_THRESHOLD = 5
MIN_IO_COUNT                 = 100


def detect_io_saturation_pattern(
    file_stats_df: pd.DataFrame,
    pageiolatch_df: pd.DataFrame,
) -> bool:
    """
    Signal A: any data file with avg_read_stall_ms > READ_STALL_MS_THRESHOLD
              or avg_write_stall_ms > WRITE_STALL_MS_THRESHOLD
    Signal B: >= PAGEIOLATCH_WAITER_THRESHOLD sessions waiting on PAGEIOLATCH
              on user database data pages
    """
    if file_stats_df is not None and len(file_stats_df) > 0:
        if "avg_read_stall_ms" in file_stats_df.columns:
            if bool((file_stats_df["avg_read_stall_ms"].fillna(0) > READ_STALL_MS_THRESHOLD).any()):
                return True
        if "avg_write_stall_ms" in file_stats_df.columns:
            if bool((file_stats_df["avg_write_stall_ms"].fillna(0) > WRITE_STALL_MS_THRESHOLD).any()):
                return True

    if pageiolatch_df is not None and len(pageiolatch_df) >= PAGEIOLATCH_WAITER_THRESHOLD:
        return True

    return False


def get_io_saturation_evidence(db_password: str) -> dict[str, pd.DataFrame]:
    """
    Returns dict with keys: "file_stats", "page_latches".
    Live-only — sys.dm_io_virtual_file_stats accumulates since last restart.
    Never raises.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    empty = {"file_stats": pd.DataFrame(), "page_latches": pd.DataFrame()}

    try:
        conn = connect_to_sql_server(db_password)
    except Exception as e:
        print(f"⚠️  io_saturation: DB connection failed: {e}")
        return empty

    result = dict(empty)

    # ── Signal A: Data file stall statistics ──────────────────────────────────
    try:
        result["file_stats"] = pd.read_sql("""
        SELECT
            DB_NAME(fs.database_id)                         AS database_name,
            mf.physical_name,
            mf.name                                         AS logical_name,
            fs.io_stall_read_ms / NULLIF(fs.num_of_reads, 0)  AS avg_read_stall_ms,
            fs.io_stall_write_ms / NULLIF(fs.num_of_writes, 0) AS avg_write_stall_ms,
            fs.io_stall / NULLIF(fs.num_of_reads + fs.num_of_writes, 0)
                                                            AS avg_total_stall_ms,
            fs.num_of_reads,
            fs.num_of_writes,
            fs.io_stall_read_ms,
            fs.io_stall_write_ms,
            fs.size_on_disk_bytes / 1024 / 1024             AS size_mb
        FROM sys.dm_io_virtual_file_stats(NULL, NULL) fs
        JOIN sys.master_files mf
          ON fs.database_id = mf.database_id
         AND fs.file_id      = mf.file_id
        WHERE mf.type = 0
          AND fs.database_id > 4
          AND (fs.num_of_reads + fs.num_of_writes) >= ?
        ORDER BY avg_total_stall_ms DESC
        """, conn, params=[MIN_IO_COUNT])
    except Exception as e:
        print(f"⚠️  io_saturation: file stats query failed: {e}")
        result["file_stats"] = pd.DataFrame()

    # ── Signal B: Active PAGEIOLATCH waiters ──────────────────────────────────
    try:
        result["page_latches"] = pd.read_sql("""
        SELECT
            r.session_id,
            r.wait_type,
            r.wait_time,
            r.wait_resource,
            r.total_elapsed_time / 1000  AS elapsed_ms,
            r.logical_reads,
            s.login_name,
            s.host_name,
            s.program_name,
            DB_NAME(r.database_id)       AS database_name
        FROM sys.dm_exec_requests r
        JOIN sys.dm_exec_sessions s ON r.session_id = s.session_id
        WHERE r.wait_type IN ('PAGEIOLATCH_EX', 'PAGEIOLATCH_SH', 'PAGEIOLATCH_UP')
          AND r.database_id > 4
          AND r.session_id > 50
        ORDER BY r.wait_time DESC
        """, conn)
    except Exception as e:
        print(f"⚠️  io_saturation: page latch query failed: {e}")
        result["page_latches"] = pd.DataFrame()

    try:
        conn.close()
    except Exception:
        pass

    return result


def build_io_saturation_description(
    file_stats_df: pd.DataFrame,
    pageiolatch_df: pd.DataFrame,
) -> str:
    """Build human-readable description for register_issue() and the AI prompt."""
    parts = []

    if file_stats_df is not None and len(file_stats_df) > 0:
        if "avg_read_stall_ms" in file_stats_df.columns:
            flagged = file_stats_df[
                (file_stats_df["avg_read_stall_ms"].fillna(0) > READ_STALL_MS_THRESHOLD)
                | (file_stats_df["avg_write_stall_ms"].fillna(0) > WRITE_STALL_MS_THRESHOLD)
            ]
            if len(flagged) > 0:
                flagged = flagged.copy()
                flagged["max_stall_ms"] = flagged[
                    ["avg_read_stall_ms", "avg_write_stall_ms"]
                ].fillna(0).max(axis=1)
                worst = flagged.loc[flagged["max_stall_ms"].idxmax()]
                parts.append(
                    f"{len(flagged)} data file(s) exceeding stall threshold "
                    f"(>{READ_STALL_MS_THRESHOLD}ms). "
                    f"Worst: db='{worst.get('database_name') or worst.get('db_name', '?')}' "
                    f"read={worst.get('avg_read_stall_ms', 0) or 0:.0f}ms "
                    f"write={worst.get('avg_write_stall_ms', 0) or 0:.0f}ms avg per IO."
                )

    if pageiolatch_df is not None and len(pageiolatch_df) >= PAGEIOLATCH_WAITER_THRESHOLD:
        parts.append(
            f"{len(pageiolatch_df)} session(s) waiting on PAGEIOLATCH "
            f"(PAGEIOLATCH_EX/SH) — storage I/O pressure confirmed live."
        )

    if not parts:
        return "I/O saturation: no significant findings."
    return " | ".join(parts)
