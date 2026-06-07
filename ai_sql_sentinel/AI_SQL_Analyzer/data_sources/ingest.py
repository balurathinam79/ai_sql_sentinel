"""
AI_SQL_Analyzer/data_sources/ingest.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Python replacement for usp_Ingest_SQLAgent_JobHistory.

WHAT THIS REPLACES
───────────────────
The T-SQL stored procedure usp_Ingest_SQLAgent_JobHistory performed two
repository-write operations inside the monitored SQL Server database:

  Part 1 — Read msdb.dbo.sysjobhistory → write dbo.JobHistory
  Part 2 — Read sys.query_store_*      → write dbo.QueryMetrics
           Both advance dbo.IngestionWatermark after each run.

This module performs the same two operations using the new two-connection model:

  Target connection  (SQL Server, read-only) — collects the source rows
  Repository connection (PostgreSQL, write)  — persists rows + advances watermarks

DEDUPLICATION GUARANTEE
─────────────────────────
The T-SQL procedure used WHERE NOT EXISTS (... instance_id) to deduplicate
JobHistory rows. This module uses PostgreSQL's atomic
ON CONFLICT (target_id, instance_id) DO NOTHING, which provides the same
guarantee without a race condition.

The first run after cutover seeds the watermark 7 days back (same as the
T-SQL procedure's seed logic), so no history is lost during transition.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd


# ── SQL Agent job history ingestion (Part 1) ──────────────────────────────────

_INGEST_JOB_SOURCE = "SQLAgentJobHistory"

# Guard: Azure SQL Database does not support msdb cross-db queries.
_AZURE_GUARD_SQL = "SELECT SERVERPROPERTY('EngineEdition') AS edition;"

_MSDB_QUERY = """
SELECT
    h.instance_id,
    j.name  AS job_name,
    CAST(
        CAST(h.run_date AS CHAR(8))
        + ' '
        + RIGHT('0' + CAST(h.run_time / 10000       AS VARCHAR), 2)
        + ':'
        + RIGHT('0' + CAST(h.run_time % 10000 / 100 AS VARCHAR), 2)
        + ':'
        + RIGHT('0' + CAST(h.run_time % 100         AS VARCHAR), 2)
    AS DATETIME2(7)) AS run_date,
    (h.run_duration / 10000) * 3600
        + ((h.run_duration % 10000) / 100) * 60
        + (h.run_duration % 100) AS duration_seconds,
    CASE h.run_status
        WHEN 0 THEN 'Failed'
        WHEN 1 THEN 'Succeeded'
        WHEN 2 THEN 'Retry'
        WHEN 3 THEN 'Canceled'
        WHEN 4 THEN 'In Progress'
        ELSE       'Unknown'
    END AS status
FROM msdb.dbo.sysjobhistory h
JOIN msdb.dbo.sysjobs       j ON j.job_id = h.job_id
WHERE h.step_id = 0
  AND CAST(
        CAST(h.run_date AS CHAR(8))
        + ' '
        + RIGHT('0' + CAST(h.run_time / 10000       AS VARCHAR), 2)
        + ':'
        + RIGHT('0' + CAST(h.run_time % 10000 / 100 AS VARCHAR), 2)
        + ':'
        + RIGHT('0' + CAST(h.run_time % 100         AS VARCHAR), 2)
      AS DATETIME2(7)) > ?
"""


def ingest_job_history(
    target_id: int,
    connect_target_fn,   # zero-arg callable → pyodbc read-only connection to SQL Server
) -> int:
    """
    Read SQL Agent history from the monitored SQL Server (read-only) and
    persist new rows into the PostgreSQL repository (write).

    Flow mirrors usp_Ingest_SQLAgent_JobHistory Part 1:
      1. Read watermark from PostgreSQL (seed to 7 days ago on first run)
      2. Connect read-only to SQL Server → query msdb newer than watermark
      3. INSERT rows into public.job_history ON CONFLICT DO NOTHING
      4. Advance watermark to max(run_date) inserted
      5. Return count of rows inserted

    Azure SQL Database guard: returns 0 immediately when EngineEdition = 5
    (Azure SQL DB does not support msdb cross-database queries).
    """
    from AI_SQL_Analyzer.data_sources.repository import (
        get_watermark, set_watermark, ingest_job_history as _repo_insert,
    )

    # ── Azure SQL guard ──────────────────────────────────────────────────────
    try:
        conn_target = connect_target_fn()
        edition_df  = pd.read_sql(_AZURE_GUARD_SQL, conn_target)
        conn_target.close()
        if len(edition_df) > 0 and int(edition_df.iloc[0]["edition"] or 0) == 5:
            print("  JobHistory ingest: skipped (Azure SQL Database — no msdb access)")
            return 0
    except Exception:
        pass  # non-critical guard; proceed

    # ── Watermark ────────────────────────────────────────────────────────────
    last_job = get_watermark(target_id, _INGEST_JOB_SOURCE)
    if last_job is None:
        last_job = datetime.now(timezone.utc) - timedelta(days=7)
        set_watermark(target_id, _INGEST_JOB_SOURCE, last_job)

    # pyodbc does not accept timezone-aware datetimes as query parameters.
    # Strip tzinfo before passing to SQL Server — the value is always UTC.
    last_job_naive = last_job.replace(tzinfo=None) if hasattr(last_job, 'tzinfo') and last_job.tzinfo else last_job

    # ── Read from SQL Server (read-only) ─────────────────────────────────────
    try:
        conn_target = connect_target_fn()
        df          = pd.read_sql(_MSDB_QUERY, conn_target, params=[last_job_naive])
        conn_target.close()
    except Exception as e:
        print(f"  JobHistory ingest: msdb query failed ({type(e).__name__}) — skipped")
        return 0

    if df.empty:
        print("  JobHistory ingest: 0 new rows")
        return 0

    rows = df.to_dict("records")

    # ── Write to PostgreSQL repository ───────────────────────────────────────
    inserted = _repo_insert(target_id, rows)

    # ── Advance watermark ────────────────────────────────────────────────────
    if inserted > 0 and "run_date" in df.columns:
        try:
            new_watermark = df["run_date"].max()
            if hasattr(new_watermark, "to_pydatetime"):
                new_watermark = new_watermark.to_pydatetime()
            # Strip tzinfo — last_job_naive is naive; comparison requires same type
            if hasattr(new_watermark, "tzinfo") and new_watermark.tzinfo is not None:
                new_watermark = new_watermark.replace(tzinfo=None)
            if new_watermark and new_watermark > last_job_naive:
                set_watermark(target_id, _INGEST_JOB_SOURCE, new_watermark)
        except Exception:
            pass  # watermark advance failure is non-fatal

    print(f"  JobHistory ingest: {inserted} row(s) inserted")
    return inserted


# ── Query Store metrics ingestion (Part 2) ────────────────────────────────────

_INGEST_QS_SOURCE = "QueryStoreMetrics"

_QS_STATE_SQL = """
SELECT actual_state, actual_state_desc
FROM sys.database_query_store_options;
"""

_QS_QUERY = """
SELECT
    q.query_id,
    CAST(rs.last_execution_time AS DATETIME2(7)) AS execution_time,
    rs.avg_duration      / 1000.0         AS duration_ms,
    rs.avg_cpu_time      / 1000.0         AS cpu_ms,
    rs.avg_logical_io_reads               AS reads,
    p.plan_id
FROM sys.query_store_query         q
JOIN sys.query_store_plan          p  ON q.query_id = p.query_id
JOIN sys.query_store_runtime_stats rs ON p.plan_id  = rs.plan_id
WHERE CAST(rs.last_execution_time AS DATETIME2(7)) > ?
  AND NOT EXISTS (
      SELECT 1 FROM sys.query_store_runtime_stats x
      WHERE x.plan_id = p.plan_id
        AND x.last_execution_time = rs.last_execution_time
        AND x.runtime_stats_id   < rs.runtime_stats_id
  )
"""


def ingest_query_metrics(
    target_id: int,
    connect_target_fn,
) -> int:
    """
    Read Query Store metrics from the monitored SQL Server (read-only) and
    persist new rows into the PostgreSQL repository (write).

    Mirrors usp_Ingest_SQLAgent_JobHistory Part 2:
      1. Read watermark from PostgreSQL (seed to 7 days ago on first run)
      2. Check Query Store state — skip if OFF or ERROR
      3. Connect read-only to SQL Server → query newer than watermark
      4. INSERT rows into public.query_metrics ON CONFLICT DO NOTHING
      5. Advance watermark to max(execution_time) inserted
      6. Return count of rows inserted
    """
    from AI_SQL_Analyzer.data_sources.repository import (
        get_watermark, set_watermark, ingest_query_metrics as _repo_insert,
    )

    # ── Watermark ────────────────────────────────────────────────────────────
    last_qs = get_watermark(target_id, _INGEST_QS_SOURCE)
    if last_qs is None:
        last_qs = datetime.now(timezone.utc) - timedelta(days=7)
        set_watermark(target_id, _INGEST_QS_SOURCE, last_qs)

    # pyodbc does not accept timezone-aware datetimes as query parameters.
    last_qs_naive = last_qs.replace(tzinfo=None) if hasattr(last_qs, 'tzinfo') and last_qs.tzinfo else last_qs

    # ── Query Store state guard ───────────────────────────────────────────────
    try:
        conn_target = connect_target_fn()
        qs_df       = pd.read_sql(_QS_STATE_SQL, conn_target)
        conn_target.close()
        if qs_df.empty or int(qs_df.iloc[0]["actual_state"] or 0) not in (1, 2):
            state_desc = str(qs_df.iloc[0]["actual_state_desc"]) if not qs_df.empty else "UNKNOWN"
            print(f"  QueryMetrics ingest: skipped (Query Store state={state_desc})")
            print("    Enable with: ALTER DATABASE <db> SET QUERY_STORE = ON;")
            return 0
    except Exception as e:
        print(f"  QueryMetrics ingest: state check failed ({type(e).__name__}) — skipped")
        return 0

    # ── Read from SQL Server (read-only) ─────────────────────────────────────
    try:
        conn_target = connect_target_fn()
        df          = pd.read_sql(_QS_QUERY, conn_target, params=[last_qs_naive])
        conn_target.close()
    except Exception as e:
        print(f"  QueryMetrics ingest: query failed ({type(e).__name__}) — skipped")
        return 0

    if df.empty:
        print("  QueryMetrics ingest: 0 new rows")
        return 0

    rows = df.to_dict("records")

    # ── Write to PostgreSQL repository ───────────────────────────────────────
    inserted = _repo_insert(target_id, rows)

    # ── Advance watermark ────────────────────────────────────────────────────
    if inserted > 0 and "execution_time" in df.columns:
        try:
            new_watermark = df["execution_time"].max()
            if hasattr(new_watermark, "to_pydatetime"):
                new_watermark = new_watermark.to_pydatetime()
            # Strip tzinfo — last_qs_naive is naive; comparison requires same type
            if hasattr(new_watermark, "tzinfo") and new_watermark.tzinfo is not None:
                new_watermark = new_watermark.replace(tzinfo=None)
            if new_watermark and new_watermark > last_qs_naive:
                set_watermark(target_id, _INGEST_QS_SOURCE, new_watermark)
        except Exception:
            pass  # watermark advance failure is non-fatal

    print(f"  QueryMetrics ingest: {inserted} row(s) inserted")
    return inserted


# ── Combined ingest entry point (mirrors the stored procedure call) ───────────

def run_ingestion(
    target_id: int,
    connect_target_fn,
) -> dict[str, int]:
    """
    Run both ingestion jobs in sequence.
    Equivalent to EXEC dbo.usp_Ingest_SQLAgent_JobHistory.
    Returns {source: rows_inserted}.
    """
    job_rows = ingest_job_history(target_id, connect_target_fn)
    qs_rows  = ingest_query_metrics(target_id, connect_target_fn)
    print(f"✓ JobHistory:   {job_rows} row(s) inserted")
    print(f"✓ QueryMetrics: {qs_rows} row(s) inserted")
    return {"SQLAgentJobHistory": job_rows, "QueryStoreMetrics": qs_rows}
