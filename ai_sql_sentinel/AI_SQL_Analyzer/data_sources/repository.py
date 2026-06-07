"""
AI_SQL_Analyzer/data_sources/repository.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PostgreSQL Repository — the ONLY module that reads from or writes to the
analyzer's PostgreSQL repository tables.

TWO-CONNECTION MODEL
─────────────────────
  Repository connection  → always PostgreSQL  (this module)
  Target connection      → always SQL Server, read-only  (connections.py)

Every module that previously read from or wrote to a dbo.* table on SQL Server
now calls a function here instead.  SQL Server is never written to by the
analyzer after this migration.

PHASE 1 TARGET CONVENTION
───────────────────────────
Phase 1 supports one monitored target.  ensure_target_registered() derives a
stable target_id from .env (DB_SERVER + DB_NAME) using INSERT ... ON CONFLICT.
All insert functions receive target_id explicitly so the schema is already
multi-target-ready for Phase 2.

SQL DIALECT — all queries in this module use PostgreSQL syntax:
  T-SQL                        PostgreSQL
  ─────────────────────────────────────────
  DATEADD(DAY,-N,x)         →  x - INTERVAL 'N days'
  SYSUTCDATETIME()          →  NOW() AT TIME ZONE 'UTC'
  GETDATE()                 →  NOW()
  SELECT TOP N … ORDER BY   →  SELECT … ORDER BY … LIMIT N
  DATEPART(HOUR, x)         →  EXTRACT(HOUR FROM x)
  ABS(DATEPART(HOUR,x)-h)   →  ABS(EXTRACT(HOUR FROM x) - h)
  DATEDIFF(DAY, a, b)       →  EXTRACT(EPOCH FROM (b-a))/86400
  ? (pyodbc placeholder)    →  %s (psycopg2 placeholder)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Callable, Optional

import pandas as pd
import psycopg2
import psycopg2.extras


# ── Internal helpers ──────────────────────────────────────────────────────────

def _audit() -> logging.Logger:
    logger = logging.getLogger("ops_audit")
    if not logger.handlers:
        h = logging.FileHandler("ops_audit.log")
        h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(h)
        logger.setLevel(logging.INFO)
    return logger


def connect_repository() -> psycopg2.extensions.connection:
    """
    Open a psycopg2 connection to the PostgreSQL repository database.
    Reads PG_HOST, PG_PORT, PG_DATABASE, PG_USER, PG_PASSWORD from environment.
    Raises ConnectionError with a clear message on failure.
    """
    host    = os.getenv("PG_HOST", "localhost")
    sslmode = os.getenv("PG_SSLMODE",
                        "disable" if host in ("localhost", "127.0.0.1") else "require")
    try:
        return psycopg2.connect(
            host     = host,
            port     = int(os.getenv("PG_PORT", "5432")),
            database = os.getenv("PG_DATABASE", "opsinsights_kb"),
            user     = os.getenv("PG_USER", "opsinsights_svc"),
            password = os.getenv("PG_PASSWORD", ""),
            sslmode  = sslmode,
        )
    except psycopg2.Error as exc:
        raise ConnectionError(
            f"PostgreSQL repository connection failed.\n"
            f"host={host} port={os.getenv('PG_PORT','5432')} "
            f"db={os.getenv('PG_DATABASE','opsinsights_kb')} "
            f"user={os.getenv('PG_USER','opsinsights_svc')}\n"
            f"psycopg2: {exc.__class__.__name__}: {exc}"
        ) from None


# ── Target registration ───────────────────────────────────────────────────────

_CACHED_TARGET_ID: Optional[int] = None


def ensure_target_registered() -> int:
    """
    Phase 1: ensure the single monitored target defined in .env is registered
    in public.monitored_targets and return its target_id.

    Uses INSERT ... ON CONFLICT DO UPDATE so this is safe to call on every
    startup.  Result is cached in a module-level variable — subsequent calls
    within the same process cost nothing.
    """
    global _CACHED_TARGET_ID
    if _CACHED_TARGET_ID is not None:
        return _CACHED_TARGET_ID

    host    = os.getenv("DB_SERVER", "localhost").split(",")[0].strip()
    db_name = os.getenv("DB_NAME", "unknown")
    label   = f"{host}/{db_name}"

    conn = connect_repository()
    cur  = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO public.monitored_targets
                (target_name, engine_type, host_or_endpoint, port, database_name,
                 auth_mode, is_active, environment)
            VALUES (%s, 'sqlserver', %s, 1433, %s, %s, TRUE, %s)
            ON CONFLICT (engine_type, host_or_endpoint, port, database_name)
            DO UPDATE SET updated_at = NOW(), is_active = TRUE
            RETURNING target_id;
        """, (
            label, host, db_name,
            os.getenv("DB_AUTH_MODE", "sql"),
            os.getenv("TARGET_ENVIRONMENT", "prod"),
        ))
        row = cur.fetchone()
        conn.commit()
        _CACHED_TARGET_ID = int(row[0])
        return _CACHED_TARGET_ID
    finally:
        conn.close()


# ── Schema validation ─────────────────────────────────────────────────────────

_REQUIRED_TABLES = {
    "monitored_targets", "incidents", "alert_quality",
    "ingestion_watermarks", "job_history", "query_metrics",
    "snapshot_blocking", "snapshot_deadlocks", "snapshot_memory_pressure",
    "snapshot_cpu_pressure", "snapshot_cdc_log_pressure",
    "schema_migrations", "runbooks",
}


def validate_repository_schema() -> None:
    """
    Verify all required repository tables exist in PostgreSQL.
    Replaces the SQL Server validate_schema() / dbo.Incidents column check.
    Raises RuntimeError with actionable message if tables are missing.
    """
    conn = connect_repository()
    try:
        result = pd.read_sql("""
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_type   = 'BASE TABLE';
        """, conn)
        found   = set(result["table_name"].tolist())
        missing = _REQUIRED_TABLES - found
        if missing:
            print(f"❌  Repository missing tables: {sorted(missing)}")
            print("    Run: psql -U opsinsights_admin -f "
                  "database/postgresql/001_repository_schema.sql")
            raise RuntimeError(f"Repository tables missing: {sorted(missing)}")
        print("✅  Repository schema check passed: all required tables present.")
    finally:
        conn.close()


def validate_incidents_columns() -> None:
    """
    Check that public.incidents has the columns added by migrations 005 and 006.
    Called by preflight so operators get actionable messages if migrations
    have not yet been applied.
      005_concurrent_issues.sql  → concurrent_issues JSONB
      006_ai_analysis_raw.sql    → ai_analysis_raw TEXT
    """
    conn = connect_repository()
    try:
        result = pd.read_sql("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name   = 'incidents'
              AND column_name  IN ('concurrent_issues', 'ai_analysis_raw');
        """, conn)
        found = set(result["column_name"].tolist())

        if "concurrent_issues" not in found:
            raise RuntimeError(
                "public.incidents is missing the concurrent_issues column. "
                "Run: psql -U opsinsights_admin -d <neon_db> "
                "-f database/postgresql/005_concurrent_issues.sql"
            )
        if "ai_analysis_raw" not in found:
            raise RuntimeError(
                "public.incidents is missing the ai_analysis_raw column. "
                "Run: psql -U opsinsights_admin -d <neon_db> "
                "-f database/postgresql/006_ai_analysis_raw.sql"
            )
        print("✅  incidents.concurrent_issues and ai_analysis_raw columns present.")
    finally:
        conn.close()


# ── Incidents ─────────────────────────────────────────────────────────────────

def store_incident(
    target_id: int,
    incident_type: str,
    job_name: str,
    current: float,
    baseline: float,
    ai_analysis: str,
    get_model_fn: Callable[[], str],
    event_start: Optional[datetime] = None,
    event_end: Optional[datetime] = None,
    concurrent_issues: Optional[list] = None,
) -> Optional[int]:
    """
    Save an AI diagnosis to public.incidents.
    Returns the new incident id on success, None on failure.
    Works in both AI mode (raw LLM JSON) and --no-ai mode (placeholder JSON).

    concurrent_issues : list of dicts describing issue types that were firing
        at the same time as this incident, e.g.:
        [{"issue_type": "contention_lock_blocking", "job_name": "ETL_Load"},
         {"issue_type": "memory_pressure", "job_name": "MEMORY_PRESSURE"}]
        Stored as JSONB in public.incidents.concurrent_issues.
        Queried by find_historical_patterns() Query 4 to surface co-occurrence
        patterns on future incidents of the same type.

    ai_analysis_raw : the complete model response text stored verbatim alongside
        the parsed structured fields (root_cause, confidence_score, evidence,
        recommended_actions). Allows DBAs to review the full AI reasoning across
        repeated incidents and use high-confidence accumulations as source material
        for runbook authoring — manually, not automatically.
        Safe to store: sanitization happens in build_ai_context() BEFORE the LLM
        call so this text reflects already-sanitized evidence only.
        Added by migration 006_ai_analysis_raw.sql. Column is TEXT (nullable) —
        if the column does not exist yet the INSERT will fail gracefully and log.
    """
    from AI_SQL_Analyzer.persistence.storage import (
        extract_json_object, _validate_ai_response
    )
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        raw    = json.loads(extract_json_object(ai_analysis))
        result = _validate_ai_response(raw)

        concurrent_json = json.dumps(concurrent_issues or [])

        cur.execute("""
            INSERT INTO public.incidents
                (target_id, incident_type, job_name, current_duration, baseline_duration,
                 root_cause, confidence_score, evidence, recommended_actions, ai_model,
                 event_start, event_end, concurrent_issues, ai_analysis_raw)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id;
        """, (
            target_id, incident_type, job_name,
            float(current)  if current  is not None else None,
            float(baseline) if baseline is not None else None,
            result["root_cause"],
            result["confidence"],
            json.dumps(result["evidence"]),
            json.dumps(result["recommended_actions"]),
            get_model_fn(),
            event_start,
            event_end,
            concurrent_json,
            ai_analysis,        # raw model response — safe (post-sanitization output)
        ))
        row    = cur.fetchone()
        new_id = int(row[0]) if row else None
        conn.commit()
        print("✅ AI analysis saved to repository incidents")
        return new_id
    except Exception as e:
        print(f"⚠️  Could not save incident ({type(e).__name__}) — check ops_audit.log")
        _audit().error(
            f"STORE_INCIDENT FAILED | {type(e).__name__} "
            f"| incident={incident_type} | job={job_name}"
        )
        return None
    finally:
        conn.close()


def fetch_recent_incidents(
    target_id: int,
    job_name: str,
    top_n: int = 5,
    lookback_days: int = 7,
) -> pd.DataFrame:
    """
    Pull the last N incidents for the same job.
    Replaces the dbo.Incidents SELECT TOP query in incident_memory.py.
    Returns empty DataFrame on any error.
    """
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT created_at, incident_type, root_cause, confidence_score
            FROM public.incidents
            WHERE target_id  = %s
              AND job_name   = %s
              AND created_at >= NOW() AT TIME ZONE 'UTC' - (%s * INTERVAL '1 day')
            ORDER BY created_at DESC
            LIMIT %s;
        """, conn, params=[target_id, job_name, lookback_days, top_n])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


# ── Alert quality ─────────────────────────────────────────────────────────────

def record_alert_quality(
    target_id: int,
    issue_type: str,
    job_name: str,
    action: str,
    suppression_reason: Optional[str],
    incident_id: Optional[int],
    confidence_score: Optional[float],
    severity_score: Optional[int],
) -> None:
    """
    Insert one row into public.alert_quality.
    Replaces the dbo.AlertQuality INSERT in storage.py.
    Silent on failure — never blocks the detection loop.
    """
    try:
        conn = connect_repository()
        cur  = conn.cursor()
        try:
            cur.execute("""
                INSERT INTO public.alert_quality
                    (target_id, issue_type, job_name, action, suppression_reason,
                     incident_id, confidence_score, severity_score)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s);
            """, (
                target_id, issue_type, job_name or "", action,
                suppression_reason, incident_id, confidence_score, severity_score,
            ))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass  # never block the main detection loop


def update_operator_feedback(
    incident_id: int,
    result: str,
    notes: Optional[str],
) -> int:
    """
    Update operator_feedback on matching alert_quality rows.
    Returns rowcount (0 = no matching row found — caller should INSERT instead).
    """
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        cur.execute("""
            UPDATE public.alert_quality
            SET operator_feedback = %s,
                feedback_notes    = %s
            WHERE incident_id = %s
              AND action       = 'fired';
        """, (result, notes or None, incident_id))
        count = cur.rowcount
        conn.commit()
        return count
    finally:
        conn.close()


def insert_feedback_row(
    target_id: int,
    incident_id: int,
    incident_type: str,
    job_name: str,
    result: str,
    notes: Optional[str],
) -> None:
    """Insert a new feedback row when no existing alert_quality row exists."""
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO public.alert_quality
                (target_id, incident_id, issue_type, job_name, action,
                 operator_feedback, feedback_notes)
            VALUES (%s, %s, %s, %s, 'fired', %s, %s);
        """, (target_id, incident_id, incident_type, job_name or "", result, notes or None))
        conn.commit()
    finally:
        conn.close()


def get_repository_connection_for_quality() -> psycopg2.extensions.connection:
    """
    Return an open psycopg2 connection for quality/metrics.py and feedback.py.
    Callers are responsible for closing it.
    These modules previously received a pyodbc connection; they now receive
    a psycopg2 connection. The query syntax differences are handled inside
    each function using %s placeholders and PostgreSQL SQL.
    """
    return connect_repository()


def fetch_incidents_for_feedback(incident_id: int):
    """Fetch incident details for feedback validation."""
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        cur.execute("""
            SELECT incident_type, job_name, created_at
            FROM public.incidents
            WHERE id = %s;
        """, (incident_id,))
        return cur.fetchone()
    finally:
        conn.close()


def list_recent_incidents_with_quality(days: int) -> pd.DataFrame:
    """List recent incidents with their feedback status for --list output."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT
                i.id            AS incident_id,
                i.incident_type,
                i.job_name,
                i.confidence_score,
                i.created_at,
                aq.operator_feedback
            FROM public.incidents i
            LEFT JOIN public.alert_quality aq
                ON aq.incident_id = i.id AND aq.action = 'fired'
            WHERE i.created_at >= NOW() AT TIME ZONE 'UTC' - (%s * INTERVAL '1 day')
            ORDER BY i.created_at DESC
            LIMIT 50;
        """, conn, params=[days])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


# ── Watermarks ────────────────────────────────────────────────────────────────

def get_watermark(target_id: int, source_name: str) -> Optional[datetime]:
    """
    Return last_ingested_at for a source, or None if not yet seeded.
    Replaces the SELECT from dbo.IngestionWatermark in usp_Ingest_SQLAgent_JobHistory.
    """
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        cur.execute("""
            SELECT last_ingested_at
            FROM public.ingestion_watermarks
            WHERE target_id   = %s
              AND source_name = %s;
        """, (target_id, source_name))
        row = cur.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def set_watermark(target_id: int, source_name: str, watermark: datetime) -> None:
    """
    Upsert the watermark for a source.
    Replaces the UPDATE on dbo.IngestionWatermark.
    """
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO public.ingestion_watermarks
                (target_id, source_name, last_ingested_at, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (target_id, source_name)
            DO UPDATE SET
                last_ingested_at = EXCLUDED.last_ingested_at,
                updated_at       = NOW();
        """, (target_id, source_name, watermark))
        conn.commit()
    finally:
        conn.close()


# ── Job history ingestion (replaces usp_Ingest_SQLAgent_JobHistory Part 1) ────

def ingest_job_history(
    target_id: int,
    rows: list[dict],
) -> int:
    """
    Bulk-insert job history rows from msdb into public.job_history.

    Deduplication: ON CONFLICT (target_id, instance_id) DO NOTHING
    This preserves the exact dedup guarantee of the T-SQL procedure's
    WHERE NOT EXISTS (...instance_id) pattern — atomically in PostgreSQL.

    Each dict must have: instance_id, job_name, run_date, duration_seconds, status.
    Returns count of rows actually inserted.
    """
    if not rows:
        return 0
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO public.job_history
                (target_id, job_name, run_date, duration_seconds, status, instance_id)
            VALUES %s
            ON CONFLICT (target_id, instance_id) DO NOTHING;
            """,
            [
                (
                    target_id,
                    str(r["job_name"]),
                    r["run_date"],
                    int(r["duration_seconds"]) if r["duration_seconds"] is not None else None,
                    str(r["status"]),
                    int(r["instance_id"]),
                )
                for r in rows
            ],
        )
        count = cur.rowcount
        conn.commit()
        return count
    finally:
        conn.close()


def ingest_query_metrics(
    target_id: int,
    rows: list[dict],
) -> int:
    """
    Bulk-insert query metrics rows into public.query_metrics.
    Each dict must have: query_id, execution_time, duration_ms, cpu_ms, reads, plan_id.
    Replaces usp_Ingest_SQLAgent_JobHistory Part 2.
    Returns count of rows inserted.
    """
    if not rows:
        return 0
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO public.query_metrics
                (target_id, query_id, execution_time, duration_ms, cpu_ms, reads, plan_id)
            VALUES %s
            ON CONFLICT DO NOTHING;
            """,
            [
                (
                    target_id,
                    int(r["query_id"]),
                    r["execution_time"],
                    float(r["duration_ms"])  if r["duration_ms"]  is not None else None,
                    float(r["cpu_ms"])       if r["cpu_ms"]       is not None else None,
                    float(r["reads"])        if r["reads"]        is not None else None,
                    int(r["plan_id"]),
                )
                for r in rows
            ],
        )
        count = cur.rowcount
        conn.commit()
        return count
    finally:
        conn.close()


# ── Job history reads (for D1/D3 baselines — replaces dbo.JobHistory reads) ───

def fetch_slow_jobs(target_id: int) -> pd.DataFrame:
    """
    D1 — Find jobs whose recent average duration exceeds 2x their 30-day
    P50 median baseline.

    Baseline window: days -30 to -7
    Recent window:   last 24 hours
    Requires >= 10 baseline runs for statistical stability.

    PostgreSQL translation of the T-SQL CTE in detectors/jobs.py.
    Uses PERCENTILE_CONT (supported natively in PostgreSQL 9.4+) and
    GENERATED ALWAYS AS run_end_date column from the schema.
    """
    conn = connect_repository()
    try:
        return pd.read_sql("""
            WITH params AS (
                SELECT
                    NOW() AT TIME ZONE 'UTC' - INTERVAL '30 days' AS baseline_start,
                    NOW() AT TIME ZONE 'UTC' - INTERVAL '7 days'  AS baseline_end,
                    NOW() AT TIME ZONE 'UTC' - INTERVAL '1 day'   AS recent_start
            ),
            baseline_raw AS (
                SELECT j.job_name, j.duration_seconds
                FROM public.job_history j
                CROSS JOIN params p
                WHERE j.target_id  = %s
                  AND j.run_date  >= p.baseline_start
                  AND j.run_date  <  p.baseline_end
                  AND j.status    = 'Succeeded'
                  AND j.duration_seconds IS NOT NULL
            ),
            baseline_stats AS (
                SELECT DISTINCT
                    job_name,
                    PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY duration_seconds)
                        OVER (PARTITION BY job_name) AS baseline_median_seconds,
                    COUNT(*) OVER (PARTITION BY job_name) AS baseline_runs
                FROM baseline_raw
            ),
            recent_raw AS (
                SELECT
                    j.job_name,
                    j.run_date,
                    j.duration_seconds,
                    j.run_end_date
                FROM public.job_history j
                CROSS JOIN params p
                WHERE j.target_id  = %s
                  AND j.run_date  >= p.recent_start
                  AND j.status    = 'Succeeded'
                  AND j.duration_seconds IS NOT NULL
            ),
            recent_stats AS (
                SELECT
                    job_name,
                    COUNT(*)                                   AS recent_runs,
                    AVG(CAST(duration_seconds AS float))       AS current_duration_seconds,
                    MAX(run_date)                              AS latest_run_date,
                    MAX(run_end_date)                          AS latest_run_end_date
                FROM recent_raw
                GROUP BY job_name
            )
            SELECT
                r.job_name,
                r.latest_run_date                                                    AS run_date,
                r.latest_run_end_date                                                AS run_end_date,
                r.current_duration_seconds                                           AS current_duration,
                b.baseline_median_seconds                                            AS baseline_duration,
                (r.current_duration_seconds * 100.0
                    / NULLIF(b.baseline_median_seconds, 0) - 100)                   AS pct_slower,
                r.recent_runs,
                b.baseline_runs
            FROM recent_stats r
            JOIN baseline_stats b ON b.job_name = r.job_name
            WHERE b.baseline_runs >= 10
              AND r.recent_runs   >= 1
              AND r.current_duration_seconds > b.baseline_median_seconds * 2
            ORDER BY pct_slower DESC;
        """, conn, params=[target_id, target_id])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_trending_jobs(target_id: int) -> pd.DataFrame:
    """
    D3 — Find jobs trending toward failure before crossing the 2x threshold.
    PostgreSQL translation of the T-SQL regression CTE in detectors/jobs.py.
    """
    conn = connect_repository()
    try:
        return pd.read_sql("""
            WITH recent AS (
                SELECT
                    job_name,
                    run_date,
                    duration_seconds,
                    ROW_NUMBER() OVER (PARTITION BY job_name ORDER BY run_date)       AS rn,
                    COUNT(*)     OVER (PARTITION BY job_name)                         AS total_runs,
                    AVG(CAST(duration_seconds AS float)) OVER (PARTITION BY job_name) AS period_avg,
                    LAST_VALUE(duration_seconds) OVER (
                        PARTITION BY job_name
                        ORDER BY run_date
                        ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
                    ) AS latest_duration
                FROM public.job_history
                WHERE target_id  = %s
                  AND run_date  >= NOW() AT TIME ZONE 'UTC' - INTERVAL '14 days'
                  AND status    = 'Succeeded'
                  AND duration_seconds IS NOT NULL
            ),
            slope_calc AS (
                SELECT
                    job_name,
                    total_runs,
                    period_avg,
                    MAX(latest_duration)                              AS latest_duration,
                    SUM(CAST(rn AS float) * CAST(duration_seconds AS float)) AS sum_xy,
                    SUM(CAST(rn AS float))                            AS sum_x,
                    SUM(CAST(duration_seconds AS float))              AS sum_y,
                    SUM(CAST(rn AS float) * CAST(rn AS float))        AS sum_x2
                FROM recent
                GROUP BY job_name, total_runs, period_avg
                HAVING COUNT(*) >= 5
            )
            SELECT
                job_name,
                total_runs                                                  AS run_count,
                period_avg                                                  AS period_avg_seconds,
                latest_duration                                             AS latest_duration_seconds,
                (latest_duration * 100.0 / NULLIF(period_avg, 0) - 100)    AS pct_above_avg,
                (total_runs * sum_xy - sum_x * sum_y)
                    / NULLIF((total_runs * sum_x2 - sum_x * sum_x), 0)     AS slope_seconds_per_run
            FROM slope_calc
            WHERE
                (total_runs * sum_xy - sum_x * sum_y)
                    / NULLIF((total_runs * sum_x2 - sum_x * sum_x), 0) > 0
                AND latest_duration > period_avg * 1.3
                AND latest_duration <= period_avg * 2.0
            ORDER BY slope_seconds_per_run DESC;
        """, conn, params=[target_id])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


# ── Historical patterns (replaces dbo.Incidents queries in correlation.py) ────

def find_historical_patterns(
    target_id: int,
    issue_type: str,
    job_name: str,
    event_start: Optional[datetime],
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    Return (same_job_df, same_type_df, time_of_day_df, cooccurrence_df).

    Query 4 (new) — co-occurrence pattern:
        For past incidents of the same issue_type on this target, aggregate
        which concurrent issue types appeared alongside them most often.
        Returns one row per co-occurring issue_type with a count, so
        correlation.py can surface:
        "3 of the last 4 deadlocks also had contention_lock_blocking active."
    """
    conn = connect_repository()
    tb   = event_start if event_start else datetime.now(timezone.utc)
    try:
        # Query 1: same job + same issue type, last 30 days before event
        q1 = pd.read_sql("""
            SELECT
                created_at,
                root_cause,
                confidence_score,
                EXTRACT(EPOCH FROM (%s - created_at)) / 86400 AS days_ago
            FROM public.incidents
            WHERE target_id     = %s
              AND job_name       = %s
              AND incident_type  = %s
              AND created_at    < %s
            ORDER BY created_at DESC
            LIMIT 5;
        """, conn, params=[tb, target_id, job_name, issue_type, tb])

        # Query 2: same issue type, all jobs, last 30 days
        q2 = pd.read_sql("""
            SELECT job_name, created_at, root_cause
            FROM public.incidents
            WHERE target_id     = %s
              AND incident_type  = %s
              AND created_at    >= %s - INTERVAL '30 days'
              AND created_at    <  %s
            ORDER BY created_at DESC
            LIMIT 10;
        """, conn, params=[target_id, issue_type, tb, tb])

        # Query 3: same job, same hour-of-day (±1 hour), last 30 days
        hour = event_start.hour if event_start else datetime.now().hour
        q3 = pd.read_sql("""
            SELECT incident_type, created_at, root_cause,
                   EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC') AS incident_hour
            FROM public.incidents
            WHERE target_id  = %s
              AND job_name   = %s
              AND ABS(EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC') - %s) <= 1
              AND created_at < %s
            ORDER BY created_at DESC
            LIMIT 5;
        """, conn, params=[target_id, job_name, hour, tb])

        # Query 4: co-occurrence pattern — which issue types most frequently
        # appeared alongside past incidents of this same issue_type.
        # Unnests the concurrent_issues JSONB array and counts by issue_type.
        # total_incidents: how many past incidents of this type were examined.
        # co_count: how many of those had this co-occurring issue type.
        q4 = pd.read_sql("""
            WITH base AS (
                SELECT id, concurrent_issues
                FROM public.incidents
                WHERE target_id    = %s
                  AND incident_type = %s
                  AND created_at   >= %s - INTERVAL '30 days'
                  AND created_at   <  %s
                  AND concurrent_issues IS NOT NULL
                  AND concurrent_issues != '[]'::jsonb
            ),
            total AS (
                SELECT COUNT(*) AS total_incidents FROM base
            ),
            unnested AS (
                SELECT
                    elem->>'issue_type' AS co_issue_type,
                    elem->>'job_name'   AS co_job_name
                FROM base,
                LATERAL jsonb_array_elements(concurrent_issues) AS elem
            )
            SELECT
                co_issue_type,
                COUNT(*)                        AS co_count,
                (SELECT total_incidents FROM total) AS total_incidents
            FROM unnested
            WHERE co_issue_type IS NOT NULL
              AND co_issue_type != %s
            GROUP BY co_issue_type
            ORDER BY co_count DESC
            LIMIT 5;
        """, conn, params=[target_id, issue_type, tb, tb, issue_type])

        return q1, q2, q3, q4
    except Exception:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    finally:
        conn.close()


# ── Snapshot writes (replaces dbo.Snapshot* INSERTs in collect_snapshots.py) ──

def insert_snapshot_blocking(
    target_id: int, snapshot_time: datetime, rows: list[dict]
) -> None:
    if not rows:
        return
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        psycopg2.extras.execute_values(cur, """
            INSERT INTO public.snapshot_blocking
                (target_id, snapshot_time, session_id, blocking_session_id,
                 wait_type, wait_time, status, command, db_name,
                 login_name, host_name, program_name)
            VALUES %s;
        """, [(
            target_id, snapshot_time,
            r["session_id"], r["blocking_session_id"],
            r.get("wait_type"), r.get("wait_time"), r.get("status"),
            r.get("command"), r.get("db_name"),
            r.get("login_name"), r.get("host_name"), r.get("program_name"),
        ) for r in rows])
        conn.commit()
    finally:
        conn.close()


def insert_snapshot_deadlock(
    target_id: int, snapshot_time: datetime,
    deadlock_time: datetime, victim_process_id: Optional[str],
    deadlock_graph: Optional[str], contested_object: Optional[str],
    db_name: Optional[str],
) -> bool:
    """Returns True if inserted, False if duplicate (deadlock_time already stored)."""
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO public.snapshot_deadlocks
                (target_id, snapshot_time, deadlock_time, victim_process_id,
                 deadlock_graph, contested_object, db_name)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (target_id, deadlock_time) DO NOTHING;
        """, (target_id, snapshot_time, deadlock_time, victim_process_id,
              deadlock_graph, contested_object, db_name))
        inserted = cur.rowcount > 0
        conn.commit()
        return inserted
    finally:
        conn.close()


def insert_snapshot_memory(
    target_id: int, snapshot_time: datetime,
    server_memory_pct: int, available_physical_kb: int,
    rows: list[dict],
) -> None:
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        if not rows:
            cur.execute("""
                INSERT INTO public.snapshot_memory_pressure
                    (target_id, snapshot_time, server_memory_pct, available_physical_kb)
                VALUES (%s,%s,%s,%s);
            """, (target_id, snapshot_time, server_memory_pct, available_physical_kb))
        else:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO public.snapshot_memory_pressure
                    (target_id, snapshot_time, server_memory_pct, available_physical_kb,
                     session_id, wait_type, wait_time, total_elapsed_time, cpu_time,
                     requested_memory_kb, granted_memory_kb, required_memory_kb,
                     used_memory_kb, ideal_memory_kb, avg_grant_ms,
                     login_name, host_name, program_name, db_name)
                VALUES %s;
            """, [(
                target_id, snapshot_time, server_memory_pct, available_physical_kb,
                r.get("session_id"), r.get("wait_type"), r.get("wait_time"),
                r.get("total_elapsed_time"), r.get("cpu_time"),
                r.get("requested_memory_kb"), r.get("granted_memory_kb"),
                r.get("required_memory_kb"), r.get("used_memory_kb"),
                r.get("ideal_memory_kb"), r.get("avg_grant_ms"),
                r.get("login_name"), r.get("host_name"),
                r.get("program_name"), r.get("db_name"),
            ) for r in rows])
        conn.commit()
    finally:
        conn.close()


def insert_snapshot_cpu(
    target_id: int, snapshot_time: datetime,
    avg_sql_cpu_pct: float, max_sql_cpu_pct: float, cpu_samples: int,
    rows: list[dict],
) -> None:
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        if not rows:
            cur.execute("""
                INSERT INTO public.snapshot_cpu_pressure
                    (target_id, snapshot_time, avg_sql_cpu_pct, max_sql_cpu_pct, cpu_samples)
                VALUES (%s,%s,%s,%s,%s);
            """, (target_id, snapshot_time, avg_sql_cpu_pct, max_sql_cpu_pct, cpu_samples))
        else:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO public.snapshot_cpu_pressure
                    (target_id, snapshot_time, avg_sql_cpu_pct, max_sql_cpu_pct,
                     cpu_samples, session_id, wait_type, wait_time, cpu_time,
                     total_elapsed_time, logical_reads,
                     login_name, host_name, program_name, db_name)
                VALUES %s;
            """, [(
                target_id, snapshot_time, avg_sql_cpu_pct, max_sql_cpu_pct, cpu_samples,
                r.get("session_id"), r.get("wait_type"), r.get("wait_time"),
                r.get("cpu_time"), r.get("total_elapsed_time"), r.get("logical_reads"),
                r.get("login_name"), r.get("host_name"),
                r.get("program_name"), r.get("db_name"),
            ) for r in rows])
        conn.commit()
    finally:
        conn.close()


def insert_snapshot_cdc(
    target_id: int, snapshot_time: datetime,
    max_avg_write_ms: float, top_stall_db: Optional[str],
    rows: list[dict],
) -> None:
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        if not rows:
            cur.execute("""
                INSERT INTO public.snapshot_cdc_log_pressure
                    (target_id, snapshot_time, max_avg_write_ms, top_stall_db)
                VALUES (%s,%s,%s,%s);
            """, (target_id, snapshot_time, max_avg_write_ms, top_stall_db))
        else:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO public.snapshot_cdc_log_pressure
                    (target_id, snapshot_time, max_avg_write_ms, top_stall_db,
                     scan_start_time, scan_end_time, scan_duration_seconds,
                     command_count, tran_count, scan_status)
                VALUES %s;
            """, [(
                target_id, snapshot_time, max_avg_write_ms, top_stall_db,
                r.get("start_time"), r.get("end_time"),
                r.get("duration_seconds"), r.get("command_count"),
                r.get("tran_count"), r.get("scan_status"),
            ) for r in rows])
        conn.commit()
    finally:
        conn.close()


# ── Snapshot reads (for historical replay — replaces sqlserver_snapshots.py) ──

def fetch_snapshot_blocking(target_id: int, target_date: datetime) -> pd.DataFrame:
    """Replaces get_blocking_evidence_historical()."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT session_id, blocking_session_id, wait_type, wait_time,
                   status, command, db_name, login_name, host_name, program_name
            FROM public.snapshot_blocking
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <  %s + INTERVAL '1 day'
            ORDER BY snapshot_time DESC, wait_time DESC;
        """, conn, params=[target_id, target_date, target_date])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_snapshot_deadlocks(target_id: int, target_date: datetime) -> pd.DataFrame:
    """Replaces get_deadlock_evidence_historical()."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT
                deadlock_time     AS event_time,
                victim_process_id AS victim_process,
                deadlock_graph    AS deadlock_graph_xml,
                contested_object,
                db_name
            FROM public.snapshot_deadlocks
            WHERE target_id    = %s
              AND deadlock_time >= %s
              AND deadlock_time <  %s + INTERVAL '1 day'
            ORDER BY deadlock_time DESC;
        """, conn, params=[target_id, target_date, target_date])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_snapshot_memory(target_id: int, target_date: datetime) -> pd.DataFrame:
    """Replaces get_memory_pressure_evidence_historical()."""
    conn = connect_repository()
    try:
        df = pd.read_sql("""
            SELECT session_id, wait_type, wait_time, cpu_time, total_elapsed_time,
                   requested_memory_kb, granted_memory_kb, required_memory_kb,
                   used_memory_kb, ideal_memory_kb, avg_grant_ms,
                   login_name, host_name, program_name, db_name,
                   server_memory_pct, available_physical_kb
            FROM public.snapshot_memory_pressure
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <  %s + INTERVAL '1 day'
              AND session_id IS NOT NULL
            ORDER BY snapshot_time DESC, wait_time DESC;
        """, conn, params=[target_id, target_date, target_date])
        meta = pd.read_sql("""
            SELECT server_memory_pct, available_physical_kb, avg_grant_ms
            FROM public.snapshot_memory_pressure
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <  %s + INTERVAL '1 day'
            ORDER BY snapshot_time DESC LIMIT 1;
        """, conn, params=[target_id, target_date, target_date])
        if len(meta) > 0:
            df.attrs["avg_grant_ms"] = float(meta.iloc[0].get("avg_grant_ms") or 0.0)
        else:
            df.attrs["avg_grant_ms"] = 0.0
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_snapshot_cpu(target_id: int, target_date: datetime) -> pd.DataFrame:
    """Replaces get_cpu_pressure_evidence_historical()."""
    conn = connect_repository()
    try:
        df = pd.read_sql("""
            SELECT session_id, wait_type, wait_time, cpu_time, total_elapsed_time,
                   logical_reads, login_name, host_name, program_name, db_name,
                   avg_sql_cpu_pct, max_sql_cpu_pct, cpu_samples
            FROM public.snapshot_cpu_pressure
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <  %s + INTERVAL '1 day'
            ORDER BY snapshot_time DESC, cpu_time DESC;
        """, conn, params=[target_id, target_date, target_date])
        meta = pd.read_sql("""
            SELECT avg_sql_cpu_pct, max_sql_cpu_pct, cpu_samples
            FROM public.snapshot_cpu_pressure
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <  %s + INTERVAL '1 day'
            ORDER BY snapshot_time DESC LIMIT 1;
        """, conn, params=[target_id, target_date, target_date])
        if len(meta) > 0:
            df.attrs["avg_sql_cpu_pct"] = float(meta.iloc[0]["avg_sql_cpu_pct"] or 0)
            df.attrs["max_sql_cpu_pct"] = float(meta.iloc[0]["max_sql_cpu_pct"] or 0)
            df.attrs["cpu_samples"]     = int(meta.iloc[0]["cpu_samples"] or 0)
        else:
            df.attrs["avg_sql_cpu_pct"] = 0.0
            df.attrs["max_sql_cpu_pct"] = 0.0
            df.attrs["cpu_samples"]     = 0
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_snapshot_cdc(target_id: int, target_date: datetime) -> pd.DataFrame:
    """Replaces get_cdc_log_pressure_evidence_historical()."""
    conn = connect_repository()
    try:
        df = pd.read_sql("""
            SELECT
                scan_start_time      AS start_time,
                scan_end_time        AS end_time,
                scan_duration_seconds AS duration_seconds,
                command_count, tran_count, scan_status,
                max_avg_write_ms, top_stall_db, snapshot_time
            FROM public.snapshot_cdc_log_pressure
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <  %s + INTERVAL '1 day'
              AND scan_status IS NOT NULL
            ORDER BY snapshot_time DESC, scan_start_time DESC;
        """, conn, params=[target_id, target_date, target_date])
        summary = pd.read_sql("""
            SELECT max_avg_write_ms, top_stall_db
            FROM public.snapshot_cdc_log_pressure
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <  %s + INTERVAL '1 day'
            ORDER BY snapshot_time DESC LIMIT 1;
        """, conn, params=[target_id, target_date, target_date])
        if len(summary) > 0:
            df.attrs["max_avg_write_ms"] = float(summary.iloc[0]["max_avg_write_ms"] or 0.0)
            df.attrs["top_stall_db"]     = str(summary.iloc[0]["top_stall_db"] or "unknown")
        else:
            df.attrs["max_avg_write_ms"] = 0.0
            df.attrs["top_stall_db"]     = "unknown"
        df.attrs["top_stall_ms"]  = 0.0
        df.attrs["log_io_detail"] = []
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


# ── Snapshot reads for correlation (dbo.SnapshotBlocking in get_blocking_for_window) ──

def fetch_blocking_for_window(
    target_id: int,
    event_start_utc: datetime,
    event_end_utc: datetime,
) -> pd.DataFrame:
    """
    Return blocking snapshots within a job's time window.
    Replaces the dbo.SnapshotBlocking query in correlation.get_blocking_for_window().
    """
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT session_id, blocking_session_id, wait_type, wait_time,
                   status, command, db_name, login_name, host_name, program_name
            FROM public.snapshot_blocking
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <= %s
            ORDER BY wait_time DESC;
        """, conn, params=[target_id, event_start_utc, event_end_utc])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


# ── Quality metrics reads (for metrics.py — replaces dbo.AlertQuality reads) ──

def fetch_quality_action_counts(
    target_id: int, cutoff: datetime
) -> pd.DataFrame:
    """Suppression rate computation."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT action, COUNT(*) AS cnt
            FROM public.alert_quality
            WHERE target_id   = %s
              AND recorded_at >= %s
            GROUP BY action;
        """, conn, params=[target_id, cutoff])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_quality_confidence(
    target_id: int, cutoff: datetime
) -> pd.DataFrame:
    """Mean confidence computation."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT issue_type, confidence_score
            FROM public.alert_quality
            WHERE target_id       = %s
              AND action          = 'fired'
              AND confidence_score IS NOT NULL
              AND recorded_at     >= %s;
        """, conn, params=[target_id, cutoff])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_quality_precision(
    target_id: int, cutoff: datetime
) -> pd.DataFrame:
    """Precision computation (requires operator feedback)."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT operator_feedback, COUNT(*) AS cnt
            FROM public.alert_quality
            WHERE target_id         = %s
              AND operator_feedback IS NOT NULL
              AND recorded_at       >= %s
            GROUP BY operator_feedback;
        """, conn, params=[target_id, cutoff])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_repeat_offenders(
    target_id: int, cutoff: datetime, threshold: int
) -> pd.DataFrame:
    """Repeat offender computation."""
    conn = connect_repository()
    try:
        return pd.read_sql(f"""
            SELECT
                job_name,
                incident_type          AS issue_type,
                COUNT(*)               AS count,
                MAX(created_at)        AS last_fired
            FROM public.incidents
            WHERE target_id  = %s
              AND job_name   IS NOT NULL
              AND created_at >= %s
            GROUP BY job_name, incident_type
            HAVING COUNT(*) > {int(threshold)}
            ORDER BY count DESC;
        """, conn, params=[target_id, cutoff])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_detector_activity(
    target_id: int, cutoff: datetime
) -> pd.DataFrame:
    """Detector activity count from alert_quality."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT issue_type, COUNT(*) AS cnt
            FROM public.alert_quality
            WHERE target_id  = %s
              AND action      = 'fired'
              AND recorded_at >= %s
            GROUP BY issue_type;
        """, conn, params=[target_id, cutoff])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_incidents_confidence_fallback(
    target_id: int, cutoff: datetime
) -> pd.DataFrame:
    """Fallback confidence read from incidents when alert_quality absent."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT incident_type, confidence_score
            FROM public.incidents
            WHERE target_id       = %s
              AND confidence_score IS NOT NULL
              AND created_at       >= %s;
        """, conn, params=[target_id, cutoff])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def fetch_incidents_activity_fallback(
    target_id: int, cutoff: datetime
) -> pd.DataFrame:
    """Fallback activity count from incidents when alert_quality absent."""
    conn = connect_repository()
    try:
        return pd.read_sql("""
            SELECT incident_type, COUNT(*) AS cnt
            FROM public.incidents
            WHERE target_id  = %s
              AND created_at >= %s
            GROUP BY incident_type;
        """, conn, params=[target_id, cutoff])
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


# ── Retention / cleanup (replaces cleanup_snapshots.sql T-SQL) ───────────────

def purge_old_snapshots(
    target_id: int,
    snapshot_retention_days: int = 30,
    incident_retention_days: int = 90,
) -> dict[str, int]:
    """
    Delete old repository rows beyond retention windows.
    Replaces cleanup_snapshots.sql (T-SQL batched DELETE loops).
    Batching is not needed in PostgreSQL for typical sizes, but a single
    DELETE per table is safe for up to millions of rows with the index on
    snapshot_time / created_at.
    Returns {table_name: rows_deleted}.
    """
    conn    = connect_repository()
    cur     = conn.cursor()
    deleted = {}
    snap_cutoff = f"NOW() AT TIME ZONE 'UTC' - INTERVAL '{snapshot_retention_days} days'"
    inc_cutoff  = f"NOW() AT TIME ZONE 'UTC' - INTERVAL '{incident_retention_days} days'"
    try:
        for table in [
            "snapshot_blocking", "snapshot_deadlocks",
            "snapshot_memory_pressure", "snapshot_cpu_pressure",
            "snapshot_cdc_log_pressure",
        ]:
            col = "deadlock_time" if table == "snapshot_deadlocks" else "snapshot_time"
            cur.execute(
                f"DELETE FROM public.{table} WHERE target_id = %s AND {col} < {snap_cutoff};",
                (target_id,)
            )
            deleted[table] = cur.rowcount

        cur.execute(
            f"DELETE FROM public.incidents WHERE target_id = %s AND created_at < {inc_cutoff};",
            (target_id,)
        )
        deleted["incidents"] = cur.rowcount
        conn.commit()
        return deleted
    except Exception as e:
        conn.rollback()
        _audit().error(f"PURGE_SNAPSHOTS FAILED | {type(e).__name__}")
        return {}
    finally:
        conn.close()


# ── Phase 2: Multi-engine target registration ─────────────────────────────────
# These functions replace the single-target ensure_target_registered() pattern.
# target_id is resolved ONCE in main() and passed explicitly to all callers.
# No function below main() calls ensure_target_registered() for a new engine.

def ensure_target_registered_from_ctx(ctx: "TargetContext") -> int:
    """
    Register (or update) the monitored target described by ctx in
    public.monitored_targets using the CORRECTED 4-column unique key:
        engine_type + host_or_endpoint + port + database_name

    This replaces the 2-column key (host_or_endpoint, database_name) that
    caused silent collisions when the same host+database was registered for
    two different engines.

    Sets ctx.target_id and all capability flags from the returned row.
    Returns the stable target_id (same value on every subsequent call for
    the same engine+host+port+database combination).

    Called ONCE in main() — result stored in ctx.target_id for the process
    lifetime. No other function should call ensure_target_registered() for
    an engine that is not sqlserver (the legacy function only supports
    the SQL Server path).
    """
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO public.monitored_targets
                (target_name, engine_type, host_or_endpoint, port,
                 database_name, auth_mode, is_active, environment,
                 supports_agent_jobs, supports_cdc,
                 supports_deadlock_capture, supports_replication)
            VALUES (%s, %s, %s, %s, %s, 'sql', TRUE, %s,
                    %s, %s, %s, %s)
            ON CONFLICT (engine_type, host_or_endpoint, port, database_name)
            DO UPDATE SET
                target_name = EXCLUDED.target_name,
                updated_at  = NOW(),
                is_active   = TRUE
            RETURNING
                target_id,
                supports_agent_jobs,
                supports_cdc,
                supports_deadlock_capture,
                supports_replication;
        """, (
            ctx.label,
            ctx.engine,
            ctx.host,
            ctx.port,
            ctx.database,
            os.getenv("TARGET_ENVIRONMENT", "prod"),
            ctx.engine == "sqlserver",   # supports_agent_jobs
            False,                        # supports_cdc (set manually if needed)
            True,                         # supports_deadlock_capture
            ctx.engine == "postgresql",  # supports_replication
        ))
        row = cur.fetchone()
        conn.commit()

        # Store into context so callers can use ctx.target_id
        ctx.target_id                 = int(row[0])
        ctx.supports_agent_jobs       = bool(row[1])
        ctx.supports_cdc              = bool(row[2])
        ctx.supports_deadlock_capture = bool(row[3])
        ctx.supports_replication      = bool(row[4])

        return ctx.target_id
    finally:
        conn.close()


# ── Phase 2: Replication lag snapshot writes ──────────────────────────────────

def insert_snapshot_replication_lag(
    target_id: int,
    snapshot_time: datetime,
    max_lag_bytes: int,
    max_lag_seconds: float,
    has_sync_replica: bool,
    inactive_slot_count: int,
    replica_count: int,
    rows: list[dict],
) -> None:
    """
    Write WAL replication lag snapshot to public.snapshot_replication_lag.

    Called by collect_snapshots.py for PostgreSQL targets.
    Each dict in rows may contain per-replica or per-slot fields.
    If rows is empty, writes a sentinel row with only the scalar summary
    (so historical replay knows a snapshot was taken, even with no replicas).

    Requires migration 004_create_snapshot_replication_lag.sql to be applied.
    """
    conn = connect_repository()
    cur  = conn.cursor()
    try:
        if not rows:
            # Sentinel row — snapshot taken but no replicas/slots found
            cur.execute("""
                INSERT INTO public.snapshot_replication_lag
                    (target_id, snapshot_time, max_lag_bytes, max_lag_seconds,
                     has_sync_replica, inactive_slot_count, replica_count)
                VALUES (%s, %s, %s, %s, %s, %s, %s);
            """, (target_id, snapshot_time, max_lag_bytes, max_lag_seconds,
                  has_sync_replica, inactive_slot_count, replica_count))
        else:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO public.snapshot_replication_lag
                    (target_id, snapshot_time,
                     replica_name, replica_host, replication_state, sync_state,
                     replay_lag_bytes, replay_lag_seconds,
                     slot_name, slot_active, retained_wal_bytes, slot_health,
                     max_lag_bytes, max_lag_seconds, has_sync_replica,
                     inactive_slot_count, replica_count)
                VALUES %s;
            """, [(
                target_id, snapshot_time,
                r.get("replica_name"), r.get("replica_host"),
                r.get("replication_state"), r.get("sync_state"),
                r.get("replay_lag_bytes"), r.get("replay_lag_seconds"),
                r.get("slot_name"), r.get("slot_active"),
                r.get("retained_wal_bytes"), r.get("slot_health"),
                max_lag_bytes, max_lag_seconds, has_sync_replica,
                inactive_slot_count, replica_count,
            ) for r in rows])
        conn.commit()
    finally:
        conn.close()


# ── Phase 2: Replication lag snapshot reads ───────────────────────────────────

def fetch_snapshot_replication_lag(
    target_id: int, target_date: datetime
) -> "pd.DataFrame":
    """
    Historical replay: return WAL replication lag for a specific date.

    Returns DataFrame with columns matching get_pg_wal_replication_evidence()
    output schema including attrs: max_lag_bytes, max_lag_seconds,
    inactive_slot_count, replica_count, has_sync_replica.
    """
    conn = connect_repository()
    try:
        df = pd.read_sql("""
            SELECT
                replica_name, replica_host, replication_state, sync_state,
                replay_lag_bytes, replay_lag_seconds,
                slot_name, slot_active, retained_wal_bytes, slot_health,
                max_lag_bytes, max_lag_seconds, has_sync_replica,
                inactive_slot_count, replica_count
            FROM public.snapshot_replication_lag
            WHERE target_id    = %s
              AND snapshot_time >= %s
              AND snapshot_time <  %s + INTERVAL '1 day'
            ORDER BY snapshot_time DESC;
        """, conn, params=[target_id, target_date, target_date])

        # Attach summary attrs for pattern detection
        if len(df) > 0:
            df.attrs["max_lag_bytes"]       = int(df["max_lag_bytes"].max() or 0)
            df.attrs["max_lag_seconds"]     = float(df["max_lag_seconds"].max() or 0)
            df.attrs["inactive_slot_count"] = int(df["inactive_slot_count"].max() or 0)
            df.attrs["replica_count"]       = int(df["replica_count"].max() or 0)
            df.attrs["has_sync_replica"]    = bool(df["has_sync_replica"].any())
        else:
            df.attrs["max_lag_bytes"]       = 0
            df.attrs["max_lag_seconds"]     = 0.0
            df.attrs["inactive_slot_count"] = 0
            df.attrs["replica_count"]       = 0
            df.attrs["has_sync_replica"]    = False

        return df
    except Exception:
        empty = pd.DataFrame()
        empty.attrs["max_lag_bytes"]       = 0
        empty.attrs["max_lag_seconds"]     = 0.0
        empty.attrs["inactive_slot_count"] = 0
        empty.attrs["replica_count"]       = 0
        empty.attrs["has_sync_replica"]    = False
        return empty
    finally:
        conn.close()
