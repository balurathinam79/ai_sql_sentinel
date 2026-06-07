import pandas as pd

def detect_memory_pressure_pattern(memory_df: pd.DataFrame) -> bool:
    """Returns True if sessions are actively waiting for memory grants."""
    if memory_df is None:
        return False
    # Active RESOURCE_SEMAPHORE waiters = immediate pressure
    if len(memory_df) > 0:
        return True
    # Server memory > 92% even with no current waiters = pre-pressure warning
    return memory_df.attrs.get("server_memory_pct", 0) > 92

def detect_cpu_pressure_pattern(cpu_df: pd.DataFrame) -> bool:
    """
    Returns True if CPU pressure is detected.

    SQL Server path:
      Checks avg_sql_cpu_pct > 80 OR max_sql_cpu_pct > 95 over >= 5 samples.
      These come from the SQL Server ring buffer DMV.

    PostgreSQL path (cpu_inference == 'indirect'):
      PostgreSQL does not expose per-server CPU% via system views.
      Instead the signal is active_sessions (sessions on CPU with no wait event)
      and autovacuum_workers (the primary PostgreSQL CPU consumer).
      Thresholds: > 10 active sessions OR > 3 autovacuum workers running.
      The _run_postgresql_detection() path bypasses this function and applies
      those thresholds directly, so this function only needs to handle the
      SQL Server case correctly. However if called directly with PG data
      (e.g. in tests), it returns False gracefully (avg_sql_cpu_pct = 0).
    """
    if cpu_df is None:
        return False

    # PostgreSQL indirect inference — handled upstream in _run_postgresql_detection
    if cpu_df.attrs.get("cpu_inference") == "indirect":
        active  = cpu_df.attrs.get("active_sessions", 0)
        autovac = cpu_df.attrs.get("autovacuum_workers", 0)
        return active > 10 or autovac > 3

    # SQL Server path — ring buffer CPU samples
    samples = cpu_df.attrs.get("cpu_samples", 0)
    avg_cpu = cpu_df.attrs.get("avg_sql_cpu_pct", 0)
    max_cpu = cpu_df.attrs.get("max_sql_cpu_pct", 0)
    if samples < 5:
        return False
    return avg_cpu > 80 or max_cpu > 95
