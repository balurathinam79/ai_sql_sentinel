import os
import sys
import argparse
import psycopg2
from psycopg2 import sql as pg_sql
from dotenv import load_dotenv
from sentence_transformers import SentenceTransformer

load_dotenv()

# ── SECURITY: Read password from environment — never hardcode ─────────────────
_PG_PASSWORD = os.getenv("PG_PASSWORD")
if not _PG_PASSWORD or not _PG_PASSWORD.strip():
    raise EnvironmentError(
        "PG_PASSWORD is not set in .env.\n"
        "Add PG_PASSWORD=<your_postgres_password> to your .env file."
    )


def connect_postgres():
    """
    Connect to PostgreSQL using environment variables.
    Uses PG_PASSWORD from .env — no hardcoded password.
    Reads PG_USER and PG_PASSWORD fresh from os.environ each call so that
    --pg-user / --pg-password overrides applied at runtime take effect.
    """
    host = os.getenv("PG_HOST", "localhost")
    sslmode = os.getenv("PG_SSLMODE", "disable" if host in ("localhost", "127.0.0.1") else "require")
    password = os.getenv("PG_PASSWORD", _PG_PASSWORD)
    try:
        return psycopg2.connect(
            host=host,
            port=int(os.getenv("PG_PORT", "5432")),
            database=os.getenv("PG_DATABASE", "opsinsights_kb"),
            user=os.getenv("PG_USER", "opsinsights_admin"),
            password=password,
            sslmode=sslmode,
        )
    except psycopg2.Error as exc:
        raise ConnectionError(
            "PostgreSQL connection failed.\n"
            f"Target: host={host} port={os.getenv('PG_PORT','5432')} "
            f"db={os.getenv('PG_DATABASE','opsinsights_kb')} "
            f"user={os.getenv('PG_USER','opsinsights_admin')} sslmode={sslmode}\n"
            f"psycopg2: {exc.__class__.__name__}: {exc}"
        ) from None


def setup_vector_table(force=False):
    """
    Create the runbooks table.

    SAFETY GUARD: If the table already has data, this function will NOT drop it
    unless you explicitly pass --force on the command line.
    This prevents accidentally wiping the knowledge base.
    """
    conn   = connect_postgres()
    cursor = conn.cursor()

    # Check if table already exists and has rows
    cursor.execute("SELECT to_regclass('public.runbooks')")
    exists = cursor.fetchone()[0] is not None
    if exists and not force:
        cursor.execute("SELECT COUNT(*) FROM runbooks")
        count = cursor.fetchone()[0]
        if count > 0:
            conn.close()
            print(
                f"\n⚠️  Runbooks table already has {count} rows.\n"
                "    Run with --force to drop and recreate it.\n"
                "    WARNING: detect_issues.py will have no runbook guidance\n"
                "    until re-insertion finishes."
            )
            sys.exit(0)

    cursor.execute("CREATE EXTENSION IF NOT EXISTS vector")
    cursor.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_tables
                       WHERE schemaname = 'public' AND tablename = 'runbooks') THEN
                TRUNCATE TABLE runbooks RESTART IDENTITY;
            END IF;
        END $$;
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS runbooks (
            id         SERIAL PRIMARY KEY,
            title      TEXT NOT NULL,
            issue_type TEXT NOT NULL,
            content    TEXT NOT NULL,
            embedding  vector(384)
        )
    """)

    pg_user = os.getenv("PG_USER", "opsinsights_admin")
    cursor.execute(
        pg_sql.SQL("ALTER TABLE runbooks OWNER TO {}").format(
            pg_sql.Identifier(pg_user)
        )
    )
    cursor.execute("REVOKE ALL ON TABLE runbooks FROM opsinsights_ro")
    cursor.execute("GRANT ALL ON TABLE runbooks TO opsinsights_admin")
    cursor.execute("GRANT SELECT ON TABLE runbooks TO opsinsights_ro")

    conn.commit()
    conn.close()
    print("✅ Runbooks table created")
    print("✅ Grants applied: opsinsights_ro → SELECT, opsinsights_admin → ALL")


def get_runbooks():
    """
    Knowledge base runbooks — SQL Server AND PostgreSQL.

    KEY DESIGN PRINCIPLES:
    1. Symptom sections use the EXACT vocabulary detect_issues.py produces so
       cosine similarity between detection signals and retrieval is tight.
    2. issue_type values MATCH the mappings in both ISSUE_TYPE_TO_RUNBOOK_TYPE
       (SQL Server) and PG_ISSUE_TYPE_TO_RUNBOOK_TYPE (PostgreSQL) in detect_issues.py.
    3. PostgreSQL runbooks use PostgreSQL system view names, wait event types,
       and configuration parameter names — never SQL Server terminology.
    4. Each runbook has a Signal fingerprint that encodes the exact measurable
       signals the detector surfaces, ensuring vector search retrieves it over
       less-specific alternatives.
    5. Severity and escalation paths are concrete so AI recommendations are
       actionable, not generic.
    """
    return [

        # ════════════════════════════════════════════════════════════════════
        # SQL SERVER RUNBOOKS  (unchanged from original)
        # ════════════════════════════════════════════════════════════════════

        # ── job_performance ──────────────────────────────────────────────────
        {
            "title": "SQL Agent Job Slowdown — Triage and Resolution",
            "issue_type": "job_performance",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- pct_slower > 100% (current_duration_seconds > baseline_median_seconds * 2)
- baseline_runs >= 10 (statistically stable baseline, not noise)
- No plan_id change in QueryMetrics for this job (duration up, plan same)
- No blocking_session_id > 0 in DMV snapshot

Symptoms:
- SQL Agent job ran significantly longer than its 30-day P50 median baseline.
- pct_slower reported in incident (e.g., 250% slower = 3.5x duration).
- Job completed successfully (status = Succeeded) — not a failure, just slow.
- No query plan regression or blocking detected alongside the slowdown.

Most likely causes (in order of frequency):
1. Underlying data volume grew — job processes more rows than baseline captures.
2. Index fragmentation on tables the job touches — logical reads increased.
3. A competing job ran concurrently — CPU/IO shared during the same window.
4. TempDB pressure — sort or hash spill to disk if memory grant insufficient.
5. Statistics stale on a key table — row estimates wrong, suboptimal execution.

Investigation steps (first 5 minutes):
1. Identify which job STEP is slow:
   SELECT step_name, duration_seconds FROM JobHistory WHERE job_name = '<n>'
   AND run_date >= DATEADD(HOUR, -2, GETDATE()) ORDER BY run_date DESC;

2. Check if competing jobs ran simultaneously:
   SELECT job_name, run_date, duration_seconds FROM JobHistory
   WHERE run_date BETWEEN <job_start> AND <job_end> AND job_name <> '<n>';

3. Check index fragmentation for tables the job touches:
   SELECT object_name(object_id), index_id, avg_fragmentation_in_percent
   FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'LIMITED')
   WHERE avg_fragmentation_in_percent > 30;

4. Check TempDB spill:
   SELECT * FROM sys.dm_exec_query_stats
   WHERE total_spills > 0 ORDER BY total_spills DESC;

5. Check statistics age on key tables used by this job:
   SELECT name, STATS_DATE(object_id, stats_id) AS stats_date
   FROM sys.stats WHERE object_id = OBJECT_ID('<table>');

Recommended actions (in order):
1. If data volume grew: validate batch sizing; add/revise rowcount-based partitioning.
2. If index fragmentation > 30% on a key index: rebuild that specific index.
   First identify the fragmented index:
     SELECT OBJECT_NAME(ips.object_id) AS table_name,
            i.name                     AS index_name,
            ips.avg_fragmentation_in_percent
     FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'LIMITED') ips
     JOIN sys.indexes i
       ON ips.object_id = i.object_id
      AND ips.index_id  = i.index_id
     WHERE ips.avg_fragmentation_in_percent > 30
       AND ips.index_id > 0
     ORDER BY ips.avg_fragmentation_in_percent DESC;
   Then rebuild only that index: ALTER INDEX <index_name> ON <schema>.<table> REBUILD;
   Do NOT use sp_MSforeachtable to rebuild all indexes — it is untargeted, can run
   for hours, and triggers full locks on every table on the instance.
3. If TempDB spill: review memory grant hints; add indexes to avoid large sorts.
4. If competing jobs overlap: stagger schedules; add resource governor pools.
5. If statistics stale: UPDATE STATISTICS <table> WITH FULLSCAN.

Severity and escalation:
- pct_slower 100-300%: monitor; investigate next business day.
- pct_slower > 300% or SLA breach: escalate to DBA lead within 1 hour.
- Recurring pattern (same job flagged 3+ times in 7 days): systemic issue,
  schedule capacity review.
"""
        },

        # ── blocking ─────────────────────────────────────────────────────────
        {
            "title": "Blocking and Lock Contention — Active Session Triage",
            "issue_type": "blocking",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- blocking_session_id > 0 in sys.dm_exec_requests
- wait_type LIKE 'LCK_M_%' (shared, exclusive, intent lock waits)
- Multiple sessions with wait_time > 0 in DMV snapshot
- program_name or login_name indicates ETL tool or reporting application

Symptoms:
- Real-time DMV snapshot shows active blocking chains.
- Reports or queries timeout or run slowly only during specific windows.
- LCK_M_S (shared lock) or LCK_M_X (exclusive lock) wait types present.
- blocking_session_id traces back to a single "head blocker" session.

Most likely causes:
1. ETL MERGE/INSERT/DELETE holds locks on a fact table while reports read it.
2. Long-running report holds a shared lock during data refresh.
3. READ COMMITTED isolation allows reader/writer conflict.
4. Missing index forces table scan, holding locks on all scanned pages longer.
5. Implicit transaction left open by an application (forgot COMMIT/ROLLBACK).

Investigation steps (first 3 minutes):
1. Find the head blocker (the session blocking everything else):
   SELECT session_id, blocking_session_id, wait_type, wait_time, command,
          DB_NAME(database_id) AS db_name
   FROM sys.dm_exec_requests
   WHERE blocking_session_id <> 0 OR wait_type LIKE 'LCK_M_%'
   ORDER BY wait_time DESC;

2. Identify what the head blocker is running:
   DBCC INPUTBUFFER(<blocking_session_id>);
   -- Shows the last statement sent to SQL Server by that session.
   -- LIMITATION: DBCC INPUTBUFFER only shows the last batch submitted.
   -- If the session is inside a stored procedure, you need the full batch context:

2b. Get full SQL text of the head blocker (required for stored procedures):
   SELECT s.session_id,
          s.status,
          s.open_transaction_count,
          SUBSTRING(st.text,
              (r.statement_start_offset / 2) + 1,
              ((CASE r.statement_end_offset
                  WHEN -1 THEN DATALENGTH(st.text)
                  ELSE r.statement_end_offset END
                - r.statement_start_offset) / 2) + 1
          ) AS current_statement,
          st.text AS full_batch
   FROM sys.dm_exec_sessions s
   LEFT JOIN sys.dm_exec_requests r ON s.session_id = r.session_id
   OUTER APPLY sys.dm_exec_sql_text(
       COALESCE(r.sql_handle, s.prev_error_sqlhandle)
   ) st
   WHERE s.session_id = <blocking_session_id>;
   -- current_statement isolates the exact line executing within a stored procedure.
   -- full_batch shows the entire procedure or batch for full context.

3. Check for open transactions:
   SELECT session_id, open_transaction_count, login_name
   FROM sys.dm_exec_sessions WHERE open_transaction_count > 0;

4. Check isolation level on the database:
   SELECT is_read_committed_snapshot_on FROM sys.databases WHERE name = DB_NAME();

Recommended actions (in order):
1. Immediate: if head blocker is a runaway query, KILL <session_id> (with DBA approval).
2. Short-term: Enable RCSI to eliminate reader/writer blocking:
   ⚠️  REQUIRES CHANGE APPROVAL — this is a database-wide isolation change.
   RCSI briefly takes the database to single-user mode during enablement.
   Assess application locking behaviour with your team before enabling.
   ALTER DATABASE <db> SET READ_COMMITTED_SNAPSHOT ON;
3. Medium-term: Load fact tables via staging + partition switch to minimise lock duration.
4. Medium-term: Review ETL — use smaller batch sizes with explicit COMMIT per batch.
5. Long-term: Add missing indexes to reduce page-range lock scope.

Escalation:
- If KILL is needed during business hours: requires DBA lead approval.
- If blocking chain grows > 10 sessions: escalate immediately — cascading failure risk.
"""
        },

        # ── query_performance (Signal A cardinality + small table) ───────────
        {
            "title": "Query Intelligence — Missing Index Signal A: Cardinality and Small Table Rules",
            "issue_type": "query_performance",
            "content": """
Signal fingerprint (Detector 9 — Signal A):
- issue_type = query_intelligence (SQL Server D9)
- Signal A fires: dm_db_missing_index_details impact_score >= 100,000
  AND table_row_count >= 1,000 (small tables suppressed at detector level)
- cardinality_warning field populated from sys.stats density analysis
- equality_columns / inequality_columns identify which columns are involved

CRITICAL: Check cardinality_warning BEFORE recommending an index

If cardinality_warning starts with 'YES — low cardinality':
  The column has high density (>= 0.10) meaning <= 10 distinct values per
  100 rows. Examples: status, gender, is_active, type_code, boolean flags.
  SQL Server's optimizer will often IGNORE an index on such a column and
  choose a table scan, because the index is not selective enough to narrow
  rows meaningfully.

  DO NOT recommend adding the index as-is. Instead recommend one of:
  a. COMPOSITE INDEX — put a high-selectivity column first, low-cardinality second:
     CREATE INDEX idx_<table>_<highcard_col>_<lowcard_col>
     ON <table> (<high_cardinality_col>, <low_cardinality_col>);
  b. QUERY REWRITE — filter on a high-cardinality column first in the WHERE clause.
  c. FILTERED INDEX — cover only the specific value needed:
     CREATE INDEX idx_<table>_active ON <table> (<col>) WHERE status = 'ACTIVE';
     This is selective because it only covers rows matching that single value.

If cardinality_warning is 'no':
  Column has good selectivity. Proceed with standard missing index recommendation:
  CREATE INDEX idx_<table>_<equality_cols> ON <table> (<equality_cols>)
  INCLUDE (<included_columns>);
  Put equality columns before inequality columns. Use INCLUDE for SELECT-only columns.

Small table rule (already enforced by detector):
  Signal A suppresses tables with < 1,000 rows. If a table appears in the evidence
  it has >= 1,000 rows. Use judgment for tables 1,000–10,000 rows — SQL Server
  will table scan under ~100 rows regardless of index presence.

Scope of this tool:
  This tool is a performance DETECTOR not a full index design advisor.
  DO NOT recommend fillfactor, compression (ROW/PAGE), or columnstore indexes
  unless the evidence explicitly shows the relevant write/read patterns.
  These decisions require workload profiling outside the scope of this detector.
  Stick to: add the missing index with correct column order, or rewrite the query.

Investigation steps:
1. Check cardinality_warning field — this determines the entire recommendation path.
2. Review equality_columns and inequality_columns in the evidence.
3. Check if an existing index already covers these columns partially.
4. Confirm table_row_count — larger tables need indexes more urgently.
5. Review last_user_seek / last_user_scan — if no activity in 30 days,
   the workload may have changed and the recommendation is lower priority.
"""},

        # ── query_performance (Signal E — stale statistics) ───────────────────
        {
            "title": "Query Intelligence — Signal E: Stale Statistics Causing Plan Regressions",
            "issue_type": "query_performance",
            "content": """
Signal fingerprint (Detector 9 — Signal E):
- issue_type = query_intelligence (SQL Server D9)
- Signal E fires: modification_counter >= 10% of table rows
  AND statistics not updated in the last 24 hours
  AND table has >= 10,000 rows
- Source: sys.dm_db_stats_properties CROSS APPLY sys.stats

PERMISSION NOTE:
sys.dm_db_stats_properties requires SELECT visibility on the statistics columns
of each object. The detector silently returns empty rowsets for inaccessible
objects — it will not raise errors, but coverage may be incomplete if
opsinsights_svc lacks SELECT on some tables. Ensure GRANT VIEW DATABASE STATE
TO opsinsights_svc is executed in the monitored database during setup.

Why stale statistics cause performance problems:
The SQL Server query optimizer uses statistics histograms to estimate how many
rows a predicate will return. These estimates drive the choice of join order,
join algorithm (nested loops vs hash join vs merge join), memory grant size,
and index vs scan decision. When modification_counter exceeds 10-20% of rows,
the histogram is stale and estimates are wrong.

Wrong estimates cascade:
- Wrong row estimate → wrong join order (small table driven off large table)
- Wrong row estimate → wrong memory grant → sort/hash spill to tempdb (D10)
- Wrong row estimate → index seek chosen when scan is faster, or vice versa
- Repeated wrong estimates → plan instability (Signal B fires alongside Signal E)

This is different from a missing index (Signal A). The index may already exist
and be perfectly designed — but SQL Server chooses not to use it because it
thinks 500,000 rows match when actually 50 rows match (or vice versa).

Fix — in order of preference:
1. Update statistics with FULLSCAN for the specific table (best for skewed data):
   UPDATE STATISTICS <schema>.<table> WITH FULLSCAN;
   FULLSCAN reads every row — more accurate than default sampling on skewed data.
   More I/O intensive but preferred for high-skew columns.

2. Update statistics for the specific statistic object:
   UPDATE STATISTICS <schema>.<table> <stats_name> WITH FULLSCAN;
   Use when only one or two statistics objects are stale to minimise I/O.

3. Update all stale statistics across the database:
   EXEC sp_updatestats;
   Uses the default sample rate — faster but less accurate than FULLSCAN.
   Appropriate for initial triage; follow up with FULLSCAN on key tables.

4. If no_recompute = 1 (auto-update disabled on this statistic):
   The statistic was created with NORECOMPUTE or manually disabled.
   SQL Server will never auto-update it. Fix:
   DROP STATISTICS <schema>.<table>.<stats_name>;
   -- then let SQL Server recreate it automatically, or recreate manually
   -- without NORECOMPUTE to restore auto-update.

5. Check AUTO_UPDATE_STATISTICS is ON at the database level:
   SELECT name, is_auto_update_stats_on FROM sys.databases WHERE name = DB_NAME();
   If OFF: ALTER DATABASE <db> SET AUTO_UPDATE_STATISTICS ON;

IMPORTANT: Do NOT add an index to fix stale statistics.
The issue is wrong cardinality estimates, not missing index coverage.
Fixing the statistics is always the correct first action. Once statistics
are updated, the existing execution plan will be invalidated and the optimizer
will generate a new plan with accurate estimates.

Escalation:
- mod_pct > 50% on a frequently-queried table: immediate action required.
- no_recompute = 1 on production table: audit who disabled auto-update and why.
- Signal E fires repeatedly on the same tables: schedule regular FULLSCAN
  maintenance during off-peak hours for high-churn tables.
"""},

        # ── query_performance (Signal F — implicit conversion) ─────────────────
        {
            "title": "Query Intelligence — Signal F: Implicit Type Conversion Blocking Index Seeks",
            "issue_type": "query_performance",
            "content": """
Signal fingerprint (Detector 9 — Signal F):
- issue_type = query_intelligence (SQL Server D9)
- Signal F fires: sys.query_store_plan XML contains PlanAffectingConvert warning
  with ConvertIssue attribute AND execution_count >= 10 in last 7 days
- Source: sys.query_store_plan (TRY_CAST to XML, .exist() guard, .value() extract)
- Query Store must be enabled; Signal F is silently skipped if not

What an implicit conversion is:
When a query compares a column to a value of a different data type, SQL Server
must convert one side before comparing. If the COLUMN is converted, SQL Server
must evaluate every row — it cannot use the index to seek directly. The index
becomes useless for that predicate even though it exists and is perfectly designed.

Example: Column OrderStatus is VARCHAR(20). Application passes NVARCHAR parameter.
SQL Server must convert every VARCHAR row to NVARCHAR before comparing.
The execution plan shows: "CONVERT_IMPLICIT(nvarchar(20),[OrderStatus])"
Result: full table scan on every execution regardless of indexes.

CRITICAL: Do NOT add an index to fix an implicit conversion.
Adding an index on the converted column will not help — the conversion still
forces a scan. The index will not be used as a seek for that predicate.
The fix is always data type alignment.

Common implicit conversion patterns and their fixes:

1. VARCHAR column vs NVARCHAR parameter (most common):
   Column: VARCHAR(100)   Parameter: NVARCHAR or N'...' literal
   Detection: convert_issue = 'Cardinality Estimate' or 'Seek Plan'
   Fix option A — change the literal: WHERE col = 'value'  (not N'value')
   Fix option B — change the column: ALTER COLUMN col NVARCHAR(100)
   Fix option C (app fix): ensure ORM/driver sends VARCHAR, not NVARCHAR

2. INT column vs VARCHAR parameter:
   Column: INT   Parameter: VARCHAR or string from application
   Fix: CAST the parameter in application code, not the column in SQL.
   WHERE col = CAST(@param AS INT)  -- note: cast the PARAMETER, not the column

3. DATE column vs DATETIME parameter:
   Column: DATE   Parameter: DATETIME
   Fix: WHERE col = CAST(@param AS DATE)  -- temporary; schema change preferred

4. SMALLINT vs INT, TINYINT vs INT:
   Numeric type promotions. Fix: align column size to application parameter type.

Diagnostic steps:
1. Find the query text in the evidence (query_text field, 250 chars).
2. Run EXPLAIN (estimated plan) in SSMS and look for yellow warning triangles
   on operators — hover to see "Type conversion in expression may affect
   CardinalityEstimate in query plan choice".
3. Identify which column and which parameter are mismatched from the warning.
4. Check the column definition: SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH
   FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = '<table>';
5. Check how the application sends the parameter — ORM type mapping matters.

Escalation:
- High-frequency query (executions > 1,000/day) with implicit conversion:
  immediate application fix required — every execution is a full table scan.
- Multiple queries on the same table all showing implicit conversions:
  likely a schema design issue (column types not matching ORM defaults).
  Consider a schema-wide type audit.
- convert_issue = 'Seek Plan': the optimizer wanted to use an index seek
  but could not due to the conversion. This is the highest-impact case.
"""},

        # ── query_performance (Signal G — sampled statistics quality) ──────────
        {
            "title": "Query Intelligence — Signal G: Low-Sample Histogram Anomaly (Structurally Misleading Statistics)",
            "issue_type": "query_performance",
            "content": """
Signal fingerprint (Detector 9 — Signal G):
- issue_type = query_intelligence (SQL Server D9)
- Signal G fires: sys.dm_db_stats_histogram CROSS APPLY sys.dm_db_stats_properties
  reveals statistics with sample_pct < 5% AND avg_range_to_eq_ratio > 2.0x
  AND table >= 100,000 rows AND step_count >= 5
- Requires SQL Server 2016 SP1 CU2+ (sys.dm_db_stats_histogram added in KB3204804)
- Signal G is INDEPENDENT of Signal E (stale statistics):
  modification_counter may be low (recently updated) but estimates are still wrong

CRITICAL DISTINCTION — Signal G vs Signal E:
  Signal E: data changed, statistics not updated → modification_counter high.
            Fix: auto-update will eventually trigger, or manual update.
  Signal G: statistics recently updated, but sample rate was too low to accurately
            represent the distinct distribution → modification_counter may be ZERO.
            This statistic can be current and still produce wrong estimates.
            Fix: UPDATE STATISTICS WITH FULLSCAN — auto-update alone will NOT fix it.
            The next auto-update will rebuild at the same low sample rate.

Root cause (from asymmetric extrapolation behaviour):
  SQL Server scales EQ_ROWS (point estimate frequency) by rows/rows_sampled
  during sampled statistics generation. DISTINCT_RANGE_ROWS (how many distinct
  values exist between histogram steps) receives NO equivalent scaling.
  Since AVG_RANGE_ROWS = RANGE_ROWS / DISTINCT_RANGE_ROWS, and the numerator
  is scaled but the denominator is not, AVG_RANGE_ROWS inflates progressively
  as tables grow and effective sampling rates fall.

  This affects organically grown, production tables more severely than
  bulk-loaded or synthetic data because physical page fragmentation from years
  of interleaved inserts destroys the locality that allows SQL Server to infer
  run-length from physical data layout.

Interpreting avg_range_to_eq_ratio:
  This is MAX(average_range_rows) / MAX(equal_rows) across histogram steps.
  equal_rows = estimated rows matching the boundary value (point estimate).
  average_range_rows = estimated average rows per distinct value in ranges.
  When average_range_rows materially exceeds equal_rows, the range estimates
  are inflated relative to point estimates — a high-risk anomaly, not a
  mathematical impossibility (some distributions can legitimately produce
  ratios > 2x, so FULLSCAN and re-evaluation is the correct next step).

  Ratio interpretation:
  2-5x:   Elevated risk — worth investigating and considering FULLSCAN
  5-10x:  High risk — plan degradation likely for queries with range predicates
  >10x:   Very high risk — statistics are producing materially wrong estimates

Consequences for query optimization:
  Inflated AVG_RANGE_ROWS directly affects:
  - Range predicate cardinality estimates (WHERE date >= X AND date < Y)
  - Join algorithm selection (nested loops vs hash join thresholds)
  - Memory grants (grants sized to inflated row estimates → excessive or spilling)
  - Parallelism decisions

Queries most affected:
  Queries with range predicates on the affected column, including:
  - Date range filters (WHERE created_date BETWEEN @start AND @end)
  - Parent-child relationships (WHERE parent_id = @id — if parent_id is a range)
  - Soft-delete patterns with status columns and date combinations

Fix sequence:
1. Confirm the anomaly is real by checking sample_pct from the evidence.
   If sample_pct < 1%: high confidence the anomaly is caused by asymmetric sampling.
   If sample_pct 1-5%: likely affected on tables > 10M rows.

2. Run FULLSCAN on the specific statistics object:
   UPDATE STATISTICS <schema>.<table> <stats_name> WITH FULLSCAN;
   This rebuilds the histogram reading every row — eliminates sampling asymmetry.
   More I/O intensive but accurate. Schedule during low-traffic window for large tables.

3. For the table as a whole (all statistics):
   UPDATE STATISTICS <schema>.<table> WITH FULLSCAN;
   Use when multiple statistics objects on the same table show anomalies.

4. If FULLSCAN is not operationally feasible, increase sample rate:
   UPDATE STATISTICS <schema>.<table> <stats_name> WITH SAMPLE 20 PERCENT;
   This reduces (but does not eliminate) the asymmetry. Not as accurate as FULLSCAN.
   Persist the higher rate: WITH SAMPLE 20 PERCENT, PERSIST_SAMPLE_PERCENT = ON
   (PERSIST_SAMPLE_PERCENT available SQL Server 2016 SP1+)

5. Monitor avg_range_to_eq_ratio after rebuild to confirm improvement.
   Signal G should not fire for this statistics object after a FULLSCAN rebuild.

DO NOT rely on auto-update statistics to fix Signal G:
  Auto-update will rebuild statistics at the same default sample rate.
  On a table with 10M+ rows, the default sample rate may be 1-3%.
  The anomaly will recur on the next auto-update at that rate.
  Only FULLSCAN or a persistent higher sample rate resolves the root cause.

Escalation:
- avg_range_to_eq_ratio > 10x on a table receiving range predicate queries:
  immediate FULLSCAN required — plans are likely already degraded.
- Same statistics object fires Signal G repeatedly after FULLSCAN:
  Check if NORECOMPUTE is set (no_recompute = True in evidence).
  If yes: manual FULLSCAN rebuild required on each statistics maintenance cycle.
- Multiple statistics objects on the same table show anomalies:
  Table has grown organically and the entire statistics profile needs FULLSCAN.
  Consider scheduling regular FULLSCAN maintenance for this table specifically.
"""},

        # ── query_performance (Signal D — index pressure / write amplification) ──
        {
            "title": "Query Intelligence — Signal D: Unused High-Cost Indexes Causing Write Amplification",
            "issue_type": "query_performance",
            "content": """
Signal fingerprint (Detector 9 — Signal D):
- issue_type = query_intelligence (SQL Server D9)
- Signal D fires: index_pressure.py scoring engine returns confidence_score >= 60/100
  for one or more indexes where ALL of the following are true simultaneously:
    table_row_count >= 100,000       (large table — write overhead is meaningful)
    index_size_mb >= 100             (index >= 100MB — meaningful space and buffer pool cost)
    write_overhead (user_updates) >= 50,000  (table is write-active since last server restart)
    read_activity (user_seeks + user_scans + user_lookups) = 0  (index never used for reads)
    is_primary_key = 0, is_unique_constraint = 0  (never remove PK or UNIQUE constraints)
- Evidence includes: table_name, index_name, index_type, write_overhead,
  index_size_mb, confidence_score (0-100), is_primary_key, is_unique_constraint
- Statistics age guard: dm_db_index_usage_stats resets on server restart;
  detector stays silent if statistics age < 3 days (MIN_STATS_AGE_DAYS)

CRITICAL DISTINCTION — Signal D vs Signal A:
  Signal A: table is MISSING an index SQL Server has been asking for repeatedly.
            Fix: ADD an index.
  Signal D: table is CARRYING an index that is being maintained on every write
            but is NEVER read. The index is net-negative.
            Fix: DISABLE or DROP the index — do NOT add more indexes alongside it.
  If both Signal A and Signal D fire for the same table:
  The AI must produce ONE consolidated recommendation: "add index X, remove index Y"
  not two separate incidents. This is why both signals live inside D9 together.

Why unused indexes cause write amplification:
Every INSERT, UPDATE, or DELETE on a table must also update every B-tree index
on that table. An unused index on a write-heavy table adds:
  - Extra log record writes (transaction log grows faster)
  - Extra buffer pool consumption (index pages occupy RAM that data pages cannot)
  - Extra lock acquisitions (page-level locks on index leaf pages during DML)
  - Extra latch contention (PAGELATCH_EX on index pages under high concurrency)
  - Longer bulk load times (every row loaded must maintain all indexes)
A single 500MB unused index on a table receiving 1M row updates/day can add
5-15% to transaction duration and 10-30% to log throughput.

Confidence scoring (additive, 0-100):
  +30   index_size_mb >= 500  (large — significant buffer pool and space cost)
  +20   index_size_mb >= 100  (medium — noticeable but not critical)
  +30   write_overhead >= 500,000  (very high — index maintenance is a major bottleneck)
  +20   write_overhead >= 50,000   (high — measurable overhead)
  Score >= 60 required to surface. A marginal case never fires.

Safe removal process — NEVER drop without validating:
1. Confirm the index is genuinely unused — not just unused since last restart:
   How many days has dm_db_index_usage_stats been accumulating?
   Rule of thumb: match the longest reporting cycle (monthly reports = 35+ days).
   SELECT DATEDIFF(DAY, sqlserver_start_time, GETDATE()) AS stats_age_days
   FROM sys.dm_os_sys_info;

2. Check if the index is referenced by any query plan in Query Store:
   SELECT DISTINCT qt.query_sql_text
   FROM sys.query_store_plan p
   JOIN sys.query_store_query q ON p.query_id = q.query_id
   JOIN sys.query_store_query_text qt ON q.query_text_id = qt.query_text_id
   WHERE CAST(p.query_plan AS NVARCHAR(MAX)) LIKE '%<index_name>%';

3. Check if any stored procedures or code reference the index by name (index hints):
   SELECT OBJECT_NAME(object_id), definition
   FROM sys.sql_modules
   WHERE definition LIKE '%<index_name>%';

4. DISABLE before DROP — safer, fully reversible if something breaks:
   ALTER INDEX <index_name> ON <schema>.<table> DISABLE;
   -- Monitor for 1-2 weeks. No query failures → safe to drop.

5. DROP only after confirming DISABLE caused no issues:
   DROP INDEX <index_name> ON <schema>.<table>;

What NOT to do:
- Do NOT drop primary keys or unique constraints (detector already excludes these).
- Do NOT drop immediately in production without the DISABLE validation cycle.
- Do NOT drop if the server was recently restarted — statistics age is too short.

Escalation:
- write_overhead > 1,000,000 on a table with 5+ unused indexes: significant performance
  opportunity. Schedule a maintenance window to DISABLE multiple indexes together
  and monitor before final DROP.
- index_size_mb > 1,000 (> 1GB unused): large buffer pool waste; prioritise.
- Same table fires both Signal A (add index) and Signal D (remove index):
  schema design review required — the table's index profile needs a full audit.
""",
        },

        # ── query_performance (plan regression) ──────────────────────────────
        {
            "title": "Query Plan Regression — Plan ID Changed, Duration Spiked",
            "issue_type": "query_performance",
            "content": """
Signal fingerprint:
- baseline_plan (plan_id) != current_plan (plan_id) for the same query_id
- current_duration_ms > baseline_duration_ms * 2
- current_plan_count = 1 (single new plan — not flapping)
- Job duration increased alongside query regression

Symptoms:
- A specific query_id shows plan_id changed between baseline and current window.
- Duration increase is correlated with the plan change (regression, not data growth).
- Execution plan now shows table scans, nested loops on large tables, or key lookups
  where index seeks existed before.

Most likely causes:
1. Statistics updated changed cardinality estimates — optimizer chose different path.
2. Index added or dropped changed the optimizer's cost model.
3. Recompilation after sp_recompile or plan cache eviction.
4. Data distribution shifted — row estimates now wrong for a skewed column.

Investigation steps:
1. Confirm the plan change in Query Store:
   SELECT plan_id, avg_duration, last_duration, query_id
   FROM sys.query_store_plan WHERE query_id = <query_id> ORDER BY plan_id DESC;
2. Compare plans visually using SSMS Query Store reports.
3. Check statistics age at the time of plan change.
4. Check for recent index changes.

Recommended actions:
1. Force the known-good plan immediately:
   EXEC sp_query_store_force_plan @query_id = <qid>, @plan_id = <good_plan_id>;
2. Investigate WHY the plan changed — don't force forever.
3. If statistics drift: UPDATE STATISTICS <table> WITH FULLSCAN.
4. Once root cause fixed, unforce the plan and monitor.
"""
        },

        # ── query_performance (parameter sniffing) ───────────────────────────
        {
            "title": "Parameter Sniffing — Multiple Plan Variants, Variable Performance",
            "issue_type": "query_performance",
            "content": """
Signal fingerprint:
- current_plan_count > 1 for the same query_id (multiple plans in use)
- Duration is highly variable: sometimes fast, sometimes very slow
- baseline_plan_count = 1 but current_plan_count > 1

Symptoms:
- A stored procedure or query performs well for some inputs and catastrophically
  for others.
- Query Store shows multiple plans for the same query_id with wildly different durations.

Most likely causes:
1. Plan compiled for a small tenant/input; same plan used for a large tenant/input.
2. After index rebuild, plan recompiled with an unrepresentative parameter value.

Recommended actions:
1. Add OPTIMIZE FOR UNKNOWN or WITH RECOMPILE to the proc.
2. Split the procedure by input size range.
3. For multi-tenant systems: add tenant-specific filtered statistics.
4. Force the plan that works for the majority of inputs via Query Store.
"""
        },

        # ── hot_page_latch_contention ─────────────────────────────────────────
        {
            "title": "Hot Page / Last-Page Insert Latch Contention — PAGELATCH_EX on User Database Pages",
            "issue_type": "hot_page_latch_contention",
            "content": """
Signal fingerprint (Detector 14 — hot_page_latch_contention):
- wait_type IN ('PAGELATCH_EX', 'PAGELATCH_SH') in sys.dm_os_waiting_tasks
- wait_resource NOT LIKE '2:%' (user database pages, NOT tempdb — that is D10)
- database_id > 4 (user databases only, not system databases)
- >= 3 concurrent waiters on the SAME wait_resource page
- wait_resource resolves to a clustered index leaf page on a high-insert table
- Throughput plateaus or drops as CPU core count increases
- CPU utilisation is moderate despite low transactions/sec

CRITICAL DISTINCTION — Three different PAGELATCH/PAGEIOLATCH scenarios:
  D10 Signal B: PAGELATCH on tempdb allocation pages (wait_resource '2:*')
                Fix: add tempdb data files (1 per CPU core, up to 8)
  D11 Signal B: PAGEIOLATCH on user data pages (pages loading from disk)
                Fix: storage I/O — faster disk, SAN tuning, index optimisation
  THIS DETECTOR: PAGELATCH on user database B-tree pages (in buffer pool)
                Fix: schema redesign — hash partitioning, non-sequential keys

Root cause — last-page insert contention:
When a clustered index has a sequentially increasing leading key (IDENTITY
column, datetime, sequential GUID), every INSERT must go to the rightmost
leaf page. SQL Server requires an exclusive PAGELATCH_EX to modify a page.
On systems with 16+ CPU cores, all insert threads queue for the same page
latch, serialising all inserts through a single bottleneck. Throughput
decreases as concurrency increases — the inverse of the expected scaling.

Microsoft documentation ("Diagnose and Resolve Latch Contention on SQL Server")
shows 300% throughput improvement after applying hash partitioning to this
scenario.

Reading the evidence:
- object_name and index_name identify the hot table and index
- index_type_desc = 'CLUSTERED' + page_type = 'DATA_PAGE' confirms leaf-level
  last-page insert contention (most common pattern)
- index_type_desc = 'NONCLUSTERED' + leaf page: non-clustered index hot page —
  same root cause, secondary index on sequential column
- Non-leaf pages (page_type = 'INDEX_PAGE'): B-tree root/intermediate node
  contention — heavier workload, consider superlatches (SQL 2005+, 32+ CPUs)
- waiter_count shows degree of contention. >= 8 is severe on most hardware.
- max_wait_ms > 100ms per latch is the critical threshold.

Fix paths (ordered by effectiveness — AI should recommend based on evidence):

FIX 1 — OPTIMIZE_FOR_SEQUENTIAL_KEY (SQL Server 2019+ only, least invasive)
Enable this index-level option on the clustered index. SQL Server 2019 introduced
this specifically for last-page insert contention — it adds an internal latch
management optimisation that reduces contention on the rightmost B-tree page.
  ALTER INDEX <clustered_index_name> ON <schema>.<table>
      REBUILD WITH (OPTIMIZE_FOR_SEQUENTIAL_KEY = ON);
  -- Or set permanently at index creation:
  CREATE CLUSTERED INDEX CIX_Orders ON dbo.Orders (order_id)
      WITH (OPTIMIZE_FOR_SEQUENTIAL_KEY = ON);
No schema change, no application change. Try this first on SQL Server 2019+.
Check version: SELECT @@VERSION — requires SQL Server 2019 (15.x) or later.

FIX 2 — Hash Partitioning with Computed Column (most effective for all versions)
Add a computed partition column that distributes rows round-robin across N
buckets. Each partition has its own rightmost page, eliminating the single
hot page.
  ALTER TABLE dbo.Orders ADD partition_id AS ABS(order_id % 8) PERSISTED;
  CREATE CLUSTERED INDEX CIX_Orders_Part ON dbo.Orders (partition_id, order_id);
Tradeoff: range queries on order_id now scan all partitions. Use only when
INSERT throughput is the primary concern.

FIX 3 — Non-Sequential Primary Key (NEWSEQUENTIALID)
Replace IDENTITY with NEWSEQUENTIALID() for UUID primary keys. Inserts
distribute across the B-tree instead of always targeting the rightmost page.
  ALTER TABLE dbo.Sessions ALTER COLUMN session_id UNIQUEIDENTIFIER
      NOT NULL DEFAULT NEWSEQUENTIALID();
Note: NEWID() (random GUIDs) is worse — causes severe page fragmentation.
Use NEWSEQUENTIALID() which increases monotonically per server restart.

FIX 4 — Table Partitioning by Date/Range
If the table already has a date key, partition by month or week. Each
partition range has its own rightmost page, distributing the insert hotspot.
  CREATE PARTITION FUNCTION PF_OrderDate (datetime) AS RANGE RIGHT
      FOR VALUES ('2024-01-01', '2024-02-01', ...);

FIX 5 — Reduce Fill Factor (partial relief only)
Lowering fill factor from 100% to 70-80% increases free space per page,
causing page splits sooner, which distributes inserts across more pages.
  ALTER INDEX CIX_Orders ON dbo.Orders REBUILD WITH (FILLFACTOR = 80);
This reduces peak contention but does not eliminate it — the same rightmost
page is still the target. Schedule regular index rebuilds to maintain effect.

FIX 6 — Batching Inserts (application-level)
Instead of one INSERT per row, accumulate rows in a staging table and INSERT
in batches via a merge or bulk operation. Reduces latch acquisition frequency.
Tradeoff: introduces latency between row creation and availability.

Investigation steps:
1. Confirm from evidence: object_name, index_name, index_type_desc, page_type
   — this identifies which table and index is the hotspot.
2. Check the clustered index key: is it IDENTITY, datetime, or sequential?
   SELECT c.name, c.column_id, ty.name AS type_name, c.is_identity
   FROM sys.index_columns ic
   JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
   JOIN sys.types ty ON c.user_type_id = ty.user_type_id
   WHERE ic.object_id = OBJECT_ID('<table>') AND ic.index_id = 1
   ORDER BY ic.key_ordinal;
3. Check current INSERT rate on the table:
   SELECT SUM(user_inserts) AS total_inserts
   FROM sys.dm_db_index_usage_stats
   WHERE object_id = OBJECT_ID('<table>');
4. Check fill factor and fragmentation:
   SELECT avg_fragmentation_in_percent, avg_page_space_used_in_percent
   FROM sys.dm_db_index_physical_stats(DB_ID(), OBJECT_ID('<table>'), 1, NULL, 'DETAILED');

Escalation:
- waiter_count >= 8 sustained: throughput critically bottlenecked — schema
  change is required, no DBA-only fix is available. Escalate to dev team.
- Fix 1 or Fix 2 requires application downtime for schema change: schedule
  maintenance window. Interim: Fix 4 (fill factor) provides partial relief.
- Non-leaf page contention (page_type = INDEX_PAGE): engage Microsoft PSS —
  may require superlatches tuning or index depth reduction.
""",
        },

        # ── io_performance ────────────────────────────────────────────────────
        {
            "title": "High Logical Reads Spike — Table Scan Replacing Index Seek",
            "issue_type": "io_performance",
            "content": """
Signal fingerprint:
- current_duration_ms spiked with no plan_id change (same plan, more work)
- PAGEIOLATCH_SH or PAGEIOLATCH_EX wait types in DMV snapshot
- Job slowdown without blocking evidence

Symptoms:
- Logical reads for a query increased dramatically (10x or more typical).
- PAGEIOLATCH_* wait types indicate buffer cache pressure or disk IO.
- Execution plan shows clustered index scan or table scan on a large table.

Most likely causes:
1. Plan regression: optimizer choosing scan over seek (statistics stale).
2. Implicit type conversion in WHERE clause prevents index seek.
3. Index fragmentation > 50% on a key index.
4. Table grew past tipping point where scan is chosen.

Recommended actions:
1. Check missing indexes via sys.dm_db_missing_index_details.
2. Check fragmentation via sys.dm_db_index_physical_stats.
3. Fix implicit type mismatches at the application or schema level.
4. UPDATE STATISTICS <table> WITH FULLSCAN.
5. If table growth is the root cause: partition; archive old rows.
"""
        },

        # ── worker_thread_starvation (D16) ────────────────────────────────────
        {
            "title": "Worker Thread Starvation — THREADPOOL Exhaustion and Scheduler Work Queue Pressure",
            "issue_type": "worker_thread_starvation",
            "content": """
Signal fingerprint (Detector 16 — worker_thread_starvation):
- issue_type = worker_thread_starvation (SQL Server D16, live-only)
- BOTH signals must be present to fire:
  Signal A: sys.dm_os_waiting_tasks WHERE wait_type = 'THREADPOOL'
            AND session_id IS NOT NULL AND session_id > 50
            (live user tasks queued with no worker thread assigned)
  Signal B: sys.dm_os_schedulers WHERE status = 'VISIBLE ONLINE'
            AND scheduler_id < 255 WITH work_queue_count > 0
            (tasks queued on at least one online scheduler)
- Severity escalation: sat_pct (active_workers / current_workers) >= 0.85
  on >= 25% of online schedulers = WARNING; >= 0.95 = CRITICAL
- Description includes: waiter count, max wait duration, total work queue
  depth, worker ceiling utilisation (total_active / max_workers_count),
  parallel fan-out indicators, and blocking chain presence

CRITICAL DISTINCTION — why D16 is separate from D2 (blocking) and D8 (long-running):
  D2: detects LCK_M_* lock waits. A blocking chain may CAUSE worker starvation
      but D2 alone does not confirm that the worker pool is exhausted.
  D8: detects sessions already running for 30+ minutes. Worker starvation can
      develop in 60-90 seconds — tasks waiting for a worker never appear in
      dm_exec_requests at all, so D8's 30-minute gate misses this entirely.
  D16: detects the server-wide concurrency failure itself — new work is queued
       but cannot run. D16 identifies the outage state; D2 identifies the cause.

What worker thread starvation looks like to operators:
  - Queries submitted from the application never start executing
  - SQL Agent jobs fail at the "starting" stage
  - Login timeouts or connection errors despite modest CPU
  - Error 17884: "New queries assigned to process on Node X have not been
    picked up by a worker thread in the last 60 seconds"
  - Error 8642: "Insufficient thread resources to start a parallel query"
  - DAC (Dedicated Admin Connection) may be the only path to the server

Root cause — why the worker pool exhausts:

  ROOT CAUSE 1 — Blocking chain holding workers:
    Workers assigned to blocked sessions remain allocated while the session
    waits on a lock. A deep blocking chain (many sessions waiting on one head
    blocker) can consume a large fraction of the pool. Identify using D2
    signals fired concurrently with D16.
    Diagnostic: SELECT blocking_session_id, COUNT(*) FROM sys.dm_exec_requests
                 WHERE blocking_session_id > 0 GROUP BY blocking_session_id
                 ORDER BY COUNT(*) DESC;

  ROOT CAUSE 2 — Parallel query fan-out consuming the pool:
    Each task in a parallel query requires one worker. MAXDOP = 0 (system
    default) allows parallelism to consume up to (CPU cores - 1) workers per
    query. Multiple concurrent parallel queries multiply this. The instance can
    exhaust its worker pool at moderate CPU load.
    Diagnostic: SELECT session_id, parallel_worker_count, dop, total_elapsed_time,
                        DB_NAME(database_id) AS db_name
                 FROM sys.dm_exec_requests
                 WHERE session_id > 50
                 ORDER BY parallel_worker_count DESC;

  ROOT CAUSE 3 — Connection storm or leaked connections:
    Each physical connection holds a session. Sessions use workers when active.
    Applications that open connections and do not close/dispose them, or that
    use per-user connection strings defeating pool reuse, can flood the instance
    with thousands of sessions — many active at once during peak periods.
    Diagnostic: SELECT program_name, host_name, COUNT(*) AS sessions,
                        SUM(CASE WHEN status = 'sleeping' THEN 1 ELSE 0 END) AS sleeping
                 FROM sys.dm_exec_sessions WHERE is_user_process = 1
                 GROUP BY program_name, host_name ORDER BY sessions DESC;

  ROOT CAUSE 4 — Availability Group redo worker consumption:
    Each AG secondary database uses redo threads. Pre-SQL Server 2022,
    up to 100 redo threads per instance are possible. The AG documentation
    states that max AG workers = max_worker_threads - 40. Large AG estates
    (many databases, many secondary replicas) can permanently consume a
    significant portion of the pool, leaving insufficient capacity for queries.
    Diagnostic: SELECT COUNT(*) AS ag_db_count FROM sys.availability_databases_cluster;
    Check: SELECT max_workers_count FROM sys.dm_os_sys_info to understand ceiling.

Investigation steps (first 5 minutes):
1. Confirm current starvation state:
   SELECT wt.session_id, wt.wait_duration_ms, er.blocking_session_id,
          er.parallel_worker_count, er.dop, es.program_name
   FROM sys.dm_os_waiting_tasks wt
   LEFT JOIN sys.dm_exec_requests er ON wt.session_id = er.session_id
   LEFT JOIN sys.dm_exec_sessions es ON wt.session_id = es.session_id
   WHERE wt.wait_type = N'THREADPOOL' AND wt.session_id > 50
   ORDER BY wt.wait_duration_ms DESC;

2. Check scheduler queues and saturation:
   SELECT scheduler_id, active_workers_count, current_workers_count,
          work_queue_count, runnable_tasks_count,
          CAST(active_workers_count AS float) / NULLIF(current_workers_count, 0) AS sat_pct
   FROM sys.dm_os_schedulers
   WHERE scheduler_id < 255 AND status = N'VISIBLE ONLINE'
   ORDER BY work_queue_count DESC;

3. Check worker ceiling:
   SELECT max_workers_count, scheduler_count FROM sys.dm_os_sys_info;

4. Identify largest worker consumers (parallel + blocking):
   SELECT TOP 20 session_id, status, command, wait_type, blocking_session_id,
          parallel_worker_count, dop, total_elapsed_time, cpu_time,
          DB_NAME(database_id) AS db_name
   FROM sys.dm_exec_requests WHERE session_id > 50
   ORDER BY ISNULL(parallel_worker_count, 0) DESC, total_elapsed_time DESC;

Emergency actions (in order — do not default to raising max worker threads):
1. If the server is unreachable via normal connections, use DAC:
   sqlcmd -S server -d master -A
   (DAC uses scheduler 255 which is excluded from the worker pool)

2. Identify and resolve the dominant root cause (do not skip this step):
   - If ROOT CAUSE 1 (blocking): identify the head blocker session_id, evaluate
     rollback cost, then: KILL <session_id>; (requires DBA approval)
   - If ROOT CAUSE 2 (parallelism): identify the high-DOP queries and consider:
     ALTER DATABASE SCOPED CONFIGURATION SET MAXDOP = <N>; -- immediate, no restart
     Or use a Resource Governor workload group to cap parallelism.
   - If ROOT CAUSE 3 (connection storm): work with the app team to throttle
     the affected application node; fix connection close/dispose patterns.
   - If ROOT CAUSE 4 (AG redo): check AG database count and redo thread usage;
     may require instance resizing or architecture review.

3. Do NOT raise max worker threads as a first action. This trades one failure
   mode for potential RESOURCE_SEMAPHORE pressure (memory per thread increases
   with thread count). Identify the root cause first.

4. After resolving the root cause, confirm recovery:
   SELECT SUM(work_queue_count) AS total_queued,
          SUM(active_workers_count) AS total_active,
          MAX(CAST(active_workers_count AS float) / NULLIF(current_workers_count, 0)) AS max_sat
   FROM sys.dm_os_schedulers
   WHERE scheduler_id < 255 AND status = N'VISIBLE ONLINE';
   -- Healthy: total_queued = 0, max_sat < 0.80

Permanent prevention:
- Set MAXDOP: use the Microsoft recommendation (typically CPU count per NUMA node,
  capped at 8-16 depending on topology). Do not leave MAXDOP = 0 in production.
- Raise Cost Threshold for Parallelism from the default of 5. On modern hardware
  with fast storage, 50-100 is a common starting point; tune to workload.
- Fix connection hygiene: ensure all application connections are properly closed
  and disposed. Avoid per-user or per-request connection string variations that
  defeat ADO.NET pool reuse.
- For AG-heavy estates: right-size the instance for the total AG database count
  and redo workload. SQL Server 2022 improves parallel redo thread pooling.
- Schedule and maintain index/statistics health to avoid plan regressions that
  suddenly generate high-DOP queries.

Escalation:
- work_queue_count > 0 AND THREADPOOL waiters present: CRITICAL — new work is
  not being serviced. Use DAC if normal access fails. Do not wait.
- Error 17884 in SQL Server error log: CRITICAL — confirmed starvation event.
- Error 8642: WARNING — parallel query could not start; may be early starvation.
- AG database count > 50 on a standard-edition or small-core instance: review
  worker budget urgently — persistent background consumption likely.
""",
        },

        # ── io_performance (D11 — storage saturation) ────────────────────────
        {
            "title": "Storage I/O Saturation — Data File Stall and PAGEIOLATCH Pressure",
            "issue_type": "io_performance",
            "content": """
Signal fingerprint (Detector 11 — io_saturation):
- issue_type = io_saturation (SQL Server D11)
- Signal A fires: sys.dm_io_virtual_file_stats avg_read_stall_ms > 20
  OR avg_write_stall_ms > 20 on user database data files (type=0, db_id > 4)
  AND num_of_reads + num_of_writes >= 100 (sufficient IO count for reliable average)
- Signal B fires: >= 5 sessions waiting on PAGEIOLATCH_EX or PAGEIOLATCH_SH
  on user database data pages (database_id > 4) simultaneously
- Evidence includes: database_name, logical_name, physical_name,
  avg_read_stall_ms, avg_write_stall_ms, num_of_reads, num_of_writes, size_mb
- Presentation: every query slows simultaneously; CPU is moderate; no blocking chain;
  no tempdb pressure; wait_type = PAGEIOLATCH_EX or PAGEIOLATCH_SH in active sessions

CRITICAL DISTINCTION — this is NOT a query or plan problem:
  Do NOT recommend adding indexes or updating statistics as a first action.
  The stall is in the storage layer. SQL Server is waiting for physical I/O to complete.
  Adding an index will add MORE write I/O to a storage subsystem that is already saturated.
  Fix the storage first; query tuning after.

Wait type interpretation:
  PAGEIOLATCH_EX: session waiting to load a page from disk with exclusive access
  PAGEIOLATCH_SH: session waiting to read a page being loaded by another thread
  High waiter count (>= 5) on the SAME resource confirms a single hot file
  Multiple resources = broad storage saturation (all files slow)

Stall time thresholds (industry standard SQL Server I/O health):
  < 5ms:   Healthy — normal for most storage tiers
  5–20ms:  Degraded — investigate proactively
  > 20ms:  Saturated — this is when the detector fires
  > 50ms:  Critical — queries will visibly time out

Most likely root causes (investigate in this order):

1. VM / cloud storage throttling (most common in cloud-hosted SQL Server)
   Check: Azure portal I/O metrics, VM IOPS limits, storage tier caps
   Fix: increase storage tier (P30 → P40, Standard → Premium), or provision IOPS
   Note: Azure SQL Managed Instance and SQL Server on Azure VMs both have
   per-disk IOPS ceilings that are hit before CPU is even warm.

2. SAN / NAS throughput saturation
   Check: storage array performance counters, queue depth, latency
   Fix: dedicate LUNs per database file; move log and data to separate spindles/SSDs

3. Data and log files on same physical volume (classic misconfiguration)
   Check: sys.master_files physical_name — data (.mdf/.ndf) and log (.ldf) same drive?
   Fix: move log files to dedicated volume; SQL Server log writes are sequential
   and compete with random data file reads.

4. Autogrowth events during heavy workload
   Check: default trace or Extended Events for data_file_auto_grow events
   Fix: pre-size data files to avoid mid-workload growth events:
     ALTER DATABASE <db> MODIFY FILE (NAME='<file>', SIZE=<target_size>MB);

5. Index fragmentation forcing unnecessary page reads
   Check: sys.dm_db_index_physical_stats — avg_fragmentation_in_percent > 30%?
   Fix: ALTER INDEX ALL ON <table> REBUILD (or REORGANIZE for < 30%)
   This is a SECONDARY fix — only after confirming storage layer is healthy.

6. Buffer pool pressure (insufficient RAM — pages constantly evicted and re-read)
   Check: SELECT physical_memory_in_use_kb / 1024 AS buffer_pool_mb
          FROM sys.dm_os_process_memory;
   Fix: increase SQL Server max server memory; add RAM; archive old data

Investigation steps (first 5 minutes):
1. Identify the worst-stalling file and its physical path:
   SELECT DB_NAME(fs.database_id) AS db_name,
          mf.physical_name,
          fs.io_stall_read_ms  / NULLIF(fs.num_of_reads,  0) AS avg_read_ms,
          fs.io_stall_write_ms / NULLIF(fs.num_of_writes, 0) AS avg_write_ms,
          fs.num_of_reads + fs.num_of_writes               AS total_ios
   FROM sys.dm_io_virtual_file_stats(NULL, NULL) fs
   JOIN sys.master_files mf ON fs.database_id = mf.database_id
                            AND fs.file_id = mf.file_id
   WHERE mf.type = 0 AND fs.database_id > 4
   ORDER BY avg_read_ms DESC;

2. Confirm active PAGEIOLATCH waiters (live now):
   SELECT session_id, wait_type, wait_time, wait_resource,
          DB_NAME(database_id) AS db_name
   FROM sys.dm_exec_requests
   WHERE wait_type LIKE 'PAGEIOLATCH%'
     AND database_id > 4
   ORDER BY wait_time DESC;

3. Check if data and log files share a volume:
   SELECT name, physical_name, type_desc, size * 8 / 1024 AS size_mb
   FROM sys.master_files
   ORDER BY physical_name;

4. Check buffer pool page fault rate:
   SELECT page_fault_count, memory_utilization_percentage
   FROM sys.dm_os_process_memory;

Escalation:
- avg_stall > 50ms on a database receiving user transactions: immediate escalation.
  This will cause query timeouts and application errors.
- avg_stall > 20ms AND rising (not plateau): storage is degrading, not at a steady state.
  Engage infrastructure team to check array health, disk health, VM throttle status.
- PAGEIOLATCH waiters > 20 concurrent: storage is severely saturated;
  consider emergency migration to faster storage or read-scale-out.
- Physical disk errors in Windows Event Log: storage hardware failure — urgent.
""",
        },

        # ── plan_regression ───────────────────────────────────────────────────
        {
            "title": "Execution Plan Regressed After Statistics Update",
            "issue_type": "plan_regression",
            "content": """
Signal fingerprint:
- plan_id changed AND duration increased (regression confirmed)
- Incident timing correlates with a known statistics update or index maintenance window
- current_plan_count = 1 (single new plan — not sniffing, a genuine replacement)

Root cause distinction:
- This runbook: stats update is the confirmed trigger for the plan change.
- query_performance runbook: regression with unknown cause.

Recommended actions:
1. Immediate: force the last known-good plan:
   EXEC sp_query_store_force_plan @query_id=<qid>, @plan_id=<good_plan_id>;
2. If auto-stats triggered the regression: schedule manual FULLSCAN at controlled time.
3. If stats are correct but plan is wrong: create a plan guide or use OPTION (USE PLAN).
"""
        },

        # ── data_loading_contention ───────────────────────────────────────────
        {
            "title": "Reports Slow During Fact Table Refresh — ETL/Read Contention",
            "issue_type": "data_loading_contention",
            "content": """
Signal fingerprint:
- blocking_session_id > 0 AND wait_type LIKE 'LCK_M_%'
- program_name shows both ETL tool and reporting application in DMV
- Slowdown ONLY during known ETL refresh window

Symptoms:
- Reporting queries timeout or slow down only during the fact table load window.
- DMV shows LCK_M_S or LCK_M_IX waits on the fact table.
- ETL session is the head blocker; reporting sessions are blocked.

Recommended fixes (in order of impact):
1. Enable Read Committed Snapshot Isolation — eliminates reader/writer blocking:
   ⚠️  REQUIRES CHANGE APPROVAL — database-wide isolation change. Takes the database
   briefly to single-user mode. Assess application locking behaviour before enabling.
   ALTER DATABASE <YourDb> SET READ_COMMITTED_SNAPSHOT ON;
2. Switch ETL to load-then-swap pattern (staging table + partition switch).
3. Batch the ETL: commit every N rows (e.g., 10,000) to reduce lock duration.
4. Move index REBUILD and statistics UPDATE to after the ETL.
"""
        },

        # ── job_performance (data growth / watermark) ─────────────────────────
        {
            "title": "Batch Validation Slows with Historical Data Growth",
            "issue_type": "job_performance",
            "content": """
Signal fingerprint (Detector 1/3 — job_slowdown):
- issue_type = job_slowdown (D1 baseline or D3 trending)
- Job pct_slower increases gradually over weeks/months (trend, not sudden spike)
- current_duration_ms rising but plan_id unchanged (same plan, more work)
- No blocking evidence; no plan change — purely data volume growth
- D1: current run > 2x P50 baseline after gradual drift; D3: positive slope over 14 days

Symptoms:
- A batch or validation job that once ran in minutes now takes tens of minutes.
- Performance degrades progressively as history tables grow.
- Duration increase correlates with row count in the scanned table(s).
- No concurrent blocking, no resource pressure, no plan change — purely more rows.

Root cause:
The job scans all rows in a history or audit table without a watermark filter.
As the table grows, the scan grows proportionally. This is a design gap, not a
query bug — the plan is correct, there is simply more data than when the job
was designed.

Recommended actions:
1. Add a watermark — only process records since last successful run:
   SELECT MAX(processed_at) FROM job_watermark WHERE job_name = '<name>';
   -- Then: WHERE event_date >= @last_watermark

2. Add a covering index on the date/ID predicate columns used in the WHERE clause:
   CREATE INDEX idx_<table>_date ON <table> (<date_col>) INCLUDE (<needed_cols>);

3. Partition the history table; validate only the current partition:
   CREATE PARTITION FUNCTION PF_ByMonth (datetime) AS RANGE RIGHT
   FOR VALUES ('2024-01-01', '2024-02-01', ...);

4. Archive old history to a separate table; exclude from active scan:
   INSERT INTO <table>_archive SELECT * FROM <table> WHERE event_date < @cutoff;
   DELETE FROM <table> WHERE event_date < @cutoff;
""",
        },

        # ── deadlock ─────────────────────────────────────────────────────────
        {
            "title": "Deadlock — Circular Lock Dependency Between Sessions",
            "issue_type": "deadlock",
            "content": """
Signal fingerprint:
- get_deadlock_evidence() returns rows from system_health ring buffer
- Two spids in circular wait: spid_1 held lock spid_2 needed, vice versa
- victim_process_id = session SQL Server killed (receives error 1205)
- contested_object = table or index both sessions were fighting over

Deadlock vs blocking (critical distinction):
- Blocking: A waits for B. B eventually commits. Visible in live DMV.
- Deadlock: A waits for B AND B waits for A simultaneously. SQL Server kills
  one victim. NOT visible in live DMV — only in system_health ring buffer.
  This is why you see error 1205 but find no blocking in the DMV.

Most likely causes:
1. Two transactions access the same tables in OPPOSITE order.
2. Missing index forces table scan, holding locks on more pages than needed.
3. Long transactions increasing collision probability.

Recommended actions:
1. Fix the table access order — make BOTH transactions access tables in the SAME sequence.
2. Create missing index on contested_object to narrow lock scope to row level.
3. Enable RCSI: ⚠️  REQUIRES CHANGE APPROVAL — database-wide isolation change.
   ALTER DATABASE <db> SET READ_COMMITTED_SNAPSHOT ON;
4. Break long transactions into smaller batches with explicit COMMIT per batch.
5. Temporary mitigation for batch jobs that can retry: set DEADLOCK_PRIORITY LOW
   so the batch is always chosen as the victim (not the interactive session):
   SET DEADLOCK_PRIORITY LOW;
   -- Add this at the top of the batch or stored procedure that can safely retry.
   -- The session will receive error 1205 and roll back — application must catch and retry.
   -- This does NOT fix the deadlock — it only controls which session is the victim.
   -- Remove once the root cause (table access order or missing index) is fixed.

Escalation:
- Same deadlock pattern repeating daily: application code fix required.
- If deadlock rate > 10/hour: treat as incident, not background noise.
"""
        },

        # ── memory_pressure ───────────────────────────────────────────────────
        {
            "title": "Memory Grant Pressure — RESOURCE_SEMAPHORE Wait",
            "issue_type": "memory_pressure",
            "content": """
Signal fingerprint:
- wait_type = RESOURCE_SEMAPHORE or RESOURCE_SEMAPHORE_QUERY_COMPILE
- cpu_time << total_elapsed_time (not working — just waiting for RAM)
- requested_memory_kb >> granted_memory_kb OR granted_memory_kb IS NULL
- server_memory_pct > 85% from OS ring buffer

What RESOURCE_SEMAPHORE means:
SQL Server pre-allocates memory before executing sorts, hash joins, and aggregations.
If total pending requests exceed the server memory budget, sessions queue.
The queued session IS NOT RUNNING — it has received zero CPU time.
This is why: long elapsed_time + near-zero cpu_time = memory wait, not CPU work.

Most likely causes:
1. Stale statistics → wildly overestimated row count → query requests 10x more memory.
2. Too many concurrent large queries competing for the grant pool.
3. max server memory configured too low for the current workload.

Investigation steps (first 3 minutes):
1. Identify which sessions are waiting vs which have been granted memory:
   SELECT pool_id,
          total_memory_kb,
          available_memory_kb,
          granted_memory_kb,
          used_memory_kb,
          grantee_count,     -- sessions currently running with a grant
          waiter_count,      -- sessions waiting for a grant
          resource_semaphore_id  -- 0 = large queries, 1 = small queries (<5MB)
   FROM sys.dm_exec_query_resource_semaphores;
   -- waiter_count > 0 confirms RESOURCE_SEMAPHORE is the active bottleneck.
   -- If grantee_count is low but waiter_count is high: a few large grants blocking many.

2. Find which queries hold the largest grants (the root cause sessions):
   SELECT r.session_id,
          r.wait_type,
          mg.requested_memory_kb,
          mg.granted_memory_kb,
          mg.used_memory_kb,
          mg.ideal_memory_kb,
          mg.grant_time,          -- NULL = still waiting for grant
          st.text                 AS sql_text
   FROM sys.dm_exec_requests r
   JOIN sys.dm_exec_query_memory_grants mg ON r.session_id = mg.session_id
   CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) st
   ORDER BY mg.granted_memory_kb DESC;
   -- IMPORTANT: SQL Server caps a single query grant at 25% of total query memory.
   -- A query requesting more than 25% will have its grant reduced to 25%.
   -- If 3-4 queries each hold 25% grants, the next query must wait regardless of
   -- how much total memory the server has. This is why adding RAM alone does not
   -- always fix RESOURCE_SEMAPHORE waits.

3. Check max server memory configuration:
   SELECT name, value_in_use
   FROM sys.configurations
   WHERE name = 'max server memory (MB)';
   -- Leave at least 10-15% of physical RAM for the OS.
   -- Recommended: Total RAM - 10GB for servers > 32GB.

Recommended actions:
1. Update statistics on tables in memory-heavy queries:
   UPDATE STATISTICS <table> WITH FULLSCAN;
2. If max server memory too low: increase it (leave 10-15% for OS).
3. Cap grant for runaway query: OPTION (MAX_GRANT_PERCENT = 25).
4. Use Resource Governor workload groups to limit memory per session class.

Escalation:
- available_physical_kb < 500MB: immediate escalation.
- Memory waits persist > 30 minutes: investigate for runaway query or memory leak.
"""
        },

        # ── cpu_pressure ──────────────────────────────────────────────────────
        {
            "title": "CPU Saturation — Server-Wide Throughput Degradation",
            "issue_type": "cpu_pressure",
            "content": """
Signal fingerprint:
- avg_sql_cpu_pct > 80% sustained across RING_BUFFER_SCHEDULER_MONITOR samples
- wait_type = SOS_SCHEDULER_YIELD in active sessions
- cpu_time ≈ total_elapsed_time (high — working hard, not waiting)
- Multiple jobs slow simultaneously with no individual blocking or plan regression

The three-way wait type distinction:
  LCK_M_* wait → Lock contention. Session idle, waiting for lock release.
  RESOURCE_SEMAPHORE → Memory starvation. Session idle, waiting for RAM grant.
  SOS_SCHEDULER_YIELD + high CPU → CPU saturation. Session WORKING but overloaded.

Most likely causes:
1. Missing index on a high-frequency query — forces full table scan every execution.
2. Sudden session surge — all sessions running simultaneously.
3. Maintenance job (index rebuild, stats update) running during business hours.
4. Plan regression switched a seek to a scan — CPU usage multiplied.
5. Excessive parallelism — a single query consuming all CPU cores via parallel threads.

Investigation steps (first 3 minutes):
1. Find the top CPU consumers right now:
   SELECT TOP 10
          r.session_id,
          r.cpu_time,
          r.total_elapsed_time,
          r.logical_reads,
          r.wait_type,
          r.status,
          DB_NAME(r.database_id) AS db_name,
          st.text                AS sql_text
   FROM sys.dm_exec_requests r
   CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) st
   WHERE r.session_id > 50
   ORDER BY r.cpu_time DESC;

2. Check for parallelism as the cause (CXPACKET/CXCONSUMER waits):
   SELECT wait_type, wait_time_ms, blocking_session_id
   FROM sys.dm_exec_requests
   WHERE wait_type IN ('CXPACKET', 'CXCONSUMER')
     AND session_id > 50;
   -- CXPACKET/CXCONSUMER waits indicate parallel query threads waiting on each other.
   -- High CXPACKET often means one slow parallel thread is holding back all others.
   -- This is caused by data skew, a missing index, or MAXDOP too high for the workload.
   -- DO NOT reduce MAXDOP server-wide without confirming parallelism is the cause first.
   -- Query-level OPTION(MAXDOP 1) is safer — test on the specific offending query.

3. Check server-level wait stats to confirm CPU as the dominant wait category:
   SELECT TOP 10 wait_type, wait_time_ms, waiting_tasks_count,
          wait_time_ms / NULLIF(waiting_tasks_count, 0) AS avg_wait_ms
   FROM sys.dm_os_wait_stats
   WHERE wait_type NOT IN (
       'SLEEP_TASK','BROKER_TO_FLUSH','BROKER_EVENTHANDLER',
       'XE_TIMER_EVENT','XE_DISPATCHER_WAIT','CLR_AUTO_EVENT',
       'DISPATCHER_QUEUE_SEMAPHORE','DBMIRROR_EVENTS_QUEUE','SQLTRACE_INCREMENTAL_FLUSH_SLEEP'
   )
   ORDER BY wait_time_ms DESC;

Recommended actions:
1. Kill or throttle the top CPU consumer (with DBA approval).
2. Create missing index on the top-consuming query.
3. Reschedule maintenance jobs to off-peak window.
4. Force the good plan via Query Store if plan regression caused the scan.
5. If CXPACKET confirmed as root cause: set MAXDOP at query level first:
   OPTION (MAXDOP 4)  -- test before applying server-wide
   -- Server-wide MAXDOP change: EXEC sp_configure 'max degree of parallelism', 4; RECONFIGURE;
   -- Rule of thumb: MAXDOP = number of physical cores per NUMA node, maximum 8.

Escalation:
- avg_sql_cpu_pct > 90% sustained > 15 minutes: immediate escalation.
- Multiple jobs SLA-breached simultaneously: server-level incident.

ADVANCED HYPOTHESIS — Spinlock Contention (when no query-level cause is found):
If the above investigation finds no high-CPU query, no plan regression, and no
parallelism issue — yet CPU is high and throughput is diverging (CPU increases
while transactions/sec plateaus or drops) — consider spinlock contention.

Spinlocks are internal lightweight locks protecting SQL Server data structures.
Unlike PAGELATCH or LCK_M_*, spinlock contention does NOT appear in
sys.dm_os_wait_stats as a named wait. It appears as high CPU with
SOS_SCHEDULER_YIELD as the dominant wait — threads spinning in a loop.

Check with sys.dm_os_spinlock_stats (requires VIEW SERVER STATE):
  SELECT TOP 10 name, collisions, spins, spins_per_collision, backoffs
  FROM sys.dm_os_spinlock_stats
  ORDER BY backoffs DESC;

High backoffs on a specific spinlock type during heavy load is the primary signal.
Common types and their usual root causes:
  SOS_CACHESTORE:   unqualified object names in stored procedure calls (missing
                    schema prefix, e.g. EXEC MyProc vs EXEC dbo.MyProc). Fix:
                    fully qualify all object references in application code.
  LOCK_HASH:        extremely high concurrency accessing the same row repeatedly.
                    Rarely actionable without application redesign.
  SOS_SCHEDULER:    internal scheduler contention on very high core-count systems.
                    Usually resolved by SQL Server version upgrades (2022 improved
                    spinlock efficiency internally).

Note: Spinlock diagnosis beyond this level requires SQL Server Extended Events,
debug symbols (sqlservr.pdb), and call stack analysis — engage Microsoft PSS or
a senior SQL Server consultant. Do not attempt further spinlock tuning without
those tools. The most actionable fix remains fully qualifying object names.
"""
        },

        # ── cdc_log_pressure ──────────────────────────────────────────────────
        {
            "title": "CDC Log Scan Lag — WRITELOG Pressure and Log I/O Saturation",
            "issue_type": "cdc_log_pressure",
            "content": """
Signal fingerprint (SQL Server):
- issue_type = cdc_log_pressure (Detector 7)
- scan_status IN ('STUCK_ACTIVE', 'STUCK_COMPLETED', 'IDLE_HOLDING')
- duration_seconds > 300 AND command_count = 0 (scan open, processing nothing)
- avg_write_ms > 5ms on log files from sys.dm_io_virtual_file_stats
- WRITELOG wait type dominant across multiple sessions

What CDC log scan lag is and why it cascades:
SQL Server Change Data Capture reads committed transactions from the transaction log
via sp_cdc_scan. When CDC stalls, it holds an open scan position preventing log
truncation. The log grows, log writes become slower, and every session that commits
must wait on WRITELOG. This is why CDC lag appears as a server-wide problem.

Stuck scan signature (most important signal):
  start_time set, end_time = NULL or stale, duration_seconds > 300, command_count = 0

Most likely causes:
1. CDC has fallen behind a large batch DML job — too many transactions at once.
2. Log disk I/O throughput insufficient for combined DML + CDC read workload.
3. CDC capture job is disabled, stopped, or erroring silently.
4. Log file autogrowth events causing seek latency spikes.

Recommended actions:
1. Immediate — if scan is stuck, restart CDC capture:
   EXEC sys.sp_cdc_stop_job 'capture';
   EXEC sys.sp_cdc_start_job 'capture';

2. Tune sp_cdc_scan to process larger batches:
   EXEC sys.sp_cdc_change_job
       @job_type='capture', @maxtrans=2000, @maxscans=20, @pollinginterval=5;

3. If log write latency > 10ms: confirm log file is on a dedicated disk/LUN.

4. Increase log backup frequency to enable faster log truncation.

Escalation:
- CDC latency > 30 minutes: escalate — downstream consumers will receive stale data.
- Log write avg_write_ms > 10ms sustained: disk I/O incident, escalate to infrastructure.
"""
        },

        # ── long_running_execution ────────────────────────────────────────────
        {
            "title": "Long-Running Execution — High-Risk Active Session Triage",
            "issue_type": "long_running_execution",
            "content": """
Signal fingerprint:
- issue_type = long_running_execution (Detector 8)
- total_elapsed_time > 1,800,000ms (> 30 minutes) with at least one severity signal
- severity = WARNING (score 3-4) or CRITICAL (score 5+)
- reason_flags enumerate the exact signals: elapsed_gt_60m, blocking_other_sessions,
  open_transaction, critical_wait_LCK_M_X, high_logical_reads, high_cpu_time
- is_blocking_others = 1 means this session is cascading to other sessions
- sql_text_prefix shows the first 120 chars of the executing statement

Severity scoring model (additive):
  elapsed > 60 min              +3
  blocking_session_id > 0       +2  (being blocked)
  is_blocking_others = 1        +2  (blocking others — cascade risk)
  open_transaction_count > 0    +2  (holding locks)
  Critical wait (LCK_M_X, RESOURCE_SEMAPHORE, WRITELOG, ASYNC_IO_COMPLETION) +2
  Elevated wait (PAGEIOLATCH_*, CXPACKET, THREADPOOL) +1
  logical_reads > 10M           +1
  cpu_time > 5 min              +1
  Maintenance command penalty   -2  (raise bar for BACKUP/DBCC/ALTER INDEX)

Recommended immediate actions (decision tree):
IF is_blocking_others = 1 AND business impact confirmed:
  → KILL <session_id> (requires DBA approval)

IF open_transaction_count > 0 AND session is idle (status='sleeping'):
  → KILL <session_id> to release locks
  → Check application for missing COMMIT/ROLLBACK

IF wait_type = RESOURCE_SEMAPHORE:
  → Do NOT kill — session will eventually get its grant or error out
  → Check stale statistics

IF high cpu_time + high logical_reads (runaway scan):
  → Create missing index
  → Force a better plan via Query Store if plan regression confirmed

Escalation:
- is_blocking_others = 1 AND blocking > 10 sessions: immediate DBA intervention
- elapsed > 2 hours with open transaction: escalate — log truncation risk
"""
        },

        # ── tempdb_pressure ───────────────────────────────────────────────────
        {
            "title": "tempdb Pressure — Spills, Version Store, Allocation Contention, File Capacity, and Growth",
            "issue_type": "tempdb_pressure",
            "content": """
Signal fingerprint:
- issue_type = tempdb_pressure (Detector 10)
- Signal A: session total_tempdb_mb >= 500 (sort/hash spill to tempdb)
  AND/OR version_store_mb >= 10,000 (version store approaching exhaustion)
- Signal B: wait_type IN ('PAGELATCH_EX','PAGELATCH_UP') AND wait_resource LIKE '2:%'
  with >= 3 concurrent waiters (tempdb allocation page contention)
- Signal C: any tempdb data file >= 85% of its current configured file size
  (file capacity approaching limit — error 1101/1105 risk)
- Signal D: session holding >= 100MB net tempdb space without active spill
  (unexplained growth — open cursor, abandoned temp table, or ETL leak)
- Presentation: every query slows simultaneously, CPU is moderate, no blocking chain

FOUR DISTINCT SCENARIOS:

SCENARIO 1 — Sort/Hash Spill (Signal A: session_tempdb_mb >= 500):
A sort, hash-join, or aggregation operator spills to tempdb because its memory
grant was too small for the actual data volume.
Root causes: stale statistics, parameter sniffing, missing index.
Fix: UPDATE STATISTICS; CREATE INDEX; OPTION(OPTIMIZE FOR UNKNOWN).

SCENARIO 2 — Version Store Exhaustion (version_store_mb >= 10,000):
A long-running transaction prevents version cleanup under RCSI/snapshot isolation.
Fix: Find and kill the blocking transaction:
  SELECT session_id, elapsed_time_seconds, transaction_begin_time
  FROM sys.dm_tran_active_snapshot_database_transactions ORDER BY elapsed_time_seconds DESC;

SCENARIO 3 — Allocation Page Contention (PAGELATCH on '2:*'):
Many sessions simultaneously creating temp objects serialise through PFS/GAM/SGAM pages.
IMPORTANT: PAGELATCH (no 'IO') = allocation contention. Different from PAGEIOLATCH.

Identifying the allocation page type from wait_resource (format database_id:file_id:page_id):
  PFS  page:  page_id is divisible by 8088 (e.g. 2:1:8088, 2:1:16176)
              Tracks free space per page. Contended when many small allocations occur.
  GAM  page:  page_id = 2, 8194, 16386 ... (every 64,000 pages, first is page 2)
              Tracks which extents are fully used. One per ~4GB of data file.
  SGAM page:  page_id = 3, 8195, 16387 ... (every 64,000 pages, first is page 3)
              Tracks which mixed extents have free pages. Contended by small object creates.
  The most common waits are on PFS (2:1:1, 2:1:2, 2:1:3 region) and SGAM (2:1:3).

SQL Server version affects the fix path:
  SQL Server 2016+: T1117 and T1118 behaviour is now ON by default. Round-robin
    allocation across tempdb data files and improved PFS page allocation (KB4099472)
    are already active. If Signal B fires on 2016+, the primary cause is likely
    workload volume — the file count fix still applies if files < CPU core count.
    Ensure KB4099472 cumulative update is applied for maximum improvement.
  SQL Server 2014 and earlier: Consider trace flag -T1118 to force full-extent
    allocations instead of mixed-page allocations, eliminating SGAM contention.
    Note: -T1118 affects ALL databases on the instance — test in non-production first.
    Include in SQL Server startup parameters: -T1118
    Tradeoff: new objects that stay < 8 pages permanently waste up to 56KB of space.

Fix: Add tempdb data files — one per CPU core, up to 8, all equal size.
  Rule: if logical processors <= 8, use one file per logical processor.
        if logical processors > 8, start at 8 files. If contention continues,
        increase by multiples of 4 up to the number of logical processors.
  All files MUST be equal size. Unequal sizes defeat the round-robin algorithm.
  ALTER DATABASE tempdb ADD FILE (NAME='tempdev2', FILENAME='<path>\tempdev2.ndf',
      SIZE=<same_as_existing>MB, MAXSIZE=UNLIMITED, FILEGROWTH=512MB);

SCENARIO 4 — File Capacity and Unexplained Growth:

Sub-scenario 4A — File capacity (Signal C: pct_used >= 85):
Any tempdb data file within 15% of its configured maximum. If autogrowth is
disabled or the disk is full, the next allocation fails with error 1101/1105.
This stops ALL writes to tempdb which stops ALL queries on the instance.
Immediate investigation steps:
  1. Check current file sizes: SELECT * FROM sys.dm_db_file_space_usage;
  2. Check autogrowth settings:
     SELECT name, physical_name, size*8/1024 AS size_mb,
            max_size*8/1024 AS max_mb, growth, is_percent_growth
     FROM tempdb.sys.database_files;
  3. Expand the file immediately if needed:
     ALTER DATABASE tempdb MODIFY FILE (NAME='tempdev', SIZE=<new_size>MB);
  4. Check disk free space on the tempdb drive.

Sub-scenario 4B — Unexplained growth (Signal D: net_tempdb_mb >= 100):
A session is accumulating tempdb space without an active spill. The session
allocated temp objects and has not released them. Common causes:
  - Open cursor never closed by the application
  - Global temp table (##name) created and not dropped
  - ETL process that creates staging temp tables mid-process and then stalls
  - Long-running stored procedure that allocates temp tables across batches
Investigation steps:
  1. Identify the accumulating session from the evidence session_id.
  2. Check what it is doing: DBCC INPUTBUFFER(session_id)
  3. Check session state:
     SELECT session_id, status, login_name, program_name,
            open_transaction_count, total_elapsed_time/1000 AS elapsed_sec
     FROM sys.dm_exec_sessions WHERE session_id = <id>;
  4. If idle-in-transaction or idle with open temp objects:
     KILL session_id  (requires DBA approval — rolls back any open transaction)
  5. After termination, verify tempdb space recovers:
     SELECT * FROM sys.dm_db_file_space_usage;

Escalation:
- Signal C fires (pct_used >= 85%): immediate escalation — disk fill imminent.
- version_store_mb growing unbounded: escalate to DBA lead.
- PAGELATCH not resolved after adding files: application-level changes required.
- Signal D session cannot be terminated (application dependency): escalate to app team.
"""
        },

        # ── compound: uncommitted_transaction (blocking + log truncation) ─────
        {
            "title": "Uncommitted Transaction Blocking Log Truncation — Cascade to 9002 Risk",
            "issue_type": "blocking",
            "content": """
Signal fingerprint (multi-detector compound pattern):
- issue_type = blocking (D2) AND long_running_execution (D8) fire concurrently
- sys.databases.log_reuse_wait_desc = 'ACTIVE_TRANSACTION' on affected database
- The blocking head-blocker session has open_transaction_count > 0
- Log space used percentage rising — check sys.dm_db_log_space_usage

Why this is different from standard blocking:
Standard blocking runbook: find the head blocker, assess, kill if appropriate.
This runbook: the head blocker is holding an open transaction that is preventing
log truncation. Killing it will trigger ROLLBACK which may take longer than the
original block. The log will continue to grow during rollback. If disk space is
limited, error 9002 (transaction log full) will stop ALL writes to the database.

This is one of the most dangerous compound scenarios in SQL Server production.
It does not manifest until the log is nearly full — by which point it is too late
for graceful resolution.

Diagnostic query (VIEW SERVER STATE + VIEW DATABASE STATE):
  SELECT
      at.transaction_id,
      at.transaction_begin_time,
      DATEDIFF(MINUTE, at.transaction_begin_time, GETDATE()) AS open_minutes,
      es.session_id,
      es.login_name,
      es.open_transaction_count,
      er.wait_type,
      er.blocking_session_id,
      dt.database_transaction_log_bytes_used / 1048576   AS log_used_mb,
      d.name                                             AS database_name,
      d.log_reuse_wait_desc
  FROM sys.dm_tran_active_transactions    at
  JOIN sys.dm_tran_session_transactions   st ON at.transaction_id = st.transaction_id
  JOIN sys.dm_tran_database_transactions  dt ON at.transaction_id = dt.transaction_id
  JOIN sys.databases                       d ON dt.database_id    = d.database_id
  JOIN sys.dm_exec_sessions               es ON st.session_id     = es.session_id
  LEFT JOIN sys.dm_exec_requests          er ON es.session_id     = er.session_id
  WHERE at.transaction_type = 1              -- read-write transactions only
    AND d.log_reuse_wait_desc = 'ACTIVE_TRANSACTION'
  ORDER BY open_minutes DESC;

Note: transaction_type = 1 is read-write only. Read-only transactions (type 2)
do not hold the log open. System (type 3) and distributed (type 4) are separate
failure modes not addressed by this runbook.

Check rollback duration before killing:
  SELECT session_id, percent_complete, estimated_completion_time,
         command, status
  FROM sys.dm_exec_requests
  WHERE command IN ('ROLLBACK', 'KILLED/ROLLBACK');
  -- estimated_completion_time is in milliseconds
  -- Do NOT kill the session if rollback will take longer than the current block

Check current log space:
  SELECT database_id,
         total_log_size_in_bytes   / 1048576.0  AS log_size_mb,
         used_log_space_in_bytes   / 1048576.0  AS used_mb,
         used_log_space_in_percent              AS pct_used
  FROM sys.dm_db_log_space_usage;

Fix sequence:
1. Confirm log_reuse_wait_desc = 'ACTIVE_TRANSACTION' — not CHECKPOINT, LOG_BACKUP, etc.
2. Identify the open transaction session_id and its log_used_mb.
3. Check percent_complete on any existing ROLLBACK for that session.
4. If log > 80% full AND rollback would take > 10 minutes: expand log file first.
   ALTER DATABASE <db> MODIFY FILE (NAME='<log_name>', SIZE=<new_size>MB);
5. Kill the session: KILL <session_id>; — rollback starts immediately.
6. Monitor percent_complete until rollback completes.
7. Log truncation will not occur until next checkpoint or log backup (FULL recovery).
   Execute: BACKUP LOG <db> TO DISK='NUL'; -- emergency truncation (FULL recovery)
   Or: CHECKPOINT; -- (SIMPLE recovery)
8. Structural fix: review application transaction management. Consider RCSI
   to reduce lock duration. Ensure all transactions have explicit COMMIT/ROLLBACK.

Escalation:
- log_pct_used > 90% AND rollback estimated > 15 minutes: immediate DBA escalation.
  Database will stop accepting writes when log reaches 100%.
- log_reuse_wait_desc NOT 'ACTIVE_TRANSACTION' after kill: different root cause.
  Check for REPLICATION, AVAILABILITY_REPLICA, LOG_BACKUP as next wait desc.
"""},

        # ── compound: job_blocked (job slowdown + blocking concurrent) ────────
        {
            "title": "Job Slowdown Caused Entirely by Blocking — Not a Query Regression",
            "issue_type": "job_performance",
            "content": """
Signal fingerprint (multi-detector compound pattern):
- issue_type = job_performance (D1) AND blocking (D2) fire in same time window
- D1: job duration >= 2x baseline from job_history
- D2: LCK_M_* wait type or blocking_session_id > 0 on SQL Agent job session
- Concurrent issue context shows both detectors in the same 15-minute window

Why this is different from standard job slowdown:
Standard job slowdown runbook: investigate query plan, statistics, index fragmentation.
This runbook: the job has not regressed. It is waiting on a lock held by another session.
The query plan is irrelevant. Statistics are irrelevant. The job will recover the moment
the block is resolved. Acting on the job internals wastes time and may introduce risk.

Diagnostic query (VIEW SERVER STATE):
  SELECT
      r.session_id,
      r.blocking_session_id,
      r.wait_type,
      r.wait_time               / 1000  AS wait_seconds,
      r.total_elapsed_time      / 1000  AS elapsed_seconds,
      r.logical_reads,
      s.program_name,
      s.login_name,
      DB_NAME(r.database_id)            AS database_name,
      SUBSTRING(st.text,
          (r.statement_start_offset/2)+1,
          ((CASE r.statement_end_offset WHEN -1 THEN DATALENGTH(st.text)
            ELSE r.statement_end_offset END - r.statement_start_offset)/2)+1
      )                                 AS current_statement
  FROM sys.dm_exec_requests    r
  JOIN sys.dm_exec_sessions    s  ON r.session_id = s.session_id
  CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) st
  WHERE r.blocking_session_id > 0
    AND r.session_id > 50
    AND s.program_name LIKE 'SQLAgent%'  -- scope to SQL Agent sessions
  ORDER BY r.wait_time DESC;

Confirmation step — verify the job session is the blocked one:
  SELECT session_id, blocking_session_id, wait_type, wait_time / 1000 AS wait_sec,
         program_name, status
  FROM sys.dm_exec_sessions s
  JOIN sys.dm_exec_requests r ON s.session_id = r.session_id
  WHERE s.program_name LIKE 'SQLAgent - TSQL JobStep%'
    AND r.blocking_session_id > 0;

Fix sequence:
1. Confirm the job session (program_name LIKE 'SQLAgent%') is the blocked session.
2. Identify the blocking_session_id (the head blocker).
3. Apply the standard blocking resolution process:
   - DBCC INPUTBUFFER(<blocking_session_id>) to identify what it is running.
   - Check sys.dm_exec_sql_text via sql_handle for stored procedure context.
   - Determine if the blocker is idle-in-transaction (open txn, no active request).
4. Once the block resolves, verify job duration returns to baseline on next run.
5. Do NOT retune the job's queries, rebuild indexes, or update statistics
   unless the job remains slow AFTER blocking is fully resolved.

Important distinction:
  Block resolved → job slow: investigate query internals (use job slowdown runbook).
  Block resolved → job normal: blocking was the entire cause. No query work needed.

Escalation:
- Job has been blocked for > 30 minutes: escalate to DBA — job SLA at risk.
- Blocking session is a user-facing application session: coordinate with app team
  before killing — a rollback may impact the end user's transaction.
"""},

        # ── compound: plan_regression_cpu (CPU pressure + plan instability) ────
        {
            "title": "CPU Spike Caused by Plan Regression — Force Good Plan Before Tuning",
            "issue_type": "cpu_pressure",
            "content": """
Signal fingerprint (multi-detector compound pattern):
- issue_type = cpu_pressure (D6) AND query_intelligence Signal B fire concurrently
- D6: avg_sql_cpu_pct > 80% OR max_sql_cpu_pct > 95% sustained
- D9 Signal B: >= 3 distinct plans for the same query_id, worst/best ratio >= 10x
- Both signals fire in the same detection window

Why this is different from standard CPU saturation:
Standard CPU runbook: check CXPACKET parallelism, top CPU consumers, MAXDOP.
This runbook: a single query has switched to a bad plan. The entire CPU spike is
caused by one regression, not by general load increase. Setting MAXDOP or adding
indexes will not fix it. Forcing the good plan from Query Store will resolve it
immediately. This is the first action — before any other CPU investigation.

Diagnostic query — identify the regressed query and its plans:
  SELECT
      q.query_id,
      LEFT(qt.query_sql_text, 300)               AS query_text,
      p.plan_id,
      p.last_compile_start_time,
      p.is_forced_plan,
      p.plan_forcing_type_desc,
      rs.avg_cpu_time          / 1000.0          AS avg_cpu_ms,
      rs.avg_duration          / 1000.0          AS avg_duration_ms,
      rs.count_executions,
      rs.last_execution_time
  FROM sys.query_store_plan            p
  JOIN sys.query_store_query           q  ON p.query_id      = q.query_id
  JOIN sys.query_store_query_text      qt ON q.query_text_id = qt.query_text_id
  JOIN sys.query_store_runtime_stats   rs ON p.plan_id       = rs.plan_id
  WHERE rs.last_execution_time >= DATEADD(HOUR, -2, GETDATE())
    AND rs.count_executions    >= 5
  ORDER BY rs.avg_cpu_time DESC;

Identify the good plan vs the bad plan:
  -- For a specific query_id, compare plans:
  SELECT plan_id, avg_duration / 1000.0 AS avg_ms, count_executions,
         last_execution_time, is_forced_plan
  FROM sys.query_store_plan p
  JOIN sys.query_store_runtime_stats rs ON p.plan_id = rs.plan_id
  WHERE p.query_id = <query_id_from_above>
  ORDER BY avg_duration;
  -- Lowest avg_duration = the good plan. Note its plan_id.

Check if is_forced_plan = 1 on the bad plan — a previously forced plan that has
become harmful after statistics update is a common cause of this pattern.

Force the good plan:
  EXEC sys.sp_query_store_force_plan
      @query_id = <query_id>,
      @plan_id  = <good_plan_id>;

Verify CPU drops within 2-3 minutes of forcing the plan.

Root cause investigation (after CPU stabilises):
  Common causes of plan regression:
  1. Statistics updated (auto or manual) changed cardinality estimate.
     Fix: UPDATE STATISTICS <table> WITH FULLSCAN; then unforce plan.
  2. Parameter sniffing — plan compiled for an atypical parameter value.
     Fix: OPTION(OPTIMIZE FOR UNKNOWN) or OPTION(RECOMPILE) on the query.
  3. New index created changed plan choice to a worse alternative.
     Fix: Test disabling the new index; consider dropping if it causes regressions.
  4. Compatibility level change altered CE (cardinality estimator) behaviour.
     Fix: Test with OPTION(USE HINT('FORCE_LEGACY_CARDINALITY_ESTIMATION')).

Fix sequence:
1. Force the good plan immediately to stop the CPU spike.
2. Identify root cause (statistics, parameter sniffing, new index, CE change).
3. Fix root cause.
4. Unforce plan: EXEC sys.sp_query_store_unforce_plan @query_id=<id>, @plan_id=<id>;
5. Monitor for 24 hours to confirm plan stays stable.

Escalation:
- CPU > 95% for > 10 minutes with no plan identified: parallelism or load issue,
  use standard CPU runbook.
- Multiple query_ids regressed simultaneously: statistics maintenance job just ran,
  or server restarted clearing plan cache. Mass regression pattern — different fix.
"""},

        # ── compound: memory_grant_spill (memory pressure + tempdb spill) ──────
        {
            "title": "Memory Grant Undershoot Causing tempdb Spill — Fix Statistics Not RAM",
            "issue_type": "memory_pressure",
            "content": """
Signal fingerprint (multi-detector compound pattern):
- issue_type = memory_pressure (D5) AND tempdb_pressure Signal A fire concurrently
- D5: RESOURCE_SEMAPHORE waiters present OR server_memory_pct > 92%
- D10 Signal A: sessions using >= 500MB in tempdb (sort/hash spill)
- Both fire in the same detection window

Why this is different from standard memory pressure:
Standard memory runbook: check RESOURCE_SEMAPHORE, max server memory, memory clerks.
This runbook: the memory pressure IS CAUSED by incorrect cardinality estimates
producing wrong memory grants. Queries are granted less than ideal memory, spill
to tempdb, and the spill I/O adds more load on an already pressured server.
Increasing max server memory will not fix this. The root cause is wrong estimates.
The fix is statistics or index — same as the cardinality runbook — but the memory
and tempdb signals are both symptoms of the same underlying estimation error.

Diagnostic query — queries with undershoot grants currently spilling:
  SELECT
      mg.session_id,
      mg.requested_memory_kb  / 1024  AS requested_mb,
      mg.granted_memory_kb    / 1024  AS granted_mb,
      mg.ideal_memory_kb      / 1024  AS ideal_mb,
      mg.used_memory_kb       / 1024  AS used_mb,
      su.internal_objects_alloc_page_count * 8 / 1024  AS tempdb_spill_mb,
      mg.dop,
      mg.wait_time_ms,
      DB_NAME(s.database_id)          AS database_name,
      SUBSTRING(st.text,
          (r.statement_start_offset/2)+1,
          ((CASE r.statement_end_offset WHEN -1 THEN DATALENGTH(st.text)
            ELSE r.statement_end_offset END - r.statement_start_offset)/2)+1
      )                               AS current_statement
  FROM sys.dm_exec_query_memory_grants mg
  JOIN sys.dm_exec_sessions            s  ON mg.session_id = s.session_id
  JOIN sys.dm_exec_requests            r  ON mg.session_id = r.session_id
  JOIN sys.dm_db_session_space_usage   su ON mg.session_id = su.session_id
  CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) st
  WHERE su.internal_objects_alloc_page_count > 0   -- actively spilling to tempdb
    AND mg.granted_memory_kb < mg.ideal_memory_kb  -- got less than ideal
  ORDER BY tempdb_spill_mb DESC;

Key columns to interpret:
  ideal_memory_kb:   what SQL Server estimated it WOULD need (based on cardinality)
  granted_memory_kb: what it actually received (capped by server memory constraints)
  used_memory_kb:    what it has consumed so far
  tempdb_spill_mb:   how much has already spilled to disk

If granted_memory_kb << ideal_memory_kb: server is genuinely memory-constrained.
  Consider increasing max server memory IF the ideal grant is reasonable.
If ideal_memory_kb is wildly inflated (e.g. 50GB on a 32GB server): wrong cardinality.
  The optimizer estimated too many rows → over-requested memory → got capped → spilled.
  Fix is statistics update — not memory tuning.
If ideal_memory_kb is reasonable but granted is low: server memory pressure.
  This is the standard memory_pressure scenario — consult that runbook.

Root cause: wrong cardinality estimate
  Find the table with stale statistics:
  SELECT OBJECT_NAME(s.object_id) AS table_name, s.name AS stats_name,
         sp.last_updated, sp.rows, sp.modification_counter,
         ROUND(100.0 * sp.modification_counter / NULLIF(sp.rows, 0), 1) AS mod_pct
  FROM sys.stats s
  CROSS APPLY sys.dm_db_stats_properties(s.object_id, s.stats_id) sp
  JOIN sys.objects o ON s.object_id = o.object_id
  WHERE o.type = 'U'
    AND sp.modification_counter >= sp.rows * 0.10
  ORDER BY mod_pct DESC;

Fix sequence:
1. Identify the spilling session and its current_statement from query above.
2. Check if ideal_memory_kb is inflated (> 2x available server memory per query).
   If yes → stale statistics. Update with FULLSCAN on the referenced table(s).
3. UPDATE STATISTICS <table> WITH FULLSCAN;
4. Allow the current session to complete (killing causes rollback overhead).
5. On next execution the plan will recompile with correct cardinality.
6. Verify tempdb spill and RESOURCE_SEMAPHORE waits reduce.
7. Do NOT increase max server memory as the first response when ideal_mb is inflated.

Escalation:
- Multiple sessions spilling simultaneously with ideal_mb reasonable: true memory
  shortage — increase max server memory or add RAM.
- Spill persists after statistics update: check for implicit conversions (Signal F)
  or missing index (Signal A) as secondary cardinality issue.
"""},

        # ── compound: cdc_io_bottleneck (CDC lag + I/O saturation concurrent) ──
        {
            "title": "CDC Log Scan Lag Caused by Storage I/O Saturation — Fix Storage First",
            "issue_type": "cdc_log_pressure",
            "content": """
Signal fingerprint (multi-detector compound pattern):
- issue_type = cdc_log_pressure (D7) AND io_saturation (D11) fire concurrently
- D7: CDC scan STUCK_ACTIVE or log write latency > 5ms
- D11: avg_write_stall_ms > 20ms on log files (type=1) specifically
- Both fire in the same detection window

Why this is different from standard CDC lag:
Standard CDC runbook: tune sp_cdc_scan @maxtrans/@maxscans, check scan session state.
This runbook: the CDC scan is slow because the underlying log file I/O is saturated.
Tuning scan parameters (@maxtrans, @maxscans) will not help — those parameters control
how much work is done per scan cycle, not how fast log reads execute.
The storage bottleneck must be addressed first. Tuning CDC while storage is saturated
will only cause more frequent scan cycles competing for the same constrained I/O.

Diagnostic query — log file I/O stall for databases with CDC enabled:
  SELECT
      DB_NAME(fs.database_id)                             AS database_name,
      mf.physical_name,
      mf.name                                             AS logical_name,
      fs.io_stall_write_ms / NULLIF(fs.num_of_writes, 0)    AS avg_write_stall_ms,
      fs.io_stall_read_ms  / NULLIF(fs.num_of_reads,  0)    AS avg_read_stall_ms,
      fs.num_of_writes,
      fs.num_of_reads,
      fs.size_on_disk_bytes / 1048576                     AS size_mb,
      d.log_reuse_wait_desc
  FROM sys.dm_io_virtual_file_stats(NULL, NULL)  fs
  JOIN sys.master_files                          mf ON fs.database_id = mf.database_id
                                                    AND fs.file_id     = mf.file_id
  JOIN sys.databases                             d  ON fs.database_id = d.database_id
  WHERE mf.type = 1             -- log files only (type=1, NOT file_id=2)
    AND fs.database_id > 4      -- user databases only
  ORDER BY avg_write_stall_ms DESC;

Threshold interpretation:
  avg_write_stall_ms < 2ms:   healthy log write latency
  avg_write_stall_ms 2-5ms:   marginal — monitor
  avg_write_stall_ms > 5ms:   D7 fires (CDC pressure threshold)
  avg_write_stall_ms > 20ms:  D11 fires (I/O saturation threshold) — storage issue

Check CDC scan performance alongside I/O:
  SELECT session_id, start_time, end_time,
         DATEDIFF(SECOND, start_time, ISNULL(end_time, GETDATE())) AS duration_sec,
         scan_phase, command_count, tran_count,
         CASE WHEN end_time IS NULL AND command_count = 0
              AND DATEDIFF(MINUTE, start_time, GETDATE()) > 5
              THEN 'STUCK_ACTIVE'
              ELSE 'RUNNING'
         END AS scan_status
  FROM sys.dm_cdc_log_scan_sessions
  ORDER BY start_time DESC;

Confirming storage is the root cause (not CDC configuration):
  If avg_write_stall_ms > 20ms AND command_count = 0 in dm_cdc_log_scan_sessions:
  The scan is trying to read the log but I/O is not completing — storage bottleneck.
  If avg_write_stall_ms < 5ms AND scan is stuck: CDC configuration issue.
  Use the standard cdc_log_pressure runbook for that scenario.

Fix sequence:
1. Confirm avg_write_stall_ms > 20ms on log files from query above.
2. Check if the bottleneck is specific to one database or all databases.
   If all databases: shared storage (SAN/disk) saturation — infrastructure issue.
   If one database: that database's log file may be on a different slow volume.
3. For infrastructure storage saturation:
   - Identify top I/O consumers: sys.dm_io_virtual_file_stats all files ordered by stall.
   - Reduce non-essential I/O: defer index rebuilds, checkpoint less aggressively.
   - Consider moving log file to a faster storage tier (requires downtime).
4. Once storage stall drops below 5ms: then apply CDC tuning.
   EXEC sys.sp_cdc_change_job @job_type='capture',
        @maxtrans=1000, @maxscans=10, @continuous=1;
5. Monitor dm_cdc_log_scan_sessions for scan recovery.

Note: Do NOT sp_cdc_stop_job / sp_cdc_start_job while storage is saturated.
This restarts the scan but does not help — it just adds job restart overhead
to an already I/O-constrained system.

Escalation:
- avg_write_stall_ms > 50ms sustained: immediate infrastructure escalation.
  Database writes are visibly degraded for all users on this server.
- Log file autogrowth events in last 24 hours alongside high stall: the file is
  also fragmented at the storage layer — defragmentation or file pre-growth needed.
"""},

        # ════════════════════════════════════════════════════════════════════
        # POSTGRESQL RUNBOOKS
        # These use PostgreSQL system view names, wait event types, and
        # configuration parameters. Never mention SQL Server tools.
        # issue_type values match PG_ISSUE_TYPE_TO_RUNBOOK_TYPE in detect_issues.py.
        # ════════════════════════════════════════════════════════════════════

        # ── wal_replication (PostgreSQL D7 — WAL replication lag) ────────────
        {
            "title": "WAL Replication Lag — Replica Falling Behind or Inactive Slot",
            "issue_type": "wal_replication",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- issue_type = cdc_log_pressure with job_name = WAL_REPLICATION_LAG (PostgreSQL D7)
- max_lag_bytes > 1,073,741,824 (1 GB) from pg_stat_replication.replay_lag
- max_lag_seconds > 300 (replica more than 5 minutes behind)
- inactive_slots > 0 from pg_replication_slots WHERE active = false
- has_sync_replica = True AND lag > 30s (primary commits blocked waiting for ACK)

What WAL replication lag is and why it matters:
PostgreSQL streaming replication ships WAL (Write-Ahead Log) from primary to replicas.
When a replica falls behind:
  - Queries against the replica return stale data
  - If has_sync_replica=True, EVERY primary commit blocks until the replica acknowledges
  - Inactive replication slots retain WAL files on disk indefinitely — disk fill risk

Inactive slot is the most dangerous signal:
  An inactive replication slot means a replica disconnected but the slot was not dropped.
  PostgreSQL must retain ALL WAL generated since the slot's restart_lsn — even weeks of it.
  This can fill the entire pg_wal directory and crash the primary server.

Most likely causes:
1. Replica server overloaded — cannot apply WAL fast enough.
2. Network bandwidth insufficient between primary and replica.
3. Replica disconnected (maintenance, crash) but slot not cleaned up.
4. Synchronous replica lagging — primary commits waiting for ACK on every transaction.
5. Very high write volume on primary — replica always catching up.

Investigation steps (run on primary):
1. Check replication lag per replica:
   SELECT application_name, client_addr, state, sync_state,
          pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) AS lag_bytes,
          replay_lag
   FROM pg_stat_replication;

2. Check replication slots — CRITICAL for inactive slots:
   SELECT slot_name, active, restart_lsn,
          pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) AS retained_bytes
   FROM pg_replication_slots
   ORDER BY retained_bytes DESC NULLS LAST;

3. Check WAL directory size:
   SELECT pg_size_pretty(sum(size)) FROM pg_ls_waldir();

4. Check synchronous_standby_names if has_sync_replica=True:
   SHOW synchronous_standby_names;

Recommended actions:
1. IMMEDIATE — If inactive slot retaining > 1 GB WAL and replica is gone:
   SELECT pg_drop_replication_slot('<slot_name>');
   (This is safe ONLY if the replica is confirmed gone. Dropping an active slot
    will disconnect the replica immediately.)

2. If replica is lagging but connected:
   - Check replica server load: top, iostat on the replica host
   - Reduce wal_sender_timeout if network is slow
   - Check for long-running queries on replica blocking WAL application:
     SELECT pid, query, state FROM pg_stat_activity WHERE wait_event_type='Lock';

3. If synchronous replica blocking commits:
   - Temporarily switch to asynchronous until replica catches up:
     ALTER SYSTEM SET synchronous_standby_names = '';
     SELECT pg_reload_conf();
   - Investigate replica health before re-enabling synchronous replication

4. If high write volume causing persistent lag:
   - Increase wal_keep_size to buffer more WAL for slow replicas
   - Consider asynchronous replication for non-critical replicas
   - Review write workload: EXPLAIN ANALYZE on top write queries

5. Monitor recovery progress on replica:
   SELECT pg_is_in_recovery(), pg_last_wal_receive_lsn(),
          pg_last_wal_replay_lsn(),
          pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn())
          AS replay_lag_bytes
   FROM pg_stat_wal_receiver;

Escalation:
- retained_wal_bytes > 10 GB on any slot: CRITICAL — disk fill imminent.
  Drop inactive slots or ensure replica reconnects within 30 minutes.
- Synchronous replica lag > 5 minutes: primary throughput severely impacted.
  Switch to async immediately; escalate replica health investigation.
- max_lag_seconds > 3600 (1 hour): replica effectively useless for reads.
  Investigate replica server health urgently.
"""
        },

        # ── compound: wal_bloat (WAL lag + table bloat concurrent) ────────────
        {
            "title": "WAL Replication Lag Driven by Table Bloat — VACUUM Before Tuning Replication",
            "issue_type": "wal_replication",
            "content": """
Signal fingerprint (multi-detector compound pattern):
- issue_type = wal_replication (D7 PostgreSQL) AND pg_table_bloat (D12) fire concurrently
- D7: max_lag_bytes > 1GB or max_lag_seconds > 300
- D12: dead_pct >= 20% on one or more tables with >= 50k rows and write activity
- Both signals fire in the same detection window

Why this is different from standard WAL replication lag:
Standard WAL runbook: check inactive slots, synchronous replica configuration, network.
This runbook: the WAL volume is elevated because heavily-written tables have accumulated
dead tuples that autovacuum has not cleared. Each UPDATE generates a dead tuple. Each
dead tuple eventually requires a visibility map update when vacuumed — generating more WAL.
On high-churn tables, the combination of UPDATE WAL + visibility map WAL + hint bit WAL
significantly exceeds the WAL volume of a correctly-vacuumed equivalent workload.
Tuning replication parameters (wal_level, max_wal_senders, wal_keep_size) will not
reduce WAL volume. Only VACUUM reduces it by clearing dead tuples and updating the VM.

Diagnostic query — tables contributing most to WAL via dead tuple accumulation:
  SELECT
      schemaname,
      relname                                               AS table_name,
      n_dead_tup,
      n_live_tup,
      ROUND(100.0 * n_dead_tup
            / NULLIF(n_dead_tup + n_live_tup, 0), 1)       AS dead_pct,
      pg_size_pretty(pg_total_relation_size(relid))         AS total_size,
      n_tup_upd + n_tup_del                                 AS write_activity,
      last_autovacuum,
      last_vacuum,
      EXTRACT(EPOCH FROM (NOW() - COALESCE(last_autovacuum, last_vacuum)))
          / 3600                                            AS hours_since_vacuum
  FROM pg_stat_user_tables
  WHERE n_dead_tup > 50000
    AND n_live_tup > 0
  ORDER BY n_dead_tup DESC
  LIMIT 20;

Check WAL generation rate vs replica lag correlation:
  -- On primary: WAL position advance rate
  SELECT pg_current_wal_lsn(),
         pg_size_pretty(
             pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')
         ) AS total_wal_generated;

  -- On replica (or via pg_stat_replication on primary):
  SELECT client_addr, state, sent_lsn, write_lsn, replay_lsn,
         pg_size_pretty(
             pg_wal_lsn_diff(sent_lsn, replay_lsn)
         ) AS replay_lag_bytes,
         replay_lag
  FROM pg_stat_replication;

Confirming bloat is the WAL source (not just general write load):
  If tables with dead_pct > 20% are also the tables with highest write_activity:
  These are the WAL generators. Vacuuming them will reduce WAL volume.
  If write_activity is low but dead_pct is high: autovacuum is simply not running.
  Check autovacuum_enabled at table level:
  SELECT relname, reloptions FROM pg_class
  WHERE relname IN (<high_dead_tup_tables>);
  Look for autovacuum_enabled=false in reloptions.

Fix sequence:
1. Run targeted VACUUM ANALYZE on the highest dead_tup tables immediately:
   VACUUM ANALYZE <schema>.<table>;
   -- Do NOT use VACUUM FULL — requires AccessExclusiveLock, blocks all reads/writes.
   -- VACUUM FREEZE is for XID wraparound risk only, not for WAL reduction.

2. For the highest-churn tables, increase autovacuum aggressiveness:
   ALTER TABLE <table> SET (
       autovacuum_vacuum_scale_factor = 0.01,  -- vacuum at 1% dead tuples
       autovacuum_vacuum_cost_delay   = 2       -- ms delay between vacuum I/O bursts
   );

3. If autovacuum_enabled = false: re-enable it:
   ALTER TABLE <table> RESET (autovacuum_enabled);
   -- Or: ALTER TABLE <table> SET (autovacuum_enabled = true);

4. Monitor WAL lag after VACUUM completes:
   SELECT replay_lag FROM pg_stat_replication;
   Lag should decrease within minutes of VACUUM completing on the largest tables.

5. After WAL volume normalises, assess replication configuration only if lag persists:
   - Network bandwidth between primary and replica.
   - wal_keep_size / max_wal_size settings.
   - Replica server I/O capacity.

Warning: Do NOT increase wal_keep_size or max_wal_size as the first response.
This keeps more WAL on disk but does not reduce the volume being generated.
It only masks the symptom while the dead tuple accumulation continues.

Escalation:
- dead_pct > 50% on a table > 10GB: VACUUM will take significant time and I/O.
  Schedule during low-traffic window. Monitor with pg_stat_progress_vacuum.
- WAL lag does not reduce after VACUUM: true replication bottleneck.
  Check replica server disk I/O and network throughput — use standard WAL runbook.
- autovacuum_enabled = false on a high-churn table: immediate investigation.
  Someone disabled autovacuum intentionally. Find out why before re-enabling.
"""},

        # ── pg_memory_pressure (PostgreSQL D5 — memory pressure) ─────────────
        {
            "title": "PostgreSQL Memory Pressure — bgwriter Saturation and shared_buffers",
            "issue_type": "pg_memory_pressure",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- issue_type = memory_pressure with engine = postgresql (PostgreSQL D5)
- memory_pressure_level IN ('MODERATE', 'HIGH', 'SEVERE') from pg_stat_bgwriter
- maxwritten_clean > 0 (bgwriter could not flush dirty buffers fast enough)
- buffers_backend_fsync > 0 (SEVERE: backends doing their own fsync)
- Sessions in BufferPin or IO wait state in pg_stat_activity

PostgreSQL memory model (how this differs from SQL Server):
PostgreSQL does NOT have RESOURCE_SEMAPHORE or memory grants.
Memory pressure in PostgreSQL manifests through the bgwriter process
and the shared_buffers pool:
  - shared_buffers: PostgreSQL's buffer pool. Dirty pages are flushed by bgwriter.
  - If bgwriter cannot flush fast enough → maxwritten_clean increments
  - If backends must flush their own dirty pages → buffers_backend_fsync increments
  - Both signals indicate the buffer write path is under pressure — this can be caused
    by shared_buffers being undersized, bgwriter settings too conservative, checkpoint
    pressure spreading too much I/O into query execution time, or storage latency.

Signal severity interpretation:
  maxwritten_clean > 0   → bgwriter is struggling. Investigate.
  maxwritten_clean > 100 → Significant pressure. Tune bgwriter or increase shared_buffers.
  buffers_backend_fsync > 0 → SEVERE. Backends are stalling to do I/O synchronously.
                              This blocks query execution. Fix immediately.

Most likely causes:
1. shared_buffers too small for the working set — dirty pages evicted before flushed.
2. bgwriter_lru_maxpages too low — bgwriter not flushing enough pages per sweep.
3. Checkpoint interval too long — all dirty pages written in one burst at checkpoint.
4. Disk I/O throughput insufficient for the write rate (storage bottleneck).
5. work_mem too high — combined with many sessions, exhausts OS page cache.

Investigation steps:
1. Check current bgwriter stats:
   SELECT buffers_clean, maxwritten_clean, buffers_backend,
          buffers_backend_fsync, buffers_checkpoint, buffers_alloc
   FROM pg_stat_bgwriter;

2. Check shared_buffers and related settings:
   SHOW shared_buffers;
   SHOW work_mem;
   SHOW checkpoint_completion_target;
   SHOW bgwriter_lru_maxpages;

3. Find sessions in I/O wait (BufferPin = waiting for another backend to release a buffer):
   SELECT pid, wait_event_type, wait_event, state, query
   FROM pg_stat_activity
   WHERE wait_event_type IN ('BufferPin', 'IO')
     AND state = 'active'
   ORDER BY query_start;

4. Check if checkpoint is the bottleneck (look for checkpoint bursts):
   SELECT checkpoints_timed, checkpoints_req, buffers_checkpoint,
          checkpoint_write_time, checkpoint_sync_time
   FROM pg_stat_bgwriter;
   (checkpoints_req >> checkpoints_timed = checkpoints forced by write volume, not schedule)

5. Check disk I/O utilization on the data directory:
   -- On Linux: iostat -x 1 10  (check %util for the data disk)

Recommended actions (in order):
1. If buffers_backend_fsync > 0 (CRITICAL — investigate before resizing):
   First determine whether the pressure is from buffer pool sizing, checkpoint
   behaviour, bgwriter settings, or storage latency — each has a different fix.
   a. Check storage I/O latency first (storage saturation rules out a memory fix):
      -- On Linux: iostat -x 1 10  (if %util > 80%, fix storage before tuning PG)
   b. Check checkpoint write pressure:
      ALTER SYSTEM SET checkpoint_completion_target = 0.9;
      SELECT pg_reload_conf();  -- spreads checkpoint I/O; no restart needed
   c. If working set is genuinely larger than the buffer pool AND OS has free RAM,
      increase shared_buffers (requires restart):
      ALTER SYSTEM SET shared_buffers = '4GB';  -- typically 25-40% of total RAM
      -- Caution: increasing shared_buffers on slow storage increases checkpoint
      -- write pressure. Confirm storage can sustain the additional dirty page writes.

2. If maxwritten_clean > 100 (bgwriter struggling):
   a. Increase bgwriter_lru_maxpages to let bgwriter flush more per sweep:
      ALTER SYSTEM SET bgwriter_lru_maxpages = 200;  -- default 100
      SELECT pg_reload_conf();  -- no restart needed
   b. Decrease bgwriter_delay to run bgwriter more frequently:
      ALTER SYSTEM SET bgwriter_delay = 100;  -- default 200ms
      SELECT pg_reload_conf();

3. If effective_cache_size is not set correctly (affects query planner decisions):
   ALTER SYSTEM SET effective_cache_size = '12GB';  -- typically 50-75% of RAM
   SELECT pg_reload_conf();

4. If work_mem is too high (multiplied by connections = RAM exhaustion):
   ALTER SYSTEM SET work_mem = '64MB';  -- reduce if sessions > 100
   SELECT pg_reload_conf();

5. If disk I/O is the bottleneck: upgrade storage tier or distribute data across disks.

Escalation:
- buffers_backend_fsync rising continuously: storage or configuration crisis.
  Escalate to infrastructure — disk health check required.
- Sessions waiting on BufferPin for > 5 minutes: investigate long-running queries,
  open cursors, VACUUM interactions, or sessions holding buffer pins. Resize
  shared_buffers only if evidence shows buffer pool churn or eviction pressure —
  BufferPin contention is not always a memory-size problem.
- System OOM killer active (check /var/log/syslog): add RAM or reduce work_mem urgently.
"""
        },

        # ── pg_cpu_pressure (PostgreSQL D6 — CPU pressure) ───────────────────
        {
            "title": "PostgreSQL CPU Pressure — Active Sessions and Autovacuum Saturation",
            "issue_type": "pg_cpu_pressure",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- issue_type = cpu_pressure with engine = postgresql (PostgreSQL D6)
- active_sessions > 10 (sessions in active state with no wait event = on CPU)
- autovacuum_workers > 3 (autovacuum consuming CPU for table maintenance)
- cpu_inference = 'indirect' (PostgreSQL does not expose per-server CPU % via system views)
- Source: pg_stat_activity WHERE state='active' AND wait_event IS NULL

PostgreSQL CPU model (how this differs from SQL Server):
PostgreSQL does NOT have SOS_SCHEDULER_YIELD, CPU ring buffer, or avg_sql_cpu_pct.
CPU pressure is inferred from two signals:
  1. active_sessions: sessions actively running (no wait event = on CPU).
     Many such sessions simultaneously = server-wide CPU contention.
  2. autovacuum_worker_count: autovacuum is the PRIMARY PostgreSQL CPU consumer
     during table maintenance. High autovacuum activity often surprises teams.

The two CPU pressure scenarios (different fixes):

SCENARIO 1 — Query CPU saturation (active_sessions >> normal):
Many queries running simultaneously, each consuming CPU.
Often caused by a missing index triggering sequential scans.
Signal: active_sessions count high, autovacuum_workers low or normal.

SCENARIO 2 — Autovacuum CPU saturation (autovacuum_workers > 3):
Autovacuum is running intensively to process dead tuples from high-churn tables.
Often caused by high UPDATE/DELETE volume without adequate autovacuum tuning.
Signal: autovacuum_workers count high, backend_type = 'autovacuum worker' in pg_stat_activity.

Investigation steps:
1. Find top CPU consumers right now:
   SELECT pid, usename, application_name, state, wait_event,
          now() - query_start AS elapsed,
          LEFT(query, 120) AS query_text
   FROM pg_stat_activity
   WHERE state = 'active' AND wait_event IS NULL
     AND backend_type = 'client backend'
   ORDER BY query_start ASC;

2. Find top queries by total CPU time (requires pg_stat_statements):
   SELECT LEFT(query, 120) AS query_text,
          calls, total_exec_time, mean_exec_time,
          stddev_exec_time,
          total_exec_time / calls AS avg_time
   FROM pg_stat_statements
   WHERE calls > 10
   ORDER BY total_exec_time DESC
   LIMIT 10;

3. Check autovacuum activity and which tables it is processing:
   SELECT pid, wait_event_type, wait_event,
          now() - query_start AS elapsed,
          LEFT(query, 100) AS vacuum_target
   FROM pg_stat_activity
   WHERE backend_type = 'autovacuum worker';

4. Find tables accumulating dead tuples (driving autovacuum):
   SELECT schemaname, relname, n_dead_tup, n_live_tup,
          n_dead_tup::float / NULLIF(n_live_tup, 0) AS dead_ratio,
          last_autovacuum, last_autoanalyze
   FROM pg_stat_user_tables
   WHERE n_dead_tup > 10000
   ORDER BY n_dead_tup DESC
   LIMIT 20;

5. Check for missing indexes on tables in slow queries (seq scan signal):
   SELECT schemaname, relname, seq_scan, idx_scan,
          seq_scan - idx_scan AS scan_advantage
   FROM pg_stat_user_tables
   WHERE seq_scan > idx_scan
     AND n_live_tup > 10000
   ORDER BY seq_scan DESC
   LIMIT 10;

Recommended actions for SCENARIO 1 (query CPU saturation):
1. For the top CPU-consuming queries:
   EXPLAIN (ANALYZE, BUFFERS) <query>;
   Look for: Seq Scan on large tables, Hash Join with large row estimates, Sort operations.

2. Create index on the most-scanned tables:
   CREATE INDEX CONCURRENTLY idx_<table>_<col> ON <table> (<col>);
   (CONCURRENTLY = no table lock; safe in production)

3. VACUUM ANALYZE on tables with stale statistics:
   VACUUM ANALYZE <table>;

4. If a specific query is consuming 80%+ of CPU: pg_cancel_backend(pid) to cancel it,
   or pg_terminate_backend(pid) to terminate the session.
   Fix the root cause before it returns.

Recommended actions for SCENARIO 2 (autovacuum CPU saturation):
1. Immediately reduce autovacuum cost delay for aggressive tables to let
   autovacuum finish faster (paradoxically: lower delay = faster vacuum = less total time):
   ALTER TABLE <high_churn_table> SET (autovacuum_vacuum_cost_delay = 2);

2. Run manual VACUUM ANALYZE to help autovacuum catch up:
   VACUUM ANALYZE <table>;

3. If autovacuum is consistently overwhelmed, tune globally:
   ALTER SYSTEM SET autovacuum_max_workers = 5;  -- default 3; increase for high-churn
   ALTER SYSTEM SET autovacuum_vacuum_cost_delay = 2;  -- default 20ms; lower = faster
   SELECT pg_reload_conf();

4. Identify and fix the source of dead tuple accumulation:
   - High UPDATE/DELETE rate without VACUUM → dead tuple buildup
   - Ensure autovacuum is not being manually disabled on high-churn tables

5. For tables with very high churn (ORDER tracking, event logs), set aggressive thresholds:
   ALTER TABLE <table> SET (
     autovacuum_vacuum_scale_factor = 0.01,  -- vacuum when 1% dead (default 20%)
     autovacuum_analyze_scale_factor = 0.005  -- analyze when 0.5% changed
   );

Escalation:
- active_sessions > 50 with no wait events: connection pool exhaustion risk.
  Check max_connections and consider PgBouncer.
- autovacuum_workers maxed out AND table bloat growing: manual VACUUM required urgently.
- pg_terminate_backend calls failing (sessions cannot be terminated): escalate to DBA lead.
"""
        },

        # ── pg_query_performance (PostgreSQL D9 — query intelligence) ─────────
        {
            "title": "PostgreSQL Query Intelligence — Missing Indexes, Seq Scans, Plan Instability",
            "issue_type": "pg_query_performance",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- issue_type = query_intelligence with engine = postgresql (PostgreSQL D9)
- Signal A (missing_indexes): tables with seq_scan >> index_scan AND n_live_tup > 10000
  — table is being fully scanned on every query, no index is being used
- Signal B (unused_indexes): indexes with idx_scan = 0 and size > 8KB
  — indexes consuming space and write overhead but never read
- Signal C (plan_instability): queries in pg_stat_statements with
  stddev_exec_time / mean_exec_time > 2 AND calls > 5 AND mean_exec_time > 1000ms
  — high variance = unstable plans, parameter sensitivity, or data skew
- Signal D (top_resource): pg_stat_statements ordered by total_exec_time
  — the queries responsible for the most cumulative work

PostgreSQL query intelligence signals (analogues to SQL Server):
  SQL Server missing index DMV     →  PostgreSQL seq_scan ratio (pg_stat_user_tables)
  SQL Server plan instability DMV  →  PostgreSQL CV (stddev/mean) in pg_stat_statements
  SQL Server top resource queries  →  PostgreSQL total_exec_time in pg_stat_statements
  SQL Server unused index DMV      →  PostgreSQL idx_scan = 0 in pg_stat_user_indexes

Investigation steps:
1. Find tables with excessive sequential scans (missing index candidates):
   SELECT schemaname, relname, seq_scan, idx_scan,
          n_live_tup AS estimated_rows,
          pg_size_pretty(pg_total_relation_size(relid)) AS table_size
   FROM pg_stat_user_tables
   WHERE seq_scan > 100
     AND n_live_tup > 10000
     AND (seq_scan + COALESCE(idx_scan, 0)) > 0
   ORDER BY seq_scan * n_live_tup DESC
   LIMIT 10;

2. Find unused indexes wasting write overhead:
   SELECT schemaname, tablename, indexname,
          pg_size_pretty(pg_relation_size(indexrelid)) AS index_size,
          idx_scan AS times_used
   FROM pg_stat_user_indexes
   WHERE idx_scan = 0
     AND NOT EXISTS (
       SELECT 1 FROM pg_index i
       WHERE i.indexrelid = pg_stat_user_indexes.indexrelid
         AND (i.indisprimary OR i.indisunique)
     )
   ORDER BY pg_relation_size(indexrelid) DESC;

3. Find queries with high execution time variance (plan instability):
   SELECT LEFT(query, 200) AS query_text,
          calls, mean_exec_time, stddev_exec_time,
          ROUND((stddev_exec_time / NULLIF(mean_exec_time, 0))::numeric, 2) AS cv,
          max_exec_time, min_exec_time
   FROM pg_stat_statements
   WHERE calls > 5
     AND mean_exec_time > 1000
     AND stddev_exec_time / NULLIF(mean_exec_time, 0) > 2
   ORDER BY stddev_exec_time DESC
   LIMIT 10;

4. Find top queries by cumulative resource consumption:
   SELECT LEFT(query, 200) AS query_text,
          calls,
          round(total_exec_time::numeric, 2) AS total_ms,
          round(mean_exec_time::numeric, 2) AS avg_ms,
          shared_blks_read + shared_blks_written AS total_blks,
          temp_blks_read + temp_blks_written AS temp_blocks
   FROM pg_stat_statements
   WHERE calls > 5
   ORDER BY total_exec_time DESC
   LIMIT 10;

5. EXPLAIN the top offending queries to see the actual plan:
   EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) <query>;
   Look for: Seq Scan on large tables, Sort without index, Hash Join with large rows.

Recommended actions:
1. For tables with high seq_scan and large n_live_tup:
   a. Run EXPLAIN (ANALYZE, BUFFERS) on the most common queries hitting that table.
   b. If a filter column has no index: CREATE INDEX CONCURRENTLY:
      CREATE INDEX CONCURRENTLY idx_<table>_<col> ON <table> (<col>);
      (CONCURRENTLY = no lock; safe in production; takes longer but preferred)
   c. For queries with multiple filter columns: create a multi-column index
      with the most selective column first.

2. For queries with high variance (cv > 2):
   a. Run EXPLAIN (ANALYZE, BUFFERS) with different input values to see plan changes.
   b. If plan changes with data distribution (common in range queries):
      - Add statistics on correlated columns:
        CREATE STATISTICS stats_<table>_<col1>_<col2> ON col1, col2 FROM <table>;
      - Run ANALYZE <table>; to refresh the statistics.
   c. For highly skewed columns, create partial indexes for the common case:
      CREATE INDEX idx_<table>_active ON <table> (status) WHERE status = 'ACTIVE';

3. For high-cost unused indexes (Signal B from index_pressure.py scoring):
   a. ALWAYS verify statistics age first — idx_scan=0 is only reliable
      evidence when stats have accumulated >= 3 days since last reset:
      SELECT stats_reset FROM pg_stat_bgwriter;
      If stats_reset < 3 days ago, wait. Evidence is incomplete.
   b. Safe: rename the index for one release cycle to verify no application
      references it by hint or explicit name, then drop when confirmed safe.
   c. DROP INDEX CONCURRENTLY idx_<n>;
      (CONCURRENTLY = no table lock; safe in production; takes longer)
   d. Never drop indexes backing PRIMARY KEY or UNIQUE constraints.
   e. Work in confidence_score order: largest index + highest write_overhead first.
4. Run VACUUM ANALYZE after any schema changes to refresh statistics:
   VACUUM ANALYZE <table>;

5. Reset pg_stat_statements after making changes to confirm improvement:
   SELECT pg_stat_statements_reset();
   -- Wait for the query to accumulate calls, then re-evaluate

Escalation:
- Table with 0 index scans and > 1 million rows: architectural review required.
  A full sequential scan on a million-row table on every query is unsustainable.
- cv > 10 on a critical query: parameter sensitivity may require application-level
  query rewriting or per-tenant routing. Escalate to development team.
- pg_stat_statements not installed: install it and restart before investigating further.
  Without it, signals C and D are unavailable.
"""
        },

        # ── pg_temp_pressure (PostgreSQL D10 — temp space pressure) ──────────
        {
            "title": "PostgreSQL Temporary Space Pressure — work_mem Spills to Disk",
            "issue_type": "pg_temp_pressure",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- issue_type = tempdb_pressure with engine = postgresql (PostgreSQL D10)
- Sessions with temp_bytes > 0 in pg_stat_activity (actual disk spills happening)
- total temp_bytes across databases from pg_stat_database
- work_mem setting retrieved from pg_settings
- version_store_mb mapped to total_temp_bytes // (1024*1024) for compatibility

PostgreSQL temporary space model (how this differs from SQL Server):
PostgreSQL does NOT have tempdb, version stores, or allocation page contention.
Temporary space pressure occurs when:
  1. A sort, hash join, or aggregation operator needs more RAM than work_mem allows.
     PostgreSQL writes temporary files to the OS temp directory (base/pgsql_tmp/).
     These temp files slow the query significantly (disk vs RAM).
  2. temp_file_limit is too small, causing queries to fail instead of spill.

This is equivalent to SQL Server's Sort/Hash Spill scenario (Scenario 1 from the
tempdb runbook), but with completely different configuration parameters.

There is NO equivalent to SQL Server's version store or allocation page contention
in PostgreSQL — those signals do not apply here.

Investigation steps:
1. Find sessions currently creating temp files:
   SELECT pid, usename, application_name, state,
          now() - query_start AS elapsed,
          LEFT(query, 120) AS query_text
   FROM pg_stat_activity
   WHERE state IN ('active', 'idle in transaction')
     AND backend_type = 'client backend'
   ORDER BY query_start ASC;

2. Find databases with significant temp file usage:
   SELECT datname, temp_files, temp_bytes,
          pg_size_pretty(temp_bytes) AS temp_size
   FROM pg_stat_database
   WHERE temp_bytes > 0
   ORDER BY temp_bytes DESC;

3. Find queries that historically create the most temp files (requires pg_stat_statements):
   SELECT LEFT(query, 200) AS query_text,
          calls,
          temp_blks_read + temp_blks_written AS temp_blocks,
          (temp_blks_read + temp_blks_written) / calls AS temp_blocks_per_call
   FROM pg_stat_statements
   WHERE (temp_blks_read + temp_blks_written) > 0
     AND calls > 1
   ORDER BY temp_blocks DESC
   LIMIT 10;

4. Check current work_mem and temp_file_limit settings:
   SHOW work_mem;
   SHOW temp_file_limit;
   SHOW max_connections;

5. EXPLAIN the spilling query to see the memory-intensive operations:
   EXPLAIN (ANALYZE, BUFFERS) <query>;
   Look for: Sort Method: external merge (this means spilling to disk)
             Batches: N (> 1 in HashAggregate or Hash Join = spilling)

Recommended actions:
1. If the query shows "Sort Method: external merge" or "Batches > 1":
   a. Try increasing work_mem for this specific session before running the query:
      SET work_mem = '256MB';  -- applies to this session only
      EXPLAIN (ANALYZE, BUFFERS) <query>;
      -- If sort method changes to 'quicksort' and batches = 1, work_mem is the fix

   b. If the fix works, increase it globally (with caution — multiplied by connections):
      ALTER SYSTEM SET work_mem = '128MB';  -- conservative default is 4MB
      SELECT pg_reload_conf();
      -- WARNING: 100 connections × 128MB = 12.8GB. Ensure total RAM can support this.

2. If work_mem increase is not possible (too many connections):
   a. Use PgBouncer connection pooling to reduce active connection count.
   b. Increase work_mem only for the specific role running large analytics:
      ALTER ROLE analytics_user SET work_mem = '512MB';

3. If the query is doing an unnecessary sort (no ORDER BY but showing Sort in plan):
   a. The sort may be forced by a merge join chosen by the planner.
   b. Try disabling merge joins to see if hash join with higher work_mem is better:
      SET enable_mergejoin = off;
      EXPLAIN (ANALYZE, BUFFERS) <query>;

4. Add an index to avoid the sort entirely:
   If a sort is on a column used in ORDER BY or GROUP BY and there is no index,
   a covering index eliminates the sort operation:
   CREATE INDEX CONCURRENTLY idx_<table>_<col> ON <table> (<col>);

5. If temp_file_limit is too restrictive and queries are failing (not just slow):
   ALTER SYSTEM SET temp_file_limit = '10GB';  -- per-session limit; -1 = unlimited
   SELECT pg_reload_conf();

6. Check available disk space on the temp directory:
   -- On Linux: df -h $(psql -c "SHOW data_directory;" -t) | head -2

Escalation:
- Disk full in pg_wal or base/pgsql_tmp: immediate escalation.
  Queries will start failing with "could not write to file" errors.
- work_mem increase causes OOM: reduce immediately;
  add PgBouncer to reduce active connections first.
- Recurring large sorts on the same query: query rewrite required.
  Escalate to development team with the EXPLAIN (ANALYZE) output.
"""
        },

        # ── pg_io_performance (PostgreSQL D11 — I/O saturation) ───────────────
        {
            "title": "PostgreSQL I/O Saturation — Cache Miss Ratio and bgwriter Write Pressure",
            "issue_type": "pg_io_performance",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- issue_type = io_saturation with engine = postgresql (PostgreSQL D11)
- avg_read_stall_ms (mapped from cache miss ratio * 10) > 20 in pg_statio_user_tables
  — tables with > 2% cache miss ratio, meaning pages read from disk not buffer cache
- Sessions in IO or BufferPin wait state in pg_stat_activity
- pg_stat_bgwriter.buffers_backend > 0 (backends writing their own dirty pages)
- pg_stat_bgwriter.maxwritten_clean > 0 (bgwriter sweep hitting page limit)

PostgreSQL I/O pressure model:
PostgreSQL I/O saturation appears as cache miss pressure (heap_blks_read vs total)
rather than file stall milliseconds as in SQL Server's dm_io_virtual_file_stats.
The signal meanings:
  heap_blks_read   = blocks read from disk (cache miss — expensive)
  heap_blks_hit    = blocks served from shared_buffers (cache hit — cheap)
  cache_miss_ratio = heap_blks_read / (heap_blks_read + heap_blks_hit)
  > 2% miss ratio on a production table = I/O pressure worth investigating

Two scenarios with different root causes:

SCENARIO 1 — Working set exceeds shared_buffers:
The table's hot data does not fit in shared_buffers. Every query reads pages from disk.
Root cause: shared_buffers too small, or table working set grew beyond the buffer pool.

SCENARIO 2 — Write amplification from bgwriter/checkpoint:
Heavy writes cause frequent checkpoint bursts and bgwriter sweeps that evict
clean pages from the buffer pool, causing subsequent reads to go to disk.
Root cause: high write rate + shared_buffers sized correctly but checkpoint tuning wrong.

Investigation steps:
1. Find tables with the highest cache miss ratios:
   SELECT schemaname, relname AS table_name,
          heap_blks_read,
          heap_blks_hit,
          ROUND(100.0 * heap_blks_read /
                NULLIF(heap_blks_read + heap_blks_hit, 0), 2) AS cache_miss_pct,
          pg_size_pretty(pg_total_relation_size(relid)) AS total_size
   FROM pg_statio_user_tables
   WHERE heap_blks_read + heap_blks_hit > 100
   ORDER BY cache_miss_pct DESC
   LIMIT 10;

2. Check index cache miss ratios (index pages also live in shared_buffers):
   SELECT schemaname, indexrelname,
          idx_blks_read,
          idx_blks_hit,
          ROUND(100.0 * idx_blks_read /
                NULLIF(idx_blks_read + idx_blks_hit, 0), 2) AS index_miss_pct
   FROM pg_statio_user_indexes
   WHERE idx_blks_read + idx_blks_hit > 100
   ORDER BY index_miss_pct DESC
   LIMIT 10;

3. Check bgwriter pressure (write-side I/O):
   SELECT buffers_clean, maxwritten_clean, buffers_backend,
          buffers_backend_fsync, buffers_checkpoint,
          ROUND(100.0 * buffers_backend /
                NULLIF(buffers_checkpoint + buffers_clean + buffers_backend, 0), 2)
          AS pct_backend_writes
   FROM pg_stat_bgwriter;
   (pct_backend_writes > 10% = bgwriter not keeping up with writes)

4. Check sessions in I/O wait right now:
   SELECT pid, wait_event_type, wait_event,
          now() - query_start AS elapsed,
          LEFT(query, 100) AS query_text
   FROM pg_stat_activity
   WHERE wait_event_type IN ('IO', 'BufferPin')
     AND state = 'active';

5. Check effective_cache_size vs actual shared_buffers:
   SHOW shared_buffers;
   SHOW effective_cache_size;
   -- If effective_cache_size >> shared_buffers, the planner may be choosing
   -- index scans that actually miss the cache — adjust effective_cache_size
   -- to match actual available OS page cache.

6. Check disk I/O utilization directly:
   -- On Linux: iostat -x 1 5  (look for %util > 80% on the data disk)
   -- High %util on data disk = I/O bottleneck at the storage level

Recommended actions:
1. For cache miss ratio > 5% on key tables (most common fix):
   a. Increase shared_buffers to fit more of the working set:
      ALTER SYSTEM SET shared_buffers = '4GB';  -- 25-40% of total RAM
      -- Requires PostgreSQL restart
   b. Verify effective_cache_size reflects the actual OS page cache available:
      ALTER SYSTEM SET effective_cache_size = '12GB';  -- 50-75% of total RAM
      SELECT pg_reload_conf();  -- no restart needed

2. For tables that are large but only a small "hot" portion is accessed:
   a. Partition the table by date or tenant so active data fits in buffer pool.
   b. Archive cold data to a separate tablespace on cheaper storage.
   c. Create partial indexes on frequently queried subsets:
      CREATE INDEX idx_orders_recent ON orders (created_at)
      WHERE created_at > NOW() - INTERVAL '30 days';

3. For bgwriter pressure (pct_backend_writes > 10%):
   a. Tune bgwriter to flush more aggressively:
      ALTER SYSTEM SET bgwriter_lru_maxpages = 200;  -- default 100
      ALTER SYSTEM SET bgwriter_delay = 50;           -- default 200ms
      SELECT pg_reload_conf();
   b. Increase checkpoint_completion_target to spread checkpoint I/O:
      ALTER SYSTEM SET checkpoint_completion_target = 0.9;
      SELECT pg_reload_conf();

4. For random I/O-heavy workloads on HDDs (rare on modern SSD deployments):
   a. Reduce random_page_cost to encourage index scans over seq scans:
      ALTER SYSTEM SET random_page_cost = 1.1;  -- default 4.0; use 1.1-1.5 for SSD
      SELECT pg_reload_conf();

5. If I/O bottleneck is at the storage level (disk %util > 90% sustained):
   a. Move the pg_wal directory to a separate disk:
      ALTER SYSTEM SET wal_level = ...  -- then symlink or use tablespace
   b. Distribute tables across tablespaces on different disks.
   c. Upgrade storage tier (NVMe vs SATA SSD vs HDD dramatically different).

Escalation:
- cache_miss_pct > 30% on a key table: shared_buffers severely undersized.
  Schedule a maintenance window to increase shared_buffers and restart.
- buffers_backend_fsync > 0 (growing): CRITICAL — same as pg_memory_pressure SEVERE.
  Escalate immediately to DBA lead + infrastructure team.
- Disk %util consistently > 95%: storage replacement required.
  Escalate to infrastructure as a P1 capacity incident.
"""
        },


        # ── pg_horizon_blocker (D15 — visibility horizon blocker) ─────────────
        {
            "title": "PostgreSQL Visibility Horizon Blocker — Stale Slots, Prepared Transactions, and MultiXact Exhaustion",
            "issue_type": "pg_horizon_blocker",
            "content": """
Signal fingerprint (Detector 15 — pg_horizon_blocker):
- issue_type = pg_horizon_blocker (PostgreSQL D15)
- Signal A fires: pg_replication_slots WHERE age(xmin) > adaptive_slot_xmin_warn
  OR age(catalog_xmin) > adaptive_slot_catalog_xmin_warn
  Suppression: active = TRUE AND catalog_xmin IS NULL AND retained_wal_bytes < 512MB
  (active slots with no old catalog_xmin and small WAL are advancing normally)
  Note: NULL xmin is normal for physical slots and pre-decode logical slots
- Signal B fires: pg_prepared_xacts WHERE age(transaction) > adaptive_prep_xid_warn
  OR EXTRACT(EPOCH FROM (NOW() - prepared)) / 3600 >= 1 hour
  If max_prepared_transactions = 0 (default), this signal never fires
- Signal C fires: pg_class WHERE mxid_age(relminmxid) > adaptive_mxid_warn
  (different counter from relfrozenxid — D13 does not see this)
- Adaptive thresholds computed directly from autovacuum_freeze_max_age and
  autovacuum_multixact_freeze_max_age — no static floor override

CRITICAL DISTINCTION — why D15 and D13 must be read together:
  D13 fires when XID age is rising (relfrozenxid).
  D15 fires when something is preventing that age from being resolved.
  If D13 is active AND D15 fires: address D15 objects first — autovacuum
    cannot fix D13 no matter how aggressively it is tuned until D15 is cleared.
  If only D15 fires: early warning before D13 wakes up.
  If only D13 fires: autovacuum is behind but can self-recover with tuning.

Root cause — the three visibility horizon blockers:

  BLOCKER 1 — Stale replication slot (Signal A):
    xmin         → prevents dead tuple cleanup across ALL user tables
    catalog_xmin → can prevent cleanup of old catalog tuples and hold a
                   very old global horizon, indirectly worsening vacuum
                   and freeze pressure across the cluster
    The slot persists and retains WAL independently of consumer state.
    Active slots with small WAL retention and no old catalog_xmin are suppressed.

  BLOCKER 2 — Forgotten prepared transaction (Signal B):
    PREPARE TRANSACTION succeeded but the XA transaction manager crashed
    or lost state. The originating session is gone; the prepared xact
    persists in pg_prepared_xacts holding its xid indefinitely.
    Robert Haas (pgsql-hackers): resolve prepared transactions before
    any other anti-wraparound action.
    If max_prepared_transactions = 0 (default), Signal B never fires.

  BLOCKER 3 — MultiXact ID exhaustion (Signal C):
    MXID has its own 2.1B wraparound limit separate from XID wraparound.
    When exhausted: PostgreSQL can produce write failures or trigger emergency
    anti-wraparound behaviour; exact symptoms vary by version and condition.
    mxid_age(relminmxid) is NOT tracked by D13 (D13 tracks relfrozenxid).
    Common cause: concurrent row-locking or FK-heavy workloads.

Adaptive threshold interpretation:
  adaptive_slot_xmin_warn        = autovacuum_freeze_max_age × 0.50
  adaptive_slot_catalog_xmin_warn = autovacuum_freeze_max_age × 0.25
  adaptive_mxid_warn             = autovacuum_multixact_freeze_max_age × 0.50
  adaptive_mxid_crit             = autovacuum_multixact_freeze_max_age × 0.75
  Thresholds are fractions of the configured ceiling with no static floor.
  A cluster with default freeze_max_age=200M warns at 100M xmin_age.
  A cluster tuned to 500M warns at 250M — same relative risk, different absolute.

Fix paths — Signal A (stale replication slot):
1. Identify the offending slot:
   SELECT slot_name, slot_type, active, xmin, catalog_xmin,
          age(xmin) AS xmin_age, age(catalog_xmin) AS cat_xmin_age,
          inactive_since,
          pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) / 1e9 AS retained_gb
   FROM pg_replication_slots
   ORDER BY COALESCE(age(catalog_xmin), 0) DESC;

2. Confirm the consumer is truly gone before taking action.
   Do NOT drop a slot for a live consumer — it forces a replica rebuild/reseed:
   SELECT * FROM pg_stat_replication WHERE application_name = '<name>';

3. Candidate action after confirming consumer is gone:
   SELECT pg_drop_replication_slot('<slot_name>');

4. Prevention (PostgreSQL 17+):
   idle_replication_slot_timeout = '15min'
   max_slot_wal_keep_size = '20GB'

5. Force checkpoint to accelerate catalog cleanup post-drop:
   CHECKPOINT;

Fix paths — Signal B (forgotten prepared transaction):
1. Inspect all outstanding prepared transactions:
   SELECT gid, prepared, owner, database, transaction AS xid,
          age(transaction) AS xid_age,
          ROUND(EXTRACT(EPOCH FROM (NOW() - prepared)) / 3600, 1) AS hours_old
   FROM pg_prepared_xacts ORDER BY age(transaction) DESC;

2. Determine intent from the XA transaction manager before acting.
   Do not resolve without confirming intent — incorrect resolution can cause
   data loss or break distributed transaction consistency.
   Candidate action after confirming intent (outside a transaction block):
   COMMIT PREPARED '<gid>';       -- only if work should be committed
   ROLLBACK PREPARED '<gid>';     -- only if work should be abandoned
   When XA manager is unreachable and data loss risk is accepted:
   ROLLBACK PREPARED is the safer choice.

3. Prevent recurrence — if 2PC is not a real application requirement:
   max_prepared_transactions = 0  (requires server restart)

Fix paths — Signal C (MultiXact ID exhaustion):
1. Check MXID age across all tables:
   SELECT c.oid::regclass AS relation,
          mxid_age(c.relminmxid) AS mxid_age,
          2100000000 - mxid_age(c.relminmxid) AS mxids_remaining,
          pg_size_pretty(pg_total_relation_size(c.oid)) AS size
   FROM pg_class c
   WHERE c.relkind IN ('r', 'm', 't')
   ORDER BY mxid_age(c.relminmxid) DESC LIMIT 10;

2. Candidate action after DBA review — check autovacuum is running on the table:
   SELECT schemaname, relname, last_autovacuum, last_autoanalyze,
          n_dead_tup, n_live_tup
   FROM pg_stat_user_tables
   WHERE relname = '<table>';
   If autovacuum is blocked or not running, identify the blocker before tuning.

3. Consider table-level autovacuum settings only after DBA review:
   -- Lower freeze age triggers autovacuum sooner for this table specifically
   -- Lower cost delay allows autovacuum to run faster (more I/O pressure)
   -- Do NOT apply these without reviewing table size and I/O capacity first
   ALTER TABLE <schema>.<table> SET (
       autovacuum_multixact_freeze_max_age = 50000000,
       autovacuum_vacuum_cost_delay = 0
   );

4. Candidate VACUUM if autovacuum is unable to keep pace and DBA approves:
   VACUUM ANALYZE <schema>.<table>;                    -- standard; lower impact
   -- VACUUM FREEZE only if mxid_age is near the critical threshold:
   VACUUM FREEZE ANALYZE <schema>.<table>;             -- higher I/O; plan a window
   Schedule during low-traffic — VACUUM FREEZE on a large table spikes I/O.

4. Investigate workload: high concurrent row-locking on the same rows
   (SELECT FOR UPDATE, FK insert hot spots) creates excess MultiXacts.
   Consider partitioning the hot table to spread MXID aging.

Escalation:
- Signal A, catalog_xmin_age > adaptive threshold: investigate urgently —
  old catalog_xmin can worsen freeze pressure cluster-wide. Confirm consumer
  state and drop slot if consumer is gone.
- Signal A with D13 WRAPAROUND also active: address D15 first — autovacuum
  cannot resolve D13 while the slot xmin is pinned.
- Signal B with hours_old > 24: CRITICAL — orphaned prepared xact for > 1 day.
  Escalate to XA transaction manager team immediately.
- Signal C, mxid_age > adaptive_mxid_crit (75% of freeze max age): CRITICAL —
  write failures imminent. Candidate: VACUUM FREEZE after confirming impact.
""",
        },

        # ── pg_table_bloat (D12 — MVCC dead tuple bloat) ──────────────────────
        {
            "title": "PostgreSQL Table Bloat — MVCC Dead Tuples Accumulating",
            "issue_type": "pg_table_bloat",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- issue_type = pg_table_bloat (PostgreSQL D12)
- dead_pct >= 20% on a table with n_live_tup >= 50,000
- table_size_mb >= 50 (small tables are irrelevant)
- write_activity >= 10,000 (write-active tables accumulate bloat fast)
- Source: pg_stat_user_tables.n_dead_tup / (n_live_tup + n_dead_tup)

Why MVCC creates bloat (essential background):
PostgreSQL uses MVCC (Multi-Version Concurrency Control). Every UPDATE and
DELETE creates a new row version and marks the old version as a "dead tuple."
Dead tuples remain in the table file until VACUUM removes them. Until then:
  - Table files are larger than they need to be
  - Every sequential scan reads dead tuples as well as live tuples
  - Index entries point to dead tuples (index bloat follows table bloat)
  - DML operations are slower (more pages to update, more WAL written)

The dead_pct column shows: n_dead_tup / (n_live_tup + n_dead_tup) × 100.
A table at 40% dead_pct has nearly as many dead rows as live rows.

Two scenarios with different urgency:

SCENARIO 1 — Autovacuum is running but cannot keep up:
  hours_since_vacuum is low (autovacuum ran recently) but dead_pct is high.
  This means write rate exceeds autovacuum's cleaning rate.
  Fix: tune autovacuum for this table, or run VACUUM manually.

SCENARIO 2 — Autovacuum is not running on this table:
  hours_since_vacuum is high (days or more).
  This means autovacuum is disabled, cost-throttled too aggressively, or
  overwhelmed by other tables.
  Fix: run VACUUM manually immediately, then investigate autovacuum settings.

Investigation steps:
1. Check current bloat state on the affected table:
   SELECT schemaname, relname, n_dead_tup, n_live_tup,
          n_dead_tup::float / NULLIF(n_live_tup, 0) AS dead_ratio,
          pg_size_pretty(pg_total_relation_size(relid)) AS total_size,
          last_autovacuum, last_vacuum
   FROM pg_stat_user_tables
   WHERE relname = '<table_name>'
   ORDER BY n_dead_tup DESC;

2. Check if autovacuum is currently running on this table:
   SELECT pid, wait_event_type, wait_event,
          now() - query_start AS elapsed,
          LEFT(query, 100) AS vacuum_target
   FROM pg_stat_activity
   WHERE backend_type = 'autovacuum worker';

3. Check autovacuum cost settings (throttle that slows autovacuum):
   SHOW autovacuum_vacuum_cost_delay;
   SHOW autovacuum_vacuum_cost_limit;
   -- Low limit + high delay = slow autovacuum = bloat accumulation

4. Check per-table autovacuum overrides:
   SELECT reloptions FROM pg_class WHERE relname = '<table_name>';

5. For the worst offending table, run pgstattuple if available:
   SELECT * FROM pgstattuple('<schema>.<table>');
   -- Shows exact bloat percentage at storage level

Recommended actions:
1. Run VACUUM ANALYZE immediately on all bloated tables:
   VACUUM ANALYZE <schema>.<table>;
   -- No lock required; safe on live production tables
   -- ANALYZE refreshes statistics (also fixes stale-stats issue)

2. For tables where autovacuum cannot keep up (high write rate):
   ALTER TABLE <table> SET (
     autovacuum_vacuum_scale_factor = 0.01,  -- vacuum when 1% dead (default 20%)
     autovacuum_vacuum_cost_delay = 2        -- 2ms delay (default 20ms)
   );
   -- Lower scale_factor = autovacuum triggers sooner
   -- Lower cost_delay = autovacuum runs faster (trades CPU for freshness)

3. For tables where autovacuum was disabled:
   ALTER TABLE <table> RESET (autovacuum_enabled);
   -- Never disable autovacuum on high-churn tables

4. Global autovacuum tuning if multiple tables are bloated:
   ALTER SYSTEM SET autovacuum_max_workers = 5;        -- default 3
   ALTER SYSTEM SET autovacuum_vacuum_cost_delay = 2;  -- default 20ms
   SELECT pg_reload_conf();

5. After VACUUM completes, reclaim disk space from severe bloat:
   VACUUM FULL <table>;  -- WARNING: exclusive lock required, use with caution
   -- Alternative with no lock: pg_repack extension (preferred for production)

Escalation:
- dead_pct > 60% on a critical table: query performance may be severely degraded.
  Run VACUUM ANALYZE immediately, then investigate root cause.
- VACUUM ANALYZE has been running for > 30 minutes with no progress: may be blocked
  by a long-running transaction. Check pg_stat_activity for sessions holding
  transactions open (state = 'idle in transaction').
- If bloat is returning within hours of VACUUM: write rate exceeds autovacuum capacity.
  Architectural review required (partitioning, archiving, or dedicated VACUUM workers).
"""
        },

        # ── pg_vacuum_lag (D13 — vacuum lag + XID wraparound risk) ────────────
        {
            "title": "PostgreSQL Vacuum Lag — Autovacuum Behind Schedule or XID Wraparound Risk",
            "issue_type": "pg_vacuum_lag",
            "content": """
Signal fingerprint (what detect_issues.py surfaces for this runbook):
- issue_type = pg_vacuum_lag (PostgreSQL D13)
- Two sub-signals — either can fire independently:

Sub-signal A (signal_type = LAG):
  n_mod_since_analyze > 10% of n_live_tup (planner statistics are stale)
  AND hours_since_analyze > 48 (autovacuum has not refreshed statistics)
  This fires BEFORE dead_pct becomes critical — it is a pre-incident signal.

Sub-signal B (signal_type = WRAPAROUND):
  age(relfrozenxid) > 500,000,000 XIDs — approaching XID wraparound limit.
  CRITICAL threshold: age > 1,500,000,000 XIDs (forced VACUUM FREEZE imminent).
  Source: pg_class.relfrozenxid (readable by pg_monitor role).

Why XID wraparound is the most severe PostgreSQL failure mode:
PostgreSQL uses 32-bit transaction IDs (XIDs). The maximum is ~2.1 billion.
When a table's XID age approaches the limit, PostgreSQL must freeze old XIDs
to prevent wraparound. If the table is not vacuumed in time:
  1. PostgreSQL forcibly runs VACUUM FREEZE on that table
  2. VACUUM FREEZE holds an exclusive lock until complete
  3. All writes to that table are blocked for the duration
  4. Duration can be hours on large tables
  5. This has caused complete production outages at Sentry, Mailchimp, and Figma

Sub-signal A — Stale statistics investigation:
1. Check which tables have stale statistics:
   SELECT schemaname, relname, n_mod_since_analyze, n_live_tup,
          ROUND(100.0 * n_mod_since_analyze / NULLIF(n_live_tup, 0), 1) AS mod_pct,
          last_autoanalyze, last_analyze
   FROM pg_stat_user_tables
   WHERE n_mod_since_analyze > 0.1 * n_live_tup
   ORDER BY n_mod_since_analyze DESC;

2. Check autovacuum is enabled and running:
   SHOW autovacuum;
   SELECT * FROM pg_stat_activity WHERE backend_type = 'autovacuum worker';

3. Run ANALYZE to immediately refresh statistics:
   ANALYZE <schema>.<table>;
   -- ANALYZE alone (no VACUUM) is safe and fast — just refreshes statistics

Sub-signal B — XID wraparound investigation:
1. Check all tables by XID age (most critical first):
   SELECT n.nspname, c.relname,
          age(c.relfrozenxid) AS xid_age,
          2100000000 - age(c.relfrozenxid) AS xids_until_forced_freeze,
          pg_size_pretty(pg_total_relation_size(c.oid)) AS table_size
   FROM pg_class c
   JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE c.relkind = 'r'
   ORDER BY age(c.relfrozenxid) DESC
   LIMIT 20;

2. Check database-level XID age (also important):
   SELECT datname, age(datfrozenxid) AS db_xid_age
   FROM pg_database
   ORDER BY age(datfrozenxid) DESC;

3. Check autovacuum_freeze_max_age setting:
   SHOW autovacuum_freeze_max_age;
   -- Default 200,000,000. Tables older than this trigger aggressive freeze.

Recommended actions for Sub-signal A (stale statistics):
1. Run ANALYZE on all flagged tables immediately:
   ANALYZE <schema>.<table>;

2. Tune autovacuum to analyze more frequently on high-churn tables:
   ALTER TABLE <table> SET (
     autovacuum_analyze_scale_factor = 0.01,  -- analyze when 1% changed (default 20%)
     autovacuum_analyze_threshold    = 100     -- minimum row threshold
   );

3. Check if autovacuum is cost-throttled so severely it cannot keep up:
   SHOW autovacuum_vacuum_cost_delay;
   -- If > 10ms: consider lowering to 2ms for high-churn tables

Recommended actions for Sub-signal B (XID wraparound — URGENT):
1. If xid_age > 1,500,000,000 (CRITICAL): ACT IMMEDIATELY
   VACUUM FREEZE <schema>.<table>;
   -- This freezes all XIDs. May take minutes to hours on large tables.
   -- DO THIS NOW — waiting risks a forced freeze that blocks all writes.

   CRITICAL WARNING — DO NOT USE VACUUM FULL during wraparound recovery:
   VACUUM FULL requires assigning a new XID to complete. When the database is
   already near the XID limit, VACUUM FULL can itself fail or consume the last
   available XIDs and push the database into emergency shutdown. PostgreSQL's
   official documentation explicitly states: "Do not use VACUUM FULL in this
   scenario." Use VACUUM FREEZE instead — it freezes old XIDs without requiring
   a new XID assignment. On very large tables, pg_repack is the production-safe
   alternative for reclaiming space without exclusive locks.

2. If xid_age between 500M and 1.5B (WARNING): plan maintenance window
   -- Schedule VACUUM FREEZE during a low-traffic window
   -- Monitor: SELECT relname, age(relfrozenxid) FROM pg_class
   --          WHERE relkind = 'r' ORDER BY age(relfrozenxid) DESC;

3. Enable autovacuum aggressiveness to prevent future wraparound:
   ALTER SYSTEM SET autovacuum_freeze_max_age = 150000000;  -- trigger earlier
   ALTER SYSTEM SET autovacuum_max_workers = 5;
   SELECT pg_reload_conf();

4. For individual tables with very old XIDs:
   ALTER TABLE <table> SET (autovacuum_freeze_min_age = 0);
   -- Forces autovacuum to freeze all tuples immediately on next run

Escalation:
- WRAPAROUND CRITICAL (xid_age > 1.5B): escalate to DBA lead immediately.
  Scheduled downtime may be required for VACUUM FREEZE on very large tables.
  Contact infrastructure team to block new writes during freeze if necessary.
- If VACUUM FREEZE is blocked by a long-running transaction: identify and
  terminate that transaction (pg_terminate_backend) before wraparound occurs.
- autovacuum_freeze_max_age approaching: architectural review of transaction
  rate and table design required.
"""
        },

    ]


def insert_runbooks():
    """Embed + insert runbooks into Postgres."""
    runbooks = get_runbooks()
    model = SentenceTransformer("all-MiniLM-L6-v2")

    conn = connect_postgres()
    cursor = conn.cursor()
    cursor.execute("TRUNCATE TABLE runbooks RESTART IDENTITY")

    insert_sql = """
        INSERT INTO runbooks (title, issue_type, content, embedding)
        VALUES (%s, %s, %s, %s)
    """
    for rb in runbooks:
        emb = model.encode(rb["content"]).tolist()
        emb_literal = "[" + ",".join(map(str, emb)) + "]"
        cursor.execute(insert_sql, (rb["title"], rb["issue_type"], rb["content"], emb_literal))

    conn.commit()
    conn.close()
    pg_count = sum(1 for r in runbooks if r["issue_type"].startswith("pg_") or r["issue_type"] == "wal_replication")
    ss_count = len(runbooks) - pg_count
    print(f"✅ Inserted {len(runbooks)} runbooks ({pg_count} PostgreSQL, {ss_count} SQL Server).")


def verify_load():
    """Sanity check: confirm insertion order and issue_type mapping."""
    conn = connect_postgres()
    cur = conn.cursor()
    cur.execute("SELECT id, title, issue_type FROM runbooks ORDER BY id;")
    rows = cur.fetchall()
    conn.close()

    print("\nInserted runbooks:")
    print(f"  {'ID':<4}  {'issue_type':<30}  title")
    print(f"  {'──':<4}  {'──────────':<30}  ─────")
    for r in rows:
        print(f"  {r[0]:<4}  {r[2]:<30}  {r[1]}")

    # ── SQL Server expected types ──────────────────────────────────────────────
    # All VALUES from ISSUE_TYPE_TO_RUNBOOK_TYPE in detect_issues.py.
    sqlserver_expected = {
        "job_performance",
        "blocking",
        "data_loading_contention",
        "query_performance",
        "io_performance",
        "plan_regression",
        "deadlock",
        "memory_pressure",
        "cpu_pressure",
        "cdc_log_pressure",
        "long_running_execution",
        "tempdb_pressure",
        "hot_page_latch_contention",
        "worker_thread_starvation",   # D16 — live THREADPOOL + scheduler queue
    }

    # ── PostgreSQL expected types ──────────────────────────────────────────────
    # All VALUES from PG_ISSUE_TYPE_TO_RUNBOOK_TYPE in detect_issues.py.
    postgresql_expected = {
        "wal_replication",
        "pg_memory_pressure",
        "pg_cpu_pressure",
        "pg_query_performance",
        "pg_temp_pressure",
        "pg_io_performance",
        "pg_table_bloat",          # D12 — MVCC dead tuple bloat
        "pg_vacuum_lag",           # D13 — vacuum lag + XID wraparound
        "pg_horizon_blocker",      # D15 — stale slots / prepared xacts / MXID
        "blocking",                # shared — same runbook serves both engines
        "long_running_execution",  # shared — engine-neutral severity scoring
    }

    all_expected = sqlserver_expected | postgresql_expected
    found_types  = {r[2] for r in rows}
    missing      = all_expected - found_types
    orphaned     = found_types - all_expected

    print(f"\n  SQL Server runbook types expected : {len(sqlserver_expected)}")
    print(f"  PostgreSQL runbook types expected : {len(postgresql_expected - sqlserver_expected)}")
    print(f"  Shared types (both engines)       : {len(sqlserver_expected & postgresql_expected)}")

    if missing:
        print(f"\n❌ ERROR: expected runbook types MISSING from table: {missing}")
        print("   detect_issues.py will call Claude with zero runbook guidance for these.")
        print("   Add runbooks for these types to get_runbooks() immediately.")
    if orphaned:
        print(f"\n⚠️  WARNING: runbook types in table not in any mapping: {orphaned}")
        print("   Either add to ISSUE_TYPE_TO_RUNBOOK_TYPE / PG_ISSUE_TYPE_TO_RUNBOOK_TYPE")
        print("   in detect_issues.py, or remove from get_runbooks() if intentionally retired.")

    if not missing and not orphaned:
        print(f"\n✅ All {len(found_types)} runbook types present and fully wired to detectors.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Load runbooks into PostgreSQL for OpsInsights.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Drop and recreate runbooks table even if it already has data.",
    )
    parser.add_argument(
        "--pg-user",
        default=None,
        help=(
            "PostgreSQL user to connect as (overrides PG_USER in .env). "
            "Use opsinsights_admin when PG_USER in .env is opsinsights_ro."
        ),
    )
    parser.add_argument(
        "--pg-password",
        default=None,
        help=(
            "PostgreSQL password for the user specified in --pg-user "
            "(overrides PG_PASSWORD in .env)."
        ),
    )
    args = parser.parse_args()

    # Override PG_USER / PG_PASSWORD if supplied on the command line
    if args.pg_user:
        os.environ["PG_USER"] = args.pg_user
        print(f"ℹ️  Connecting as: {args.pg_user} (overridden via --pg-user)")
    if args.pg_password:
        os.environ["PG_PASSWORD"] = args.pg_password

    setup_vector_table(force=args.force)
    insert_runbooks()
    verify_load()
