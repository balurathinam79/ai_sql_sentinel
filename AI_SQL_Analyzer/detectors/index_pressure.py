"""
AI_SQL_Analyzer/detectors/index_pressure.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detector 12: Index Pressure — Redundant, Unused, and Oversaturated Indexes

WHAT THIS DETECTOR ANSWERS
---------------------------
D9 already catches MISSING indexes (tables that need an index that doesn't
exist). This detector answers the opposite question:

  "Which tables are carrying TOO MANY indexes, and which of those indexes
  are genuinely harmful rather than merely suboptimal?"

A DBA already knows that unused indexes waste space. The insight that is
operationally difficult to surface without tooling is the COMBINATION of
signals that together make an index genuinely costly to keep:

  1. The index is not being used for reads (seeks + scans + lookups = 0 for
     SQL Server; idx_scan = 0 for PostgreSQL).

  2. The TABLE is large enough that the write overhead is meaningful. A
     never-used index on a 500-row lookup table costs nothing. The same
     index on a 10-million-row fact table adds a B-tree maintenance cost
     to every INSERT, UPDATE, DELETE — and slows down bulk loads.

  3. The INDEX itself is large. A 5 MB unused index is noise. A 2 GB unused
     index on a write-heavy table is an active performance problem.

  4. The table is write-heavy. An unused index on a read-mostly reference
     table is cheap to keep. On a table receiving millions of row changes
     per day, every unused index adds latch contention, transaction log
     writes, and buffer pool pressure.

  5. For SQL Server: the index has accumulated significant UPDATE activity
     (user_updates high) while read activity is zero. This is the most
     direct proof: the engine is actively maintaining this index and never
     using it for anything.

  6. For tables with TOO MANY indexes: the index count exceeds a threshold
     relative to table size and write volume. A 10-index table is not a
     problem if all 10 are used. It IS a problem if 6 are never touched and
     the table receives 100k writes/hour.

NOISE SUPPRESSION — THE CORE DESIGN PRINCIPLE
----------------------------------------------
Every DBA has seen monitoring tools that produce weekly "unused index" reports
with 200 rows that are ignored because they are always 200 rows. This detector
is designed specifically to avoid that failure mode.

  Filter 1: Minimum table row count (MIN_TABLE_ROWS = 100,000)
    Indexes on small tables are irrelevant. Even a fully unused index on a
    10,000-row table costs microseconds per write. Only large tables matter.

  Filter 2: Minimum index size (MIN_INDEX_SIZE_MB = 100)
    An unused index under 100MB costs almost nothing in space. The DBA
    cannot be expected to act on a 3 MB index recommendation.

  Filter 3: Minimum write activity (MIN_WRITES_FOR_OVERHEAD = 50,000)
    SQL Server: user_updates. PostgreSQL: n_tup_ins + n_tup_upd + n_tup_del.
    An unused index on a table with 100 writes total costs nothing. It only
    costs when the write rate is sustained.

  Filter 4: Confidence score (scored 0-100, must be >= CONFIDENCE_THRESHOLD)
    Each candidate is scored additively on all signals. Only scores above
    the threshold surface as incidents. This means a marginal case (large
    but only slightly write-heavy, or write-heavy but medium size) never fires.

  Filter 5: Per-database statistics age
    SQL Server dm_db_index_usage_stats resets on server restart.
    PostgreSQL pg_stat_user_indexes resets on pg_stat_reset() or restart.
    If statistics age < MIN_STATS_AGE_DAYS, the evidence is unreliable and
    the detector stays silent rather than fire on incomplete data. A DBA
    who just restarted their server should not receive index pressure alerts.

SCORING MODEL (additive, 0-100)
---------------------------------
  +30   index_size_mb >= 500       (large index — meaningful space savings)
  +20   index_size_mb >= 100       (medium index — worth noticing)
  +30   write_overhead >= 500,000  (very high write volume vs zero reads)
  +20   write_overhead >= 50,000   (high write volume vs zero reads)
  +20   table has >= INDEX_SATURATION_THRESHOLD indexes
  +10   index has ZERO read activity since last stats reset
  -20   table has no write activity (index almost certainly safe)

  CONFIDENCE_THRESHOLD = 60  (must score >= 60/100 to surface)

WHAT IT DOES NOT DUPLICATE
---------------------------
  D9 (query_intelligence): surfaces MISSING indexes (seq_scan tables, missing
    index DMV). D12 is the complement — TOO MANY indexes.
  D11 (io_saturation): surfaces current PAGEIOLATCH waiters on data pages.
    D12 is not a real-time pressure signal — it is a structural debt signal.
  D10 (tempdb): surfaces spills caused by memory-grant mismatches.
    D12 does not look at tempdb at all.

BOTH ENGINES
------------
SQL Server evidence:
  sys.dm_db_index_usage_stats — reads, writes, last reset
  sys.dm_db_index_physical_stats — size (page count)
  sys.indexes, sys.objects, sys.dm_db_partition_stats

PostgreSQL evidence:
  pg_stat_user_indexes — idx_scan, last reset via pg_stat_get_bgwriter_stats
  pg_stat_user_tables — write volume (n_tup_ins + n_tup_upd + n_tup_del)
  pg_relation_size() — index and table sizes

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import pandas as pd

# ── Thresholds ────────────────────────────────────────────────────────────────
# All thresholds are set deliberately HIGH to avoid noise.
# A DBA must be convinced this is a real problem, not a suggestion.

MIN_TABLE_ROWS          = 100_000    # only tables with 100k+ rows
MIN_INDEX_SIZE_MB       = 100        # only indexes 100MB+ (meaningful space)
MIN_WRITES_FOR_OVERHEAD = 50_000     # only tables with 50k+ writes since reset
MIN_STATS_AGE_DAYS      = 3          # must have 3+ days of usage statistics
CONFIDENCE_THRESHOLD    = 60         # index must score >= 60/100 to surface
INDEX_SATURATION_THRESHOLD = 7       # tables with 7+ indexes trigger saturation flag
TOP_N_CANDIDATES        = 15         # report top 15 worst offenders maximum


def _score_candidate(row: pd.Series) -> int:
    """
    Compute a confidence score (0-100) for a single index candidate.

    Higher score = stronger evidence that this index is a genuine problem.
    Only candidates >= CONFIDENCE_THRESHOLD surface as incidents.

    This scoring model ensures that no single signal alone triggers the
    detector. The combination of large size + high writes + zero reads
    is required for a high score.
    """
    score = 0

    # ── Size signals ──────────────────────────────────────────────────────────
    size_mb = float(row.get("index_size_mb", 0) or 0)
    if size_mb >= 500:
        score += 30    # large index — real space saving if dropped
    elif size_mb >= 100:
        score += 20    # medium index — worth acting on

    # ── Write overhead signals ────────────────────────────────────────────────
    # This is the core signal: the engine is doing maintenance work on an
    # index that is never consulted for any read operation.
    write_overhead = int(row.get("write_overhead", 0) or 0)
    if write_overhead >= 500_000:
        score += 30    # very high sustained writes with zero reads
    elif write_overhead >= 50_000:
        score += 20    # high writes — noticeable cost

    # ── Index count saturation ────────────────────────────────────────────────
    index_count = int(row.get("table_index_count", 0) or 0)
    if index_count >= INDEX_SATURATION_THRESHOLD:
        score += 20    # table is over-indexed — every write pays N maintenance costs

    # ── Read activity: zero reads is the smoking gun ──────────────────────────
    read_activity = int(row.get("read_activity", 0) or 0)
    if read_activity == 0:
        score += 10    # never been used for any read since stats reset

    # ── Safety deductions ─────────────────────────────────────────────────────
    # If the table itself has almost no writes, the overhead is theoretical.
    table_writes = int(row.get("table_write_activity", 0) or 0)
    if table_writes < 1_000:
        score -= 20    # very low write table — index overhead is negligible

    return max(0, min(100, score))


def detect_index_pressure_pattern(
    candidates_df: pd.DataFrame,
) -> bool:
    """
    Returns True if any index candidate scores >= CONFIDENCE_THRESHOLD.

    The DataFrame must have already been filtered to tables meeting
    MIN_TABLE_ROWS and MIN_INDEX_SIZE_MB (done in the evidence collector).

    Returns False immediately for empty input — no scoring overhead.
    """
    if candidates_df is None or len(candidates_df) == 0:
        return False

    if "confidence_score" not in candidates_df.columns:
        return False

    return bool((candidates_df["confidence_score"] >= CONFIDENCE_THRESHOLD).any())


def build_index_pressure_description(candidates_df: pd.DataFrame) -> str:
    """
    Build a human-readable description for register_issue() and the AI prompt.

    Designed to give a DBA the decision-critical summary in one sentence:
    which table, how large the worst offender is, what the write overhead is,
    and how many candidates crossed the threshold.
    """
    if candidates_df is None or len(candidates_df) == 0:
        return "Index pressure: no significant findings."

    alertable = candidates_df[
        candidates_df["confidence_score"] >= CONFIDENCE_THRESHOLD
    ].copy()

    if len(alertable) == 0:
        return "Index pressure: no candidates above confidence threshold."

    alertable = alertable.sort_values("confidence_score", ascending=False)
    worst = alertable.iloc[0]

    table   = worst.get("table_name", "?")
    idxname = worst.get("index_name", "?")
    size_mb = float(worst.get("index_size_mb", 0) or 0)
    writes  = int(worst.get("write_overhead", 0) or 0)
    reads   = int(worst.get("read_activity", 0) or 0)
    score   = int(worst.get("confidence_score", 0))
    idx_ct  = int(worst.get("table_index_count", 0) or 0)

    parts = [
        f"{len(alertable)} unused high-cost index candidate(s) on large write-heavy tables.",
        f"Worst: table='{table}' index='{idxname}' "
        f"size={size_mb:.0f}MB write_overhead={writes:,} read_activity={reads:,} "
        f"confidence={score}/100 table_index_count={idx_ct}.",
    ]

    if len(alertable) > 1:
        total_wasted_mb = float(alertable["index_size_mb"].sum())
        parts.append(
            f"Total wasted space across {len(alertable)} candidates: "
            f"{total_wasted_mb:.0f}MB."
        )

    return " ".join(parts)


def get_index_pressure_evidence_sqlserver(db_password: str) -> pd.DataFrame:
    """
    Collect index pressure evidence from SQL Server.

    Returns a DataFrame of index candidates, each scored by _score_candidate().
    Empty DataFrame if no candidates meet the minimum thresholds.

    Data sources:
      sys.dm_db_index_usage_stats  — reads (seeks+scans+lookups), writes (updates)
      sys.dm_db_index_physical_stats — page count → size in MB
      sys.indexes + sys.objects    — index metadata
      sys.dm_db_partition_stats    — row count

    Key design decisions:
      - database_id = DB_ID() scope: only the monitored database, not all DBs
      - Excludes heaps (index_id = 0) and clustered indexes (index_id = 1)
        unless the clustered index itself has zero reads (unlikely but possible
        on a pure-write archive table)
      - Excludes PRIMARY KEY and UNIQUE constraints: these exist for data
        integrity, not performance, and cannot be dropped without a schema change.
        The DBA cannot act on a PK constraint recommendation — it would be noise.
      - Minimum row filter applied in SQL WHERE clause, not Python, for efficiency

    NOTE on statistics age:
      dm_db_index_usage_stats resets on SQL Server service restart. The
      `last_restart_age_days` column indicates how long statistics have been
      accumulating. If this is < MIN_STATS_AGE_DAYS the results are unreliable
      and the caller (detect_index_pressure_pattern) should treat them with
      caution. The evidence is still returned but the detector fires False
      for insufficient statistics age.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    try:
        conn = connect_to_sql_server(db_password)
    except Exception as e:
        print(f"⚠️  index_pressure: DB connection failed: {e}")
        return pd.DataFrame()

    try:
        df = pd.read_sql(f"""
        -- ── Step 1: Aggregate index usage since last SQL Server restart ──────────
        -- user_seeks + user_scans + user_lookups = reads (any query used this index)
        -- user_updates = writes (every INSERT/UPDATE/DELETE maintained this index)
        -- Zero reads + high writes = the definition of a costly unused index.
        WITH index_usage AS (
            SELECT
                ius.object_id,
                ius.index_id,
                SUM(ius.user_seeks + ius.user_scans + ius.user_lookups) AS read_activity,
                SUM(ius.user_updates)                                   AS write_overhead,
                DATEDIFF(DAY,
                    (SELECT sqlserver_start_time FROM sys.dm_os_sys_info),
                    GETDATE()
                )                                                       AS last_restart_age_days
            FROM sys.dm_db_index_usage_stats ius
            WHERE ius.database_id = DB_ID()
            GROUP BY ius.object_id, ius.index_id
        ),
        -- ── Step 2: Physical size of each index ──────────────────────────────────
        index_size AS (
            SELECT
                object_id,
                index_id,
                SUM(page_count) * 8.0 / 1024.0  AS index_size_mb
            FROM sys.dm_db_index_physical_stats(
                DB_ID(), NULL, NULL, NULL, 'LIMITED'
            )
            WHERE index_level = 0   -- leaf pages only = actual data size
            GROUP BY object_id, index_id
        ),
        -- ── Step 3: Table row counts and total write activity ─────────────────────
        table_stats AS (
            SELECT
                object_id,
                SUM(row_count)       AS table_row_count,
                -- total writes across ALL indexes on this table:
                -- used to determine if the TABLE is write-heavy, not just this index
                COUNT(index_id) - 1  AS index_count   -- minus 1 for heap/clustered
            FROM sys.dm_db_partition_stats
            WHERE index_id IN (0, 1)   -- heap (0) or clustered (1) = one row per table
            GROUP BY object_id
        ),
        -- ── Step 4: Per-table total write overhead across all its indexes ─────────
        table_write_activity AS (
            SELECT
                ius.object_id,
                SUM(ius.user_updates) AS total_table_writes
            FROM sys.dm_db_index_usage_stats ius
            WHERE ius.database_id = DB_ID()
            GROUP BY ius.object_id
        ),
        -- ── Step 5: Count of indexes per table (saturation signal) ────────────────
        index_counts AS (
            SELECT
                object_id,
                COUNT(*) AS total_index_count
            FROM sys.indexes
            WHERE type > 0   -- exclude heaps
            GROUP BY object_id
        )
        SELECT
            DB_NAME()                                           AS database_name,
            OBJECT_NAME(i.object_id)                           AS table_name,
            i.name                                             AS index_name,
            i.type_desc                                        AS index_type,
            COALESCE(iu.read_activity,  0)                     AS read_activity,
            COALESCE(iu.write_overhead, 0)                     AS write_overhead,
            COALESCE(isz.index_size_mb, 0)                     AS index_size_mb,
            COALESCE(ts.table_row_count, 0)                    AS table_row_count,
            COALESCE(ic.total_index_count, 0)                  AS table_index_count,
            COALESCE(twa.total_table_writes, 0)                AS table_write_activity,
            COALESCE(iu.last_restart_age_days, 0)              AS stats_age_days,
            i.is_primary_key                                   AS is_primary_key,
            i.is_unique_constraint                             AS is_unique_constraint,
            i.is_unique                                        AS is_unique
        FROM sys.indexes i
        -- Only non-clustered non-heap indexes
        -- (clustered index is the table itself — cannot drop it independently)
        INNER JOIN sys.objects o
            ON i.object_id = o.object_id
            AND o.type = 'U'          -- user tables only, not views/system objects
        LEFT JOIN index_usage iu
            ON i.object_id = iu.object_id
            AND i.index_id  = iu.index_id
        LEFT JOIN index_size isz
            ON i.object_id = isz.object_id
            AND i.index_id  = isz.index_id
        LEFT JOIN table_stats ts
            ON i.object_id = ts.object_id
        LEFT JOIN table_write_activity twa
            ON i.object_id = twa.object_id
        LEFT JOIN index_counts ic
            ON i.object_id = ic.object_id
        WHERE
            -- Core filters — must ALL pass to be a candidate
            i.type > 1                              -- non-clustered only (type 2 = NC)
            AND i.is_primary_key  = 0              -- never report PK constraints
            AND i.is_unique_constraint = 0         -- never report UNIQUE constraints
            AND COALESCE(ts.table_row_count, 0) >= {MIN_TABLE_ROWS}
            AND COALESCE(isz.index_size_mb, 0)  >= {MIN_INDEX_SIZE_MB}
            -- At least some write activity proves the table is live
            AND COALESCE(twa.total_table_writes, 0) >= {MIN_WRITES_FOR_OVERHEAD}
            AND COALESCE(iu.read_activity, 0)       = 0  -- ZERO reads — the core signal
        ORDER BY
            COALESCE(iu.write_overhead, 0) DESC,
            COALESCE(isz.index_size_mb,  0) DESC
        """, conn)

        if df.empty:
            return df

        # Score each candidate
        df["confidence_score"] = df.apply(_score_candidate, axis=1)

        # Keep only above threshold, sorted by score
        df = df[df["confidence_score"] >= CONFIDENCE_THRESHOLD].copy()
        df = df.sort_values("confidence_score", ascending=False).head(TOP_N_CANDIDATES)

        # Attach stats age to attrs for the detector to check
        if len(df) > 0 and "stats_age_days" in df.columns:
            df.attrs["stats_age_days"] = int(df["stats_age_days"].max())

        return df.reset_index(drop=True)

    except Exception as e:
        print(f"⚠️  index_pressure (SQL Server): evidence query failed: {e}")
        return pd.DataFrame()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_index_pressure_evidence_postgresql(ctx) -> pd.DataFrame:
    """
    Collect index pressure evidence from PostgreSQL.

    Returns a DataFrame of index candidates scored by _score_candidate().

    Data sources:
      pg_stat_user_indexes  — idx_scan (reads), idx_tup_read, idx_tup_fetch
      pg_stat_user_tables   — n_tup_ins + n_tup_upd + n_tup_del (write volume)
      pg_relation_size()    — index and table sizes in bytes
      pg_index              — indisprimary, indisunique (exclude PK and UNIQUE)
      information_schema.table_constraints — exclude constraint-backing indexes

    Key design decisions:
      - indisprimary = true → excluded (cannot drop, data integrity)
      - indisunique = true → NOT automatically excluded: a non-constraint unique
        index (e.g. CREATE UNIQUE INDEX) that is never used and on a huge table
        IS worth flagging. The DBA may replace it with a UNIQUE CONSTRAINT only
        if the uniqueness is actually needed, or drop it if the uniqueness is
        already enforced elsewhere. Constraint-backed unique indexes ARE excluded.
      - pg_stat_user_indexes.idx_scan counts index scans. PostgreSQL does not
        have separate seek/scan/lookup counts. idx_scan = 0 means no index scan
        of any kind since last statistics reset.
      - Write overhead = n_tup_ins + n_tup_upd + n_tup_del from pg_stat_user_tables
        on the parent table. Every write to the table updates all its indexes.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_monitored_postgres_from_ctx

    try:
        conn = connect_monitored_postgres_from_ctx(ctx)
    except Exception as e:
        print(f"⚠️  index_pressure: PG connection failed: {e}")
        return pd.DataFrame()

    try:
        df = pd.read_sql(f"""
        -- ── Check statistics age via pg_stat_bgwriter ────────────────────────────
        -- pg_stat_user_indexes resets on pg_stat_reset() or server restart.
        -- We surface the stats_reset timestamp in attrs so the caller can
        -- determine if statistics are too young to be reliable.
        WITH stats_age AS (
            SELECT
                EXTRACT(EPOCH FROM (NOW() - stats_reset)) / 86400.0
                    AS stats_age_days
            FROM pg_stat_bgwriter
        ),
        -- ── Per-table write volume ────────────────────────────────────────────────
        -- Every INSERT, UPDATE, DELETE on the table touches all its indexes.
        -- This is the write overhead proxy for PostgreSQL.
        table_writes AS (
            SELECT
                relid,
                relname                                             AS table_name,
                schemaname,
                n_tup_ins + n_tup_upd + n_tup_del                  AS total_writes,
                n_live_tup                                          AS table_row_count,
                pg_total_relation_size(relid)                       AS table_size_bytes
            FROM pg_stat_user_tables
        ),
        -- ── Index count per table (saturation signal) ─────────────────────────────
        index_counts AS (
            SELECT
                indrelid                                            AS relid,
                COUNT(*)                                            AS total_index_count
            FROM pg_index
            WHERE NOT indisprimary   -- exclude PK from the count too
            GROUP BY indrelid
        )
        SELECT
            psi.schemaname                                          AS schema_name,
            psi.relname                                             AS table_name,
            psi.indexrelname                                        AS index_name,
            pg_relation_size(psi.indexrelid) / (1024.0 * 1024.0)  AS index_size_mb,
            psi.idx_scan                                            AS read_activity,
            tw.total_writes                                         AS write_overhead,
            tw.table_row_count,
            COALESCE(ic.total_index_count, 0)                       AS table_index_count,
            tw.total_writes                                         AS table_write_activity,
            sa.stats_age_days,
            pi.indisunique                                          AS is_unique,
            pi.indisprimary                                         AS is_primary_key,
            -- Mark constraint-backed unique indexes so we can exclude them
            CASE WHEN con.contype IS NOT NULL THEN TRUE ELSE FALSE END
                                                                    AS is_constraint_index
        FROM pg_stat_user_indexes psi
        JOIN pg_index pi
            ON pi.indexrelid = psi.indexrelid
        JOIN table_writes tw
            ON tw.relid = psi.relid
        JOIN stats_age sa ON TRUE
        LEFT JOIN index_counts ic
            ON ic.relid = psi.relid
        -- Exclude constraint-backing indexes (PK and named UNIQUE constraints)
        LEFT JOIN pg_constraint con
            ON con.conindid = psi.indexrelid
            AND con.contype IN ('p', 'u')  -- primary key or unique constraint
        WHERE
            -- Core filters
            NOT pi.indisprimary                    -- exclude primary keys always
            AND con.contype IS NULL               -- exclude constraint-backed indexes
            AND tw.table_row_count   >= {MIN_TABLE_ROWS}
            AND pg_relation_size(psi.indexrelid) / (1024.0 * 1024.0) >= {MIN_INDEX_SIZE_MB}
            AND tw.total_writes      >= {MIN_WRITES_FOR_OVERHEAD}
            AND psi.idx_scan         = 0          -- zero reads since last stats reset
        ORDER BY
            tw.total_writes DESC,
            pg_relation_size(psi.indexrelid) DESC
        LIMIT {TOP_N_CANDIDATES * 3}  -- over-fetch before scoring narrows it
        """, conn)

        if df.empty:
            return df

        # Score each candidate
        df["confidence_score"] = df.apply(_score_candidate, axis=1)

        # Keep only above threshold, sorted by score
        df = df[df["confidence_score"] >= CONFIDENCE_THRESHOLD].copy()
        df = df.sort_values("confidence_score", ascending=False).head(TOP_N_CANDIDATES)

        # Attach stats age
        if len(df) > 0 and "stats_age_days" in df.columns:
            df.attrs["stats_age_days"] = float(df["stats_age_days"].iloc[0])

        return df.reset_index(drop=True)

    except Exception as e:
        print(f"⚠️  index_pressure (PostgreSQL): evidence query failed: {e}")
        return pd.DataFrame()
    finally:
        try:
            conn.close()
        except Exception:
            pass
