"""
AI_SQL_Analyzer/data_sources/postgresql_snapshots.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Historical snapshot evidence collectors for PostgreSQL monitored targets.

Mirrors sqlserver_snapshots.py in structure and return schema.
All functions delegate to repository.py fetch functions, receiving target_id
explicitly — no internal ensure_target_registered() calls.

The same snapshot_* tables used for SQL Server targets store PostgreSQL
target snapshots. They are separated by target_id. No new tables are needed
for the blocking, memory, and CPU snapshots — the schema is engine-neutral.

WAL replication lag uses the new snapshot_replication_lag table
(migration 004) because its columns are PostgreSQL-specific.

RETURN SCHEMA CONTRACT
──────────────────────
Every function returns a DataFrame with the SAME column names as the
corresponding sqlserver_snapshots.py function. This ensures that the
detector pattern functions (blocking.py, resources.py etc.) receive
data they recognise regardless of which engine produced it.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd


def get_pg_blocking_historical(
    target_id: int,
    target_date: datetime,
) -> pd.DataFrame:
    """
    Return PostgreSQL blocking evidence for a specific date.
    Reads from public.snapshot_blocking (same table as SQL Server targets).
    Returns DataFrame with SQL Server-compatible column names.
    """
    from AI_SQL_Analyzer.data_sources.repository import fetch_snapshot_blocking
    return fetch_snapshot_blocking(target_id, target_date)


def get_pg_lock_chain_historical(
    target_id: int,
    target_date: datetime,
) -> pd.DataFrame:
    """
    Return PostgreSQL lock chain evidence for a specific date.
    PostgreSQL does not store deadlock history, so this reads from
    snapshot_blocking and returns sessions that were in a Lock wait.
    Used by the D4 blocking-escalation detector in historical mode.
    """
    from AI_SQL_Analyzer.data_sources.repository import fetch_snapshot_blocking
    df = fetch_snapshot_blocking(target_id, target_date)
    if df.empty:
        return df
    # Filter to lock-wait sessions — these represent potential deadlock precursors
    if "wait_type" in df.columns:
        lock_df = df[df["wait_type"].str.startswith("Lock:", na=False)].copy()
        if not lock_df.empty:
            return lock_df
    return df


def get_pg_memory_historical(
    target_id: int,
    target_date: datetime,
) -> pd.DataFrame:
    """
    Return PostgreSQL memory pressure evidence for a specific date.
    Reads from public.snapshot_memory_pressure.
    The new PostgreSQL columns (maxwritten_clean, buffers_backend_fsync,
    memory_pressure_level) are included when present (migration 003).
    """
    from AI_SQL_Analyzer.data_sources.repository import fetch_snapshot_memory
    return fetch_snapshot_memory(target_id, target_date)


def get_pg_cpu_historical(
    target_id: int,
    target_date: datetime,
) -> pd.DataFrame:
    """
    Return PostgreSQL CPU pressure evidence for a specific date.
    Reads from public.snapshot_cpu_pressure.
    The new PostgreSQL columns (active_session_count, autovacuum_worker_count)
    are included when present (migration 003). The SQL Server columns
    avg_sql_cpu_pct and max_sql_cpu_pct will be 0 for PostgreSQL rows —
    the detect_cpu_pressure_pattern() function checks active_session_count
    instead when cpu_inference='indirect' is set in attrs.
    """
    from AI_SQL_Analyzer.data_sources.repository import fetch_snapshot_cpu
    return fetch_snapshot_cpu(target_id, target_date)


def get_pg_wal_replication_historical(
    target_id: int,
    target_date: datetime,
) -> pd.DataFrame:
    """
    Return PostgreSQL WAL replication lag evidence for a specific date.
    Reads from public.snapshot_replication_lag (migration 004).
    Returns DataFrame with attrs: max_lag_bytes, max_lag_seconds,
    inactive_slot_count, replica_count, has_sync_replica.
    """
    from AI_SQL_Analyzer.data_sources.repository import fetch_snapshot_replication_lag
    return fetch_snapshot_replication_lag(target_id, target_date)
