"""
AI_SQL_Analyzer/quality/metrics.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Phase 2 — Alert Quality Scorecard

compute_quality_report(conn, lookback_days) → dict
print_quality_report(conn, lookback_days)   → None (prints to stdout)

Five metrics computed:

  SUPPRESSION_RATE
    suppressed / (suppressed + fired)
    Available from day one — no operator feedback required.

  MEAN_CONFIDENCE
    AVG(confidence_score) across fired alerts, broken down by issue_type.
    Below 0.60 for a type = evidence is thin or prompt needs strengthening.

  PRECISION
    true_positives / (true_positives + false_positives)
    Only available once operator_feedback is populated in dbo.AlertQuality.
    Reports "N/A" gracefully when no feedback exists.

  REPEAT_RATE
    Jobs with > REPEAT_THRESHOLD occurrences of the same issue_type.
    Operational signal: the diagnosis is correct but not acted on.

  DETECTOR_ACTIVITY
    Alert count per detector per lookback window.
    Zero activity for > 14 days raises a WARNING — detector may be broken.

Design:
  • All functions accept a pyodbc connection as first argument — testable
    with a mock connection, no module-level DB state.
  • Every metric degrades gracefully to "N/A" when the relevant table rows
    are absent — safe to call on a fresh installation.
  • Engine-agnostic: queries use standard SQL compatible with any future engine
    once the AlertQuality table exists for that engine.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

# Detector inactivity threshold — warn if a detector has zero alerts this long
_INACTIVITY_WARNING_DAYS = int(os.getenv("QUALITY_INACTIVITY_DAYS", "14"))

# Repeat-offender threshold — flag job+type pairs with this many recurrences
_REPEAT_THRESHOLD = int(os.getenv("QUALITY_REPEAT_THRESHOLD", "3"))

# All known detector issue_types (used for activity gap detection)
_ALL_ISSUE_TYPES = [
    "job_slowdown",
    "contention_lock_blocking",
    "deadlock",
    "memory_pressure",
    "cpu_pressure",
    "cdc_log_pressure",
    "long_running_execution",
]


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def compute_quality_report(conn, lookback_days: int = 30) -> dict[str, Any]:
    """
    Query dbo.Incidents + dbo.AlertQuality and return all quality metrics.

    Parameters
    ----------
    conn        : open pyodbc connection to the OpsInsights SQL Server database
    lookback_days : how many days to look back (default 30)

    Returns
    -------
    dict with keys:
      lookback_days, generated_at,
      suppression_rate, suppressed_count, fired_count, total_evaluated,
      mean_confidence, confidence_by_type,
      precision, true_positive_count, false_positive_count, feedback_count,
      repeat_offenders,
      detector_activity, inactive_detectors,
      alert_quality_table_exists, incidents_table_exists
    """
    cutoff = datetime.utcnow() - timedelta(days=lookback_days)

    result: dict[str, Any] = {
        "lookback_days":    lookback_days,
        "generated_at":     datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }

    aq_exists  = _table_exists(conn, "public.alert_quality")
    inc_exists = _table_exists(conn, "public.incidents")
    result["alert_quality_table_exists"] = aq_exists
    result["incidents_table_exists"]     = inc_exists

    # ── Suppression rate ─────────────────────────────────────────────────────
    if aq_exists:
        result.update(_compute_suppression_rate(conn, cutoff))
    else:
        result.update({
            "suppression_rate":  None,
            "suppressed_count":  0,
            "fired_count":       0,
            "total_evaluated":   0,
        })

    # ── Mean confidence ──────────────────────────────────────────────────────
    if aq_exists:
        result.update(_compute_mean_confidence(conn, cutoff))
    elif inc_exists:
        # Fallback: read confidence directly from dbo.Incidents when AlertQuality
        # table doesn't exist yet — partial quality data is better than nothing
        result.update(_compute_mean_confidence_from_incidents(conn, cutoff))
    else:
        result["mean_confidence"]    = None
        result["confidence_by_type"] = {}

    # ── Precision ────────────────────────────────────────────────────────────
    if aq_exists:
        result.update(_compute_precision(conn, cutoff))
    else:
        result.update({
            "precision":             None,
            "true_positive_count":   0,
            "false_positive_count":  0,
            "feedback_count":        0,
        })

    # ── Repeat offenders ─────────────────────────────────────────────────────
    if inc_exists:
        result["repeat_offenders"] = _compute_repeat_offenders(conn, cutoff)
    else:
        result["repeat_offenders"] = []

    # ── Detector activity ────────────────────────────────────────────────────
    if aq_exists:
        activity = _compute_detector_activity(conn, cutoff)
    elif inc_exists:
        activity = _compute_detector_activity_from_incidents(conn, cutoff)
    else:
        activity = {t: 0 for t in _ALL_ISSUE_TYPES}

    result["detector_activity"]  = activity
    result["inactive_detectors"] = [
        t for t in _ALL_ISSUE_TYPES
        if activity.get(t, 0) == 0
    ]

    return result


def print_quality_report(conn, lookback_days: int = 30) -> None:
    """
    Print a formatted quality report to stdout.
    Called by detect_issues.py --quality-report.
    """
    r = compute_quality_report(conn, lookback_days)

    bar = "━" * 60
    print(f"\n{bar}")
    print(f"  AI SQL Analyzer — Alert Quality Report")
    print(f"  Lookback: last {r['lookback_days']} days  |  Generated: {r['generated_at']}")
    print(bar)

    # ── Table availability notice ────────────────────────────────────────────
    if not r["alert_quality_table_exists"]:
        print(
            "\n  ⚠️  Repository alert_quality table not found.\n"
            "     Run: psql -U opsinsights_admin -f "
            "database/postgresql/001_repository_schema.sql\n"
            "     Partial metrics are shown from public.incidents where available.\n"
        )

    # ── Suppression rate ─────────────────────────────────────────────────────
    print("\n  SUPPRESSION RATE")
    if r["suppression_rate"] is not None:
        pct = r["suppression_rate"] * 100
        print(
            f"    {pct:.0f}%  "
            f"({r['suppressed_count']} suppressed / {r['total_evaluated']} evaluated)"
        )
    else:
        print("    N/A  (dbo.AlertQuality not yet populated)")

    # ── Mean confidence ──────────────────────────────────────────────────────
    print("\n  MEAN AI CONFIDENCE  (across fired alerts)")
    if r["mean_confidence"] is not None:
        print(f"    Overall: {r['mean_confidence']:.2f}")
        by_type = r.get("confidence_by_type", {})
        if by_type:
            for itype, conf in sorted(by_type.items()):
                flag = "  ⚠️  low" if conf < 0.60 else ""
                print(f"    {itype:<35} {conf:.2f}{flag}")
    else:
        print("    N/A  (no fired alerts recorded)")

    # ── Precision ────────────────────────────────────────────────────────────
    print("\n  PRECISION  (requires operator feedback)")
    if r["precision"] is not None:
        pct = r["precision"] * 100
        print(
            f"    {pct:.0f}%  "
            f"({r['true_positive_count']} TP / "
            f"{r['false_positive_count']} FP / "
            f"{r['feedback_count']} total labelled)"
        )
    else:
        fp_hint = (
            "\n     python -m AI_SQL_Analyzer.quality.feedback "
            "--incident-id <id> --result false_positive"
        )
        print(
            f"    N/A  ({r['feedback_count']} feedback records)\n"
            f"     To enable: label incidents using the feedback tool:{fp_hint}"
        )

    # ── Detector activity ────────────────────────────────────────────────────
    print("\n  DETECTOR ACTIVITY")
    activity = r.get("detector_activity", {})
    for itype in _ALL_ISSUE_TYPES:
        count = activity.get(itype, 0)
        flag  = f"  ⚠️  no activity in {r['lookback_days']} days" if count == 0 else ""
        print(f"    {itype:<35} {count:>4} alerts{flag}")

    # ── Repeat offenders ────────────────────────────────────────────────────
    offenders = r.get("repeat_offenders", [])
    if offenders:
        print(f"\n  REPEAT OFFENDERS  (> {_REPEAT_THRESHOLD} occurrences — diagnosis not acted on?)")
        for o in offenders:
            print(
                f"    {o['job_name']:<30} {o['issue_type']:<30} "
                f"× {o['count']}  (last: {o['last_fired'][:10]})"
            )

    print(f"\n{bar}\n")


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

def _table_exists(conn, table: str) -> bool:
    """Return True if the table exists in public schema (PostgreSQL)."""
    try:
        # table may be passed as 'public.incidents' or just 'incidents'
        tname = table.split(".")[-1].lower()
        df = pd.read_sql(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = %s;",
            conn,
            params=[tname],
        )
        return not df.empty
    except Exception:
        return False


def _compute_suppression_rate(conn, cutoff: datetime) -> dict:
    try:
        df = pd.read_sql(
            """
            SELECT action, COUNT(*) AS cnt
            FROM public.alert_quality
            WHERE recorded_at >= %s
            GROUP BY action
            """,
            conn,
            params=[cutoff],
        )
        counts     = dict(zip(df["action"], df["cnt"]))
        suppressed = counts.get("suppressed", 0)
        fired      = counts.get("fired", 0)
        total      = suppressed + fired
        rate       = suppressed / total if total > 0 else None
        return {
            "suppression_rate": rate,
            "suppressed_count": suppressed,
            "fired_count":      fired,
            "total_evaluated":  total,
        }
    except Exception:
        return {"suppression_rate": None, "suppressed_count": 0,
                "fired_count": 0, "total_evaluated": 0}


def _compute_mean_confidence(conn, cutoff: datetime) -> dict:
    try:
        df = pd.read_sql(
            """
            SELECT issue_type, confidence_score
            FROM public.alert_quality
            WHERE action = 'fired'
              AND confidence_score IS NOT NULL
              AND recorded_at >= %s
            """,
            conn,
            params=[cutoff],
        )
        if df.empty:
            return {"mean_confidence": None, "confidence_by_type": {}}

        overall = float(df["confidence_score"].mean())
        by_type = (
            df.groupby("issue_type")["confidence_score"]
            .mean()
            .round(3)
            .to_dict()
        )
        return {"mean_confidence": round(overall, 3), "confidence_by_type": by_type}
    except Exception:
        return {"mean_confidence": None, "confidence_by_type": {}}


def _compute_mean_confidence_from_incidents(conn, cutoff: datetime) -> dict:
    """Fallback: read confidence from dbo.Incidents when AlertQuality absent."""
    try:
        df = pd.read_sql(
            """
            SELECT incident_type, confidence_score
            FROM public.incidents
            WHERE confidence_score IS NOT NULL
              AND created_at >= %s
            """,
            conn,
            params=[cutoff],
        )
        if df.empty:
            return {"mean_confidence": None, "confidence_by_type": {}}

        overall = float(df["confidence_score"].mean())
        by_type = (
            df.groupby("incident_type")["confidence_score"]
            .mean()
            .round(3)
            .to_dict()
        )
        return {"mean_confidence": round(overall, 3), "confidence_by_type": by_type}
    except Exception:
        return {"mean_confidence": None, "confidence_by_type": {}}


def _compute_precision(conn, cutoff: datetime) -> dict:
    try:
        df = pd.read_sql(
            """
            SELECT operator_feedback, COUNT(*) AS cnt
            FROM public.alert_quality
            WHERE operator_feedback IS NOT NULL
              AND recorded_at >= %s
            GROUP BY operator_feedback
            """,
            conn,
            params=[cutoff],
        )
        counts   = dict(zip(df["operator_feedback"], df["cnt"]))
        tp       = counts.get("true_positive", 0)
        fp       = counts.get("false_positive", 0)
        total_fb = sum(counts.values())
        precision = tp / (tp + fp) if (tp + fp) > 0 else None
        return {
            "precision":            precision,
            "true_positive_count":  tp,
            "false_positive_count": fp,
            "feedback_count":       total_fb,
        }
    except Exception:
        return {
            "precision": None,
            "true_positive_count":  0,
            "false_positive_count": 0,
            "feedback_count":       0,
        }


def _compute_repeat_offenders(conn, cutoff: datetime) -> list[dict]:
    try:
        df = pd.read_sql(
            f"""
            SELECT
                job_name,
                incident_type          AS issue_type,
                COUNT(*)               AS count,
                MAX(created_at)        AS last_fired
            FROM public.incidents
            WHERE job_name IS NOT NULL
              AND created_at >= %s
            GROUP BY job_name, incident_type
            HAVING COUNT(*) > {_REPEAT_THRESHOLD}
            ORDER BY count DESC
            """,
            conn,
            params=[cutoff],
        )
        if df.empty:
            return []
        records = df.copy()
        records["last_fired"] = records["last_fired"].astype(str)
        return records.to_dict(orient="records")
    except Exception:
        return []


def _compute_detector_activity(conn, cutoff: datetime) -> dict[str, int]:
    try:
        df = pd.read_sql(
            """
            SELECT issue_type, COUNT(*) AS cnt
            FROM public.alert_quality
            WHERE action = 'fired'
              AND recorded_at >= %s
            GROUP BY issue_type
            """,
            conn,
            params=[cutoff],
        )
        base   = {t: 0 for t in _ALL_ISSUE_TYPES}
        found  = dict(zip(df["issue_type"], df["cnt"]))
        base.update(found)
        return base
    except Exception:
        return {t: 0 for t in _ALL_ISSUE_TYPES}


def _compute_detector_activity_from_incidents(conn, cutoff: datetime) -> dict[str, int]:
    """Fallback: count alerts from dbo.Incidents when AlertQuality absent."""
    try:
        df = pd.read_sql(
            """
            SELECT incident_type, COUNT(*) AS cnt
            FROM public.incidents
            WHERE created_at >= %s
            GROUP BY incident_type
            """,
            conn,
            params=[cutoff],
        )
        base  = {t: 0 for t in _ALL_ISSUE_TYPES}
        found = dict(zip(df["incident_type"], df["cnt"]))
        base.update(found)
        return base
    except Exception:
        return {t: 0 for t in _ALL_ISSUE_TYPES}
