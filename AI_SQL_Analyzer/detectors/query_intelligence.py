"""
AI_SQL_Analyzer/detectors/query_intelligence.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detector 9: Query Intelligence — Missing Indexes, Plan Instability,
             High-Impact Statements, and Index Pressure (Signal D)

WHAT THIS DETECTOR ANSWERS
---------------------------
The existing 8 detectors answer "what is failing RIGHT NOW".
This detector answers: "what SHOULD we fix so these problems stop recurring?"

  Signal A — High-impact missing indexes (SQL Server)
    Uses the correct Microsoft formula:
      avg_total_user_cost × avg_user_impact × (seeks + scans) / 100
    The AI decides: add the index, or rewrite the query.

  Signal B — Plan instability (3+ plans, >10× variance in last 7 days)
    Requires Query Store. The inner subquery aggregates per plan_id for the
    7-day window first — cross-plan variance reflects current behaviour only.

  Signal C — High-cost queries (>HIGH_AVG_READS avg logical reads/exec)
    Only fires when at least one query genuinely exceeds the threshold.
    A healthy, well-indexed server will not trigger this signal.

  Signal D — Index pressure: unused high-cost indexes on write-heavy tables
    SQL Server: calls get_index_pressure_evidence_sqlserver() from
      index_pressure.py. Returns indexes where user_updates > 0 and
      read_activity = 0 on tables with 100k+ rows, 100MB+ index size,
      50k+ write operations, scored 0-100 (confidence >= 60 to surface).

    Why Signal D belongs here, not as a separate detector:
      - Both missing (Signal A) and oversaturated (Signal D) indexes are
        structural technical debt, not real-time incidents.
      - A table with both a missing AND oversaturated index must produce ONE
        AI analysis so the recommendation is consolidated: "add this index,
        remove these three." Two separate incidents split the AI's view.
      - The suppression system, runbook retrieval, and AI prompt all work
        better with one combined incident per table cluster.
      - Signal D alone (no Signal A/B/C) still fires D9 — any qualifying
        index pressure candidate triggers the detector.

BUGS FIXED (v3.3.1)
-------------------
  Bug 1 — Signal A: LEFT JOIN dm_exec_cached_plans had no link predicate —
    near-Cartesian product on busy servers. Fix: removed join entirely.

  Bug 2 — Signal A: impact formula omitted avg_total_user_cost.
    Fix: avg_total_user_cost × avg_user_impact × (seeks+scans) / 100.
    Threshold recalibrated from 1,000,000 → 100,000.

  Bug 3 — Signal B: joined query_store_runtime_stats directly, inflating
    variance with stale historical intervals.
    Fix: inner subquery aggregates per plan_id for 7-day window first.

  Bug 4 — Signal C: SELECT TOP (?) is invalid T-SQL.
    Fix: SELECT TOP 10 (literal). Also added WHERE avg_logical_reads >
    HIGH_AVG_READS — Signal C was previously permanently noisy.

THRESHOLDS
----------
  MISSING_INDEX_IMPACT_THRESHOLD    = 100_000   (correct formula, recalibrated)
  MIN_TABLE_ROWS_FOR_INDEX          = 1_000     (suppress Signal A on tiny tables)
  PLAN_COUNT_THRESHOLD              = 3
  PLAN_VARIANCE_THRESHOLD           = 10.0
  HIGH_AVG_READS                    = 50_000    (logical reads per execution)
  TOP_RESOURCE_QUERIES              = 10
  MIN_EXECUTIONS_FOR_STATS          = 5
  STALE_STATS_MOD_PCT_THRESHOLD     = 10.0      (Signal E: >= 10% modifications)
  STALE_STATS_HOURS_THRESHOLD       = 24        (Signal E: not updated in 24h)
  STALE_STATS_MIN_ROWS              = 10_000    (Signal E: skip trivially small tables)
  MIN_IMPLICIT_CONVERT_EXECUTIONS   = 10        (Signal F: minimum executions to surface)
  SAMPLED_STATS_MIN_ROWS            = 100_000   (Signal G: large tables where sample drift matters)
  SAMPLED_STATS_MAX_SAMPLE_PCT      = 5.0       (Signal G: low sample rate threshold)
  SAMPLED_STATS_AVG_RANGE_RATIO     = 2.0       (Signal G: avg_range_rows > eq_rows * ratio = anomaly)
  SAMPLED_STATS_MIN_STEPS           = 5         (Signal G: skip statistics with too few histogram steps)

  Signal D thresholds live in index_pressure.py:
    MIN_TABLE_ROWS          = 100_000
    MIN_INDEX_SIZE_MB       = 100
    MIN_WRITES_FOR_OVERHEAD = 50_000
    CONFIDENCE_THRESHOLD    = 60

CARDINALITY NOTE (Signal A)
---------------------------
  Signal A joins sys.columns and sys.stats/sys.stats_columns to surface
  per-column density as a selectivity proxy. Columns with high density
  (>= 0.10, meaning <= 10 distinct values per 100 rows — low cardinality
  like status/gender/boolean) are flagged with a cardinality_warning in
  the evidence. The AI uses this to avoid recommending an index on a column
  SQL Server will ignore due to poor selectivity.

SMALL TABLE SUPPRESSION (Signal A)
-----------------------------------
  Signal A is suppressed for tables with fewer than MIN_TABLE_ROWS_FOR_INDEX
  rows. An index on a small table costs nothing and SQL Server will often
  choose a table scan anyway. Only indexes on tables large enough to make
  a meaningful difference in execution plans are surfaced.

STALE STATISTICS — Signal E
----------------------------
  Uses sys.dm_db_stats_properties to detect tables with modification_counter
  >= STALE_STATS_MOD_PCT_THRESHOLD % of rows AND not updated in
  STALE_STATS_HOURS_THRESHOLD hours. Stale statistics cause wrong cardinality
  estimates → wrong join order → wrong memory grants → plan regressions.

  PERMISSION NOTE: sys.dm_db_stats_properties requires the login to have
  SELECT permission on the statistics columns of the object, or to be a member
  of sysadmin, db_owner, or db_ddladmin. It silently returns empty rowsets for
  objects the login cannot access — graceful, not fatal. The function is safe
  to call via CROSS APPLY; it will simply skip inaccessible objects.
  Ensure opsinsights_svc has GRANT VIEW DATABASE STATE on the monitored database
  to maximise coverage.

IMPLICIT CONVERSION WARNINGS — Signal F
-----------------------------------------
  Queries sys.query_store_plan XML for PlanAffectingConvert warnings using
  TRY_CAST to XML and the .exist() guard before .value() to avoid XML parse
  errors. Implicit conversions prevent index seeks — adding an index does NOT
  fix them. They require data type alignment in the application or schema.
  Query Store must be enabled for Signal F; silently skipped otherwise.

SAMPLED STATISTICS QUALITY — Signal G
---------------------------------------
  Detects statistics that are RECENTLY UPDATED but STRUCTURALLY MISLEADING
  because the sample rate was too low to accurately represent the distinct
  distribution — a different failure mode from Signal E (stale statistics).

  Grounded in the asymmetric extrapolation behaviour documented in:
  "Asymmetric Extrapolation in SQL Server Sampled Statistics Generation"
  (github.com/clunn7363-dev/sql-server-sampled-statistics-asymmetry)

  Root cause: SQL Server scales EQ_ROWS (point estimates) by rows/rows_sampled
  but does NOT scale DISTINCT_RANGE_ROWS. As sampling rates fall with table
  growth, AVG_RANGE_ROWS inflates while the true per-value frequency stays
  constant. This causes plan degradation on organically grown tables even when
  statistics appear current.

  Detection: reads sys.dm_db_stats_histogram CROSS APPLY sys.dm_db_stats_properties
  to find statistics objects where:
    1. rows_sampled / rows < SAMPLED_STATS_MAX_SAMPLE_PCT (low sample rate)
    2. MAX(average_range_rows) > MAX(equal_rows) * SAMPLED_STATS_AVG_RANGE_RATIO
       (histogram anomaly — average range estimate suspiciously high relative
       to point estimate; described as "high-risk anomaly" per validator review,
       NOT "mathematically impossible" — factor of 2 avoids false positives)
    3. COUNT(step_number) >= SAMPLED_STATS_MIN_STEPS (enough steps to be meaningful)
    4. Guarded by EXISTS(dm_db_partition_stats) to avoid assertion errors on
       SQL Server 2016 SP1 CU2+ with rowversion/string edge cases

  AVAILABILITY: sys.dm_db_stats_histogram requires SQL Server 2016 SP1 CU2+
  (KB3204804). Silently skipped on earlier builds via try/except.

  PERMISSION NOTE: Same as Signal E — SELECT on statistics columns or
  db_owner/db_ddladmin/sysadmin. Silent empty rowset if login lacks access.

  Fix path: UPDATE STATISTICS <table> <stats_name> WITH FULLSCAN
  This is different from Signal E: Signal E statistics are stale (data changed).
  Signal G statistics are current but sampled too sparsely. FULLSCAN resolves
  both, but Signal G should be investigated even when modification_counter is low.
"""

from __future__ import annotations

import pandas as pd

# ── Thresholds ────────────────────────────────────────────────────────────────
MISSING_INDEX_IMPACT_THRESHOLD  = 100_000   # Bug 2 fix: correct formula, recalibrated
MIN_TABLE_ROWS_FOR_INDEX        = 1_000     # suppress Signal A on tiny tables
PLAN_COUNT_THRESHOLD            = 3
PLAN_VARIANCE_THRESHOLD         = 10.0
HIGH_AVG_READS                  = 50_000    # Signal C threshold — avg logical reads/exec
TOP_RESOURCE_QUERIES            = 10
MIN_EXECUTIONS_FOR_STATS        = 5
STALE_STATS_MOD_PCT_THRESHOLD   = 10.0     # Signal E: >= 10% row modifications
STALE_STATS_HOURS_THRESHOLD     = 24       # Signal E: not updated in last 24 hours
STALE_STATS_MIN_ROWS            = 10_000   # Signal E: skip trivially small tables
MIN_IMPLICIT_CONVERT_EXECUTIONS = 10       # Signal F: minimum executions to surface
SAMPLED_STATS_MIN_ROWS          = 100_000  # Signal G: large tables where sample drift matters
SAMPLED_STATS_MAX_SAMPLE_PCT    = 5.0      # Signal G: sample rate below this is low
SAMPLED_STATS_AVG_RANGE_RATIO   = 2.0      # Signal G: avg_range_rows > eq_rows * ratio = anomaly
SAMPLED_STATS_MIN_STEPS         = 5        # Signal G: skip stats with too few histogram steps


def detect_query_intelligence_pattern(
    missing_idx_df:           pd.DataFrame,
    plan_instability_df:      pd.DataFrame,
    top_resource_df:          pd.DataFrame,
    index_pressure_df:        pd.DataFrame = None,   # Signal D — backward-compatible default
    stale_stats_df:           pd.DataFrame = None,   # Signal E — backward-compatible default
    implicit_convert_df:      pd.DataFrame = None,   # Signal F — backward-compatible default
    sampled_stats_quality_df: pd.DataFrame = None,   # Signal G — backward-compatible default
) -> bool:
    """
    Returns True if any signal crosses its threshold.

    Signal A: any rows (SQL WHERE clause already filters by threshold)
    Signal B: any rows (SQL HAVING clause already filters by thresholds)
    Signal C: Bug 4 fix — only fires when avg_logical_reads > HIGH_AVG_READS,
              NOT merely because plan cache has any entries.
    Signal D: delegates to detect_index_pressure_pattern() from index_pressure.py.
              Returns False when index_pressure_df is None (backward compatible).
    Signal E: any rows with modification_counter >= STALE_STATS_MOD_PCT_THRESHOLD%
              and hours_since_update > STALE_STATS_HOURS_THRESHOLD.
              Returns False when stale_stats_df is None (backward compatible).
    Signal F: any rows with PlanAffectingConvert warnings and >= MIN_IMPLICIT_CONVERT_EXECUTIONS.
              Returns False when implicit_convert_df is None (backward compatible).
    Signal G: any rows where statistics have low sample rate AND histogram anomaly
              (avg_range_rows > eq_rows * SAMPLED_STATS_AVG_RANGE_RATIO).
              Returns False when sampled_stats_quality_df is None (backward compatible).
    """
    has_missing_indexes = (
        missing_idx_df is not None and len(missing_idx_df) > 0
    )
    has_plan_instability = (
        plan_instability_df is not None and len(plan_instability_df) > 0
    )
    has_expensive_queries = False
    if top_resource_df is not None and len(top_resource_df) > 0:
        if "avg_logical_reads" in top_resource_df.columns:
            has_expensive_queries = bool(
                (top_resource_df["avg_logical_reads"] > HIGH_AVG_READS).any()
            )

    # Signal D — index pressure (unused high-cost indexes on write-heavy tables)
    # Delegated to index_pressure.py so scoring logic stays in one place.
    # Returns False when index_pressure_df is None — no behaviour change for
    # callers that do not yet pass Signal D data.
    has_index_pressure = False
    if index_pressure_df is not None:
        from AI_SQL_Analyzer.detectors.index_pressure import detect_index_pressure_pattern
        has_index_pressure = detect_index_pressure_pattern(index_pressure_df)

    # Signal E — stale statistics
    has_stale_stats = (
        stale_stats_df is not None and len(stale_stats_df) > 0
    )

    # Signal F — implicit conversion warnings in Query Store plans
    has_implicit_conversions = (
        implicit_convert_df is not None and len(implicit_convert_df) > 0
    )

    # Signal G — sampled statistics quality anomaly
    has_sampled_stats_anomaly = (
        sampled_stats_quality_df is not None and len(sampled_stats_quality_df) > 0
    )

    return (has_missing_indexes or has_plan_instability
            or has_expensive_queries or has_index_pressure
            or has_stale_stats or has_implicit_conversions
            or has_sampled_stats_anomaly)


def get_query_intelligence_evidence(db_password: str) -> dict[str, pd.DataFrame]:
    """
    Collect all seven evidence DataFrames for SQL Server D9.

    Returns dict with keys:
        "missing_indexes"       — Signal A: high-impact missing index DMV
        "plan_instability"      — Signal B: Query Store plan variance
        "top_resource"          — Signal C: high-read queries from dm_exec_query_stats
        "index_pressure"        — Signal D: unused high-cost indexes (index_pressure.py)
        "stale_stats"           — Signal E: tables with stale statistics
        "implicit_conversions"  — Signal F: Query Store plans with PlanAffectingConvert
        "sampled_stats_quality" — Signal G: low-sample histogram anomaly

    Never raises — all errors caught and logged to stdout.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    empty = {
        "missing_indexes":       pd.DataFrame(),
        "plan_instability":      pd.DataFrame(),
        "top_resource":          pd.DataFrame(),
        "index_pressure":        pd.DataFrame(),        # Signal D
        "stale_stats":           pd.DataFrame(),        # Signal E
        "implicit_conversions":  pd.DataFrame(),        # Signal F
        "sampled_stats_quality": pd.DataFrame(),        # Signal G
    }

    try:
        conn = connect_to_sql_server(db_password)
    except Exception as e:
        print(f"⚠️  query_intelligence: DB connection failed: {e}")
        return empty

    result = dict(empty)

    # ── Signal A: High-impact missing indexes ─────────────────────────────────
    # Bug 1 fix: removed LEFT JOIN to dm_exec_cached_plans (no link predicate).
    # Bug 2 fix: correct formula includes avg_total_user_cost.
    # Enhancement: sys.partitions row count filter (MIN_TABLE_ROWS_FOR_INDEX)
    #   suppresses tiny-table recommendations at the database level.
    # Enhancement: sys.stats + sys.stats_columns density join surfaces column
    #   cardinality. High density (>= 0.10) = low cardinality = SQL Server may
    #   ignore the index. Surfaces as cardinality_warning for the AI.
    try:
        result["missing_indexes"] = pd.read_sql("""
        SELECT TOP 20
            DB_NAME(mid.database_id)                           AS database_name,
            OBJECT_NAME(mid.object_id, mid.database_id)        AS table_name,
            mid.equality_columns,
            mid.inequality_columns,
            mid.included_columns,
            CAST(
                migs.avg_total_user_cost
                * migs.avg_user_impact
                * (migs.user_seeks + migs.user_scans)
                / 100.0
            AS BIGINT)                                         AS impact_score,
            migs.user_seeks,
            migs.user_scans,
            migs.avg_user_impact                               AS avg_improvement_pct,
            migs.avg_total_user_cost                           AS avg_query_cost,
            migs.last_user_seek,
            migs.last_user_scan,
            p.row_count                                        AS table_row_count,
            -- Cardinality: avg rows per histogram step for equality/inequality columns.
            -- rows / steps = avg rows per histogram bucket.
            -- A LOW value (many steps, few rows each) = high cardinality = selective.
            -- A HIGH value (few steps, many rows each) = low cardinality = not selective.
            -- Threshold: avg_rows_per_step > 10 indicates <= ~10 distinct values per
            -- 100 rows — low cardinality like status/boolean/gender flags.
            -- Uses only documented sys.dm_db_stats_properties columns:
            --   rows (bigint), steps (smallint), modification_counter (bigint)
            -- NOTE: density_vector_rows_sampled does NOT exist in this DMV.
            CAST(
                ISNULL(
                    (SELECT MAX(
                         sp.rows * 1.0 / NULLIF(sp.steps, 0)
                     )
                     FROM sys.stats s
                     JOIN sys.stats_columns sc ON s.object_id = sc.object_id
                                               AND s.stats_id = sc.stats_id
                     CROSS APPLY sys.dm_db_stats_properties(s.object_id, s.stats_id) sp
                     WHERE s.object_id = mid.object_id
                       AND sc.column_id IN (
                           SELECT c.column_id FROM sys.columns c
                           WHERE c.object_id = mid.object_id
                             AND (CHARINDEX(c.name, ISNULL(mid.equality_columns,   '')) > 0
                               OR CHARINDEX(c.name, ISNULL(mid.inequality_columns, '')) > 0)
                       )
                    ), 0.0
                )
            AS DECIMAL(10,2))                                  AS avg_rows_per_step,
            CASE
                WHEN ISNULL(
                    (SELECT MAX(
                         sp.rows * 1.0 / NULLIF(sp.steps, 0)
                     )
                     FROM sys.stats s
                     JOIN sys.stats_columns sc ON s.object_id = sc.object_id
                                               AND s.stats_id = sc.stats_id
                     CROSS APPLY sys.dm_db_stats_properties(s.object_id, s.stats_id) sp
                     WHERE s.object_id = mid.object_id
                       AND sc.column_id IN (
                           SELECT c.column_id FROM sys.columns c
                           WHERE c.object_id = mid.object_id
                             AND (CHARINDEX(c.name, ISNULL(mid.equality_columns,   '')) > 0
                               OR CHARINDEX(c.name, ISNULL(mid.inequality_columns, '')) > 0)
                       )
                    ), 0.0
                ) > 10.0
                THEN 'YES — low cardinality column detected. Index may be ignored by optimizer.'
                ELSE 'no'
            END                                                AS cardinality_warning
        FROM sys.dm_db_missing_index_details    mid
        JOIN sys.dm_db_missing_index_groups     mig
          ON mid.index_handle = mig.index_handle
        JOIN sys.dm_db_missing_index_group_stats migs
          ON mig.index_group_handle = migs.group_handle
        -- Row count from sys.partitions — suppresses tiny tables
        JOIN (
            SELECT object_id, SUM(rows) AS row_count
            FROM sys.partitions
            WHERE index_id IN (0, 1)
            GROUP BY object_id
        ) p ON mid.object_id = p.object_id
        WHERE (
            migs.avg_total_user_cost
            * migs.avg_user_impact
            * (migs.user_seeks + migs.user_scans)
            / 100.0
        ) >= ?
          AND mid.database_id = DB_ID()
          AND p.row_count     >= ?
        ORDER BY impact_score DESC
        """, conn, params=[MISSING_INDEX_IMPACT_THRESHOLD, MIN_TABLE_ROWS_FOR_INDEX])
    except Exception as e:
        print(f"⚠️  query_intelligence: missing index query failed: {e}")
        result["missing_indexes"] = pd.DataFrame()

    # ── Signal B: Plan instability via Query Store ─────────────────────────────
    # Bug 3 fix: inner subquery aggregates per plan_id for 7-day window first.
    try:
        result["plan_instability"] = pd.read_sql("""
        SELECT TOP 15
            qq.query_id,
            qq.query_hash,
            COUNT(DISTINCT qp.plan_id)              AS plan_count,
            MIN(plan_agg.avg_duration_ms)           AS best_plan_avg_ms,
            MAX(plan_agg.avg_duration_ms)           AS worst_plan_avg_ms,
            CASE
                WHEN MIN(plan_agg.avg_duration_ms) > 0
                THEN CAST(MAX(plan_agg.avg_duration_ms) AS float)
                     / NULLIF(MIN(plan_agg.avg_duration_ms), 0)
                ELSE 0
            END                                     AS plan_variance_ratio,
            SUM(plan_agg.execution_count)           AS total_executions,
            MAX(plan_agg.avg_logical_reads)         AS max_avg_logical_reads,
            LEFT(ISNULL(qsqt.query_sql_text, ''), 300) AS query_text_sample
        FROM sys.query_store_query            qq
        JOIN sys.query_store_query_text       qsqt ON qq.query_text_id = qsqt.query_text_id
        JOIN sys.query_store_plan             qp   ON qq.query_id = qp.query_id
        JOIN (
            SELECT
                plan_id,
                AVG(avg_duration)        / 1000.0  AS avg_duration_ms,
                SUM(count_executions)              AS execution_count,
                AVG(avg_logical_io_reads)          AS avg_logical_reads
            FROM sys.query_store_runtime_stats
            WHERE last_execution_time >= DATEADD(DAY, -7, GETDATE())
            GROUP BY plan_id
        ) plan_agg ON qp.plan_id = plan_agg.plan_id
        GROUP BY
            qq.query_id,
            qq.query_hash,
            qsqt.query_sql_text
        HAVING
            COUNT(DISTINCT qp.plan_id) >= ?
            AND SUM(plan_agg.execution_count) >= ?
            AND (
                CASE
                    WHEN MIN(plan_agg.avg_duration_ms) > 0
                    THEN CAST(MAX(plan_agg.avg_duration_ms) AS float)
                         / NULLIF(MIN(plan_agg.avg_duration_ms), 0)
                    ELSE 0
                END
            ) >= ?
        ORDER BY plan_variance_ratio DESC, total_executions DESC
        """, conn, params=[PLAN_COUNT_THRESHOLD, MIN_EXECUTIONS_FOR_STATS,
                            PLAN_VARIANCE_THRESHOLD])
    except Exception as e:
        if "query_store" in str(e).lower() or "invalid object" in str(e).lower():
            print("ℹ️  query_intelligence: Query Store not enabled — Signal B skipped.")
        else:
            print(f"⚠️  query_intelligence: plan instability query failed: {e}")
        result["plan_instability"] = pd.DataFrame()

    # ── Signal C: High-cost individual queries ────────────────────────────────
    # Bug 4a fix: SELECT TOP 10 (literal) — T-SQL TOP rejects ? placeholder.
    # Bug 4b fix: WHERE avg_logical_reads > HIGH_AVG_READS — prevents permanent noise.
    try:
        result["top_resource"] = pd.read_sql("""
        SELECT TOP 10
            qs.total_logical_reads,
            qs.total_worker_time  / 1000                    AS total_cpu_ms,
            qs.total_elapsed_time / 1000                    AS total_elapsed_ms,
            qs.execution_count,
            qs.total_logical_reads / NULLIF(qs.execution_count, 0)
                                                            AS avg_logical_reads,
            qs.total_worker_time
                / NULLIF(qs.execution_count, 0) / 1000      AS avg_cpu_ms,
            qs.total_elapsed_time
                / NULLIF(qs.execution_count, 0) / 1000      AS avg_elapsed_ms,
            qs.last_execution_time,
            qs.plan_generation_num,
            LEFT(ISNULL(st.text, ''), 250)                  AS query_text_sample,
            DB_NAME(st.dbid)                                AS database_name
        FROM sys.dm_exec_query_stats qs
        CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
        WHERE qs.execution_count >= ?
          AND qs.last_execution_time >= DATEADD(HOUR, -24, GETDATE())
          AND qs.total_logical_reads / NULLIF(qs.execution_count, 0) > ?
          AND st.text NOT LIKE '%sys.%'
          AND st.text NOT LIKE '%FETCH%cursor%'
          AND ISNULL(st.dbid, 0) NOT IN (1, 2, 3, 4)
        ORDER BY avg_logical_reads DESC
        """, conn, params=[MIN_EXECUTIONS_FOR_STATS, HIGH_AVG_READS])
    except Exception as e:
        print(f"⚠️  query_intelligence: top resource query failed: {e}")
        result["top_resource"] = pd.DataFrame()

    # ── Signal D: Index pressure — unused high-cost indexes on write-heavy tables
    # Delegated entirely to index_pressure.py which owns all scoring logic,
    # SQL queries, and thresholds. This keeps query_intelligence.py focused
    # on orchestration while index_pressure.py owns the detail.
    # Graceful degradation: if index_pressure import fails, Signal D is silently
    # skipped. Signals A/B/C are unaffected.
    try:
        from AI_SQL_Analyzer.detectors.index_pressure import (
            get_index_pressure_evidence_sqlserver,
        )
        result["index_pressure"] = get_index_pressure_evidence_sqlserver(db_password)
    except Exception as e:
        print(f"⚠️  query_intelligence: Signal D (index pressure) skipped: {e}")
        result["index_pressure"] = pd.DataFrame()

    # ── Signal E: Stale statistics ────────────────────────────────────────────
    # sys.dm_db_stats_properties requires SELECT on statistics columns, or
    # db_owner / db_ddladmin membership. It returns empty rowsets (not errors)
    # for objects the login cannot access — safe to CROSS APPLY.
    # Fires when modification_counter >= STALE_STATS_MOD_PCT_THRESHOLD % of rows
    # AND hours_since_update > STALE_STATS_HOURS_THRESHOLD.
    # Stale stats → wrong cardinality → wrong join order / memory grants → regressions.
    try:
        result["stale_stats"] = pd.read_sql("""
        SELECT TOP 20
            OBJECT_NAME(s.object_id)                           AS table_name,
            s.name                                             AS stats_name,
            s.object_id,
            s.stats_id,
            sp.last_updated,
            sp.rows                                            AS table_rows,
            sp.rows_sampled,
            sp.modification_counter,
            ROUND(
                100.0 * sp.modification_counter / NULLIF(sp.rows, 0), 1
            )                                                  AS mod_pct,
            DATEDIFF(HOUR, sp.last_updated, GETDATE())         AS hours_since_update,
            s.auto_created,
            s.user_created,
            s.no_recompute                              -- OFF = auto-update disabled
        FROM sys.stats s
        CROSS APPLY sys.dm_db_stats_properties(s.object_id, s.stats_id) sp
        JOIN sys.objects o ON s.object_id = o.object_id
        WHERE o.type = 'U'                              -- user tables only
          AND o.is_ms_shipped = 0
          AND sp.rows          >= ?                     -- STALE_STATS_MIN_ROWS
          AND sp.modification_counter >= sp.rows * (? / 100.0)  -- STALE_STATS_MOD_PCT_THRESHOLD
          AND DATEDIFF(HOUR, sp.last_updated, GETDATE()) > ?     -- STALE_STATS_HOURS_THRESHOLD
        ORDER BY mod_pct DESC, sp.modification_counter DESC
        """, conn, params=[STALE_STATS_MIN_ROWS,
                           STALE_STATS_MOD_PCT_THRESHOLD,
                           STALE_STATS_HOURS_THRESHOLD])
    except Exception as e:
        if "permission" in str(e).lower() or "denied" in str(e).lower():
            print("ℹ️  query_intelligence: Signal E — statistics visibility limited "
                  "(opsinsights_svc needs SELECT on stats columns or VIEW DATABASE STATE).")
        else:
            print(f"⚠️  query_intelligence: stale stats query failed: {e}")
        result["stale_stats"] = pd.DataFrame()

    # ── Signal F: Implicit conversion warnings from Query Store plan XML ──────
    # Uses TRY_CAST to XML in a CROSS APPLY, then .exist() as guard before
    # .value() — avoids XML parse errors on malformed or truncated plans.
    # PlanAffectingConvert = data type mismatch forces full table scan.
    # Adding an index does NOT fix this — type alignment in code/schema is required.
    # Silently skipped if Query Store is not enabled (catches "Invalid object" error).
    try:
        result["implicit_conversions"] = pd.read_sql("""
        SELECT TOP 10
            qp.query_id,
            qp.plan_id,
            LEFT(ISNULL(qsqt.query_sql_text, ''), 250)    AS query_text,
            conv.convert_issue,
            rs.execution_count,
            rs.avg_logical_reads
        FROM sys.query_store_plan qp
        JOIN sys.query_store_query q
            ON qp.query_id = q.query_id
        JOIN sys.query_store_query_text qsqt
            ON q.query_text_id = qsqt.query_text_id
        CROSS APPLY (
            SELECT TRY_CAST(qp.query_plan AS xml) AS plan_xml
        ) px
        CROSS APPLY (
            SELECT
                px.plan_xml.value(
                    '(//Warnings/PlanAffectingConvert/@ConvertIssue)[1]',
                    'nvarchar(100)'
                ) AS convert_issue
        ) conv
        JOIN (
            SELECT
                plan_id,
                SUM(count_executions)         AS execution_count,
                AVG(avg_logical_io_reads)     AS avg_logical_reads
            FROM sys.query_store_runtime_stats
            WHERE last_execution_time >= DATEADD(DAY, -7, GETDATE())
            GROUP BY plan_id
        ) rs ON qp.plan_id = rs.plan_id
        WHERE px.plan_xml IS NOT NULL
          AND px.plan_xml.exist('//Warnings/PlanAffectingConvert') = 1
          AND conv.convert_issue IS NOT NULL
          AND rs.execution_count >= ?
        ORDER BY rs.avg_logical_reads DESC
        """, conn, params=[MIN_IMPLICIT_CONVERT_EXECUTIONS])
    except Exception as e:
        if "query_store" in str(e).lower() or "invalid object" in str(e).lower():
            print("ℹ️  query_intelligence: Signal F skipped — Query Store not enabled.")
        else:
            print(f"⚠️  query_intelligence: implicit conversion query failed: {e}")
        result["implicit_conversions"] = pd.DataFrame()

    # ── Signal G: Sampled statistics quality — low sample rate + histogram anomaly
    # Detects statistics that are RECENTLY UPDATED but STRUCTURALLY MISLEADING.
    # Root cause: SQL Server scales EQ_ROWS but not DISTINCT_RANGE_ROWS during
    # sampled statistics, causing AVG_RANGE_ROWS to inflate as tables grow.
    # This is a DIFFERENT failure mode from Signal E (stale stats).
    # Signal E: data changed but stats not updated.
    # Signal G: stats updated recently but sample too sparse for table size.
    #
    # Uses sys.dm_db_stats_histogram available from SQL Server 2016 SP1 CU2+.
    # Same permissions as Signal E: SELECT on stats columns, or db_owner/db_ddladmin.
    # Silently skipped on earlier builds (Invalid object name error caught).
    #
    # The EXISTS(dm_db_partition_stats) guard is required to prevent an assertion
    # error on SQL Server 2016 SP1 CU2 (KB3204804) and SQL Server 2017 early builds
    # when dm_db_stats_histogram is called on statistics with rowversion or certain
    # string types. Filter to tables with actual rows before CROSS APPLY.
    #
    # AVG_RANGE_ROWS > EQ_ROWS * SAMPLED_STATS_AVG_RANGE_RATIO is a high-risk
    # anomaly signal (NOT "mathematically impossible" — some legitimate distributions
    # can produce this, but combined with low sample rate it is a strong indicator
    # of the asymmetric extrapolation behaviour documented in the whitepaper).
    try:
        result["sampled_stats_quality"] = pd.read_sql("""
        SELECT TOP 15
            OBJECT_NAME(s.object_id)              AS table_name,
            s.name                                AS stats_name,
            s.object_id,
            s.stats_id,
            sp.rows                               AS table_rows,
            sp.rows_sampled,
            ROUND(
                100.0 * sp.rows_sampled / NULLIF(sp.rows, 0), 2
            )                                     AS sample_pct,
            sp.last_updated,
            DATEDIFF(HOUR, sp.last_updated, GETDATE()) AS hours_since_update,
            sp.modification_counter,
            h_agg.step_count,
            h_agg.max_avg_range_rows,
            h_agg.max_equal_rows,
            ROUND(
                h_agg.max_avg_range_rows / NULLIF(h_agg.max_equal_rows, 0), 2
            )                                     AS avg_range_to_eq_ratio,
            s.no_recompute
        FROM sys.stats s
        CROSS APPLY sys.dm_db_stats_properties(s.object_id, s.stats_id) sp
        JOIN sys.objects o ON s.object_id = o.object_id
        CROSS APPLY (
            SELECT
                COUNT(h.step_number)              AS step_count,
                MAX(h.average_range_rows)         AS max_avg_range_rows,
                MAX(h.equal_rows)                 AS max_equal_rows
            FROM sys.dm_db_stats_histogram(s.object_id, s.stats_id) h
        ) h_agg
        WHERE o.type = 'U'
          AND o.is_ms_shipped = 0
          AND sp.rows >= ?                         -- SAMPLED_STATS_MIN_ROWS
          AND sp.rows_sampled > 0
          AND ROUND(100.0 * sp.rows_sampled / NULLIF(sp.rows, 0), 2) < ?  -- SAMPLED_STATS_MAX_SAMPLE_PCT
          AND h_agg.step_count >= ?                -- SAMPLED_STATS_MIN_STEPS
          AND h_agg.max_equal_rows > 0
          AND h_agg.max_avg_range_rows > h_agg.max_equal_rows * ?  -- SAMPLED_STATS_AVG_RANGE_RATIO
          -- Guard: only tables with actual rows — prevents assertion error on
          -- SQL Server 2016 SP1 CU2 with rowversion/string statistics (KB3204804)
          AND EXISTS (
              SELECT 1 FROM sys.dm_db_partition_stats ps
              WHERE ps.object_id = s.object_id
                AND ps.index_id IN (0, 1)
                AND ps.row_count > 0
          )
        ORDER BY avg_range_to_eq_ratio DESC
        """, conn, params=[
            SAMPLED_STATS_MIN_ROWS,
            SAMPLED_STATS_MAX_SAMPLE_PCT,
            SAMPLED_STATS_MIN_STEPS,
            SAMPLED_STATS_AVG_RANGE_RATIO,
        ])
    except Exception as e:
        err_lower = str(e).lower()
        if "invalid object" in err_lower or "dm_db_stats_histogram" in err_lower:
            print("ℹ️  query_intelligence: Signal G skipped — "
                  "sys.dm_db_stats_histogram requires SQL Server 2016 SP1 CU2+.")
        elif "permission" in err_lower or "denied" in err_lower:
            print("ℹ️  query_intelligence: Signal G — statistics visibility limited "
                  "(opsinsights_svc needs SELECT on stats columns or VIEW DATABASE STATE).")
        else:
            print(f"⚠️  query_intelligence: sampled stats quality query failed: {e}")
        result["sampled_stats_quality"] = pd.DataFrame()

    try:
        conn.close()
    except Exception:
        pass

    return result


def build_query_intelligence_description(
    missing_idx_df:           pd.DataFrame,
    plan_instability_df:      pd.DataFrame,
    top_resource_df:          pd.DataFrame,
    index_pressure_df:        pd.DataFrame = None,   # Signal D — backward-compatible default
    stale_stats_df:           pd.DataFrame = None,   # Signal E — backward-compatible default
    implicit_convert_df:      pd.DataFrame = None,   # Signal F — backward-compatible default
    sampled_stats_quality_df: pd.DataFrame = None,   # Signal G — backward-compatible default
) -> str:
    """
    Build human-readable description for register_issue() and the AI prompt.

    Each signal contributes one clause. Signals E/F/G appended when present.
    """
    parts = []

    # Signal A — missing indexes
    if missing_idx_df is not None and len(missing_idx_df) > 0:
        top = missing_idx_df.iloc[0]
        cardinality_flag = ""
        if str(top.get("cardinality_warning", "no")).startswith("YES"):
            cardinality_flag = (
                " WARNING: low-cardinality column detected — "
                "verify selectivity before adding index."
            )
        parts.append(
            f"{len(missing_idx_df)} high-impact missing index suggestion(s). "
            f"Top: table='{top.get('table_name', '?')}' "
            f"({int(top.get('table_row_count', 0)):,} rows) "
            f"impact={int(top.get('impact_score', 0)):,} "
            f"avg_improvement={top.get('avg_improvement_pct', 0):.0f}%."
            f"{cardinality_flag}"
        )

    # Signal B — plan instability
    if plan_instability_df is not None and len(plan_instability_df) > 0:
        top = plan_instability_df.iloc[0]
        parts.append(
            f"{len(plan_instability_df)} query/queries with unstable plans. "
            f"Top: {int(top.get('plan_count', 0))} plans, "
            f"variance={top.get('plan_variance_ratio', 0):.0f}x "
            f"({top.get('total_executions', 0)} executions)."
        )

    # Signal C — high-cost queries
    if top_resource_df is not None and len(top_resource_df) > 0:
        if "avg_logical_reads" in top_resource_df.columns:
            hot = top_resource_df[top_resource_df["avg_logical_reads"] > HIGH_AVG_READS]
        else:
            hot = top_resource_df
        if len(hot) > 0:
            total_reads = int(hot["total_logical_reads"].sum())
            parts.append(
                f"{len(hot)} high-read query/queries "
                f"(>{HIGH_AVG_READS:,} avg logical reads/exec). "
                f"Total: {total_reads:,} logical reads in last 24h."
            )

    # Signal D — index pressure (unused high-cost indexes)
    if index_pressure_df is not None and len(index_pressure_df) > 0:
        try:
            from AI_SQL_Analyzer.detectors.index_pressure import (
                build_index_pressure_description,
                CONFIDENCE_THRESHOLD,
            )
            alertable = index_pressure_df[
                index_pressure_df.get("confidence_score", pd.Series(dtype=int)) >= CONFIDENCE_THRESHOLD
            ] if "confidence_score" in index_pressure_df.columns else index_pressure_df
            if len(alertable) > 0:
                parts.append(build_index_pressure_description(index_pressure_df))
        except Exception:
            pass   # Signal D description failure never silences Signals A/B/C

    # Signal E — stale statistics
    if stale_stats_df is not None and len(stale_stats_df) > 0:
        top = stale_stats_df.iloc[0]
        top_mod_pct = float(top.get("mod_pct", 0))
        top_hours   = int(top.get("hours_since_update", 0))
        parts.append(
            f"{len(stale_stats_df)} table(s) with stale statistics. "
            f"Top: table='{top.get('table_name', '?')}' "
            f"stats='{top.get('stats_name', '?')}' "
            f"mod_pct={top_mod_pct:.1f}% "
            f"last_updated={top_hours}h ago. "
            f"Stale stats → wrong cardinality → plan regressions."
        )

    # Signal F — implicit conversion warnings
    if implicit_convert_df is not None and len(implicit_convert_df) > 0:
        top = implicit_convert_df.iloc[0]
        parts.append(
            f"{len(implicit_convert_df)} query/queries with implicit type conversion "
            f"warnings (PlanAffectingConvert). "
            f"Top: query_id={top.get('query_id')} "
            f"convert_issue='{top.get('convert_issue', '?')}' "
            f"executions={top.get('execution_count', 0)}. "
            f"Index seeks blocked — fix requires data type alignment, not an index."
        )

    # Signal G — sampled statistics quality anomaly
    if sampled_stats_quality_df is not None and len(sampled_stats_quality_df) > 0:
        top = sampled_stats_quality_df.iloc[0]
        ratio   = float(top.get("avg_range_to_eq_ratio", 0))
        sample  = float(top.get("sample_pct", 0))
        parts.append(
            f"{len(sampled_stats_quality_df)} statistic(s) with low-sample histogram anomaly. "
            f"Top: table='{top.get('table_name', '?')}' "
            f"stats='{top.get('stats_name', '?')}' "
            f"sample_pct={sample:.1f}% "
            f"avg_range_to_eq_ratio={ratio:.1f}x. "
            f"Statistics may be recently updated but structurally misleading — "
            f"FULLSCAN required."
        )

    if not parts:
        return "Query intelligence: no significant findings."
    return " | ".join(parts)
