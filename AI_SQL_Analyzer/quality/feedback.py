"""
AI_SQL_Analyzer/quality/feedback.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Phase 2 — Operator Feedback CLI

POST-MIGRATION: reads from and writes to PostgreSQL repository
(public.incidents + public.alert_quality) instead of dbo.* tables.

Usage unchanged:
  python -m AI_SQL_Analyzer.quality.feedback --incident-id 47 --result false_positive
  python -m AI_SQL_Analyzer.quality.feedback --list --days 7
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import argparse
import sys

import pandas as pd
from dotenv import load_dotenv

load_dotenv()

_VALID_RESULTS = {"true_positive", "false_positive", "noise"}


def record_feedback(
    incident_id: int,
    result: str,
    notes: str = "",
) -> bool:
    """
    Write operator feedback for a specific incident.
    POST-MIGRATION: reads/writes PostgreSQL repository.
    """
    from AI_SQL_Analyzer.data_sources.repository import (
        fetch_incidents_for_feedback,
        update_operator_feedback,
        insert_feedback_row,
        ensure_target_registered,
    )

    if result not in _VALID_RESULTS:
        print(f"❌  Invalid result '{result}'.  Valid values: {sorted(_VALID_RESULTS)}")
        return False

    row = fetch_incidents_for_feedback(incident_id)
    if not row:
        print(f"❌  Incident id={incident_id} not found in repository incidents.")
        return False

    incident_type, job_name, created_at = row
    print(f"   Found: id={incident_id} | {incident_type} | {job_name} | {created_at}")

    # Try to update an existing alert_quality row
    updated = update_operator_feedback(incident_id, result, notes or None)
    if updated > 0:
        print(f"✅  Feedback recorded: incident_id={incident_id} → {result}")
        return True

    # No existing row — insert a new feedback row
    target_id = ensure_target_registered()
    insert_feedback_row(target_id, incident_id, incident_type, job_name or "", result, notes or None)
    print(f"✅  Feedback inserted: incident_id={incident_id} → {result}")
    return True


def list_recent_alerts(days: int = 7) -> None:
    """Print recent fired alerts available for labelling."""
    from AI_SQL_Analyzer.data_sources.repository import list_recent_incidents_with_quality

    df = list_recent_incidents_with_quality(days)
    if df.empty:
        print(f"   No alerts in the last {days} days.")
        return

    print(f"\n  Recent alerts (last {days} days):\n")
    print(f"  {'ID':>6}  {'created_at':<20}  {'issue_type':<30}  {'job_name':<25}  {'conf':>6}  {'feedback'}")
    print("  " + "-" * 110)
    for _, r in df.iterrows():
        conf = f"{r['confidence_score']:.2f}" if r["confidence_score"] is not None else "  N/A"
        fb   = r["operator_feedback"] or ""
        ts   = str(r["created_at"])[:19]
        print(
            f"  {int(r['incident_id']):>6}  {ts:<20}  "
            f"{str(r['incident_type']):<30}  {str(r['job_name'] or ''):<25}  "
            f"{conf:>6}  {fb}"
        )
    print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m AI_SQL_Analyzer.quality.feedback",
        description="Record operator feedback for AI SQL Analyzer alerts.",
    )
    parser.add_argument("--incident-id", type=int, help="Incident ID to label.")
    parser.add_argument("--result", choices=sorted(_VALID_RESULTS), help="Feedback label.")
    parser.add_argument("--notes", type=str, default="", help="Optional free-text notes.")
    parser.add_argument("--list", action="store_true", help="List recent alerts and exit.")
    parser.add_argument("--days", type=int, default=7, help="Days to look back (default 7).")
    args = parser.parse_args(argv)

    if args.list:
        list_recent_alerts(args.days)
        return 0

    if not args.incident_id or not args.result:
        parser.print_help()
        return 1

    notes = (args.notes or "")[:500]
    ok = record_feedback(args.incident_id, args.result, notes)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
