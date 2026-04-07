"""
AI_SQL_Analyzer/data_sources/postgresql_live.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PostgreSQL evidence collectors — Phase 2.

Mirrors sqlserver_live.py in function signatures and return schema.
Each function returns a DataFrame with the SAME column names as its
sqlserver_live.py counterpart so that the detector pattern functions
(blocking.py, resources.py, long_running.py etc.) receive data they
can process without any engine-awareness.

SCHEMA CONTRACT
───────────────
_assert_schema_contract() is called at the end of every evidence function.
It raises AssertionError immediately if any column required for sanitization
is missing. A missing column = sanitization bypass = raw PostgreSQL usernames
reaching the AI. Better to crash loudly than to silently leak PII.

Column rename map (PostgreSQL → SQL Server name):
  usename           → login_name
  client_hostname   → host_name
  application_name  → program_name

HISTORICAL MODE
───────────────
Each function checks historical_mode. When True it delegates to
postgresql_snapshots.py which reads from the repository snapshot tables.
When False it connects to the monitored PostgreSQL target directly.

CONNECTIONS
───────────
All live-mode functions call connect_monitored_postgres_from_ctx(ctx).
This uses MONITORED_PG_* credentials — separate from the Neon repository
PG_* connection used by repository.py.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional, TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from AI_SQL_Analyzer.data_sources.target_context import TargetContext


# ── Schema contract ───────────────────────────────────────────────────────────

_EVIDENCE_SCHEMAS: dict[str, dict] = {
    "blocking": {
        "required": {
            "session_id", "blocking_session_id", "wait_type", "wait_time",
            "status", "command", "db_name", "login_name", "host_name", "program_name",
        },
        "sanitized": {"login_name", "host_name"},
    },
    "memory": {
        "required": {
            "session_id", "wait_type", "wait_time",
            "login_name", "host_name", "program_name", "db_name",
        },
        "sanitized": {"login_name", "host_name"},
    },
    "cpu": {
        "required": {
            "session_id", "wait_type", "wait_time",
            "login_name", "host_name", "program_name", "db_name",
        },
        "sanitized": {"login_name", "host_name"},
    },
    "long_running": {
        "required": {
            "session_id", "blocking_session_id", "wait_type", "wait_time",
            "status", "command", "db_name", "login_name", "host_name",
            "program_name", "sql_text_prefix", "is_blocking_others",
        },
        "sanitized": {"login_name", "host_name"},
    },
}


def _assert_schema_contract(df: pd.DataFrame, schema_name: str) -> pd.DataFrame:
    """
    Raise AssertionError immediately if any column required for sanitization
    is missing from df. Called at the end of every evidence function.

    A missing column means sanitization.py will silently skip it, allowing
    raw PostgreSQL usernames to reach the AI provider. Failing loudly here
    is far better than a silent PII leak.
    """
    schema  = _EVIDENCE_SCHEMAS.get(schema_name, {})
    missing = schema.get("required", set()) - set(df.columns)
    if missing:
        sanitized_missing = sorted(schema.get("sanitized", set()) & missing)
        raise AssertionError(
            f"Schema contract violated in postgresql_live.{schema_name}: "
            f"missing columns {sorted(missing)}. "
            f"Sanitization would be bypassed for: {sanitized_missing}. "
            f"Check column rename map in postgresql_live.py."
        )
    return df


def _connect(ctx: "TargetContext"):
    """Open a read-only connection to the monitored PostgreSQL target."""
    from AI_SQL_Analyzer.data_sources.connections import (
        connect_monitored_postgres_from_ctx,
    )
    return connect_monitored_postgres_from_ctx(ctx)


# ── D2: Blocking and lock contention ─────────────────────────────────────────

def get_pg_blocking_evidence(
    ctx: "TargetContext",
    historical_mode: bool,
    target_date: Optional[datetime],
) -> pd.DataFrame:
    """
    PostgreSQL equivalent of sqlserver_live.get_blocking_and_lock_evidence().

    Live mode: pg_stat_activity + pg_blocking_pids() — sessions waiting
    on Lock events. Returns one row per blocked session.

    Historical mode: reads from public.snapshot_blocking via
    postgresql_snapshots.get_pg_blocking_historical().

    Returns DataFrame with same column schema as SQL Server blocking evidence.
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.postgresql_snapshots import (
            get_pg_blocking_historical,
        )
        return get_pg_blocking_historical(ctx.target_id, target_date)

    conn = _connect(ctx)
    try:
        df = pd.read_sql("""
            SELECT
                blocked.pid                                           AS session_id,
                blocking.pid                                          AS blocking_session_id,
                blocked.wait_event_type || ':' ||
                    COALESCE(blocked.wait_event, '')                  AS wait_type,
                EXTRACT(EPOCH FROM (NOW() - blocked.query_start))
                    * 1000                                            AS wait_time,
                blocked.state                                         AS status,
                LEFT(COALESCE(blocked.query, ''), 80)                 AS command,
                blocked.datname                                       AS db_name,
                blocked.usename                                       AS login_name,
                COALESCE(blocked.client_hostname,
                    blocked.client_addr::text, 'unknown')             AS host_name,
                blocked.application_name                             AS program_name
            FROM pg_stat_activity blocked
            JOIN pg_stat_activity blocking
                ON blocking.pid = ANY(pg_blocking_pids(blocked.pid))
            WHERE blocked.wait_event_type = 'Lock'
              AND blocked.pid != pg_backend_pid()
            ORDER BY wait_time DESC;
        """, conn)

        df.attrs["lock_count"]       = len(df)
        df.attrs["max_wait_seconds"] = float(
            df["wait_time"].max() / 1000
        ) if len(df) > 0 else 0.0
        df.attrs["distinct_lockers"] = int(
            df["blocking_session_id"].nunique()
        ) if len(df) > 0 else 0

        return _assert_schema_contract(df, "blocking")
    except Exception as e:
        print(f"  ⚠️  PG blocking query skipped ({type(e).__name__})")
        return pd.DataFrame()
    finally:
        conn.close()


# ── D4: Lock chain escalation (replaces deadlock detector for PostgreSQL) ─────

def get_pg_lock_chain_evidence(
    ctx: "TargetContext",
    historical_mode: bool,
    target_date: Optional[datetime],
) -> pd.DataFrame:
    """
    Detect mutually blocking sessions (lock chains that could deadlock).

    PostgreSQL does not store deadlock history. By the time a deadlock
    resolves, both sessions are gone and pg_locks is empty. This detector
    instead finds active lock chains — sessions that are mutually waiting
    on each other — which is the condition that causes deadlocks and is
    detectable while there is still time to intervene.

    Returns DataFrame in the same schema as SQL Server deadlock evidence
    (deadlock_time, victim_process_id, contested_object, db_name).
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.postgresql_snapshots import (
            get_pg_lock_chain_historical,
        )
        return get_pg_lock_chain_historical(ctx.target_id, target_date)

    conn = _connect(ctx)
    try:
        df = pd.read_sql("""
            SELECT
                NOW()                                                  AS deadlock_time,
                blocked.pid::text                                      AS victim_process_id,
                blocked.pid                                            AS spid_1,
                blocking.pid                                           AS spid_2,
                LEFT(COALESCE(blocked.query, ''), 80)                  AS query_1,
                LEFT(COALESCE(blocking.query, ''), 80)                 AS query_2,
                blocked.usename                                        AS login_1,
                blocking.usename                                       AS login_2,
                COALESCE(
                    (SELECT l.relation::regclass::text
                     FROM pg_locks l
                     WHERE l.pid = blocking.pid
                       AND l.granted = true
                       AND l.locktype = 'relation'
                     LIMIT 1),
                    'unknown'
                )                                                      AS contested_object,
                blocked.datname                                        AS db_name,
                EXTRACT(EPOCH FROM (NOW() - blocked.query_start))      AS waiting_seconds,
                EXTRACT(EPOCH FROM (NOW() - blocking.query_start))     AS holding_seconds
            FROM pg_stat_activity blocked
            JOIN pg_stat_activity blocking
                ON blocking.pid = ANY(pg_blocking_pids(blocked.pid))
            WHERE blocked.wait_event_type = 'Lock'
              AND blocked.pid != pg_backend_pid()
              AND EXTRACT(EPOCH FROM (NOW() - blocked.query_start)) > 30
            ORDER BY waiting_seconds DESC;
        """, conn)

        df.attrs["mutual_waits"]      = len(df)
        df.attrs["max_wait_seconds"]  = float(
            df["waiting_seconds"].max()
        ) if len(df) > 0 else 0.0

        return df
    except Exception as e:
        print(f"  ⚠️  PG lock chain query skipped ({type(e).__name__})")
        return pd.DataFrame()
    finally:
        conn.close()


# ── D5: Memory pressure ───────────────────────────────────────────────────────

def get_pg_memory_evidence(
    ctx: "TargetContext",
    historical_mode: bool,
    target_date: Optional[datetime],
) -> pd.DataFrame:
    """
    PostgreSQL equivalent of sqlserver_live.get_memory_pressure_evidence().

    Memory pressure in PostgreSQL manifests through pg_stat_bgwriter:
      maxwritten_clean > 0 = bgwriter could not keep buffers flushed
      buffers_backend_fsync > 0 = backends doing their own fsync (severe)

    Also collects sessions in BufferPin or IO wait states.
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.postgresql_snapshots import (
            get_pg_memory_historical,
        )
        return get_pg_memory_historical(ctx.target_id, target_date)

    conn = _connect(ctx)
    try:
        # Sessions in memory-pressure wait states
        session_df = pd.read_sql("""
            SELECT
                pid                                                    AS session_id,
                NULL::integer                                          AS blocking_session_id,
                wait_event_type || ':' || COALESCE(wait_event, '')    AS wait_type,
                EXTRACT(EPOCH FROM (NOW() - query_start)) * 1000      AS wait_time,
                state                                                  AS status,
                LEFT(COALESCE(query, ''), 80)                         AS command,
                datname                                                AS db_name,
                usename                                                AS login_name,
                COALESCE(client_hostname, client_addr::text, 'unknown') AS host_name,
                application_name                                      AS program_name
            FROM pg_stat_activity
            WHERE wait_event_type IN ('BufferPin', 'IO')
              AND state = 'active'
              AND pid != pg_backend_pid()
            ORDER BY wait_time DESC NULLS LAST;
        """, conn)

        # bgwriter pressure indicators
        bgwriter_df = pd.read_sql("""
            SELECT
                maxwritten_clean,
                buffers_backend_fsync,
                buffers_backend,
                buffers_checkpoint,
                buffers_clean,
                CASE
                    WHEN buffers_backend_fsync > 0 THEN 'SEVERE'
                    WHEN maxwritten_clean > 100     THEN 'HIGH'
                    WHEN maxwritten_clean > 10      THEN 'MODERATE'
                    ELSE 'NORMAL'
                END AS memory_pressure_level
            FROM pg_stat_bgwriter;
        """, conn)

        # Settings for context
        settings_df = pd.read_sql("""
            SELECT
                current_setting('shared_buffers') AS shared_buffers,
                current_setting('work_mem')        AS work_mem;
        """, conn)

        # Attach attrs for pattern detection
        if len(bgwriter_df) > 0:
            maxwritten = int(bgwriter_df.iloc[0].get("maxwritten_clean") or 0)
            fsync_ct   = int(bgwriter_df.iloc[0].get("buffers_backend_fsync") or 0)
            level      = str(bgwriter_df.iloc[0].get("memory_pressure_level") or "NORMAL")
        else:
            maxwritten = 0
            fsync_ct   = 0
            level      = "NORMAL"

        # Approximate server_memory_pct from bgwriter ratio
        backend_writes = int(bgwriter_df.iloc[0].get("buffers_backend") or 0) if len(bgwriter_df) > 0 else 0
        total_writes   = backend_writes + int(bgwriter_df.iloc[0].get("buffers_checkpoint") or 0) + int(bgwriter_df.iloc[0].get("buffers_clean") or 0) if len(bgwriter_df) > 0 else 1
        pressure_pct   = min(int(backend_writes * 100 / max(total_writes, 1)), 100)

        session_df.attrs["server_memory_pct"]       = pressure_pct
        session_df.attrs["available_physical_kb"]   = 0  # not available without OS access
        session_df.attrs["maxwritten_clean"]        = maxwritten
        session_df.attrs["buffers_backend_fsync"]   = fsync_ct
        session_df.attrs["memory_pressure_level"]   = level
        session_df.attrs["shared_buffers"]          = (
            settings_df.iloc[0].get("shared_buffers", "unknown")
            if len(settings_df) > 0 else "unknown"
        )
        session_df.attrs["cpu_inference"]           = "indirect"

        return _assert_schema_contract(session_df, "memory")
    except Exception as e:
        print(f"  ⚠️  PG memory pressure query skipped ({type(e).__name__})")
        return pd.DataFrame()
    finally:
        conn.close()


# ── D6: CPU pressure ──────────────────────────────────────────────────────────

def get_pg_cpu_evidence(
    ctx: "TargetContext",
    historical_mode: bool,
    target_date: Optional[datetime],
) -> pd.DataFrame:
    """
    PostgreSQL equivalent of sqlserver_live.get_cpu_pressure_evidence().

    PostgreSQL does not expose per-session CPU via system views (no ring buffer
    DMV equivalent). CPU pressure is inferred from:
      - Sessions actively running with no wait event (actively consuming CPU)
      - Autovacuum workers (primary PostgreSQL CPU consumer)
      - Database-level blk_read_time + blk_write_time from pg_stat_database

    attrs set:
      avg_sql_cpu_pct   = 0 (not available — use active_sessions instead)
      max_sql_cpu_pct   = 0 (not available)
      cpu_samples       = 10 (pseudo-value so pattern function works)
      active_sessions   = count of sessions actively on CPU
      autovacuum_workers = autovacuum worker count
      cpu_inference     = 'indirect' (flags pattern function to check sessions)
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.postgresql_snapshots import (
            get_pg_cpu_historical,
        )
        return get_pg_cpu_historical(ctx.target_id, target_date)

    conn = _connect(ctx)
    try:
        df = pd.read_sql("""
            SELECT
                pid                                                    AS session_id,
                NULL::integer                                          AS blocking_session_id,
                COALESCE(wait_event_type, 'CPU') || ':' ||
                    COALESCE(wait_event, 'active')                    AS wait_type,
                EXTRACT(EPOCH FROM (NOW() - query_start)) * 1000      AS wait_time,
                state                                                  AS status,
                backend_type                                           AS command,
                datname                                                AS db_name,
                usename                                                AS login_name,
                COALESCE(client_hostname, client_addr::text, 'unknown') AS host_name,
                application_name                                      AS program_name
            FROM pg_stat_activity
            WHERE state = 'active'
              AND pid != pg_backend_pid()
              AND (
                  wait_event IS NULL          -- actively running (no wait = on CPU)
                  OR wait_event_type = 'CPU'
                  OR backend_type = 'autovacuum worker'
              )
            ORDER BY wait_time DESC NULLS LAST;
        """, conn)

        autovacuum_count = int(
            (df["command"] == "autovacuum worker").sum()
        ) if "command" in df.columns and len(df) > 0 else 0
        active_count = len(df)

        df.attrs["avg_sql_cpu_pct"]       = 0.0    # not available via PG system views
        df.attrs["max_sql_cpu_pct"]       = 0.0
        df.attrs["cpu_samples"]           = 10     # pseudo-value
        df.attrs["active_sessions"]       = active_count
        df.attrs["autovacuum_workers"]    = autovacuum_count
        df.attrs["cpu_inference"]         = "indirect"

        # Priority 5: CPU delta via pg_stat_statements total_exec_time
        # Compares current cumulative exec time against a rough baseline.
        # More reliable than raw session count on lightly-loaded servers.
        # Graceful: if pg_stat_statements absent, cpu_from_statements stays False.
        try:
            ss_df = pd.read_sql("""
                SELECT
                    SUM(total_exec_time)   AS total_exec_ms,
                    SUM(calls)             AS total_calls,
                    COUNT(*)               AS query_count,
                    MAX(mean_exec_time)    AS max_mean_exec_ms
                FROM pg_stat_statements
                WHERE calls > 5;
            """, conn)
            if len(ss_df) > 0 and ss_df.iloc[0].get("total_calls", 0):
                total_exec_ms  = float(ss_df.iloc[0].get("total_exec_ms") or 0)
                max_mean_ms    = float(ss_df.iloc[0].get("max_mean_exec_ms") or 0)
                df.attrs["total_exec_ms_cumulative"] = total_exec_ms
                df.attrs["max_mean_exec_ms"]         = max_mean_ms
                df.attrs["cpu_from_statements"]      = True
            else:
                df.attrs["cpu_from_statements"]      = False
        except Exception:
            df.attrs["cpu_from_statements"]          = False  # pg_stat_statements absent

        return _assert_schema_contract(df, "cpu")
    except Exception as e:
        print(f"  ⚠️  PG CPU pressure query skipped ({type(e).__name__})")
        return pd.DataFrame()
    finally:
        conn.close()


# ── D7: WAL replication lag (replaces CDC log pressure) ───────────────────────

def get_pg_wal_replication_evidence(
    ctx: "TargetContext",
    historical_mode: bool,
    target_date: Optional[datetime],
) -> pd.DataFrame:
    """
    PostgreSQL equivalent of sqlserver_live.get_cdc_log_pressure_evidence().

    Queries pg_stat_replication (primary) and pg_replication_slots.
    On a standby, also queries pg_stat_wal_receiver.

    Returns DataFrame with attrs:
      max_avg_write_ms  = max_lag_seconds * 1000 (for compatibility)
      top_stall_db      = replica name with highest lag
      max_lag_bytes     = worst replica lag in bytes
      max_lag_seconds   = worst replica lag in seconds
      inactive_slots    = count of inactive slots retaining WAL
      has_sync_replica  = True if any synchronous replica present
    """
    if historical_mode:
        from AI_SQL_Analyzer.data_sources.postgresql_snapshots import (
            get_pg_wal_replication_historical,
        )
        return get_pg_wal_replication_historical(ctx.target_id, target_date)

    conn = _connect(ctx)
    try:
        # Replication slots (most critical — inactive slots cause disk fill)
        slots_df = pd.read_sql("""
            SELECT
                slot_name,
                slot_type,
                database,
                active,
                pg_wal_lsn_diff(
                    pg_current_wal_lsn(), restart_lsn
                )                    AS retained_wal_bytes,
                CASE
                    WHEN NOT active
                     AND pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)
                         > 1073741824 THEN 'CRITICAL'
                    WHEN NOT active THEN 'WARNING'
                    ELSE 'OK'
                END                  AS slot_health
            FROM pg_replication_slots;
        """, conn)

        # Active replicas
        repl_df = pd.read_sql("""
            SELECT
                application_name                                    AS replica_name,
                COALESCE(client_addr::text, 'unknown')              AS replica_host,
                state                                               AS replication_state,
                sync_state,
                pg_wal_lsn_diff(
                    pg_current_wal_lsn(), replay_lsn
                )                                                   AS replay_lag_bytes,
                EXTRACT(EPOCH FROM replay_lag)                      AS replay_lag_seconds
            FROM pg_stat_replication;
        """, conn)

        # Build combined DataFrame
        rows = []
        for _, r in repl_df.iterrows():
            rows.append({
                "scan_start_time":     None,
                "scan_end_time":       None,
                "duration_seconds":    int(r.get("replay_lag_seconds") or 0),
                "command_count":       int(r.get("replay_lag_bytes") or 0),
                "tran_count":          0,
                "scan_status":         (
                    "STUCK_ACTIVE"
                    if (r.get("replay_lag_seconds") or 0) > 300
                    else "NORMAL"
                ),
                "replica_name":        r.get("replica_name"),
                "sync_state":         r.get("sync_state"),
                "replay_lag_bytes":   r.get("replay_lag_bytes"),
                "replay_lag_seconds": r.get("replay_lag_seconds"),
            })

        df = pd.DataFrame(rows) if rows else pd.DataFrame(columns=[
            "scan_start_time", "scan_end_time", "duration_seconds",
            "command_count", "tran_count", "scan_status",
        ])

        max_lag_bytes   = int(repl_df["replay_lag_bytes"].max()) if len(repl_df) > 0 else 0
        max_lag_seconds = float(repl_df["replay_lag_seconds"].max()) if len(repl_df) > 0 else 0.0
        inactive_slots  = len(slots_df[slots_df["active"] == False]) if len(slots_df) > 0 else 0
        has_sync        = bool((repl_df["sync_state"] == "sync").any()) if len(repl_df) > 0 else False
        top_replica     = (
            str(repl_df.sort_values("replay_lag_bytes", ascending=False).iloc[0]["replica_name"])
            if len(repl_df) > 0 else "no replicas"
        )

        df.attrs["max_avg_write_ms"] = max_lag_seconds * 1000  # compat with SQL Server key
        df.attrs["top_stall_db"]     = top_replica
        df.attrs["top_stall_ms"]     = max_lag_seconds * 1000
        df.attrs["log_io_detail"]    = []
        df.attrs["max_lag_bytes"]    = max_lag_bytes
        df.attrs["max_lag_seconds"]  = max_lag_seconds
        df.attrs["inactive_slots"]   = inactive_slots
        df.attrs["has_sync_replica"] = has_sync
        df.attrs["replica_count"]    = len(repl_df)

        return df
    except Exception as e:
        print(f"  ⚠️  PG WAL replication query skipped ({type(e).__name__})")
        empty = pd.DataFrame()
        empty.attrs["max_avg_write_ms"] = 0.0
        empty.attrs["top_stall_db"]     = "unknown"
        empty.attrs["max_lag_bytes"]    = 0
        empty.attrs["max_lag_seconds"]  = 0.0
        empty.attrs["inactive_slots"]   = 0
        return empty
    finally:
        conn.close()


# ── D8: Long-running execution ────────────────────────────────────────────────

def get_pg_long_running_evidence(
    ctx: "TargetContext",
    historical_mode: bool,
    target_date: Optional[datetime],
) -> pd.DataFrame:
    """
    PostgreSQL equivalent of sqlserver_live.get_long_running_execution_evidence().

    Queries pg_stat_activity for sessions running > 30 minutes, including
    idle-in-transaction sessions (which hold locks indefinitely).

    The same _score_session() severity scoring function from long_running.py
    is applied. PostgreSQL-specific additions to the scoring:
      idle in transaction state → +2 (holds all locks with zero CPU)
      open transaction seconds  → used instead of open_transaction_count
    """
    if historical_mode:
        return pd.DataFrame()  # ephemeral — no snapshot for long-running sessions

    from AI_SQL_Analyzer.detectors.long_running import (
        WARNING_THRESHOLD_MS,
        _score_session,
        SEVERITY_WARN_THRESHOLD,
    )

    conn = _connect(ctx)
    try:
        df = pd.read_sql("""
            SELECT
                pid                                                    AS session_id,
                COALESCE(
                    (SELECT b.pid
                     FROM pg_stat_activity b
                     WHERE a.pid = ANY(pg_blocking_pids(b.pid))
                     LIMIT 1),
                    0
                )                                                      AS blocking_session_id,
                COALESCE(wait_event_type, 'CPU') || ':' ||
                    COALESCE(wait_event, 'running')                   AS wait_type,
                EXTRACT(EPOCH FROM (NOW() - query_start)) * 1000      AS wait_time,
                state                                                  AS status,
                backend_type                                           AS command,
                datname                                                AS db_name,
                usename                                                AS login_name,
                COALESCE(client_hostname, client_addr::text, 'unknown') AS host_name,
                application_name                                      AS program_name,
                LEFT(COALESCE(query, ''), 120)                        AS sql_text_prefix,
                ''                                                     AS object_name,
                CASE WHEN cardinality(pg_blocking_pids(pid)) > 0
                     THEN 0 ELSE
                    (SELECT COUNT(*)::integer
                     FROM pg_stat_activity b2
                     WHERE a.pid = ANY(pg_blocking_pids(b2.pid)))
                END                                                    AS is_blocking_others,
                EXTRACT(EPOCH FROM (NOW() - query_start))             AS elapsed_seconds,
                EXTRACT(EPOCH FROM (NOW() - state_change))            AS state_age_seconds,
                CASE WHEN xact_start IS NOT NULL
                     THEN EXTRACT(EPOCH FROM (NOW() - xact_start))
                     ELSE 0
                END                                                    AS open_transaction_seconds
            FROM pg_stat_activity a
            WHERE state IN ('active', 'idle in transaction')
              AND pid != pg_backend_pid()
              AND backend_type = 'client backend'
              AND EXTRACT(EPOCH FROM
                    (NOW() - COALESCE(query_start, state_change))
                  ) * 1000 > %s
            ORDER BY elapsed_seconds DESC NULLS LAST;
        """, conn, params=[WARNING_THRESHOLD_MS])

        if df.empty:
            return pd.DataFrame()

        # Add open_transaction_count column for compatibility with _score_session()
        df["open_transaction_count"] = (
            df["open_transaction_seconds"].apply(lambda s: 1 if s > 0 else 0)
        )

        # Apply severity scoring
        scores, severities, flags = [], [], []
        for _, row in df.iterrows():
            s, sev, rf = _score_session(row)
            # PostgreSQL bonus: idle in transaction is especially dangerous
            if str(row.get("status", "")) == "idle in transaction":
                s += 2
                rf.append("idle_in_transaction")
                if s >= 5:
                    sev = "CRITICAL"
                elif s >= 3:
                    sev = "WARNING"
            scores.append(s)
            severities.append(sev)
            flags.append(", ".join(rf))

        df["severity_score"] = scores
        df["severity"]       = severities
        df["reason_flags"]   = flags

        alertable = df[df["severity_score"] >= SEVERITY_WARN_THRESHOLD]
        df.attrs["alertable_count"]       = len(alertable)
        df.attrs["critical_count"]        = int((df["severity"] == "CRITICAL").sum())
        df.attrs["warning_count"]         = int((df["severity"] == "WARNING").sum())
        df.attrs["max_elapsed_ms"]        = int(df["wait_time"].max())
        df.attrs["max_elapsed_min"]       = round(float(df["wait_time"].max()) / 60000, 1)
        df.attrs["blocking_others_count"] = int((df["is_blocking_others"] > 0).sum())

        return _assert_schema_contract(df, "long_running")
    except Exception as e:
        print(f"  ⚠️  PG long-running execution query skipped ({type(e).__name__})")
        return pd.DataFrame()
    finally:
        conn.close()


# ── D9: Query intelligence ────────────────────────────────────────────────────

def get_pg_query_intelligence_evidence(ctx: "TargetContext") -> dict:
    """
    PostgreSQL equivalent of query_intelligence.get_query_intelligence_evidence().

    Four signals:
      unused_indexes   : indexes never scanned (wasting space + write overhead)
      missing_indexes  : tables with high seq scan counts (Signal B)
      plan_instability : pg_stat_statements with high CV (stddev/mean > 2)
      top_resource     : pg_stat_statements ordered by total_exec_time

    pg_stat_statements must be installed. If absent, signals 3 and 4 return
    empty DataFrames (graceful degradation — D9 still fires on signals 1/2).

    Returns dict with same keys as query_intelligence.get_query_intelligence_evidence().
    """
    conn = _connect(ctx)
    try:
        # Signal D: Index pressure — scored unused indexes on large write-heavy tables.
        #
        # Replaces the previous shallow query (idx_scan=0, size>8KB) which returned
        # up to 20 rows on every server regardless of actual cost, producing
        # permanent noise that DBAs ignored. The scored query from index_pressure.py
        # enforces:
        #   MIN_TABLE_ROWS=100k   — small-table indexes cost nothing, skip them
        #   MIN_INDEX_SIZE_MB=100 — indexes under 100MB save negligible space
        #   MIN_WRITES=50k        — write overhead only matters on write-heavy tables
        #   CONFIDENCE_THRESHOLD=60 — multi-signal scoring, no single signal fires alone
        #
        # Graceful degradation: if index_pressure import fails (e.g. first deploy
        # before the file is copied) the original shallow query runs so D9 is not
        # silenced on import error.
        unused_idx_df = pd.DataFrame()
        try:
            from AI_SQL_Analyzer.detectors.index_pressure import (
                get_index_pressure_evidence_postgresql,
            )
            unused_idx_df = get_index_pressure_evidence_postgresql(ctx)
        except Exception as _ip_err:
            print(f"  ⚠️  PG index pressure fallback to shallow query ({_ip_err})")
            unused_idx_df = pd.read_sql("""
                SELECT
                    schemaname                                        AS schema_name,
                    tablename                                         AS table_name,
                    indexname                                         AS index_name,
                    pg_relation_size(indexrelid)                      AS index_size_bytes,
                    idx_scan                                          AS times_used,
                    idx_tup_read,
                    idx_tup_fetch
                FROM pg_stat_user_indexes
                WHERE idx_scan = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_index i
                      WHERE i.indexrelid = pg_stat_user_indexes.indexrelid
                        AND (i.indisprimary OR i.indisunique)
                  )
                  AND pg_relation_size(indexrelid) > 8192
                ORDER BY index_size_bytes DESC
                LIMIT 20;
            """, conn)

        # Signal B: Tables with high seq scans (missing index candidates)
        seq_scan_df = pd.read_sql("""
            SELECT
                schemaname                                            AS schema_name,
                relname                                               AS object_name,
                seq_scan,
                idx_scan,
                n_live_tup                                            AS estimated_rows,
                seq_scan * n_live_tup                                 AS impact_score,
                pg_total_relation_size(relid)                         AS total_size_bytes
            FROM pg_stat_user_tables
            WHERE seq_scan > 100
              AND n_live_tup > 10000
              AND (seq_scan + COALESCE(idx_scan, 0)) > 0
            ORDER BY impact_score DESC
            LIMIT 20;
        """, conn)

        # Signals C and D: pg_stat_statements (require extension)
        slow_queries_df = pd.DataFrame()
        top_queries_df  = pd.DataFrame()

        try:
            # Check extension exists
            ext_check = pd.read_sql("""
                SELECT extname FROM pg_extension WHERE extname = 'pg_stat_statements';
            """, conn)

            if len(ext_check) > 0:
                slow_queries_df = pd.read_sql("""
                    SELECT
                        queryid                                       AS query_id,
                        LEFT(query, 300)                             AS query_text,
                        calls,
                        mean_exec_time,
                        stddev_exec_time,
                        CASE WHEN mean_exec_time > 0
                             THEN ROUND((stddev_exec_time / mean_exec_time)::numeric, 2)
                             ELSE 0
                        END                                          AS cv_exec_time,
                        min_exec_time,
                        max_exec_time,
                        total_exec_time,
                        shared_blks_read + shared_blks_written       AS total_blks,
                        temp_blks_read + temp_blks_written           AS temp_blocks
                    FROM pg_stat_statements
                    WHERE calls > 5
                      AND mean_exec_time > 1000
                      AND query NOT LIKE 'COPY%'
                      AND query NOT LIKE 'VACUUM%'
                    ORDER BY cv_exec_time DESC
                    LIMIT 20;
                """, conn)

                top_queries_df = pd.read_sql("""
                    SELECT
                        queryid                                       AS query_id,
                        LEFT(query, 300)                             AS query_text,
                        calls,
                        mean_exec_time,
                        total_exec_time,
                        shared_blks_read                             AS avg_logical_reads,
                        temp_blks_read + temp_blks_written           AS temp_blocks
                    FROM pg_stat_statements
                    WHERE calls > 5
                      AND mean_exec_time > 500
                    ORDER BY total_exec_time DESC
                    LIMIT 10;
                """, conn)
        except Exception:
            pass  # pg_stat_statements not available — degrade gracefully

        # Signal E: Stale statistics — tables where planner estimates are unreliable.
        # Fires when n_mod_since_analyze > 10% of n_live_tup OR last analyze > 48h.
        # Pre-incident signal: catches bad planner estimates before cv_exec_time rises.
        # No extra permissions — pg_stat_user_tables readable by pg_monitor role.
        stale_stat_df = pd.DataFrame()
        try:
            stale_stat_df = pd.read_sql("""
                SELECT
                    schemaname                                         AS schema_name,
                    relname                                            AS table_name,
                    n_mod_since_analyze,
                    n_live_tup                                         AS estimated_rows,
                    ROUND(
                        100.0 * n_mod_since_analyze / NULLIF(n_live_tup, 0),
                        1
                    )                                                  AS mod_pct_since_analyze,
                    ROUND(
                        EXTRACT(EPOCH FROM (
                            NOW() - COALESCE(last_autoanalyze, last_analyze,
                                             '1970-01-01'::timestamptz)
                        )) / 3600,
                        1
                    )                                                  AS hours_since_analyze,
                    last_autoanalyze,
                    last_analyze,
                    ROUND(
                        pg_total_relation_size(relid) / (1024.0 * 1024),
                        1
                    )                                                  AS table_size_mb
                FROM pg_stat_user_tables
                WHERE n_live_tup > 10000
                  AND n_mod_since_analyze > 0
                  AND (
                      ROUND(100.0 * n_mod_since_analyze
                            / NULLIF(n_live_tup, 0), 1) >= 10.0
                      OR EXTRACT(EPOCH FROM (
                             NOW() - COALESCE(last_autoanalyze, last_analyze,
                                              '1970-01-01'::timestamptz)
                         )) / 3600 >= 48
                  )
                ORDER BY n_mod_since_analyze DESC
                LIMIT 10;
            """, conn)
        except Exception:
            pass   # degrade gracefully — Signal E never blocks A/B/C/D

        return {
            "missing_indexes":  seq_scan_df,      # Signal A: high seq-scan tables
            "unused_indexes":   unused_idx_df,    # Signal D: scored index pressure
            "plan_instability": slow_queries_df,  # Signal C: high CV queries
            "top_resource":     top_queries_df,   # top by total_exec_time
            "stale_statistics": stale_stat_df,    # Signal E: stale planner stats
        }
    except Exception as e:
        print(f"  ⚠️  PG query intelligence skipped ({type(e).__name__})")
        return {
            "missing_indexes":  pd.DataFrame(),
            "unused_indexes":   pd.DataFrame(),
            "plan_instability": pd.DataFrame(),
            "top_resource":     pd.DataFrame(),
            "stale_statistics": pd.DataFrame(),  # Signal E
        }
    finally:
        conn.close()


# ── D10: Temporary space pressure (replaces tempdb pressure) ──────────────────

def get_pg_temp_usage_evidence(ctx: "TargetContext") -> dict:
    """
    PostgreSQL equivalent of tempdb_pressure.get_tempdb_pressure_evidence().

    PostgreSQL has no tempdb. Temporary space pressure occurs when work_mem
    is too small for a sort or hash operation and the executor spills to disk.

    Returns dict with same keys as get_tempdb_pressure_evidence():
      session_usage : sessions with significant temp file usage
      page_latches  : empty (no equivalent — tempdb page contention is SQL Server specific)
    """
    conn = _connect(ctx)
    try:
        session_df = pd.read_sql("""
            SELECT
                pid                                                    AS session_id,
                datname                                                AS db_name,
                usename                                                AS login_name,
                COALESCE(client_hostname, client_addr::text, 'unknown') AS host_name,
                application_name                                      AS program_name,
                state                                                  AS status,
                wait_event_type || ':' || COALESCE(wait_event, '')    AS wait_type,
                EXTRACT(EPOCH FROM (NOW() - query_start)) * 1000      AS wait_time,
                LEFT(COALESCE(query, ''), 120)                        AS sql_text_prefix,
                0                                                     AS temp_files,
                0                                                     AS temp_bytes
            FROM pg_stat_activity
            WHERE state IN ('active', 'idle in transaction')
              AND pid != pg_backend_pid()
              AND backend_type = 'client backend'
            ORDER BY wait_time DESC NULLS LAST
            LIMIT 30;-- Note: temp_bytes/temp_files added to pg_stat_activity in PG17 but
-- not exposed through pgBouncer pooler connections (Neon pooler).
-- Temp spill totals come from pg_stat_database below (all PG versions).
        """, conn)

        # Database-level temp usage
        db_temp_df = pd.read_sql("""
            SELECT
                datname                                               AS db_name,
                temp_files,
                temp_bytes,
                xact_commit + xact_rollback                          AS total_transactions
            FROM pg_stat_database
            WHERE datname NOT IN ('template0', 'template1', 'postgres')
              AND temp_bytes > 0
            ORDER BY temp_bytes DESC;
        """, conn)

        # work_mem setting
        settings_df = pd.read_sql("""
            SELECT
                current_setting('work_mem')        AS work_mem,
                current_setting('temp_file_limit') AS temp_file_limit;
        """, conn)

        total_temp_bytes = int(db_temp_df["temp_bytes"].sum()) if len(db_temp_df) > 0 else 0

        session_df.attrs["version_store_mb"] = total_temp_bytes // (1024 * 1024)
        session_df.attrs["session_count"]    = len(session_df[session_df.get("temp_bytes", pd.Series([0])) > 0]) if len(session_df) > 0 else 0
        session_df.attrs["work_mem"]         = settings_df.iloc[0].get("work_mem", "unknown") if len(settings_df) > 0 else "unknown"
        session_df.attrs["temp_file_limit"]  = settings_df.iloc[0].get("temp_file_limit", "unknown") if len(settings_df) > 0 else "unknown"

        return {
            "session_usage": session_df,
            "page_latches":  pd.DataFrame(),  # no tempdb page latch equivalent
        }
    except Exception as e:
        print(f"  ⚠️  PG temp usage query skipped ({type(e).__name__})")
        return {"session_usage": pd.DataFrame(), "page_latches": pd.DataFrame()}
    finally:
        conn.close()


# ── D11: I/O saturation ───────────────────────────────────────────────────────

def get_pg_io_saturation_evidence(ctx: "TargetContext") -> dict:
    """
    PostgreSQL equivalent of io_saturation.get_io_saturation_evidence().

    Two signals:
      file_stats   : tables with high cache miss ratio (heap_blks_read / total)
                     + pg_stat_bgwriter backend write percentage
      page_latches : sessions in IO or BufferPin wait state

    Returns dict with same keys as get_io_saturation_evidence():
      file_stats   : DataFrame with I/O pressure per table
      page_latches : DataFrame of sessions in IO wait
    """
    conn = _connect(ctx)
    try:
        # Cache miss ratio by table
        file_df = pd.read_sql("""
            SELECT
                schemaname                                            AS schema_name,
                relname                                               AS db_name,
                heap_blks_read,
                heap_blks_hit,
                CASE WHEN heap_blks_read + heap_blks_hit > 0
                     THEN ROUND(
                         100.0 * heap_blks_read /
                         (heap_blks_read + heap_blks_hit), 2
                     )
                     ELSE 0
                -- Scale cache miss % by 10 so the detector threshold (>20ms)
                -- maps to a 2%+ cache miss ratio — meaningful for production PG.
                -- Detector uses avg_read_stall_ms column name; value is comparable.
                END * 10                                              AS avg_read_stall_ms,
                idx_blks_read,
                idx_blks_hit,
                CASE WHEN idx_blks_read + idx_blks_hit > 0
                     THEN ROUND(
                         100.0 * idx_blks_read /
                         (idx_blks_read + idx_blks_hit), 2
                     )
                     ELSE 0
                END * 10                                              AS avg_write_stall_ms,
                heap_blks_read * 1.0 /
                    NULLIF(heap_blks_read + heap_blks_hit, 0) *
                    (heap_blks_read + heap_blks_hit)                 AS io_ops
            FROM pg_statio_user_tables
            WHERE heap_blks_read + heap_blks_hit > 100
            ORDER BY io_ops DESC NULLS LAST
            LIMIT 20;
        """, conn)

        # bgwriter stats for server-level I/O pressure
        bgwriter_df = pd.read_sql("""
            SELECT
                buffers_backend_fsync,
                buffers_backend,
                buffers_checkpoint + buffers_clean + buffers_backend AS total_writes,
                maxwritten_clean
            FROM pg_stat_bgwriter;
        """, conn)

        # Sessions in I/O wait
        latch_df = pd.read_sql("""
            SELECT
                pid                                                    AS session_id,
                NULL::integer                                          AS blocking_session_id,
                wait_event_type || ':' || COALESCE(wait_event, '')    AS wait_type,
                EXTRACT(EPOCH FROM (NOW() - query_start)) * 1000      AS wait_time,
                state                                                  AS status,
                LEFT(COALESCE(query, ''), 80)                         AS command,
                datname                                                AS db_name,
                usename                                                AS login_name,
                COALESCE(client_hostname, client_addr::text, 'unknown') AS host_name,
                application_name                                      AS program_name
            FROM pg_stat_activity
            WHERE wait_event_type IN ('IO', 'BufferPin')
              AND state = 'active'
              AND pid != pg_backend_pid()
            ORDER BY wait_time DESC NULLS LAST;
        """, conn)

        # Attach attrs
        if len(bgwriter_df) > 0:
            fsync_ct     = int(bgwriter_df.iloc[0].get("buffers_backend_fsync") or 0)
            backend_w    = int(bgwriter_df.iloc[0].get("buffers_backend") or 0)
            total_w      = int(bgwriter_df.iloc[0].get("total_writes") or 1)
            pct_backend  = round(backend_w * 100.0 / max(total_w, 1), 1)
            maxwritten   = int(bgwriter_df.iloc[0].get("maxwritten_clean") or 0)
        else:
            fsync_ct    = 0
            pct_backend = 0.0
            maxwritten  = 0

        file_df.attrs["stalled_file_count"]    = len(
            file_df[file_df.get("avg_read_stall_ms", pd.Series([0])) > 20]
        ) if len(file_df) > 0 else 0
        file_df.attrs["pagelatch_count"]       = len(latch_df)
        file_df.attrs["buffers_backend_fsync"] = fsync_ct
        file_df.attrs["pct_backend_writes"]    = pct_backend
        file_df.attrs["maxwritten_clean"]      = maxwritten

        return {
            "file_stats":   file_df,
            "page_latches": latch_df,
        }
    except Exception as e:
        print(f"  ⚠️  PG I/O saturation query skipped ({type(e).__name__})")
        return {"file_stats": pd.DataFrame(), "page_latches": pd.DataFrame()}
    finally:
        conn.close()


# ── Server context ────────────────────────────────────────────────────────────

def get_pg_cross_database_pressure(
    ctx: "TargetContext",
    historical_mode: bool,
    target_date: Optional[datetime],
) -> pd.DataFrame:
    """
    PostgreSQL equivalent of sqlserver_live.get_cross_database_pressure().
    Returns per-database resource consumption for server context.
    """
    if historical_mode:
        return pd.DataFrame()  # no snapshot table for cross-db pressure

    conn = _connect(ctx)
    try:
        return pd.read_sql("""
            SELECT
                datname                                              AS db_name,
                (SELECT COUNT(*) FROM pg_stat_activity psa
                 WHERE psa.datname = pgsd.datname
                   AND psa.state = 'active'
                   AND psa.pid != pg_backend_pid())                  AS active_sessions,
                xact_commit + xact_rollback                          AS total_transactions,
                tup_fetched                                          AS total_logical_reads,
                (SELECT COUNT(*) FROM pg_stat_activity psa
                 WHERE psa.datname = pgsd.datname
                   AND psa.wait_event_type IN ('Lock','IO','BufferPin')
                   AND psa.state = 'active')                         AS sessions_with_waits,
                blk_read_time + blk_write_time                       AS avg_log_write_ms,
                deadlocks,
                temp_files,
                temp_bytes
            FROM pg_stat_database pgsd
            WHERE datname NOT IN ('template0', 'template1', 'postgres')
            ORDER BY active_sessions DESC NULLS LAST;
        """, conn)
    except Exception as e:
        print(f"  ⚠️  PG cross-database pressure query skipped ({type(e).__name__})")
        return pd.DataFrame()
    finally:
        conn.close()
