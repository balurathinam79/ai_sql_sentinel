"""
AI_SQL_Analyzer/knowledge_base/incident_memory.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Group B — Cross-incident memory layer.

Functions moved here from detect_issues.py:
    fetch_recent_incidents_for_job(job_name, ...)
    summarize_job_memory(job_name, job_memory_df, lookback_days)
    summarize_this_run(issues)

CIRCULAR IMPORT PREVENTION
───────────────────────────
This module must NOT import detect_issues.py.

PHASE 2 CHANGE
──────────────
fetch_recent_incidents_for_job() now accepts an explicit target_id parameter.
When provided it uses that value directly instead of calling
ensure_target_registered() internally.

This fixes the _CACHED_TARGET_ID global problem: when a PostgreSQL detection
run calls this function, the module-level cache holds the SQL Server target_id
and would silently return incident history for the wrong target. Passing
target_id explicitly from TargetContext prevents this.

Backward compatible: when target_id=None the function falls back to
ensure_target_registered() so all existing SQL Server callers work unchanged.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

from typing import Callable, Optional

import pandas as pd


# Synthetic job names used for server-wide detectors.
# These are never real SQL Agent job names, so there is no incident history
# to retrieve for them.  fetch_recent_incidents_for_job returns an empty
# DataFrame immediately when job_name is one of these.
_SYNTHETIC_JOB_NAMES = frozenset({
    "REALTIME_CONTENTION",
    "DEADLOCK_EVENT",
    "MEMORY_PRESSURE",
    "CPU_PRESSURE",
    "CDC_LOG_SCAN",
    "LONG_RUNNING_EXECUTION",
    # PostgreSQL equivalents
    "WAL_REPLICATION_LAG",
    "PG_TEMP_PRESSURE",
    "PG_IO_SATURATION",
    "QUERY_INTELLIGENCE",
    "TEMPDB_PRESSURE",
    "IO_SATURATION",
})


def fetch_recent_incidents_for_job(
    job_name: str,
    connect_to_sql_server_fn: Callable,
    incident_memory_top_n: int = 5,
    incident_lookback_days: int = 7,
    target_id: Optional[int] = None,
) -> pd.DataFrame:
    """
    Pull the last N incidents for the same job from public.incidents.

    This is the 'memory' layer: if the same job is flagged repeatedly,
    the AI treats it as a systemic pattern, not an isolated event.

    Parameters
    ──────────
    job_name                  : job name. Returns empty DataFrame immediately
                                for synthetic sentinel names.
    connect_to_sql_server_fn  : kept for call-site compatibility; not used
                                post-migration (reads from PostgreSQL).
    incident_memory_top_n     : max rows to return
    incident_lookback_days    : how far back to search
    target_id                 : explicit target_id from TargetContext.
                                When provided, skips ensure_target_registered()
                                — fixes the _CACHED_TARGET_ID global bug for
                                multi-engine deployments (Phase 2).
                                When None, falls back for backward compatibility.

    Returns empty DataFrame on any DB error (graceful degradation).
    """
    if not job_name or job_name in _SYNTHETIC_JOB_NAMES:
        return pd.DataFrame()

    from AI_SQL_Analyzer.data_sources.repository import (
        fetch_recent_incidents,
        ensure_target_registered,
    )
    resolved_id = target_id if target_id is not None else ensure_target_registered()
    return fetch_recent_incidents(
        target_id     = resolved_id,
        job_name      = job_name,
        top_n         = incident_memory_top_n,
        lookback_days = incident_lookback_days,
    )


def summarize_job_memory(
    job_name: str,
    job_memory_df: pd.DataFrame,
    lookback_days: int = 7,
) -> str:
    """
    Convert incident history into a compact, token-efficient prompt summary.
    Includes incident count, type distribution, and per-incident snapshots.

    Pure function: no DB calls, no side-effects.
    Works identically in AI mode and --no-ai mode.
    """
    if job_memory_df is None or len(job_memory_df) == 0:
        return (
            f"No prior incidents for job '{job_name}' "
            f"in the last {lookback_days} days."
        )

    total = len(job_memory_df)
    types = (
        job_memory_df["incident_type"]
        .fillna("unknown")
        .astype(str)
        .value_counts()
        .head(3)
        .to_dict()
    )
    type_summary = ", ".join(f"{k}={v}" for k, v in types.items())
    header = (
        f"Prior incidents for job '{job_name}' in last {lookback_days}d: "
        f"{total} incident(s) (types: {type_summary})"
    )

    lines = []
    for _, r in job_memory_df.iterrows():
        ts       = str(r.get("created_at", ""))[:19]
        itype    = str(r.get("incident_type", "unknown"))
        conf     = r.get("confidence_score", None)
        rc       = str(r.get("root_cause", ""))[:120].replace("\n", " ").strip()
        conf_txt = f"{float(conf):.2f}" if conf is not None else "n/a"
        lines.append(f"  - {ts} | {itype} | conf={conf_txt} | {rc}")

    return header + "\n" + "\n".join(lines)


def summarize_this_run(issues: list) -> str:
    """
    Summarise all issues detected in this execution.

    Lets the AI reason about shared causes when multiple jobs are slow
    simultaneously (e.g. server-wide IO pressure, a blocking chain,
    concurrent maintenance).

    Pure function: no DB calls, no side-effects.
    Works identically in AI mode and --no-ai mode.
    """
    if not issues:
        return "No other issues detected in this run."

    lines = []
    for it in issues:
        itype = it.get("issue_type", "unknown")
        j     = it.get("job_name",   "unknown")
        cur   = it.get("current",    0.0)
        base  = it.get("baseline",   0.0)
        desc  = it.get("description", "")[:120]
        lines.append(
            f"  - {itype} | job={j} | current={cur:.0f}s "
            f"baseline={base:.0f}s | {desc}"
        )

    return (
        f"Issues detected this run ({len(issues)} total):\n"
        + "\n".join(lines[:10])
    )
