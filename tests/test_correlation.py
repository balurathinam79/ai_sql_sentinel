"""
tests/test_correlation.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for temporal correlation and context-building helpers.

Module under test:
    AI_SQL_Analyzer.knowledge_base.correlation
        → correlate_issues_by_time
        → build_correlation_context
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
from datetime import datetime, timedelta

from AI_SQL_Analyzer.knowledge_base.correlation import (
    correlate_issues_by_time,
    build_correlation_context,
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

BASE = datetime(2026, 3, 10, 10, 0, 0)

def _issue(issue_type, job, start_offset_min=0, duration_min=5):
    start = BASE + timedelta(minutes=start_offset_min)
    end   = start + timedelta(minutes=duration_min)
    return {
        "issue_type":  issue_type,
        "job_name":    job,
        "event_start": start,
        "event_end":   end,
    }

def _issue_no_time(issue_type, job):
    return {"issue_type": issue_type, "job_name": job,
            "event_start": None, "event_end": None}


def _flatten_groups(groups):
    """Return sorted list of sorted groups for order-independent comparison."""
    return sorted([sorted(g) for g in groups])


# ─────────────────────────────────────────────────────────────────────────────
# correlate_issues_by_time
# ─────────────────────────────────────────────────────────────────────────────

class TestCorrelateIssuesByTime(unittest.TestCase):

    def test_empty_list_returns_empty(self):
        self.assertEqual(correlate_issues_by_time(issues=[], tolerance_minutes=15), [])

    def test_single_issue_forms_own_group(self):
        issues = [_issue("job_slowdown", "Job_A")]
        groups = correlate_issues_by_time(issues=issues, tolerance_minutes=15)
        self.assertEqual(len(groups), 1)
        self.assertIn(0, groups[0])

    def test_overlapping_issues_merged(self):
        """Two issues whose windows overlap within tolerance are grouped together."""
        issues = [
            _issue("job_slowdown",   "Job_A", start_offset_min=0,  duration_min=10),
            _issue("memory_pressure","MEMORY", start_offset_min=5,  duration_min=10),
        ]
        groups = correlate_issues_by_time(issues=issues, tolerance_minutes=15)
        flat = _flatten_groups(groups)
        self.assertEqual(flat, [[0, 1]])

    def test_non_overlapping_issues_separate_groups(self):
        """Issues far apart in time must NOT be grouped."""
        issues = [
            _issue("job_slowdown", "Job_A", start_offset_min=0,  duration_min=5),
            _issue("deadlock",     "Job_B", start_offset_min=60, duration_min=5),
        ]
        groups = correlate_issues_by_time(issues=issues, tolerance_minutes=15)
        flat = _flatten_groups(groups)
        self.assertEqual(flat, [[0], [1]])

    def test_tolerance_bridges_small_gap(self):
        """Two issues separated by exactly tolerance_minutes are merged."""
        issues = [
            _issue("cpu_pressure",  "CPU",   start_offset_min=0,  duration_min=5),
            _issue("job_slowdown",  "Job_A", start_offset_min=20, duration_min=5),
        ]
        # gap = 15 min; tolerance = 15 → should merge
        groups = correlate_issues_by_time(issues=issues, tolerance_minutes=15)
        flat = _flatten_groups(groups)
        self.assertEqual(flat, [[0, 1]])

    def test_issues_without_timestamps_isolated(self):
        """Issues with no event_start must not be grouped with timestamped ones."""
        issues = [
            _issue("job_slowdown", "Job_A", start_offset_min=0),
            _issue_no_time("contention_lock_blocking", "REALTIME"),
        ]
        groups = correlate_issues_by_time(issues=issues, tolerance_minutes=15)
        # Issue 1 (no timestamp) must be in its own group
        for g in groups:
            if 1 in g:
                self.assertEqual(g, [1])

    def test_transitive_grouping(self):
        """If A overlaps B, and B overlaps C, all three should be in one group."""
        issues = [
            _issue("job_slowdown",   "A", start_offset_min=0,  duration_min=10),
            _issue("blocking",       "B", start_offset_min=8,  duration_min=10),
            _issue("memory_pressure","C", start_offset_min=16, duration_min=10),
        ]
        groups = correlate_issues_by_time(issues=issues, tolerance_minutes=2)
        # All three overlap transitively
        flat = _flatten_groups(groups)
        self.assertEqual(flat, [[0, 1, 2]])

    def test_three_issues_two_groups(self):
        issues = [
            _issue("job_slowdown",   "A",  start_offset_min=0,  duration_min=5),
            _issue("deadlock",       "DL", start_offset_min=2,  duration_min=5),
            _issue("cdc_log_pressure","CDC",start_offset_min=60, duration_min=5),
        ]
        groups = correlate_issues_by_time(issues=issues, tolerance_minutes=5)
        flat = _flatten_groups(groups)
        self.assertEqual(flat, [[0, 1], [2]])

    def test_all_groups_cover_all_indices(self):
        """Every input index must appear in exactly one group."""
        issues = [_issue("job_slowdown", f"Job_{i}", start_offset_min=i * 30) for i in range(5)]
        groups = correlate_issues_by_time(issues=issues, tolerance_minutes=5)
        all_indices = sorted([idx for g in groups for idx in g])
        self.assertEqual(all_indices, list(range(5)))


# ─────────────────────────────────────────────────────────────────────────────
# build_correlation_context
# ─────────────────────────────────────────────────────────────────────────────

class TestBuildCorrelationContext(unittest.TestCase):

    def _make_issues(self):
        return [
            _issue("job_slowdown",   "ETL_Load",  start_offset_min=0,  duration_min=10),
            _issue("memory_pressure","MEMORY",    start_offset_min=3,  duration_min=10),
            _issue("deadlock",       "DEADLOCK",  start_offset_min=60, duration_min=1),
        ]

    def test_solo_issue_returns_no_concurrent_message(self):
        issues = self._make_issues()
        context = build_correlation_context(issue_idx=0, group=[0], all_issues=issues)
        self.assertIn("No other issues", context)

    def test_grouped_issues_list_related(self):
        issues = self._make_issues()
        context = build_correlation_context(issue_idx=0, group=[0, 1], all_issues=issues)
        self.assertIn("memory_pressure", context)
        self.assertNotIn("DEADLOCK", context)  # issue 2 is not in this group

    def test_context_mentions_concurrent_keyword(self):
        issues = self._make_issues()
        context = build_correlation_context(issue_idx=1, group=[0, 1], all_issues=issues)
        self.assertIn("CONCURRENT", context.upper())

    def test_issue_itself_not_listed_as_related(self):
        issues = self._make_issues()
        context = build_correlation_context(issue_idx=0, group=[0, 1], all_issues=issues)
        # Issue 0's own job name should not appear in the related-issues list
        self.assertNotIn("ETL_Load", context)

    def test_all_three_in_same_group(self):
        issues = self._make_issues()
        context = build_correlation_context(issue_idx=0, group=[0, 1, 2], all_issues=issues)
        self.assertIn("memory_pressure", context)
        self.assertIn("deadlock", context)

    def test_context_includes_timestamps(self):
        """Time info should appear in the context string."""
        issues = self._make_issues()
        context = build_correlation_context(issue_idx=0, group=[0, 1], all_issues=issues)
        # expect HH:MM:SS format somewhere
        import re
        self.assertRegex(context, r"\d{2}:\d{2}:\d{2}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
