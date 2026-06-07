"""
AI_SQL_Analyzer/knowledge_base/correlation.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Correlation + historical pattern helpers.

Moved out of detect_issues.py so detect_issues.py stays orchestration-only.
This module must NOT import detect_issues.py.

PHASE 2 CHANGES
───────────────
find_historical_patterns() and get_blocking_for_window() now accept an
explicit target_id parameter. When provided it is used directly instead of
calling ensure_target_registered() internally.

This fixes the _CACHED_TARGET_ID global problem: when a PostgreSQL detection
run calls these functions, the module-level cache holds the SQL Server
target_id and would silently attribute results to the wrong target. Passing
target_id explicitly from TargetContext prevents silent data corruption.

Both functions remain backward compatible: when target_id=None they fall
back to ensure_target_registered() so existing SQL Server callers work
without change.

get_blocking_for_window() now accepts historical_mode and utc_offset_hours
as explicit parameters instead of reading the module globals HISTORICAL_MODE
and DB_UTC_OFFSET_HOURS from detect_issues.py (which this module must not
import). temporal_correlation_minutes is also an explicit parameter.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Optional

import pandas as pd


def correlate_issues_by_time(
    *,
    issues: list[dict],
    tolerance_minutes: int,
) -> list[list[int]]:
    """
    Group issues that overlapped in time using union-find algorithm.
    Returns: list of groups, where each group is list of issue indices.
    Example: [[0, 2, 5], [1], [3, 4]] means issues 0,2,5 happened together.
    """
    n = len(issues)
    if n == 0:
        return []

    parent = list(range(n))

    def find(x):
        if parent[x] != x:
            parent[x] = find(parent[x])
        return parent[x]

    def union(x, y):
        px, py = find(x), find(y)
        if px != py:
            parent[px] = py

    tolerance = timedelta(minutes=int(tolerance_minutes))

    for i in range(n):
        for j in range(i + 1, n):
            issue_i = issues[i]
            issue_j = issues[j]
            if not issue_i.get("event_start") or not issue_j.get("event_start"):
                continue
            start_i = issue_i["event_start"]
            end_i   = issue_i.get("event_end", issue_i["event_start"])
            start_j = issue_j["event_start"]
            end_j   = issue_j.get("event_end", issue_j["event_start"])
            if (start_i <= end_j + tolerance) and (start_j <= end_i + tolerance):
                union(i, j)

    groups = {}
    for idx in range(n):
        root = find(idx)
        groups.setdefault(root, []).append(idx)

    return list(groups.values())


def build_correlation_context(
    *,
    issue_idx: int,
    group: list[int],
    all_issues: list[dict],
) -> str:
    """Build correlation context string showing concurrent issues."""
    if len(group) <= 1:
        return "No other issues detected in this time window."

    related = [all_issues[j] for j in group if j != issue_idx]
    if not related:
        return "No other issues detected in this time window."

    lines = ["CONCURRENT ISSUES (overlapping time windows):"]
    for r in related:
        start = r.get("event_start")
        end   = r.get("event_end", start)
        if start:
            time_str = (
                f"({start.strftime('%H:%M:%S')} to "
                f"{end.strftime('%H:%M:%S') if end else 'unknown'})"
            )
        else:
            time_str = "(timing unknown)"
        lines.append(f"  - {r['issue_type']} on {r['job_name']} {time_str}")

    return "\n".join(lines)


def find_historical_patterns(
    *,
    issue_type: str,
    job_name: str,
    event_start: Optional[datetime],
    connect_to_sql_server_fn,
    target_id: Optional[int] = None,
) -> str:
    """
    Search incidents table for similar past incidents to detect patterns.

    Returns formatted string for AI prompt with 4 sections:
    1. Same job + same issue type (job-specific pattern)
    2. Same issue type, any job (server-level pattern)
    3. Same job, same time-of-day, any issue (scheduled conflict pattern)
    4. Co-occurrence pattern from past incidents (NEW — requires migration 005)

    Parameters
    ──────────
    connect_to_sql_server_fn : kept for call-site compatibility; not used
                               post-migration (reads from PostgreSQL).
    target_id                : explicit target_id from TargetContext.
                               When provided, skips ensure_target_registered().
                               When None, falls back for backward compatibility.
    """
    from AI_SQL_Analyzer.data_sources.repository import (
        find_historical_patterns as _repo_patterns,
        ensure_target_registered,
    )
    resolved_id   = target_id if target_id is not None else ensure_target_registered()
    time_boundary = event_start if event_start else datetime.now()

    try:
        result_tuple = _repo_patterns(
            target_id   = resolved_id,
            issue_type  = issue_type,
            job_name    = job_name,
            event_start = time_boundary,
        )
        # Unpack 4-tuple — backward safe: if repository returns 3-tuple
        # (pre-migration), pad with empty DataFrame so callers still work.
        if len(result_tuple) == 4:
            same_job_df, same_type_df, time_of_day_df, cooccurrence_df = result_tuple
        else:
            same_job_df, same_type_df, time_of_day_df = result_tuple
            cooccurrence_df = pd.DataFrame()

        hour_window = event_start.hour if event_start else datetime.now().hour

        output = []

        if len(same_job_df) > 0:
            output.append(
                f"RECURRING PATTERN (same job '{job_name}', "
                f"same issue type '{issue_type}'):"
            )
            output.append(
                f"  This job has had {len(same_job_df)} similar incident(s) "
                f"in the last 30 days:"
            )
            for _, row in same_job_df.iterrows():
                output.append(
                    f"    - {row['days_ago']} days ago: "
                    f"{str(row['root_cause'])[:100]}"
                )
            output.append("  → This is a RECURRING problem, not a one-time event.")
        else:
            output.append(
                f"NO PRIOR PATTERN: This is the first '{issue_type}' incident "
                f"for job '{job_name}' in 30 days."
            )

        if len(same_type_df) > 1:
            affected_jobs = same_type_df["job_name"].nunique()
            output.append(
                f"\nSERVER-WIDE PATTERN: {len(same_type_df)} '{issue_type}' "
                f"incidents across {affected_jobs} jobs in last 30 days."
            )
            output.append(
                "  → This issue type affects multiple workloads "
                "(possible systemic cause)."
            )

        if len(time_of_day_df) > 0:
            output.append(
                f"\nTIME-OF-DAY PATTERN: Job '{job_name}' had "
                f"{len(time_of_day_df)} incidents around {hour_window}:00 hour:"
            )
            for _, row in time_of_day_df.head(3).iterrows():
                output.append(
                    f"    - {row['created_at'].strftime('%Y-%m-%d %H:%M')}: "
                    f"{row['incident_type']}"
                )
            output.append("  → Possible scheduled workload conflict at this time.")

        # Section 4 — co-occurrence pattern from stored concurrent_issues JSONB.
        # Only present when migration 005_concurrent_issues.sql has been applied
        # and at least one past incident of this type had concurrent_issues stored.
        if cooccurrence_df is not None and len(cooccurrence_df) > 0:
            total = int(cooccurrence_df.iloc[0].get("total_incidents", 0))
            if total > 0:
                output.append(
                    f"\nCO-OCCURRENCE PATTERN FROM PRIOR INCIDENTS "
                    f"(last 30 days, {total} incident(s) of '{issue_type}' examined):"
                )
                for _, row in cooccurrence_df.iterrows():
                    co_type  = row.get("co_issue_type", "unknown")
                    co_count = int(row.get("co_count", 0))
                    pct      = round(100.0 * co_count / total) if total > 0 else 0
                    output.append(
                        f"  - {co_type}: appeared {co_count}/{total} times "
                        f"({pct}%) alongside '{issue_type}'"
                    )
                # Highlight the strongest signal explicitly for the AI
                top = cooccurrence_df.iloc[0]
                top_type  = top.get("co_issue_type", "")
                top_count = int(top.get("co_count", 0))
                if top_count >= 2 and top_count >= int(total * 0.5):
                    output.append(
                        f"  → STRONG SIGNAL: '{top_type}' was co-active "
                        f"{top_count}/{total} times. "
                        f"Likely causal — investigate '{top_type}' first."
                    )

        return "\n".join(output) if output else "No historical patterns found."

    except Exception as e:
        return f"Pattern detection unavailable: {str(e)}"


def get_blocking_for_window(
    *,
    event_start: datetime,
    event_end: datetime,
    live_snapshot: pd.DataFrame,
    tolerance_minutes: int = None,
    connect_to_sql_server_fn,
    historical_mode: bool = False,
    target_id: Optional[int] = None,
    temporal_correlation_minutes: int = 15,
    utc_offset_hours: float = None,
) -> tuple[pd.DataFrame, str]:
    """
    Return blocking evidence scoped to a job's time window plus tolerance.

    Parameters
    ──────────
    historical_mode              : True → query snapshot table; False → live_snapshot.
                                   Passed explicitly — no longer read from the
                                   detect_issues.py HISTORICAL_MODE global.
    target_id                    : explicit target_id (Phase 2 fix).
                                   When None, falls back to ensure_target_registered().
    temporal_correlation_minutes : fallback tolerance when tolerance_minutes is None.
                                   Passed explicitly — no longer read from
                                   detect_issues.py TEMPORAL_CORRELATION_MINUTES global.
    utc_offset_hours             : UTC offset of the monitored server's local clock.
                                   When None, reads DB_UTC_OFFSET_HOURS from env.
                                   Used to align job local-time windows against
                                   UTC snapshot timestamps in historical mode.
    connect_to_sql_server_fn     : kept for call-site compatibility; not used
                                   post-migration.
    """
    if tolerance_minutes is None:
        tolerance_minutes = temporal_correlation_minutes

    if historical_mode:
        # UTC alignment:
        # snapshot_time is stored in UTC by collect_snapshots.py.
        # job run_date is SQL Server LOCAL time (from msdb.dbo.agent_datetime).
        # On a non-UTC server the WHERE comparison is off by the UTC offset.
        # Default 0 = UTC server — no change for UTC deployments.
        _utc_offset = (
            utc_offset_hours
            if utc_offset_hours is not None
            else float(os.getenv("DB_UTC_OFFSET_HOURS", "0"))
        )
        _delta          = timedelta(hours=-_utc_offset)
        event_start_utc = event_start + _delta if event_start else event_start
        event_end_utc   = event_end   + _delta if event_end   else event_end

        from AI_SQL_Analyzer.data_sources.repository import (
            fetch_blocking_for_window,
            ensure_target_registered,
        )
        resolved_id = (
            target_id if target_id is not None else ensure_target_registered()
        )
        df = fetch_blocking_for_window(resolved_id, event_start_utc, event_end_utc)

        if len(df) > 0:
            return df, f"Concurrent: {len(df)} blocking snapshot(s) during job window"
        return pd.DataFrame(), "No blocking detected during job execution window"

    else:
        now       = datetime.now()
        tolerance = timedelta(minutes=tolerance_minutes)

        if event_start and event_end:
            if event_start <= now <= (event_end + tolerance):
                if live_snapshot is not None and len(live_snapshot) > 0:
                    return (
                        live_snapshot,
                        f"Concurrent: blocking active during or shortly after "
                        f"job ({len(live_snapshot)} sessions)",
                    )
                return pd.DataFrame(), "No blocking detected during job window"
            else:
                minutes_after = (
                    (now - event_end).total_seconds() / 60
                    if event_end < now else 0
                )
                return (
                    pd.DataFrame(),
                    f"Post-event: current blocking is {minutes_after:.0f} min "
                    f"after job completed (unrelated)",
                )
        # No timestamps — return live snapshot as-is
        return live_snapshot, "Timing unknown (no event timestamps)"
