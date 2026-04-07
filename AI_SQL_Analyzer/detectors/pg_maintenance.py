"""
AI_SQL_Analyzer/detectors/pg_maintenance.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detectors D12 and D13 — PostgreSQL Structural Health (Maintenance)

WHY THESE DETECTORS EXIST
--------------------------
The existing detectors (D2–D11) answer "what is hurting performance RIGHT NOW."
These two detectors answer "what structural condition will cause a performance
incident if nothing is done."

PostgreSQL uses MVCC (Multi-Version Concurrency Control). Every UPDATE creates
a new row version and marks the old one as a dead tuple. Dead tuples accumulate
until VACUUM removes them. If vacuum cannot keep up:

  Dead tuples → table/index bloat → larger files → slower every scan
                                  → index inefficiency
                                  → slower DML (more pages to update)

This is the single most common category of reported PostgreSQL performance
problems in production (Reddit, Percona forums, HackerNews, DBAs). The
community analysis confirms it drives 10% of all PostgreSQL issues directly
and contributes to the 80% "bad query" category indirectly (stale statistics
and bloat cause the planner to make wrong decisions).

D12 — pg_table_bloat
  Fires when a large table has accumulated a high ratio of dead tuples AND
  has significant write activity. Both conditions must be true — a large
  dead-tuple ratio on a read-only table is not urgent. All three of these
  signals must be significant together: dead_pct, table_size, write_rate.

D13 — pg_vacuum_lag (two sub-signals)
  Sub-signal A: Autovacuum falling behind
    n_mod_since_analyze exceeds the autovacuum trigger threshold but
    last_autoanalyze is too old. Fires BEFORE bloat becomes severe.

  Sub-signal B: XID wraparound risk
    age(relfrozenxid) from pg_class. PostgreSQL must freeze transaction IDs
    to prevent XID wraparound (2.1 billion limit). If a table's XID age
    exceeds the warning threshold, PostgreSQL will eventually force a
    VACUUM FREEZE that blocks all writes on that table until complete.
    This is one of the few ways PostgreSQL can cause a complete outage.
    Sentry, Mailchimp, and Figma have all experienced XID wraparound outages.

NOISE SUPPRESSION
-----------------
Both detectors apply the same multi-signal scoring principle as index_pressure.py.
No single signal fires alone. Minimum thresholds eliminate noise from:
  - Small tables (cheap to vacuum, never cause measurable slowdown)
  - Low write-rate tables (dead tuples accumulate slowly, low urgency)
  - Recently vacuumed tables (already being handled)

THRESHOLDS
----------
  D12 — pg_table_bloat
    MIN_TABLE_ROWS     = 50_000    (tables smaller than this are trivial to vacuum)
    MIN_DEAD_PCT       = 20.0      (< 20% dead tuples: not yet causing slowdown)
    MIN_TABLE_SIZE_MB  = 50        (< 50MB: bloat savings are negligible)
    MIN_WRITE_ACTIVITY = 10_000    (< 10k writes: dead tuples accumulate slowly)

  D13 — pg_vacuum_lag
    MIN_ANALYZE_HOURS  = 48        (tables analyzed within 48h are likely OK)
    MIN_MOD_PCT        = 10.0      (< 10% modifications: planner stats still valid)
    XID_WARN_THRESHOLD = 500_000_000   (500M XIDs — early warning)
    XID_CRIT_THRESHOLD = 1_500_000_000 (1.5B XIDs — VACUUM FREEZE imminent)

PERMISSIONS
-----------
All queries use pg_stat_user_tables and pg_class which are fully readable
by the pg_monitor role. No additional grants required beyond what preflight
already validates.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import pandas as pd

# ── D12 Thresholds — pg_table_bloat ──────────────────────────────────────────
MIN_TABLE_ROWS     = 50_000      # tables smaller than this are trivial to vacuum
MIN_DEAD_PCT       = 20.0        # dead tuple ratio must exceed this to surface
MIN_TABLE_SIZE_MB  = 50          # tables smaller than this have negligible bloat cost
MIN_WRITE_ACTIVITY = 10_000      # low-write tables accumulate dead tuples slowly

# ── D13 Thresholds — pg_vacuum_lag ───────────────────────────────────────────
MIN_ANALYZE_HOURS  = 48          # tables analyzed within 48h: planner stats likely OK
MIN_MOD_PCT        = 10.0        # < 10% modifications since analyze: statistics valid
XID_WARN_THRESHOLD = 500_000_000   # 500M XIDs — early warning, investigate soon
XID_CRIT_THRESHOLD = 1_500_000_000 # 1.5B XIDs — VACUUM FREEZE imminent, act immediately


# ── D12: Table Bloat Detection ────────────────────────────────────────────────

def get_pg_table_bloat_evidence(ctx) -> pd.DataFrame:
    """
    Query pg_stat_user_tables for tables with high dead tuple ratios.

    Applies four noise-suppression filters:
      1. Minimum row count  — small tables are trivial to vacuum
      2. Minimum dead_pct   — below threshold, bloat has no measurable impact
      3. Minimum table size — small tables have negligible space savings
      4. Minimum writes     — read-only tables accumulate dead tuples slowly

    Returns DataFrame with columns:
      schema_name, table_name, n_dead_tup, n_live_tup, dead_pct,
      table_size_mb, write_activity, hours_since_vacuum, last_autovacuum

    Returns empty DataFrame on any error (graceful degradation — D12 skips
    silently rather than blocking the rest of the detection run).
    """
    try:
        from AI_SQL_Analyzer.data_sources.connections import (
            connect_monitored_postgres_from_ctx,
        )
        conn = connect_monitored_postgres_from_ctx(ctx)
    except Exception as e:
        print(f"  ⚠️  D12 table bloat: connection failed ({e})")
        return pd.DataFrame()

    try:
        df = pd.read_sql("""
            SELECT
                schemaname                                             AS schema_name,
                relname                                                AS table_name,
                n_dead_tup,
                n_live_tup,
                ROUND(
                    100.0 * n_dead_tup
                    / NULLIF(n_live_tup + n_dead_tup, 0),
                    1
                )                                                      AS dead_pct,
                ROUND(
                    pg_total_relation_size(relid) / (1024.0 * 1024),
                    1
                )                                                      AS table_size_mb,
                n_tup_upd + n_tup_del                                  AS write_activity,
                ROUND(
                    EXTRACT(EPOCH FROM (
                        NOW() - COALESCE(last_autovacuum, last_vacuum,
                                         '1970-01-01'::timestamptz)
                    )) / 3600,
                    1
                )                                                      AS hours_since_vacuum,
                last_autovacuum,
                last_vacuum,
                n_tup_hot_upd
            FROM pg_stat_user_tables
            WHERE n_live_tup           >= %(min_rows)s
              AND n_dead_tup           >  0
              AND (n_tup_upd + n_tup_del) >= %(min_writes)s
              AND pg_total_relation_size(relid) / (1024 * 1024) >= %(min_size_mb)s
              AND ROUND(100.0 * n_dead_tup
                        / NULLIF(n_live_tup + n_dead_tup, 0), 1) >= %(min_dead_pct)s
            ORDER BY
                (n_dead_tup::float / NULLIF(n_live_tup, 1))
                * pg_total_relation_size(relid) DESC
            LIMIT 20;
        """, conn, params={
            "min_rows":     MIN_TABLE_ROWS,
            "min_writes":   MIN_WRITE_ACTIVITY,
            "min_size_mb":  MIN_TABLE_SIZE_MB,
            "min_dead_pct": MIN_DEAD_PCT,
        })

        df.attrs["bloat_table_count"] = len(df)
        df.attrs["max_dead_pct"]      = float(df["dead_pct"].max()) if len(df) > 0 else 0.0
        df.attrs["total_bloat_mb"]    = float(df["table_size_mb"].sum()) if len(df) > 0 else 0.0

        return df

    except Exception as e:
        print(f"  ⚠️  D12 table bloat query skipped ({type(e).__name__}: {e})")
        return pd.DataFrame()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def detect_table_bloat_pattern(bloat_df: pd.DataFrame) -> bool:
    """
    Returns True if any table crosses all bloat thresholds simultaneously.
    The SQL WHERE clause pre-filters by all four conditions so any non-empty
    result means at least one table is genuinely bloated.
    """
    return bloat_df is not None and len(bloat_df) > 0


def build_table_bloat_description(bloat_df: pd.DataFrame) -> str:
    """Build human-readable description for register_issue() and AI prompt."""
    if bloat_df is None or len(bloat_df) == 0:
        return "Table bloat: no significant findings."

    count     = len(bloat_df)
    max_dead  = float(bloat_df["dead_pct"].max())
    total_mb  = float(bloat_df["table_size_mb"].sum())
    worst     = bloat_df.iloc[0]

    return (
        f"{count} table(s) with significant MVCC bloat. "
        f"Worst: '{worst.get('table_name', '?')}' "
        f"dead_pct={max_dead:.1f}% "
        f"size={worst.get('table_size_mb', 0):.0f}MB "
        f"writes={int(worst.get('write_activity', 0)):,}. "
        f"Total affected table size: {total_mb:.0f}MB. "
        f"Run VACUUM ANALYZE on affected tables."
    )


# ── D13: Vacuum Lag Detection ─────────────────────────────────────────────────

def get_pg_vacuum_lag_evidence(ctx) -> pd.DataFrame:
    """
    Query pg_stat_user_tables + pg_class for two vacuum lag signals:

    Sub-signal A — Autovacuum falling behind:
      n_mod_since_analyze > MIN_MOD_PCT% of n_live_tup AND
      hours since last analyze > MIN_ANALYZE_HOURS.
      This fires BEFORE dead tuple ratios become critical.

    Sub-signal B — XID wraparound risk:
      age(relfrozenxid) > XID_WARN_THRESHOLD from pg_class.
      This is the most severe signal: approaching 2.1B XID limit forces
      VACUUM FREEZE which blocks all writes on that table.

    Returns DataFrame with columns:
      schema_name, table_name, signal_type (LAG or WRAPAROUND),
      n_mod_since_analyze, mod_pct, hours_since_analyze,
      xid_age, xids_until_wraparound, table_size_mb, severity

    Combines both sub-signals into one DataFrame (different rows, same schema).
    Callers use the 'signal_type' column to distinguish them.
    """
    try:
        from AI_SQL_Analyzer.data_sources.connections import (
            connect_monitored_postgres_from_ctx,
        )
        conn = connect_monitored_postgres_from_ctx(ctx)
    except Exception as e:
        print(f"  ⚠️  D13 vacuum lag: connection failed ({e})")
        return pd.DataFrame()

    rows = []

    # ── Sub-signal A: autovacuum falling behind ───────────────────────────────
    try:
        lag_df = pd.read_sql("""
            SELECT
                schemaname                                             AS schema_name,
                relname                                                AS table_name,
                n_mod_since_analyze,
                n_live_tup,
                ROUND(
                    100.0 * n_mod_since_analyze / NULLIF(n_live_tup, 0),
                    1
                )                                                      AS mod_pct,
                ROUND(
                    EXTRACT(EPOCH FROM (
                        NOW() - COALESCE(last_autoanalyze, last_analyze,
                                         '1970-01-01'::timestamptz)
                    )) / 3600,
                    1
                )                                                      AS hours_since_analyze,
                last_autoanalyze,
                last_autovacuum,
                ROUND(
                    pg_total_relation_size(relid) / (1024.0 * 1024),
                    1
                )                                                      AS table_size_mb
            FROM pg_stat_user_tables
            WHERE n_live_tup > %(min_rows)s
              AND n_mod_since_analyze > 0
              AND ROUND(100.0 * n_mod_since_analyze
                        / NULLIF(n_live_tup, 0), 1) >= %(min_mod_pct)s
              AND EXTRACT(EPOCH FROM (
                      NOW() - COALESCE(last_autoanalyze, last_analyze,
                                       '1970-01-01'::timestamptz)
                  )) / 3600 >= %(min_hours)s
            ORDER BY n_mod_since_analyze DESC
            LIMIT 15;
        """, conn, params={
            "min_rows":    MIN_TABLE_ROWS,
            "min_mod_pct": MIN_MOD_PCT,
            "min_hours":   MIN_ANALYZE_HOURS,
        })

        for _, row in lag_df.iterrows():
            rows.append({
                "schema_name":          row.get("schema_name"),
                "table_name":           row.get("table_name"),
                "signal_type":          "LAG",
                "n_mod_since_analyze":  row.get("n_mod_since_analyze", 0),
                "mod_pct":              row.get("mod_pct", 0.0),
                "hours_since_analyze":  row.get("hours_since_analyze", 0.0),
                "table_size_mb":        row.get("table_size_mb", 0.0),
                "xid_age":              None,
                "xids_until_wraparound": None,
                "severity":             "WARNING",
            })
    except Exception as e:
        print(f"  ⚠️  D13 vacuum lag sub-signal A skipped ({type(e).__name__})")

    # ── Sub-signal B: XID wraparound risk ────────────────────────────────────
    try:
        xid_df = pd.read_sql("""
            SELECT
                n.nspname                                              AS schema_name,
                c.relname                                              AS table_name,
                age(c.relfrozenxid)                                    AS xid_age,
                2100000000 - age(c.relfrozenxid)                       AS xids_until_wraparound,
                ROUND(
                    pg_total_relation_size(c.oid) / (1024.0 * 1024),
                    1
                )                                                      AS table_size_mb,
                CASE
                    WHEN age(c.relfrozenxid) >= %(crit)s THEN 'CRITICAL'
                    ELSE 'WARNING'
                END                                                    AS severity
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'r'
              AND age(c.relfrozenxid) >= %(warn)s
            ORDER BY age(c.relfrozenxid) DESC
            LIMIT 10;
        """, conn, params={
            "warn": XID_WARN_THRESHOLD,
            "crit": XID_CRIT_THRESHOLD,
        })

        for _, row in xid_df.iterrows():
            rows.append({
                "schema_name":           row.get("schema_name"),
                "table_name":            row.get("table_name"),
                "signal_type":           "WRAPAROUND",
                "n_mod_since_analyze":   None,
                "mod_pct":               None,
                "hours_since_analyze":   None,
                "table_size_mb":         row.get("table_size_mb", 0.0),
                "xid_age":               int(row.get("xid_age", 0)),
                "xids_until_wraparound": int(row.get("xids_until_wraparound", 0)),
                "severity":              str(row.get("severity", "WARNING")),
            })
    except Exception as e:
        print(f"  ⚠️  D13 XID wraparound sub-signal B skipped ({type(e).__name__})")

    try:
        conn.close()
    except Exception:
        pass

    if not rows:
        df = pd.DataFrame()
        df.attrs["lag_table_count"]       = 0
        df.attrs["wraparound_count"]      = 0
        df.attrs["critical_wraparound"]   = 0
        return df

    df = pd.DataFrame(rows)
    df.attrs["lag_table_count"]     = int((df["signal_type"] == "LAG").sum())
    df.attrs["wraparound_count"]    = int((df["signal_type"] == "WRAPAROUND").sum())
    df.attrs["critical_wraparound"] = int(
        ((df["signal_type"] == "WRAPAROUND") & (df["severity"] == "CRITICAL")).sum()
    )
    return df


def detect_vacuum_lag_pattern(vac_df: pd.DataFrame) -> bool:
    """
    Returns True if either sub-signal fires.
    Any WRAPAROUND row is always an alert (XID risk is never noise).
    Any LAG row crossed all SQL thresholds so is genuinely behind.
    """
    return vac_df is not None and len(vac_df) > 0


def build_vacuum_lag_description(vac_df: pd.DataFrame) -> str:
    """Build human-readable description for register_issue() and AI prompt."""
    if vac_df is None or len(vac_df) == 0:
        return "Vacuum lag: no significant findings."

    parts = []

    lag_rows = vac_df[vac_df["signal_type"] == "LAG"] if "signal_type" in vac_df.columns else pd.DataFrame()
    xid_rows = vac_df[vac_df["signal_type"] == "WRAPAROUND"] if "signal_type" in vac_df.columns else pd.DataFrame()

    if len(lag_rows) > 0:
        worst = lag_rows.iloc[0]
        parts.append(
            f"{len(lag_rows)} table(s) where autovacuum is falling behind. "
            f"Worst: '{worst.get('table_name', '?')}' "
            f"mod_pct={worst.get('mod_pct', 0):.1f}% "
            f"hours_since_analyze={worst.get('hours_since_analyze', 0):.0f}h. "
            f"Statistics are stale — planner estimates are unreliable."
        )

    if len(xid_rows) > 0:
        crit = xid_rows[xid_rows["severity"] == "CRITICAL"] if "severity" in xid_rows.columns else pd.DataFrame()
        worst_xid = xid_rows.iloc[0]
        xid_age   = int(worst_xid.get("xid_age", 0))
        remaining = int(worst_xid.get("xids_until_wraparound", 0))
        severity_label = "🚨 CRITICAL" if len(crit) > 0 else "⚠️  WARNING"
        parts.append(
            f"{severity_label}: {len(xid_rows)} table(s) at XID wraparound risk. "
            f"Worst: '{worst_xid.get('table_name', '?')}' "
            f"xid_age={xid_age:,} "
            f"({remaining:,} XIDs until forced VACUUM FREEZE). "
            f"Immediate VACUUM FREEZE required on affected tables."
        )

    return " | ".join(parts) if parts else "Vacuum lag: no significant findings."
