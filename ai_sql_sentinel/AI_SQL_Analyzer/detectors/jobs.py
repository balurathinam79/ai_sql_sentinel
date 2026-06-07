"""
AI_SQL_Analyzer/detectors/jobs.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Job-related detectors: slow jobs (D1) and trending jobs (D3).

Moved from detect_issues.py. This module must NOT import detect_issues.py.

PHASE 2 CHANGE
──────────────
Both functions now accept an explicit target_id parameter. When provided
it is used directly instead of calling ensure_target_registered() internally.

This fixes the _CACHED_TARGET_ID global problem: a PostgreSQL detection run
would call these functions and the module-level cache would return the SQL
Server target_id, causing slow-job queries to read from the wrong target's
job_history table.

Backward compatible: when target_id=None both functions fall back to
ensure_target_registered() so existing SQL Server callers work unchanged.

Note: D1 and D3 only fire for SQL Server targets (ctx.supports_agent_jobs).
PostgreSQL targets have no SQL Agent job history — detect_issues.py skips
these calls when ctx.supports_agent_jobs is False.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

from typing import Optional

import pandas as pd


def find_slow_jobs(
    db_password: str,
    target_id: Optional[int] = None,
) -> pd.DataFrame:
    """
    Find jobs whose recent average duration exceeds 2x their 30-day median baseline.

    Reads from PostgreSQL repository public.job_history (post-migration).
    db_password kept in signature for call-site compatibility.

    Parameters
    ──────────
    db_password : kept for signature compatibility; not used post-migration.
    target_id   : explicit target_id from TargetContext.
                  When provided, skips ensure_target_registered().
                  When None, falls back for backward compatibility.
    """
    from AI_SQL_Analyzer.data_sources.repository import (
        fetch_slow_jobs,
        ensure_target_registered,
    )
    resolved_id = target_id if target_id is not None else ensure_target_registered()
    return fetch_slow_jobs(resolved_id)


def find_trending_jobs(
    db_password: str,
    target_id: Optional[int] = None,
) -> pd.DataFrame:
    """
    Find jobs trending toward the 2x failure threshold (D3 early warning).

    Reads from PostgreSQL repository public.job_history (post-migration).
    db_password kept in signature for call-site compatibility.

    Parameters
    ──────────
    db_password : kept for signature compatibility; not used post-migration.
    target_id   : explicit target_id from TargetContext.
                  When provided, skips ensure_target_registered().
                  When None, falls back for backward compatibility.
    """
    from AI_SQL_Analyzer.data_sources.repository import (
        fetch_trending_jobs,
        ensure_target_registered,
    )
    resolved_id = target_id if target_id is not None else ensure_target_registered()
    return fetch_trending_jobs(resolved_id)
