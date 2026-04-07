"""
tests/test_quality_metrics.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for AI_SQL_Analyzer.quality.metrics.

No real database connection required — all tests use a mock connection that
returns pre-built DataFrames via pd.read_sql patching.

Tests verify:
  - suppression rate calculation (zero, partial, 100%)
  - mean confidence computation (overall + per type)
  - precision (N/A when no feedback, calculated when feedback exists)
  - repeat offenders detection
  - detector activity counting + inactivity flagging
  - graceful degradation when tables are empty or absent
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import unittest
import unittest.mock as mock
from datetime import datetime, timedelta

import pandas as pd

from AI_SQL_Analyzer.quality.metrics import (
    compute_quality_report,
    _compute_suppression_rate,
    _compute_mean_confidence,
    _compute_precision,
    _compute_repeat_offenders,
    _compute_detector_activity,
    _table_exists,
    _ALL_ISSUE_TYPES,
)


# ─────────────────────────────────────────────────────────────────────────────
# Mock connection builder
# ─────────────────────────────────────────────────────────────────────────────

class _MockConn:
    """Minimal pyodbc-like connection stub."""
    pass


def _patch_read_sql(df):
    """Return a context manager that replaces pd.read_sql with a stub returning df."""
    return mock.patch("pandas.read_sql", return_value=df)


def _patch_read_sql_seq(dfs):
    """Return pd.read_sql that returns successive DataFrames from dfs list."""
    iterator = iter(dfs)
    return mock.patch("pandas.read_sql", side_effect=lambda *a, **kw: next(iterator))


def _cutoff():
    return datetime.utcnow() - timedelta(days=30)


# ─────────────────────────────────────────────────────────────────────────────
# _table_exists
# ─────────────────────────────────────────────────────────────────────────────

class TestTableExists(unittest.TestCase):

    def test_returns_true_when_row_returned(self):
        df = pd.DataFrame({"1": [1]})
        with _patch_read_sql(df):
            self.assertTrue(_table_exists(_MockConn(), "dbo.AlertQuality"))

    def test_returns_false_when_empty(self):
        with _patch_read_sql(pd.DataFrame()):
            self.assertFalse(_table_exists(_MockConn(), "dbo.AlertQuality"))

    def test_returns_false_on_exception(self):
        with mock.patch("pandas.read_sql", side_effect=Exception("no table")):
            self.assertFalse(_table_exists(_MockConn(), "dbo.Missing"))


# ─────────────────────────────────────────────────────────────────────────────
# Suppression rate
# ─────────────────────────────────────────────────────────────────────────────

class TestSuppressionRate(unittest.TestCase):

    def test_zero_suppression_rate(self):
        df = pd.DataFrame({"action": ["fired", "fired"], "cnt": [10, 0]})
        # Only 'fired' rows — suppressed = 0
        df = pd.DataFrame({"action": ["fired"], "cnt": [10]})
        with _patch_read_sql(df):
            r = _compute_suppression_rate(_MockConn(), _cutoff())
        self.assertEqual(r["suppressed_count"], 0)
        self.assertEqual(r["fired_count"], 10)
        self.assertEqual(r["suppression_rate"], 0.0)

    def test_partial_suppression_rate(self):
        df = pd.DataFrame({"action": ["fired", "suppressed"], "cnt": [6, 4]})
        with _patch_read_sql(df):
            r = _compute_suppression_rate(_MockConn(), _cutoff())
        self.assertEqual(r["suppressed_count"], 4)
        self.assertEqual(r["fired_count"], 6)
        self.assertAlmostEqual(r["suppression_rate"], 0.4)

    def test_100_pct_suppression(self):
        df = pd.DataFrame({"action": ["suppressed"], "cnt": [20]})
        with _patch_read_sql(df):
            r = _compute_suppression_rate(_MockConn(), _cutoff())
        self.assertEqual(r["suppression_rate"], 1.0)

    def test_empty_table_returns_none_rate(self):
        with _patch_read_sql(pd.DataFrame({"action": [], "cnt": []})):
            r = _compute_suppression_rate(_MockConn(), _cutoff())
        self.assertIsNone(r["suppression_rate"])
        self.assertEqual(r["total_evaluated"], 0)

    def test_exception_returns_safe_defaults(self):
        with mock.patch("pandas.read_sql", side_effect=Exception("db error")):
            r = _compute_suppression_rate(_MockConn(), _cutoff())
        self.assertIsNone(r["suppression_rate"])


# ─────────────────────────────────────────────────────────────────────────────
# Mean confidence
# ─────────────────────────────────────────────────────────────────────────────

class TestMeanConfidence(unittest.TestCase):

    def test_calculates_overall_and_by_type(self):
        df = pd.DataFrame({
            "issue_type":       ["job_slowdown", "job_slowdown", "deadlock"],
            "confidence_score": [0.80, 0.90, 0.60],
        })
        with _patch_read_sql(df):
            r = _compute_mean_confidence(_MockConn(), _cutoff())
        self.assertAlmostEqual(r["mean_confidence"], round((0.80 + 0.90 + 0.60) / 3, 3))
        self.assertIn("job_slowdown", r["confidence_by_type"])
        self.assertIn("deadlock",     r["confidence_by_type"])

    def test_empty_returns_none(self):
        with _patch_read_sql(pd.DataFrame({"issue_type": [], "confidence_score": []})):
            r = _compute_mean_confidence(_MockConn(), _cutoff())
        self.assertIsNone(r["mean_confidence"])
        self.assertEqual(r["confidence_by_type"], {})

    def test_single_type_confidence(self):
        df = pd.DataFrame({
            "issue_type":       ["cpu_pressure"] * 3,
            "confidence_score": [0.70, 0.80, 0.75],
        })
        with _patch_read_sql(df):
            r = _compute_mean_confidence(_MockConn(), _cutoff())
        self.assertAlmostEqual(r["confidence_by_type"]["cpu_pressure"], 0.75, places=2)

    def test_exception_returns_safe_defaults(self):
        with mock.patch("pandas.read_sql", side_effect=Exception("error")):
            r = _compute_mean_confidence(_MockConn(), _cutoff())
        self.assertIsNone(r["mean_confidence"])


# ─────────────────────────────────────────────────────────────────────────────
# Precision
# ─────────────────────────────────────────────────────────────────────────────

class TestPrecision(unittest.TestCase):

    def test_precision_with_feedback(self):
        df = pd.DataFrame({
            "operator_feedback": ["true_positive", "true_positive", "false_positive"],
            "cnt": [7, 0, 3],
        })
        # Reshape: one row per feedback type
        df = pd.DataFrame({
            "operator_feedback": ["true_positive", "false_positive"],
            "cnt":               [7, 3],
        })
        with _patch_read_sql(df):
            r = _compute_precision(_MockConn(), _cutoff())
        self.assertAlmostEqual(r["precision"], 0.7)
        self.assertEqual(r["true_positive_count"],  7)
        self.assertEqual(r["false_positive_count"], 3)

    def test_no_feedback_returns_none_precision(self):
        with _patch_read_sql(pd.DataFrame({"operator_feedback": [], "cnt": []})):
            r = _compute_precision(_MockConn(), _cutoff())
        self.assertIsNone(r["precision"])
        self.assertEqual(r["feedback_count"], 0)

    def test_all_true_positives(self):
        df = pd.DataFrame({"operator_feedback": ["true_positive"], "cnt": [10]})
        with _patch_read_sql(df):
            r = _compute_precision(_MockConn(), _cutoff())
        self.assertEqual(r["precision"], 1.0)

    def test_all_false_positives(self):
        df = pd.DataFrame({"operator_feedback": ["false_positive"], "cnt": [5]})
        with _patch_read_sql(df):
            r = _compute_precision(_MockConn(), _cutoff())
        self.assertEqual(r["precision"], 0.0)

    def test_exception_returns_safe_defaults(self):
        with mock.patch("pandas.read_sql", side_effect=Exception("error")):
            r = _compute_precision(_MockConn(), _cutoff())
        self.assertIsNone(r["precision"])


# ─────────────────────────────────────────────────────────────────────────────
# Repeat offenders
# ─────────────────────────────────────────────────────────────────────────────

class TestRepeatOffenders(unittest.TestCase):

    def test_finds_repeat_offenders(self):
        df = pd.DataFrame({
            "job_name":   ["Daily_ETL", "Report_Refresh"],
            "issue_type": ["job_slowdown", "contention_lock_blocking"],
            "count":      [7, 5],
            "last_fired": [datetime.utcnow(), datetime.utcnow()],
        })
        with _patch_read_sql(df):
            offenders = _compute_repeat_offenders(_MockConn(), _cutoff())
        self.assertEqual(len(offenders), 2)
        jobs = [o["job_name"] for o in offenders]
        self.assertIn("Daily_ETL", jobs)

    def test_empty_table_returns_empty_list(self):
        cols = pd.DataFrame(columns=["job_name", "issue_type", "count", "last_fired"])
        with _patch_read_sql(cols):
            offenders = _compute_repeat_offenders(_MockConn(), _cutoff())
        self.assertEqual(offenders, [])

    def test_exception_returns_empty_list(self):
        with mock.patch("pandas.read_sql", side_effect=Exception("error")):
            offenders = _compute_repeat_offenders(_MockConn(), _cutoff())
        self.assertEqual(offenders, [])


# ─────────────────────────────────────────────────────────────────────────────
# Detector activity
# ─────────────────────────────────────────────────────────────────────────────

class TestDetectorActivity(unittest.TestCase):

    def test_returns_count_per_type(self):
        df = pd.DataFrame({
            "issue_type": ["job_slowdown", "deadlock"],
            "cnt":        [12, 2],
        })
        with _patch_read_sql(df):
            activity = _compute_detector_activity(_MockConn(), _cutoff())
        self.assertEqual(activity["job_slowdown"], 12)
        self.assertEqual(activity["deadlock"], 2)

    def test_missing_type_defaults_to_zero(self):
        df = pd.DataFrame({
            "issue_type": ["job_slowdown"],
            "cnt":        [5],
        })
        with _patch_read_sql(df):
            activity = _compute_detector_activity(_MockConn(), _cutoff())
        # All other types should default to 0
        self.assertEqual(activity.get("cdc_log_pressure", 0), 0)
        self.assertEqual(activity.get("cpu_pressure", 0), 0)

    def test_all_known_types_present_in_output(self):
        with _patch_read_sql(pd.DataFrame({"issue_type": [], "cnt": []})):
            activity = _compute_detector_activity(_MockConn(), _cutoff())
        for t in _ALL_ISSUE_TYPES:
            self.assertIn(t, activity)

    def test_exception_returns_zeros(self):
        with mock.patch("pandas.read_sql", side_effect=Exception("error")):
            activity = _compute_detector_activity(_MockConn(), _cutoff())
        for t in _ALL_ISSUE_TYPES:
            self.assertEqual(activity[t], 0)


# ─────────────────────────────────────────────────────────────────────────────
# compute_quality_report — full integration (mocked DB)
# ─────────────────────────────────────────────────────────────────────────────

class TestComputeQualityReport(unittest.TestCase):

    def _mock_all_tables_exist(self):
        """Patch _table_exists to return True for all tables."""
        return mock.patch(
            "AI_SQL_Analyzer.quality.metrics._table_exists",
            return_value=True,
        )

    def _mock_all_tables_missing(self):
        return mock.patch(
            "AI_SQL_Analyzer.quality.metrics._table_exists",
            return_value=False,
        )

    def test_returns_required_keys(self):
        required_keys = {
            "lookback_days", "generated_at",
            "suppression_rate", "suppressed_count", "fired_count", "total_evaluated",
            "mean_confidence", "confidence_by_type",
            "precision", "true_positive_count", "false_positive_count", "feedback_count",
            "repeat_offenders",
            "detector_activity", "inactive_detectors",
            "alert_quality_table_exists", "incidents_table_exists",
        }
        empty_df = pd.DataFrame()

        with self._mock_all_tables_exist():
            with mock.patch("pandas.read_sql", return_value=empty_df):
                r = compute_quality_report(_MockConn(), lookback_days=7)

        for key in required_keys:
            self.assertIn(key, r, f"Missing key: {key}")

    def test_lookback_days_reflected_in_output(self):
        with self._mock_all_tables_missing():
            with mock.patch("pandas.read_sql", return_value=pd.DataFrame()):
                r = compute_quality_report(_MockConn(), lookback_days=14)
        self.assertEqual(r["lookback_days"], 14)

    def test_no_tables_returns_all_none_or_empty(self):
        with self._mock_all_tables_missing():
            r = compute_quality_report(_MockConn(), lookback_days=30)

        self.assertIsNone(r["suppression_rate"])
        self.assertIsNone(r["precision"])
        self.assertEqual(r["repeat_offenders"], [])
        self.assertFalse(r["alert_quality_table_exists"])

    def test_inactive_detectors_flagged(self):
        """All detectors with zero activity appear in inactive_detectors."""
        with self._mock_all_tables_exist():
            with mock.patch("pandas.read_sql", return_value=pd.DataFrame()):
                r = compute_quality_report(_MockConn(), lookback_days=30)

        for t in _ALL_ISSUE_TYPES:
            self.assertIn(t, r["inactive_detectors"])

    def test_active_detector_not_in_inactive(self):
        activity_df = pd.DataFrame({
            "issue_type": ["job_slowdown"],
            "cnt":        [5],
        })

        def _side_effect(*args, **kwargs):
            sql = args[0] if args else ""
            if "issue_type" in sql and "cnt" in sql:
                return activity_df
            return pd.DataFrame()

        with self._mock_all_tables_exist():
            with mock.patch("pandas.read_sql", side_effect=_side_effect):
                r = compute_quality_report(_MockConn(), lookback_days=30)

        # job_slowdown has activity — should NOT be in inactive list
        self.assertNotIn("job_slowdown", r["inactive_detectors"])


if __name__ == "__main__":
    unittest.main()
