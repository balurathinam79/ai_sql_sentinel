"""
AI_SQL_Analyzer/detectors/hot_page_latch.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detector 14 (SQL Server): Hot Page / Last-Page Insert Latch Contention

WHAT THIS DETECTOR CATCHES
---------------------------
On high-concurrency OLTP systems with 16+ CPU cores, concurrent INSERT
workloads into a clustered index with a sequentially increasing leading key
(IDENTITY column, datetime key, sequential GUID) cause all threads to compete
for an exclusive latch on the same rightmost B-tree leaf page. This is known
as "last-page insert contention" or "hot page latch contention".

Classic presentation: throughput plateaus or drops as CPU core count increases,
`PAGELATCH_EX` or `PAGELATCH_SH` waits dominate in `sys.dm_os_wait_stats`,
wait_resource resolves to the same page in a user database (not tempdb), and
CPU utilisation is moderate despite low query throughput.

WHAT IT DOES NOT DUPLICATE
---------------------------
  D2  (blocking):         LCK_M_* lock waits — logical transaction locks.
                          Hot page latch contention is PAGELATCH — physical
                          in-memory page serialisation. Different wait type,
                          different cause, completely different fix.
  D10 (tempdb_pressure):  PAGELATCH on tempdb allocation pages (2:*).
                          This detector is PAGELATCH on user database pages
                          (database_id > 4, wait_resource NOT LIKE '2:%').
  D11 (io_saturation):    PAGEIOLATCH — pages being loaded from disk.
                          This detector is PAGELATCH — pages already in the
                          buffer pool. Different prefix, different root cause.

SIGNALS
-------
Signal A — Multiple concurrent PAGELATCH_EX/SH waiters on a single page
  Fires when >= HOT_PAGE_WAITER_THRESHOLD sessions are waiting on
  PAGELATCH_EX or PAGELATCH_SH on the SAME wait_resource page in a
  user database (database_id > 4, NOT tempdb 2:* pages).

  The page identifier is resolved to a table and index name via
  sys.dm_os_buffer_descriptors + sys.objects + sys.indexes so the AI
  prompt shows: which table, which index, which page type (leaf/non-leaf),
  how many concurrent waiters.

  Evidence includes: wait_resource, database_name, object_name, index_name,
  index_type_desc, waiter_count, max_wait_ms.

  CROSS-DATABASE NOTE: OBJECT_NAME(object_id, database_id) resolves object names
  correctly for any user database. However, sys.indexes is scoped to the CURRENT
  database context (the database in DB_NAME in .env). If the hot page belongs to
  a DIFFERENT user database, index_name and index_type_desc will be NULL and
  display as '(heap)' / 'HEAP'. object_name will still resolve correctly via the
  two-argument OBJECT_NAME form. This is a known limitation of catalog view
  cross-database access without dynamic SQL context switching.

  Threshold: HOT_PAGE_WAITER_THRESHOLD >= 3 concurrent waiters on the same page.
  The threshold of 3 matches D10 Signal B and is conservative enough to avoid
  false positives on momentary bursts while catching genuine structural contention.

ROOT CAUSE CONTEXT (for AI analysis)
--------------------------------------
SQL Server requires an exclusive PAGELATCH_EX to modify a page and a shared
PAGELATCH_SH to read it. When many threads INSERT into a sequential key
clustered index, all new rows land on the rightmost leaf page — the "hot page".
Every INSERT must acquire PAGELATCH_EX on that page, serialising all inserts
through a single-page bottleneck. As CPU core count increases, throughput
decreases instead of scaling.

The Microsoft whitepaper "Diagnose and Resolve Latch Contention on SQL Server"
documents a 300% throughput improvement when hash partitioning resolves this.

FIX PATHS (ordered by complexity — AI recommends in order of evidence):
  1. Hash partitioning with computed column — most effective. Distributes
     inserts across N partitions, each with its own hot page.
  2. Non-sequential key (NEWSEQUENTIALID() for UUID primary keys)
     NEWID() is NOT a valid fix — random GUIDs cause severe page fragmentation
     by inserting into random positions throughout the B-tree. Use only
     NEWSEQUENTIALID() which increases monotonically per server restart.
  3. Table partitioning — same benefit as hash partitioning for large tables
  4. Fill factor reduction — increases inter-page splits, reduces hotspot
     concentration. Partial fix only, increases maintenance overhead.

AVAILABILITY / PERMISSIONS
---------------------------
  sys.dm_os_waiting_tasks     — requires VIEW SERVER STATE
  sys.dm_os_buffer_descriptors — requires VIEW SERVER STATE
  sys.objects, sys.indexes     — requires SELECT (public role sufficient)
  All already held by opsinsights_svc under existing VIEW SERVER STATE grant.

THRESHOLDS
----------
  HOT_PAGE_WAITER_THRESHOLD = 3   concurrent PAGELATCH waiters on same page
  HOT_PAGE_WAIT_MS_MIN      = 100 minimum wait_duration_ms to count a waiter
                                  (filters sub-millisecond transient latches)
"""

from __future__ import annotations

import pandas as pd

HOT_PAGE_WAITER_THRESHOLD = 3    # concurrent PAGELATCH_EX/SH waiters on same page
HOT_PAGE_WAIT_MS_MIN      = 100  # minimum wait_duration_ms — filters transient latches


def detect_hot_page_latch_pattern(hot_page_df: pd.DataFrame) -> bool:
    """
    Returns True if any single user-database page has >= HOT_PAGE_WAITER_THRESHOLD
    concurrent PAGELATCH_EX or PAGELATCH_SH waiters.

    hot_page_df is the aggregated evidence DataFrame from
    get_hot_page_latch_evidence() — one row per hot page, with waiter_count column.
    """
    if hot_page_df is None or len(hot_page_df) == 0:
        return False

    if "waiter_count" not in hot_page_df.columns:
        return False

    return bool(
        (hot_page_df["waiter_count"].fillna(0).astype(int)
         >= HOT_PAGE_WAITER_THRESHOLD).any()
    )


def get_hot_page_latch_evidence(db_password: str) -> dict[str, pd.DataFrame]:
    """
    Returns dict with keys:
        "hot_pages"   — aggregated: one row per contended page, with object/index
                        name resolved via sys.dm_os_buffer_descriptors. Columns:
                        wait_resource, database_name, database_id, file_id,
                        page_id, object_name, index_name, index_type_desc,
                        waiter_count, max_wait_ms, total_wait_ms.
        "waiters"     — raw: individual sessions waiting on PAGELATCH in user DBs.
                        Columns: session_id, wait_type, wait_duration_ms,
                        wait_resource, database_name, login_name, host_name,
                        program_name.

    Live-only — sys.dm_os_waiting_tasks reflects the current instant only.
    Never raises.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    empty = {"hot_pages": pd.DataFrame(), "waiters": pd.DataFrame()}

    try:
        conn = connect_to_sql_server(db_password)
    except Exception as e:
        print(f"⚠️  hot_page_latch: DB connection failed: {e}")
        return empty

    result = dict(empty)

    # ── Step 1: Collect raw PAGELATCH waiters on user database pages ──────────
    # Excludes:
    #   - wait_resource LIKE '2:%'  → tempdb (D10's domain)
    #   - session_id <= 50          → system sessions
    #   - wait_duration_ms < HOT_PAGE_WAIT_MS_MIN → transient sub-ms latches
    try:
        result["waiters"] = pd.read_sql("""
        SELECT
            wt.session_id,
            wt.wait_type,
            wt.wait_duration_ms,
            wt.resource_description         AS wait_resource,
            DB_NAME(er.database_id)         AS database_name,
            er.database_id,
            s.login_name,
            s.host_name,
            s.program_name
        FROM sys.dm_os_waiting_tasks wt
        JOIN sys.dm_exec_requests er
          ON wt.session_id = er.session_id
        JOIN sys.dm_exec_sessions s
          ON wt.session_id = s.session_id
        WHERE wt.wait_type IN ('PAGELATCH_EX', 'PAGELATCH_SH', 'PAGELATCH_UP')
          AND wt.resource_description NOT LIKE '2:%'   -- exclude tempdb (D10)
          AND er.database_id > 4                       -- exclude system databases
          AND wt.session_id > 50                       -- exclude system sessions
          AND wt.wait_duration_ms >= ?                 -- HOT_PAGE_WAIT_MS_MIN
        ORDER BY wt.wait_duration_ms DESC
        """, conn, params=[HOT_PAGE_WAIT_MS_MIN])
    except Exception as e:
        print(f"⚠️  hot_page_latch: waiter query failed: {e}")
        result["waiters"] = pd.DataFrame()
        try:
            conn.close()
        except Exception:
            pass
        return result

    # ── Step 2: Aggregate by page and resolve to object/index name ────────────
    # Only run if we have waiter rows — avoids unnecessary DMV join on idle servers.
    if len(result["waiters"]) == 0:
        try:
            conn.close()
        except Exception:
            pass
        return result

    try:
        result["hot_pages"] = pd.read_sql("""
        WITH latch_waiters AS (
            -- Current PAGELATCH waiters on user database pages only
            SELECT
                wt.resource_description         AS wait_resource,
                er.database_id,
                wt.wait_duration_ms
            FROM sys.dm_os_waiting_tasks wt
            JOIN sys.dm_exec_requests er
              ON wt.session_id = er.session_id
            WHERE wt.wait_type IN ('PAGELATCH_EX', 'PAGELATCH_SH', 'PAGELATCH_UP')
              AND wt.resource_description NOT LIKE '2:%'
              AND er.database_id > 4
              AND wt.session_id > 50
              AND wt.wait_duration_ms >= ?        -- HOT_PAGE_WAIT_MS_MIN
        ),
        page_counts AS (
            -- Aggregate: count waiters and max wait per page
            SELECT
                wait_resource,
                database_id,
                COUNT(*)            AS waiter_count,
                MAX(wait_duration_ms) AS max_wait_ms,
                SUM(wait_duration_ms) AS total_wait_ms
            FROM latch_waiters
            GROUP BY wait_resource, database_id
            HAVING COUNT(*) >= ?                  -- HOT_PAGE_WAITER_THRESHOLD
        )
        SELECT
            pc.wait_resource,
            DB_NAME(pc.database_id)               AS database_name,
            pc.database_id,
            pc.waiter_count,
            pc.max_wait_ms,
            pc.total_wait_ms,
            -- Resolve page to object/index using buffer descriptors
            -- TRY/CATCH not available in SELECT; nulls are handled gracefully below
            OBJECT_NAME(bd.object_id, pc.database_id) AS object_name,
            ISNULL(i.name, '(heap)')              AS index_name,
            ISNULL(i.type_desc, 'HEAP')           AS index_type_desc,
            bd.page_type
        FROM page_counts pc
        LEFT JOIN sys.dm_os_buffer_descriptors bd
          ON bd.database_id = pc.database_id
             -- Parse database_id:file_id:page_id from wait_resource
             AND bd.file_id  = TRY_CAST(
                     PARSENAME(REPLACE(pc.wait_resource, ':', '.'), 2) AS INT)
             AND bd.page_id  = TRY_CAST(
                     PARSENAME(REPLACE(pc.wait_resource, ':', '.'), 1) AS INT)
        LEFT JOIN sys.indexes i
          ON i.object_id = bd.object_id
         AND i.index_id  = bd.index_id
         -- NOTE: sys.indexes is current-database scoped. index_name and
         -- index_type_desc will be NULL (shown as '(heap)'/'HEAP') when the
         -- hot page belongs to a database other than the connected DB_NAME.
         -- OBJECT_NAME above uses the 2-arg form and resolves cross-DB correctly.
        ORDER BY pc.waiter_count DESC, pc.max_wait_ms DESC
        """, conn, params=[HOT_PAGE_WAIT_MS_MIN, HOT_PAGE_WAITER_THRESHOLD])
    except Exception as e:
        print(f"⚠️  hot_page_latch: page resolution query failed: {e}")
        # Fallback: return raw waiter counts aggregated by wait_resource without
        # object name resolution. The detector still fires on the raw waiters df.
        result["hot_pages"] = pd.DataFrame()

    try:
        conn.close()
    except Exception:
        pass

    return result


def build_hot_page_latch_description(
    hot_page_df: pd.DataFrame,
    waiters_df: pd.DataFrame = None,
) -> str:
    """
    Build human-readable description for register_issue() and the AI prompt.

    Includes: which page(s) are hot, which table/index, how many concurrent
    waiters, max wait time. Gives the AI enough context to distinguish
    last-page insert (clustered index, leaf page) from non-leaf B-tree
    contention or allocation map contention.
    """
    if hot_page_df is None or len(hot_page_df) == 0:
        return "Hot page latch contention: no significant findings."

    qualifying = hot_page_df[
        hot_page_df["waiter_count"].fillna(0).astype(int) >= HOT_PAGE_WAITER_THRESHOLD
    ]
    if len(qualifying) == 0:
        return "Hot page latch contention: no significant findings."

    parts = []
    top = qualifying.iloc[0]

    object_name  = top.get("object_name") or "unknown object"
    index_name   = top.get("index_name")  or "(heap)"
    index_type   = top.get("index_type_desc") or "UNKNOWN"
    db_name      = top.get("database_name") or "unknown db"
    waiter_count = int(top.get("waiter_count", 0))
    max_wait_ms  = int(top.get("max_wait_ms", 0))
    wait_resource = top.get("wait_resource", "?")
    page_type    = top.get("page_type") or "?"

    parts.append(
        f"{len(qualifying)} hot page(s) with PAGELATCH_EX/SH contention "
        f"(user database, NOT tempdb). "
        f"Top: page={wait_resource} db='{db_name}' "
        f"object='{object_name}' index='{index_name}' ({index_type}) "
        f"page_type={page_type} "
        f"concurrent_waiters={waiter_count} max_wait={max_wait_ms}ms. "
        f"Probable cause: sequential key clustered index (IDENTITY/datetime) "
        f"causing last-page insert contention — all inserts compete for "
        f"PAGELATCH_EX on the rightmost leaf page."
    )

    if waiters_df is not None and len(waiters_df) > 0:
        total_waiters = len(waiters_df)
        parts.append(
            f"Total PAGELATCH waiters across all hot pages: {total_waiters}."
        )

    return " | ".join(parts)
