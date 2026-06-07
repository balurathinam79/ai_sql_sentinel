"""
AI_SQL_Analyzer/quality/suppression.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Phase 1 — False Positive Control

Single entry point:  should_suppress(issue, recent_incidents) → (bool, str)

Four suppression rules, evaluated in priority order:
  1. MAINTENANCE_WINDOW  — time-based blanket suppression
  2. KNOWN_SLOW_JOBS     — operator-configured job exclusion list
  3. COOLDOWN            — per job+type deduplication window
  4. MINIMUM_THRESHOLD   — per-detector score / pct floor

Design principles:
  • Pure function — no database calls, no side-effects, fully testable
  • Every rule reads from os.getenv() so behaviour is env-configurable
  • Returns (False, "") when nothing suppresses — zero overhead on the happy path
  • reason string is human-readable for ops_audit.log and AlertQuality table
  • Engine-agnostic: nothing SQL-Server-specific — safe for future engines

.env knobs (all optional — sensible defaults work out of the box):

  SUPPRESS_COOLDOWN_MINUTES=120
      How long after an alert fires before the same job+type can fire again.
      Default 120 (2 hours).  Set 0 to disable cooldown.

  MAINTENANCE_WINDOW_START=02:00
  MAINTENANCE_WINDOW_END=04:00
      24-hour HH:MM local server time.  Both must be set to activate.
      If END < START the window is treated as crossing midnight.

  SUPPRESS_JOB_NAMES=MonthEnd_Reconciliation,Annual_Archival
      Comma-separated job names to permanently suppress.
      Case-insensitive.  Applied only to job_slowdown + contention detectors,
      not to server-wide pressure detectors (deadlock, memory, cpu, cdc, lr).

  D1_MIN_PCT_SLOWER=0
      Minimum % above the 2× baseline before D1 alerts.  Default 0.
      Example: set 20 to require the job be 20% past threshold before alerting.

  D8_MIN_SCORE=3
      Minimum D8 severity score to alert.  Default 3 (= SEVERITY_WARN_THRESHOLD).
      Set 5 to require CRITICAL only.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import os
import logging
from datetime import datetime, timedelta

import pandas as pd

_audit = logging.getLogger("ops_audit")

# ─────────────────────────────────────────────────────────────────────────────
# Detectors whose alerts are job-specific (cooldown + known-slow-jobs apply)
# ─────────────────────────────────────────────────────────────────────────────
_JOB_SCOPED_TYPES = frozenset({"job_slowdown", "contention_lock_blocking"})

# ─────────────────────────────────────────────────────────────────────────────
# Issue types that must fire even inside a maintenance window.
# These represent active failures that can cause data loss or outages.
# ─────────────────────────────────────────────────────────────────────────────
_CRITICAL_TYPES = frozenset({
    "deadlock",
    "memory_pressure",
    "cpu_pressure",
    "tempdb_pressure",
    "io_saturation",
    "hot_page_latch_contention",
    "worker_thread_starvation",   # D16 — worker pool exhaustion blocks all new work
    "pg_horizon_blocker",         # D15 — visibility horizon blocker (PG wraparound risk)
})

# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def should_suppress(
    issue: dict,
    recent_incidents: pd.DataFrame,
) -> tuple[bool, str]:
    """
    Evaluate all suppression rules for a single detected issue.

    Parameters
    ----------
    issue : dict
        A single entry from the issues[] list built by register_issue().
        Expected keys: issue_type, job_name, current, baseline, event_start,
        and optionally severity_score (for D8).
    recent_incidents : pd.DataFrame
        Output of fetch_recent_incidents_for_job() — incidents for the same job
        from the last INCIDENT_LOOKBACK_DAYS.  May be empty (no suppression).
        Required columns when non-empty: created_at, incident_type.

    Returns
    -------
    (True, reason_str)  — suppress this alert
    (False, "")         — proceed normally
    """
    issue_type = issue.get("issue_type", "")
    job_name   = issue.get("job_name", "")

    # Rule 1 — MAINTENANCE WINDOW (highest priority, blanket suppression)
    # Critical issue types are exempt — a tempdb full or deadlock storm during
    # maintenance still needs to be surfaced. Everything else is suppressed.
    if issue_type not in _CRITICAL_TYPES:
        suppressed, reason = _check_maintenance_window()
        if suppressed:
            _log_suppression(issue_type, job_name, reason)
            return True, reason

    # Rule 2 — KNOWN SLOW JOBS (job-scoped only)
    if issue_type in _JOB_SCOPED_TYPES:
        suppressed, reason = _check_known_slow_jobs(job_name)
        if suppressed:
            _log_suppression(issue_type, job_name, reason)
            return True, reason

    # Rule 3 — COOLDOWN DEDUPLICATION
    suppressed, reason = _check_cooldown(issue_type, job_name, recent_incidents)
    if suppressed:
        _log_suppression(issue_type, job_name, reason)
        return True, reason

    # Rule 4 — MINIMUM THRESHOLD (per-detector floor)
    suppressed, reason = _check_minimum_threshold(issue)
    if suppressed:
        _log_suppression(issue_type, job_name, reason)
        return True, reason

    return False, ""


# ─────────────────────────────────────────────────────────────────────────────
# Rule 1 — Maintenance window
# ─────────────────────────────────────────────────────────────────────────────

def _check_maintenance_window(now: datetime | None = None) -> tuple[bool, str]:
    """
    Suppress all alerts if current time falls inside the configured window.

    Reads: MAINTENANCE_WINDOW_START, MAINTENANCE_WINDOW_END (HH:MM format).
    If either is missing or malformed, the rule is skipped silently.

    Supports midnight-crossing windows: if END < START (e.g. 22:00–02:00)
    the window wraps across midnight.
    """
    start_str = os.getenv("MAINTENANCE_WINDOW_START", "").strip()
    end_str   = os.getenv("MAINTENANCE_WINDOW_END",   "").strip()

    if not start_str or not end_str:
        return False, ""

    try:
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))
    except ValueError:
        _audit.warning(
            "SUPPRESSION_CONFIG | MAINTENANCE_WINDOW format invalid — "
            f"expected HH:MM, got '{start_str}' / '{end_str}'. Rule skipped."
        )
        return False, ""

    if now is None:
        now = datetime.now()

    current_minutes = now.hour * 60 + now.minute
    start_minutes   = sh * 60 + sm
    end_minutes     = eh * 60 + em

    if start_minutes <= end_minutes:
        # Normal window: e.g. 02:00–04:00
        inside = start_minutes <= current_minutes < end_minutes
    else:
        # Midnight-crossing window: e.g. 22:00–02:00
        inside = current_minutes >= start_minutes or current_minutes < end_minutes

    if inside:
        reason = (
            f"maintenance_window | window={start_str}-{end_str} | "
            f"current_time={now.strftime('%H:%M')}"
        )
        return True, reason

    return False, ""


# ─────────────────────────────────────────────────────────────────────────────
# Rule 2 — Known slow jobs
# ─────────────────────────────────────────────────────────────────────────────

def _check_known_slow_jobs(job_name: str) -> tuple[bool, str]:
    """
    Suppress alerts for jobs the operator has explicitly listed as expected-slow.

    Reads: SUPPRESS_JOB_NAMES (comma-separated, case-insensitive).
    Only applied to job_scoped issue types (job_slowdown, contention_lock_blocking).
    Never applied to server-wide pressure detectors.
    """
    raw = os.getenv("SUPPRESS_JOB_NAMES", "").strip()
    if not raw:
        return False, ""

    suppressed_names = {n.strip().lower() for n in raw.split(",") if n.strip()}
    if job_name.lower() in suppressed_names:
        reason = f"known_slow_job | job={job_name} | suppress_list={raw[:80]}"
        return True, reason

    return False, ""


# ─────────────────────────────────────────────────────────────────────────────
# Rule 3 — Cooldown deduplication
# ─────────────────────────────────────────────────────────────────────────────

def _check_cooldown(
    issue_type: str,
    job_name: str,
    recent_incidents: pd.DataFrame,
) -> tuple[bool, str]:
    """
    Suppress if the same job + issue_type fired within SUPPRESS_COOLDOWN_MINUTES.

    Uses the recent_incidents DataFrame already fetched by the main loop —
    no additional DB call.  Falls back gracefully if the DataFrame is empty
    or lacks required columns.

    Cooldown is per (job_name, issue_type) pair:
      • Daily_ETL_Load / job_slowdown  and  Daily_ETL_Load / lock_contention
        are treated as separate pairs — one cooldown does not suppress the other.
      • Different jobs with the same issue_type are also independent.

    Reads: SUPPRESS_COOLDOWN_MINUTES (default 120).
    Set to 0 to disable cooldown entirely.
    """
    try:
        cooldown_minutes = int(os.getenv("SUPPRESS_COOLDOWN_MINUTES", "120"))
    except ValueError:
        _audit.warning(
            "SUPPRESSION_CONFIG | SUPPRESS_COOLDOWN_MINUTES is not an integer — "
            "defaulting to 120."
        )
        cooldown_minutes = 120

    if cooldown_minutes <= 0:
        return False, ""

    if recent_incidents is None or recent_incidents.empty:
        return False, ""

    required = {"created_at", "incident_type"}
    if not required.issubset(set(recent_incidents.columns)):
        return False, ""

    cutoff = datetime.utcnow() - timedelta(minutes=cooldown_minutes)

    # Filter to same issue_type within cooldown window
    mask = (
        (recent_incidents["incident_type"] == issue_type) &
        (pd.to_datetime(recent_incidents["created_at"]).dt.tz_localize(None) >= cutoff)
    )
    matching = recent_incidents[mask]

    if not matching.empty:
        last_fired = pd.to_datetime(matching["created_at"]).max()
        minutes_ago = int((datetime.utcnow() - last_fired.to_pydatetime().replace(tzinfo=None)).total_seconds() / 60)
        reason = (
            f"cooldown | job={job_name} | issue_type={issue_type} | "
            f"last_fired={last_fired.strftime('%Y-%m-%d %H:%M:%S')} UTC | "
            f"{minutes_ago}min ago | cooldown={cooldown_minutes}min"
        )
        return True, reason

    return False, ""


# ─────────────────────────────────────────────────────────────────────────────
# Rule 4 — Minimum threshold floor
# ─────────────────────────────────────────────────────────────────────────────

def _check_minimum_threshold(issue: dict) -> tuple[bool, str]:
    """
    Raise the effective alert floor above the detector's built-in minimum.

    D1 — D1_MIN_PCT_SLOWER (default 0):
        Suppress job_slowdown alerts where pct_slower is below the floor.
        Example: D1 fires at 200% (2× baseline).  Set D1_MIN_PCT_SLOWER=50
        to require the job be 50% above that threshold (i.e., 250% of baseline)
        before alerting.  Useful for jobs with high natural variance.

    D8 — D8_MIN_SCORE (default 3 = SEVERITY_WARN_THRESHOLD):
        Suppress long_running_execution alerts below the configured score.
        Set D8_MIN_SCORE=5 to alert only on CRITICAL severity sessions.

    All other issue types: no threshold suppression (returns False).
    """
    issue_type = issue.get("issue_type", "")

    if issue_type == "job_slowdown":
        try:
            floor = float(os.getenv("D1_MIN_PCT_SLOWER", "0"))
        except ValueError:
            floor = 0.0

        if floor <= 0:
            return False, ""

        current  = issue.get("current",  0.0) or 0.0
        baseline = issue.get("baseline", 0.0) or 0.0
        if baseline > 0:
            pct_slower = ((current / baseline) - 1) * 100
            # D1 threshold is 2× = 100% slower.  floor is above that.
            # Suppress if pct_slower < (100 + floor).
            effective_floor = 100.0 + floor
            if pct_slower < effective_floor:
                reason = (
                    f"min_threshold | issue_type=job_slowdown | "
                    f"pct_slower={pct_slower:.1f}% < floor={effective_floor:.1f}% "
                    f"(D1_MIN_PCT_SLOWER={floor:.0f})"
                )
                return True, reason

    elif issue_type == "long_running_execution":
        try:
            min_score = int(os.getenv("D8_MIN_SCORE", "3"))
        except ValueError:
            min_score = 3

        if min_score <= 3:
            # Default — don't suppress anything extra
            return False, ""

        resource_df = issue.get("resource_df")
        if resource_df is not None and not resource_df.empty and "severity_score" in resource_df.columns:
            max_score = int(resource_df["severity_score"].max())
            if max_score < min_score:
                reason = (
                    f"min_threshold | issue_type=long_running_execution | "
                    f"max_severity_score={max_score} < D8_MIN_SCORE={min_score}"
                )
                return True, reason

    return False, ""


# ─────────────────────────────────────────────────────────────────────────────
# Audit logging
# ─────────────────────────────────────────────────────────────────────────────

def _log_suppression(issue_type: str, job_name: str, reason: str) -> None:
    """Write a SUPPRESSED entry to ops_audit.log."""
    _audit.info(
        f"SUPPRESSED | issue={issue_type} | job={job_name} | reason={reason}"
    )
