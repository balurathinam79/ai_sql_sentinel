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

TWO SIGNALS
-----------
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
  SESSION_TEMPDB_MB_THRESHOLD = 500   per-session spill threshold
  VERSION_STORE_MB_CRITICAL   = 10_000  version store exhaustion
  PAGELATCH_WAITER_THRESHOLD  = 3     concurrent allocation page waiters
"""

from __future__ import annotations

import pandas as pd

SESSION_TEMPDB_MB_THRESHOLD = 500
VERSION_STORE_MB_CRITICAL   = 10_000
PAGELATCH_WAITER_THRESHOLD  = 3


def detect_tempdb_pressure_pattern(
    session_usage_df: pd.DataFrame,
    pagelatch_df: pd.DataFrame,
) -> bool:
    """
    Signal A: any session >= SESSION_TEMPDB_MB_THRESHOLD, OR
              version_store_mb >= VERSION_STORE_MB_CRITICAL (in .attrs)
    Signal B: >= PAGELATCH_WAITER_THRESHOLD concurrent allocation waiters
    """
    if session_usage_df is not None and len(session_usage_df) > 0:
        return True
    vs_mb = (
        session_usage_df.attrs.get("version_store_mb", 0)
        if session_usage_df is not None else 0
    )
    if vs_mb >= VERSION_STORE_MB_CRITICAL:
        return True
    if pagelatch_df is not None and len(pagelatch_df) >= PAGELATCH_WAITER_THRESHOLD:
        return True
    return False


def get_tempdb_pressure_evidence(db_password: str) -> dict[str, pd.DataFrame]:
    """
    Returns dict with keys: "session_usage", "page_latches".
    Live-only — tempdb state is ephemeral (same pattern as D8).
    Never raises.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    empty = {"session_usage": pd.DataFrame(), "page_latches": pd.DataFrame()}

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

    try:
        conn.close()
    except Exception:
        pass

    return result


def build_tempdb_pressure_description(
    session_usage_df: pd.DataFrame,
    pagelatch_df: pd.DataFrame,
) -> str:
    """Build human-readable description for register_issue() and the AI prompt."""
    parts = []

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

    if pagelatch_df is not None and len(pagelatch_df) >= PAGELATCH_WAITER_THRESHOLD:
        parts.append(
            f"{len(pagelatch_df)} session(s) waiting on tempdb allocation "
            f"page latches (PAGELATCH_EX/UP on '2:*') "
            f"— insufficient tempdb file count for CPU core count."
        )

    if not parts:
        return "tempdb pressure: no significant findings."
    return " | ".join(parts)
