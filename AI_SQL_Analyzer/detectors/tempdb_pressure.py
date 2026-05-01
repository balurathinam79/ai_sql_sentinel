"""
AI_SQL_Analyzer/detectors/tempdb_pressure.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detector 10: tempdb Pressure

WHAT THIS DETECTOR CATCHES
---------------------------
tempdb is a shared SQL Server resource. When it is under pressure ALL
sessions slow down simultaneously — same server-wide stall pattern as D5
(memory) and D6 (CPU), but completely different cause and fix. None of
D1–D9 catches this.

Classic presentation: every query is slow, CPU is moderate, no blocking.

FOUR SIGNALS
------------
Signal A — Session space usage and version store exhaustion
  Spill-heavy sessions: sort/hash/aggregation operators that exceed their
  memory grant spill to tempdb. A wrong cardinality estimate → too-small
  grant → hundreds of MB of spill.
  Sources: sys.dm_db_session_space_usage, sys.dm_exec_sessions/requests,
           sys.dm_tran_version_store_space_usage (SQL 2016 SP2+)

  Version store: snapshot isolation stores old row versions in tempdb. A
  long-running transaction blocks cleanup — queries read longer version
  chains, slowing exponentially.

Signal B — PAGELATCH contention on tempdb allocation pages
  SQL Server serialises allocation through PFS/GAM/SGAM pages. Many
  concurrent sessions creating temp objects simultaneously queue on
  PAGELATCH_EX/UP — wait_resource format '2:<file>:<page>'.
  Fix path: add tempdb data files (one per CPU core, up to 8).
  Source: sys.dm_exec_requests WHERE wait_resource LIKE '2:%'

Signal C — tempdb current file usage approaching capacity
  If any tempdb data file is >= TEMPDB_FILE_PCT_CRITICAL percent used based on
  (total_page_count - unallocated_extent_page_count) / total_page_count,
  the detector fires. This measures actual page allocation within the current
  file size — not the configured max_size ceiling. The next allocation may
  trigger autogrowth; if autogrowth is disabled or disk is full, the next
  allocation fails with error 1101/1105, causing ALL writes to fail.
  Source: sys.dm_db_file_space_usage JOIN tempdb.sys.database_files
  Note: sys.dm_db_file_space_usage is tempdb-specific and available from
  any database context (no USE tempdb required).

Signal D — Session accumulating tempdb space (unexplained growth)
  A session holding net tempdb space >= NET_GROWTH_MB_THRESHOLD without
  an active spill is accumulating — typically an open cursor, an abandoned
  global temp table, or a long-running ETL that creates and never drops
  temp objects. Uses NET allocation (alloc - dealloc) so completed queries
  that already released space are not included.
  Source: sys.dm_db_session_space_usage (net formula)

WHAT IT DOES NOT DUPLICATE
---------------------------
  D5 (memory_pressure): RESOURCE_SEMAPHORE — waiting to START due to low
    RAM. Signal A is spill DURING execution. Different waits, different fix.
  D7 (cdc_log_pressure): log file I/O under CDC scan. D10 is tempdb data.
  D8 (long_running): flags sessions running too long. D10 surfaces WHY.
  D11 (io_saturation): PAGEIOLATCH on user database data pages (db_id > 4).
    D10 is PAGELATCH on tempdb allocation pages (wait_resource '2:*').

THRESHOLDS
----------
  SESSION_TEMPDB_MB_THRESHOLD = 500    per-session spill threshold (Signal A)
  VERSION_STORE_MB_CRITICAL   = 10_000 version store exhaustion (Signal A)
  PAGELATCH_WAITER_THRESHOLD  = 3      concurrent allocation page waiters (Signal B)
  TEMPDB_FILE_PCT_CRITICAL    = 85     file usage % before capacity alert fires (Signal C)
  NET_GROWTH_MB_THRESHOLD     = 100    net MB a session must hold to flag growth (Signal D)
"""

from __future__ import annotations

import pandas as pd

SESSION_TEMPDB_MB_THRESHOLD = 500
VERSION_STORE_MB_CRITICAL   = 10_000
PAGELATCH_WAITER_THRESHOLD  = 3
TEMPDB_FILE_PCT_CRITICAL    = 85     # Signal C: fire when any data file >= 85% used
NET_GROWTH_MB_THRESHOLD     = 100    # Signal D: session holding >= 100MB net


def detect_tempdb_pressure_pattern(
    session_usage_df: pd.DataFrame,
    pagelatch_df: pd.DataFrame,
    file_space_df: pd.DataFrame = None,
    net_growth_df: pd.DataFrame = None,
) -> bool:
    """
    Signal A: any session >= SESSION_TEMPDB_MB_THRESHOLD, OR
              version_store_mb >= VERSION_STORE_MB_CRITICAL (in .attrs)
    Signal B: >= PAGELATCH_WAITER_THRESHOLD concurrent allocation waiters
    Signal C: any tempdb data file >= TEMPDB_FILE_PCT_CRITICAL % used
              (measured as (total_page_count - unallocated_extent_page_count)
               / total_page_count — current allocated usage, not max_size)
    Signal D: any session holding >= NET_GROWTH_MB_THRESHOLD MB net (accumulating)
    """
    # Signal A — spill threshold
    if session_usage_df is not None and len(session_usage_df) > 0:
        return True
    vs_mb = (
        session_usage_df.attrs.get("version_store_mb", 0)
        if session_usage_df is not None else 0
    )
    if vs_mb >= VERSION_STORE_MB_CRITICAL:
        return True

    # Signal B — PAGELATCH contention
    if pagelatch_df is not None and len(pagelatch_df) >= PAGELATCH_WAITER_THRESHOLD:
        return True

    # Signal C — file capacity
    if file_space_df is not None and len(file_space_df) > 0:
        return True  # rows only present when pct_used >= TEMPDB_FILE_PCT_CRITICAL

    # Signal D — net accumulation
    if net_growth_df is not None and len(net_growth_df) > 0:
        return True  # rows only present when net_tempdb_mb >= NET_GROWTH_MB_THRESHOLD

    return False


def get_tempdb_pressure_evidence(db_password: str) -> dict[str, pd.DataFrame]:
    """
    Returns dict with keys:
      "session_usage"  — Signal A: spill sessions >= SESSION_TEMPDB_MB_THRESHOLD
      "page_latches"   — Signal B: PAGELATCH waiters on tempdb allocation pages
      "file_space"     — Signal C: tempdb files >= TEMPDB_FILE_PCT_CRITICAL % used
      "net_growth"     — Signal D: sessions holding >= NET_GROWTH_MB_THRESHOLD MB net

    Live-only — tempdb state is ephemeral (same pattern as D8).
    Never raises.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    empty = {
        "session_usage": pd.DataFrame(),
        "page_latches":  pd.DataFrame(),
        "file_space":    pd.DataFrame(),
        "net_growth":    pd.DataFrame(),
    }

    try:
        conn = connect_to_sql_server(db_password)
    except Exception as e:
        print(f"⚠️  tempdb_pressure: DB connection failed: {e}")
        return empty

    result = dict(empty)

    # ── Signal A: sessions exceeding spill threshold ──────────────────────────
    try:
        session_df = pd.read_sql("""
        SELECT
            su.session_id,
            (su.internal_objects_alloc_page_count
             + su.user_objects_alloc_page_count) * 8 / 1024   AS total_tempdb_mb,
            su.internal_objects_alloc_page_count * 8 / 1024   AS internal_obj_mb,
            su.user_objects_alloc_page_count     * 8 / 1024   AS user_obj_mb,
            s.login_name,
            s.host_name,
            s.program_name,
            r.command,
            r.wait_type,
            r.total_elapsed_time / 1000                       AS elapsed_ms,
            DB_NAME(r.database_id)                            AS database_name
        FROM sys.dm_db_session_space_usage su
        JOIN sys.dm_exec_sessions          s  ON su.session_id = s.session_id
        LEFT JOIN sys.dm_exec_requests     r  ON su.session_id = r.session_id
        WHERE (
            su.internal_objects_alloc_page_count
            + su.user_objects_alloc_page_count
        ) * 8 / 1024 >= ?
          AND su.session_id > 50
        ORDER BY total_tempdb_mb DESC
        """, conn, params=[SESSION_TEMPDB_MB_THRESHOLD])

        vs_mb = 0
        try:
            vs_df = pd.read_sql("""
            SELECT ISNULL(SUM(reserved_page_count), 0) * 8 / 1024 AS version_store_mb
            FROM sys.dm_tran_version_store_space_usage
            """, conn)
            vs_mb = int(vs_df.iloc[0]["version_store_mb"]) if len(vs_df) > 0 else 0
        except Exception:
            pass  # DMV absent on older SQL Server versions

        session_df.attrs["version_store_mb"] = vs_mb
        result["session_usage"] = session_df

    except Exception as e:
        print(f"⚠️  tempdb_pressure: session usage query failed: {e}")
        result["session_usage"] = pd.DataFrame()

    # ── Signal B: PAGELATCH contention on tempdb allocation pages ─────────────
    try:
        result["page_latches"] = pd.read_sql("""
        SELECT
            r.session_id,
            r.wait_type,
            r.wait_time,
            r.wait_resource,
            r.total_elapsed_time / 1000  AS elapsed_ms,
            s.login_name,
            s.host_name,
            r.command,
            DB_NAME(r.database_id)       AS database_name
        FROM sys.dm_exec_requests r
        JOIN sys.dm_exec_sessions s ON r.session_id = s.session_id
        WHERE r.wait_type IN ('PAGELATCH_EX', 'PAGELATCH_UP', 'PAGELATCH_SH')
          AND r.wait_resource LIKE '2:%'
          AND r.session_id > 50
        ORDER BY r.wait_time DESC
        """, conn)
    except Exception as e:
        print(f"⚠️  tempdb_pressure: page latch query failed: {e}")
        result["page_latches"] = pd.DataFrame()

    # ── Signal C: tempdb file capacity ────────────────────────────────────────
    # sys.dm_db_file_space_usage is tempdb-specific. Available from any
    # database context — no USE tempdb or FILEPROPERTY() context switch needed.
    # Joined to tempdb.sys.database_files for file name and physical path.
    try:
        file_df = pd.read_sql("""
        SELECT
            f.file_id,
            f.type_desc,
            f.name                                                        AS file_name,
            f.physical_name,
            f.size            * 8 / 1024                                  AS size_mb,
            -- used_mb = pages actually holding live data (total minus free extents).
            -- allocated_extent_page_count is the wrong metric here — it counts all
            -- extents allocated from the OS including pre-allocated and mixed extents
            -- that contain no live data. This causes used_mb > size_mb and pct_used
            -- > 100% as a false positive. (total_page_count - unallocated_extent_page_count)
            -- matches FILEPROPERTY(name, 'SpaceUsed') and is the correct measure.
            (u.total_page_count - u.unallocated_extent_page_count) * 8 / 1024  AS used_mb,
            u.unallocated_extent_page_count * 8 / 1024                          AS free_mb,
            ROUND(
                100.0 * (u.total_page_count - u.unallocated_extent_page_count)
                / NULLIF(u.total_page_count, 0), 1
            )                                                             AS pct_used
        FROM sys.dm_db_file_space_usage      u
        JOIN tempdb.sys.database_files       f ON u.file_id = f.file_id
        WHERE f.type_desc = 'ROWS'
          AND ROUND(100.0 * (u.total_page_count - u.unallocated_extent_page_count)
                    / NULLIF(u.total_page_count, 0), 1) >= ?
        ORDER BY pct_used DESC
        """, conn, params=[TEMPDB_FILE_PCT_CRITICAL])

        result["file_space"] = file_df

    except Exception as e:
        print(f"⚠️  tempdb_pressure: file space query failed: {e}")
        result["file_space"] = pd.DataFrame()

    # ── Signal D: sessions accumulating tempdb space (net growth) ─────────────
    # NET = alloc - dealloc. Catches sessions holding space without an active
    # spill — open cursors, abandoned temp tables, long-running ETL processes.
    # Threshold is lower (100MB) than Signal A (500MB) to catch gradual growth.
    try:
        growth_df = pd.read_sql("""
        SELECT
            su.session_id,
            (su.user_objects_alloc_page_count
             + su.internal_objects_alloc_page_count
             - su.user_objects_dealloc_page_count
             - su.internal_objects_dealloc_page_count) * 8 / 1024  AS net_tempdb_mb,
            su.user_objects_alloc_page_count     * 8 / 1024        AS user_obj_alloc_mb,
            su.internal_objects_alloc_page_count * 8 / 1024        AS internal_obj_alloc_mb,
            s.login_name,
            s.host_name,
            s.program_name,
            s.status                                                AS session_status,
            r.command,
            r.wait_type,
            r.total_elapsed_time / 1000                            AS elapsed_sec,
            DB_NAME(r.database_id)                                 AS database_name
        FROM sys.dm_db_session_space_usage su
        JOIN sys.dm_exec_sessions          s  ON su.session_id = s.session_id
        LEFT JOIN sys.dm_exec_requests     r  ON su.session_id = r.session_id
        WHERE (
            su.user_objects_alloc_page_count
            + su.internal_objects_alloc_page_count
            - su.user_objects_dealloc_page_count
            - su.internal_objects_dealloc_page_count
        ) * 8 / 1024 >= ?
          AND su.session_id > 50
        ORDER BY net_tempdb_mb DESC
        """, conn, params=[NET_GROWTH_MB_THRESHOLD])

        result["net_growth"] = growth_df

    except Exception as e:
        print(f"⚠️  tempdb_pressure: net growth query failed: {e}")
        result["net_growth"] = pd.DataFrame()

    try:
        conn.close()
    except Exception:
        pass

    return result


def build_tempdb_pressure_description(
    session_usage_df: pd.DataFrame,
    pagelatch_df: pd.DataFrame,
    file_space_df: pd.DataFrame = None,
    net_growth_df: pd.DataFrame = None,
) -> str:
    """Build human-readable description for register_issue() and the AI prompt."""
    parts = []

    # Signal A — spill
    if session_usage_df is not None and len(session_usage_df) > 0:
        top_mb = int(session_usage_df.iloc[0].get("total_tempdb_mb", 0))
        parts.append(
            f"{len(session_usage_df)} session(s) using "
            f">={SESSION_TEMPDB_MB_THRESHOLD}MB of tempdb. "
            f"Largest: {top_mb:,}MB — likely sort/hash spill."
        )

    vs_mb = (
        session_usage_df.attrs.get("version_store_mb", 0)
        if session_usage_df is not None else 0
    )
    if vs_mb >= VERSION_STORE_MB_CRITICAL:
        parts.append(
            f"Version store: {vs_mb:,}MB "
            f"— long-running snapshot transaction preventing cleanup."
        )

    # Signal B — PAGELATCH
    if pagelatch_df is not None and len(pagelatch_df) >= PAGELATCH_WAITER_THRESHOLD:
        parts.append(
            f"{len(pagelatch_df)} session(s) waiting on tempdb allocation "
            f"page latches (PAGELATCH_EX/UP on '2:*') "
            f"— insufficient tempdb file count for CPU core count."
        )

    # Signal C — file capacity
    if file_space_df is not None and len(file_space_df) > 0:
        worst_pct  = float(file_space_df.iloc[0].get("pct_used", 0))
        worst_name = str(file_space_df.iloc[0].get("file_name", "unknown"))
        worst_free = int(file_space_df.iloc[0].get("free_mb", 0))
        parts.append(
            f"tempdb file capacity critical: {len(file_space_df)} data file(s) "
            f">={TEMPDB_FILE_PCT_CRITICAL}% used. "
            f"Worst: '{worst_name}' at {worst_pct:.1f}% ({worst_free:,}MB free). "
            f"Risk: error 1101/1105 on next allocation if files cannot autogrow."
        )

    # Signal D — net growth
    if net_growth_df is not None and len(net_growth_df) > 0:
        top_net = int(net_growth_df.iloc[0].get("net_tempdb_mb", 0))
        parts.append(
            f"{len(net_growth_df)} session(s) accumulating tempdb space "
            f"(net >={NET_GROWTH_MB_THRESHOLD}MB). "
            f"Largest: {top_net:,}MB net — possible open cursor, "
            f"undropped temp table, or long-running ETL holding space."
        )

    if not parts:
        return "tempdb pressure: no significant findings."
    return " | ".join(parts)
