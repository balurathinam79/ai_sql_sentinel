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
  MISSING_INDEX_IMPACT_THRESHOLD = 100_000   (correct formula, recalibrated)
  MIN_TABLE_ROWS_FOR_INDEX       = 1_000     (suppress Signal A on tiny tables)
  PLAN_COUNT_THRESHOLD           = 3
  PLAN_VARIANCE_THRESHOLD        = 10.0
  HIGH_AVG_READS                 = 50_000    (logical reads per execution)
  TOP_RESOURCE_QUERIES           = 10
  MIN_EXECUTIONS_FOR_STATS       = 5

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
"""

from __future__ import annotations

import pandas as pd

# ── Thresholds ────────────────────────────────────────────────────────────────
MISSING_INDEX_IMPACT_THRESHOLD = 100_000   # Bug 2 fix: correct formula, recalibrated
MIN_TABLE_ROWS_FOR_INDEX       = 1_000     # suppress Signal A on tiny tables
PLAN_COUNT_THRESHOLD           = 3
PLAN_VARIANCE_THRESHOLD        = 10.0
HIGH_AVG_READS                 = 50_000    # Signal C threshold — avg logical reads/exec
TOP_RESOURCE_QUERIES           = 10
MIN_EXECUTIONS_FOR_STATS       = 5


def detect_query_intelligence_pattern(
    missing_idx_df:     pd.DataFrame,
    plan_instability_df: pd.DataFrame,
    top_resource_df:    pd.DataFrame,
    index_pressure_df:  pd.DataFrame = None,   # Signal D — backward-compatible default
) -> bool:
    """
    Returns True if any signal crosses its threshold.

    Signal A: any rows (SQL WHERE clause already filters by threshold)
    Signal B: any rows (SQL HAVING clause already filters by thresholds)
    Signal C: Bug 4 fix — only fires when avg_logical_reads > HIGH_AVG_READS,
              NOT merely because plan cache has any entries.
    Signal D: delegates to detect_index_pressure_pattern() from index_pressure.py.
              Returns False when index_pressure_df is None (backward compatible).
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

    return (has_missing_indexes or has_plan_instability
            or has_expensive_queries or has_index_pressure)


def get_query_intelligence_evidence(db_password: str) -> dict[str, pd.DataFrame]:
    """
    Collect all four evidence DataFrames for SQL Server D9.

    Returns dict with keys:
        "missing_indexes"  — Signal A: high-impact missing index DMV
        "plan_instability" — Signal B: Query Store plan variance
        "top_resource"     — Signal C: high-read queries from dm_exec_query_stats
        "index_pressure"   — Signal D: unused high-cost indexes (index_pressure.py)

    Never raises — all errors caught and logged to stdout.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    empty = {
        "missing_indexes":  pd.DataFrame(),
        "plan_instability": pd.DataFrame(),
        "top_resource":     pd.DataFrame(),
        "index_pressure":   pd.DataFrame(),   # Signal D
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
            -- Cardinality: max density across stats for equality/inequality columns.
            -- density = rows_sampled / range_rows.
            -- High density (>= 0.10) means <= 10 distinct values per 100 rows.
            -- e.g. 0.50 = only 2 distinct values (boolean/flag); 0.01 = 100 distinct.
            CAST(
                ISNULL(
                    (SELECT MAX(sp.density_vector_rows_sampled * 1.0
                                / NULLIF(sp.rows_sampled, 0))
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
            AS DECIMAL(10,6))                                  AS max_col_density,
            CASE
                WHEN ISNULL(
                    (SELECT MAX(sp.density_vector_rows_sampled * 1.0
                                / NULLIF(sp.rows_sampled, 0))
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
                ) >= 0.10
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

    try:
        conn.close()
    except Exception:
        pass

    return result


def build_query_intelligence_description(
    missing_idx_df:     pd.DataFrame,
    plan_instability_df: pd.DataFrame,
    top_resource_df:    pd.DataFrame,
    index_pressure_df:  pd.DataFrame = None,   # Signal D — backward-compatible default
) -> str:
    """
    Build human-readable description for register_issue() and the AI prompt.

    Each signal contributes one clause. Signal D is appended when present and
    above confidence threshold, giving the DBA the complete index picture:
    tables that need indexes AND tables burdened by unused indexes together.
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

    if not parts:
        return "Query intelligence: no significant findings."
    return " | ".join(parts)
