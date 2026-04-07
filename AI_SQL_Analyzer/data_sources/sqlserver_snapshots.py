"""
AI_SQL_Analyzer/data_sources/sqlserver_snapshots.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Historical snapshot evidence collectors — POST-MIGRATION version.

All five functions read from the PostgreSQL repository (public.snapshot_*)
instead of dbo.Snapshot* tables on SQL Server. The function signatures and
return DataFrame schemas are unchanged so all callers in detect_issues.py
continue to work without modification.

PHASE 2 CHANGE
──────────────
All five functions now accept an explicit target_id parameter. When provided
it is used directly instead of calling ensure_target_registered() internally.

This fixes the _CACHED_TARGET_ID global problem: in a multi-engine process
the module-level cache holds whatever target was registered first. If the
SQL Server target registered first and then a PostgreSQL historical replay
runs, all five functions would read snapshots from the SQL Server target_id.

Backward compatible: when target_id=None all functions fall back to
ensure_target_registered() so existing callers work unchanged.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

import pandas as pd

from AI_SQL_Analyzer.data_sources.repository import (
    ensure_target_registered,
    fetch_snapshot_blocking,
    fetch_snapshot_deadlocks,
    fetch_snapshot_memory,
    fetch_snapshot_cpu,
    fetch_snapshot_cdc,
)


def get_blocking_evidence_historical(
    target_date: datetime,
    db_password: str,
    target_id: Optional[int] = None,
) -> pd.DataFrame:
    """
    Return blocking evidence for a specific date from snapshot_blocking.

    Parameters
    ──────────
    target_date : date to replay
    db_password : kept for call-site compatibility; not used post-migration
    target_id   : explicit target_id from TargetContext (Phase 2 fix).
                  When None, falls back to ensure_target_registered().
    """
    resolved_id = target_id if target_id is not None else ensure_target_registered()
    return fetch_snapshot_blocking(resolved_id, target_date)


def get_deadlock_evidence_historical(
    target_date: datetime,
    db_password: str,
    target_id: Optional[int] = None,
) -> pd.DataFrame:
    """
    Return deadlock evidence for a specific date from snapshot_deadlocks.

    Parameters
    ──────────
    target_date : date to replay
    db_password : kept for call-site compatibility; not used post-migration
    target_id   : explicit target_id from TargetContext (Phase 2 fix).
    """
    resolved_id = target_id if target_id is not None else ensure_target_registered()
    return fetch_snapshot_deadlocks(resolved_id, target_date)


def get_memory_pressure_evidence_historical(
    target_date: datetime,
    db_password: str,
    target_id: Optional[int] = None,
) -> pd.DataFrame:
    """
    Return memory pressure evidence from snapshot_memory_pressure.

    Parameters
    ──────────
    target_date : date to replay
    db_password : kept for call-site compatibility; not used post-migration
    target_id   : explicit target_id from TargetContext (Phase 2 fix).
    """
    resolved_id = target_id if target_id is not None else ensure_target_registered()
    return fetch_snapshot_memory(resolved_id, target_date)


def get_cpu_pressure_evidence_historical(
    target_date: datetime,
    db_password: str,
    target_id: Optional[int] = None,
) -> pd.DataFrame:
    """
    Return CPU pressure evidence from snapshot_cpu_pressure.

    Parameters
    ──────────
    target_date : date to replay
    db_password : kept for call-site compatibility; not used post-migration
    target_id   : explicit target_id from TargetContext (Phase 2 fix).
    """
    resolved_id = target_id if target_id is not None else ensure_target_registered()
    return fetch_snapshot_cpu(resolved_id, target_date)


def get_cdc_log_pressure_evidence_historical(
    target_date: datetime,
    db_password: str,
    target_id: Optional[int] = None,
) -> pd.DataFrame:
    """
    Return CDC log pressure evidence from snapshot_cdc_log_pressure.

    Parameters
    ──────────
    target_date : date to replay
    db_password : kept for call-site compatibility; not used post-migration
    target_id   : explicit target_id from TargetContext (Phase 2 fix).
    """
    resolved_id = target_id if target_id is not None else ensure_target_registered()
    return fetch_snapshot_cdc(resolved_id, target_date)
