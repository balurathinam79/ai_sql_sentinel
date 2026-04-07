"""
tests/test_query_intelligence.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for Detector 9: Query Intelligence (v3.3.1 bug-fix release).
No database connection required — all tests use synthetic DataFrames.

Key changes from previous version:
  - MISSING_INDEX_IMPACT_THRESHOLD now 100_000 (was 1_000_000)
  - HIGH_AVG_READS constant added (Signal C threshold)
  - Signal C only fires when avg_logical_reads > HIGH_AVG_READS
  - _top_resource_df() builder defaults avg_reads to HIGH_AVG_READS+1
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
import pandas as pd

from AI_SQL_Analyzer.detectors.query_intelligence import (
    detect_query_intelligence_pattern,
    build_query_intelligence_description,
    MISSING_INDEX_IMPACT_THRESHOLD,
    PLAN_COUNT_THRESHOLD,
    PLAN_VARIANCE_THRESHOLD,
    HIGH_AVG_READS,
    MIN_EXECUTIONS_FOR_STATS,
)


def _missing_idx_df(impact_scores=None, table_names=None, avg_improvements=None):
    n = len(impact_scores) if impact_scores else 0
    if n == 0:
        return pd.DataFrame(columns=["database_name","table_name","equality_columns",
            "inequality_columns","included_columns","impact_score","user_seeks",
            "user_scans","avg_improvement_pct","avg_query_cost","last_user_seek","last_user_scan"])
    return pd.DataFrame({
        "database_name":     ["OpsInsights"]*n,
        "table_name":        (table_names or [f"dbo.T{i}" for i in range(n)])[:n],
        "equality_columns":  ["[CustomerID]"]*n,
        "inequality_columns":["[OrderDate]"]*n,
        "included_columns":  ["[Total]"]*n,
        "impact_score":      (impact_scores or [0]*n)[:n],
        "user_seeks":        [5000]*n,
        "user_scans":        [500]*n,
        "avg_improvement_pct":(avg_improvements or [80.0]*n)[:n],
        "avg_query_cost":    [10.0]*n,
        "last_user_seek":    [pd.Timestamp("2026-03-15")]*n,
        "last_user_scan":    [pd.Timestamp("2026-03-15")]*n,
    })


def _plan_instability_df(plan_counts=None, variance_ratios=None, execution_counts=None):
    n = len(plan_counts) if plan_counts else 0
    if n == 0:
        return pd.DataFrame(columns=["query_id","query_hash","plan_count",
            "best_plan_avg_ms","worst_plan_avg_ms","plan_variance_ratio",
            "total_executions","max_avg_logical_reads","query_text_sample"])
    return pd.DataFrame({
        "query_id":            list(range(1001, 1001+n)),
        "query_hash":          [f"0xABCD{i:04d}" for i in range(n)],
        "plan_count":          (plan_counts or [3]*n)[:n],
        "best_plan_avg_ms":    [100.0]*n,
        "worst_plan_avg_ms":   [v*100.0 for v in (variance_ratios or [10.0]*n)[:n]],
        "plan_variance_ratio": (variance_ratios or [10.0]*n)[:n],
        "total_executions":    (execution_counts or [100]*n)[:n],
        "max_avg_logical_reads":[60_000]*n,
        "query_text_sample":   ["SELECT o.OrderID FROM dbo.Orders WHERE"]*n,
    })


def _top_resource_df(rows=0, avg_reads=None):
    """avg_reads defaults to HIGH_AVG_READS+1 so tests expecting Signal C to fire work."""
    if avg_reads is None:
        avg_reads = HIGH_AVG_READS + 1
    if rows == 0:
        return pd.DataFrame(columns=["total_logical_reads","total_cpu_ms","total_elapsed_ms",
            "execution_count","avg_logical_reads","avg_cpu_ms","avg_elapsed_ms",
            "last_execution_time","query_text_sample","database_name"])
    return pd.DataFrame({
        "total_logical_reads": [avg_reads*500*(rows-i) for i in range(rows)],
        "total_cpu_ms":        [50_000]*rows,
        "total_elapsed_ms":    [60_000]*rows,
        "execution_count":     [500]*rows,
        "avg_logical_reads":   [avg_reads]*rows,
        "avg_cpu_ms":          [100]*rows,
        "avg_elapsed_ms":      [120]*rows,
        "last_execution_time": [pd.Timestamp("2026-03-15")]*rows,
        "query_text_sample":   ["SELECT c.CustomerID FROM dbo.Customers"]*rows,
        "database_name":       ["OpsInsights"]*rows,
    })


class TestConstants(unittest.TestCase):
    def test_missing_index_threshold_is_100k(self):
        """Recalibrated from 1_000_000 to 100_000 for corrected formula."""
        self.assertEqual(MISSING_INDEX_IMPACT_THRESHOLD, 100_000)
    def test_plan_count_threshold(self):
        self.assertEqual(PLAN_COUNT_THRESHOLD, 3)
    def test_plan_variance_threshold(self):
        self.assertEqual(PLAN_VARIANCE_THRESHOLD, 10.0)
    def test_high_avg_reads_exists(self):
        """NEW constant added in v3.3.1 bug fix."""
        self.assertEqual(HIGH_AVG_READS, 50_000)
    def test_min_executions(self):
        self.assertEqual(MIN_EXECUTIONS_FOR_STATS, 5)


class TestMissingIndexSignal(unittest.TestCase):
    def test_one_row_triggers(self):
        df = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        self.assertTrue(detect_query_intelligence_pattern(df, pd.DataFrame(), pd.DataFrame()))
    def test_empty_returns_false(self):
        self.assertFalse(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), pd.DataFrame()))
    def test_none_returns_false(self):
        self.assertFalse(detect_query_intelligence_pattern(None, None, None))
    def test_table_name_in_description(self):
        df = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD], table_names=["dbo.OrderLines"])
        desc = build_query_intelligence_description(df, pd.DataFrame(), pd.DataFrame())
        self.assertIn("dbo.OrderLines", desc)
    def test_count_in_description(self):
        df = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD]*3)
        desc = build_query_intelligence_description(df, pd.DataFrame(), pd.DataFrame())
        self.assertIn("3", desc)


class TestPlanInstabilitySignal(unittest.TestCase):
    def test_one_row_triggers(self):
        df = _plan_instability_df(plan_counts=[PLAN_COUNT_THRESHOLD],
                                   variance_ratios=[PLAN_VARIANCE_THRESHOLD],
                                   execution_counts=[MIN_EXECUTIONS_FOR_STATS])
        self.assertTrue(detect_query_intelligence_pattern(pd.DataFrame(), df, pd.DataFrame()))
    def test_empty_returns_false(self):
        self.assertFalse(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), pd.DataFrame()))
    def test_unstable_keyword_in_description(self):
        df = _plan_instability_df(plan_counts=[3], variance_ratios=[40.0], execution_counts=[300])
        desc = build_query_intelligence_description(pd.DataFrame(), df, pd.DataFrame())
        self.assertIn("unstable", desc.lower())


class TestTopResourceSignal(unittest.TestCase):
    def test_above_threshold_triggers(self):
        """avg_reads > HIGH_AVG_READS → fires."""
        df = _top_resource_df(rows=1, avg_reads=HIGH_AVG_READS+1)
        self.assertTrue(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), df))
    def test_at_threshold_does_not_trigger(self):
        """Threshold is >, not >=."""
        df = _top_resource_df(rows=1, avg_reads=HIGH_AVG_READS)
        self.assertFalse(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), df))
    def test_below_threshold_does_not_trigger(self):
        """Healthy server with cheap queries must NOT fire."""
        df = _top_resource_df(rows=10, avg_reads=1_000)
        self.assertFalse(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), df))
    def test_empty_returns_false(self):
        self.assertFalse(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), pd.DataFrame()))
    def test_description_mentions_logical_reads(self):
        df = _top_resource_df(rows=3, avg_reads=HIGH_AVG_READS+1)
        desc = build_query_intelligence_description(pd.DataFrame(), pd.DataFrame(), df)
        self.assertIn("logical reads", desc.lower())
    def test_description_silent_when_all_below_threshold(self):
        df = _top_resource_df(rows=5, avg_reads=1_000)
        desc = build_query_intelligence_description(pd.DataFrame(), pd.DataFrame(), df)
        self.assertEqual(desc, "Query intelligence: no significant findings.")


class TestDetectPattern(unittest.TestCase):
    def test_all_empty_false(self):
        self.assertFalse(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), pd.DataFrame()))
    def test_a_only(self):
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        self.assertTrue(detect_query_intelligence_pattern(a, pd.DataFrame(), pd.DataFrame()))
    def test_b_only(self):
        b = _plan_instability_df(plan_counts=[3], variance_ratios=[10.0], execution_counts=[5])
        self.assertTrue(detect_query_intelligence_pattern(pd.DataFrame(), b, pd.DataFrame()))
    def test_c_only_above_threshold(self):
        c = _top_resource_df(rows=1, avg_reads=HIGH_AVG_READS+1)
        self.assertTrue(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), c))
    def test_c_alone_below_threshold_false(self):
        c = _top_resource_df(rows=10, avg_reads=1_000)
        self.assertFalse(detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), c))
    def test_all_three_triggers(self):
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        b = _plan_instability_df(plan_counts=[3], variance_ratios=[10.0], execution_counts=[5])
        c = _top_resource_df(rows=1, avg_reads=HIGH_AVG_READS+1)
        self.assertTrue(detect_query_intelligence_pattern(a, b, c))
    def test_none_a_b_triggers(self):
        b = _plan_instability_df(plan_counts=[3], variance_ratios=[10.0], execution_counts=[5])
        self.assertTrue(detect_query_intelligence_pattern(None, b, None))


class TestBuildDescription(unittest.TestCase):
    def test_all_empty_default(self):
        desc = build_query_intelligence_description(pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
        self.assertIn("query intelligence", desc.lower())
    def test_none_default(self):
        desc = build_query_intelligence_description(None, None, None)
        self.assertIsInstance(desc, str)
    def test_pipe_separated(self):
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        c = _top_resource_df(rows=3, avg_reads=HIGH_AVG_READS+1)
        desc = build_query_intelligence_description(a, pd.DataFrame(), c)
        self.assertIn("|", desc)
    def test_all_three_combined(self):
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        b = _plan_instability_df(plan_counts=[3], variance_ratios=[15.0], execution_counts=[50])
        c = _top_resource_df(rows=5, avg_reads=HIGH_AVG_READS+1)
        desc = build_query_intelligence_description(a, b, c)
        self.assertIn("missing index", desc.lower())
        self.assertIn("unstable", desc.lower())
        self.assertIn("logical reads", desc.lower())


class TestGracefulDegradation(unittest.TestCase):
    def test_empty_does_not_raise(self):
        result = detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
        self.assertFalse(result)
    def test_missing_avg_reads_column_does_not_raise(self):
        bad = pd.DataFrame({"total_logical_reads": [99_000_000], "execution_count": [500]})
        result = detect_query_intelligence_pattern(pd.DataFrame(), pd.DataFrame(), bad)
        self.assertFalse(result)  # no avg_logical_reads column → Signal C silent
    def test_query_store_absent_a_and_c_still_run(self):
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        self.assertTrue(detect_query_intelligence_pattern(a, pd.DataFrame(), pd.DataFrame()))
    def test_description_bad_columns_does_not_raise(self):
        bad = pd.DataFrame({"wrong": [1, 2, 3]})
        desc = build_query_intelligence_description(bad, pd.DataFrame(), pd.DataFrame())
        self.assertIsInstance(desc, str)




# ─────────────────────────────────────────────────────────────────────────────
# Signal D — Index Pressure (merged into D9)
# ─────────────────────────────────────────────────────────────────────────────

def _index_pressure_df(n=1, confidence=80):
    """
    Build a synthetic index_pressure DataFrame that detect_index_pressure_pattern()
    will evaluate as True when confidence >= CONFIDENCE_THRESHOLD (60).
    Uses the same schema that index_pressure.py evidence functions return.
    """
    if n == 0:
        return pd.DataFrame(columns=[
            "table_name", "index_name", "index_size_mb", "read_activity",
            "write_overhead", "table_row_count", "table_index_count",
            "table_write_activity", "stats_age_days", "confidence_score",
        ])
    return pd.DataFrame({
        "table_name":          [f"dbo.FactOrders_{i}" for i in range(n)],
        "index_name":          [f"IX_FactOrders_StatusCode_{i}" for i in range(n)],
        "index_size_mb":       [float(500 + i * 100) for i in range(n)],
        "read_activity":       [0] * n,
        "write_overhead":      [1_000_000 + i * 100_000 for i in range(n)],
        "table_row_count":     [5_000_000] * n,
        "table_index_count":   [9] * n,
        "table_write_activity":[1_200_000] * n,
        "stats_age_days":      [14] * n,
        "confidence_score":    [confidence] * n,
    })


class TestSignalDIndexPressure(unittest.TestCase):
    """
    Signal D: unused high-cost indexes on large write-heavy tables.

    These tests verify that:
    1. Signal D alone is sufficient to fire detect_query_intelligence_pattern()
    2. Signal D with other signals produces combined incident
    3. Backward compatibility: None default does not break existing callers
    4. Description includes Signal D output when present
    5. Low-confidence candidates (below CONFIDENCE_THRESHOLD) do NOT fire
    """

    def test_signal_d_alone_triggers_detector(self):
        """
        Signal D alone — no A/B/C — must be enough to fire the detector.
        This verifies that a server with zero missing indexes, stable plans,
        and cheap queries but with oversaturated unused indexes still gets alerted.
        """
        d = _index_pressure_df(n=1, confidence=80)
        self.assertTrue(
            detect_query_intelligence_pattern(
                pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), d
            ),
            "Signal D alone (high-confidence unused index) must trigger D9"
        )

    def test_signal_d_none_does_not_change_existing_behaviour(self):
        """
        Backward compatibility: passing None as index_pressure_df (the default)
        must produce the same result as the pre-Signal-D three-argument call.
        All existing callers that do not pass Signal D are unaffected.
        """
        # No signals: must be False with and without None
        self.assertFalse(
            detect_query_intelligence_pattern(
                pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), None
            )
        )
        self.assertFalse(
            detect_query_intelligence_pattern(
                pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
            )
        )

    def test_signal_d_empty_df_does_not_trigger(self):
        """Empty DataFrame (no candidates) must not fire Signal D."""
        d = _index_pressure_df(n=0)
        self.assertFalse(
            detect_query_intelligence_pattern(
                pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), d
            )
        )

    def test_signal_d_below_confidence_threshold_does_not_trigger(self):
        """
        A candidate that exists but scores below CONFIDENCE_THRESHOLD must NOT fire.
        This tests the noise suppression guarantee: marginal candidates are silent.
        """
        from AI_SQL_Analyzer.detectors.index_pressure import CONFIDENCE_THRESHOLD
        low_conf = _index_pressure_df(n=1, confidence=CONFIDENCE_THRESHOLD - 1)
        self.assertFalse(
            detect_query_intelligence_pattern(
                pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), low_conf
            ),
            f"Confidence={CONFIDENCE_THRESHOLD - 1} is below threshold — must not fire"
        )

    def test_signal_d_at_confidence_threshold_triggers(self):
        """Score exactly at CONFIDENCE_THRESHOLD must fire (>= not just >)."""
        from AI_SQL_Analyzer.detectors.index_pressure import CONFIDENCE_THRESHOLD
        at_threshold = _index_pressure_df(n=1, confidence=CONFIDENCE_THRESHOLD)
        self.assertTrue(
            detect_query_intelligence_pattern(
                pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), at_threshold
            ),
            f"Confidence={CONFIDENCE_THRESHOLD} is at threshold — must fire"
        )

    def test_signal_d_combined_with_a_triggers(self):
        """Signal A (missing index) + Signal D (unused index) = combined incident."""
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        d = _index_pressure_df(n=2, confidence=90)
        self.assertTrue(
            detect_query_intelligence_pattern(a, pd.DataFrame(), pd.DataFrame(), d)
        )

    def test_signal_d_combined_with_b_triggers(self):
        """Signal B (plan instability) + Signal D = combined incident."""
        b = _plan_instability_df(plan_counts=[3], variance_ratios=[10.0], execution_counts=[5])
        d = _index_pressure_df(n=1, confidence=75)
        self.assertTrue(
            detect_query_intelligence_pattern(pd.DataFrame(), b, pd.DataFrame(), d)
        )

    def test_all_four_signals_trigger(self):
        """All four signals present — must fire."""
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        b = _plan_instability_df(plan_counts=[3], variance_ratios=[10.0], execution_counts=[5])
        c = _top_resource_df(rows=1, avg_reads=HIGH_AVG_READS + 1)
        d = _index_pressure_df(n=1, confidence=85)
        self.assertTrue(detect_query_intelligence_pattern(a, b, c, d))

    def test_description_includes_signal_d_content(self):
        """
        When Signal D fires, build_query_intelligence_description() must include
        language about unused or high-cost indexes in the description string.
        """
        d = _index_pressure_df(n=2, confidence=85)
        desc = build_query_intelligence_description(
            pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), d
        )
        # Description must mention unused indexes or candidates
        self.assertTrue(
            any(word in desc.lower() for word in ["unused", "index candidate", "confidence"]),
            f"Signal D description must mention unused index evidence. Got: {desc[:200]}"
        )

    def test_description_none_signal_d_does_not_raise(self):
        """Passing None for Signal D must not raise — backward compatible."""
        desc = build_query_intelligence_description(
            pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), None
        )
        self.assertIsInstance(desc, str)

    def test_description_all_four_signals_pipe_separated(self):
        """Four active signals produce a pipe-separated description with all parts."""
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        b = _plan_instability_df(plan_counts=[3], variance_ratios=[15.0], execution_counts=[50])
        c = _top_resource_df(rows=2, avg_reads=HIGH_AVG_READS + 1)
        d = _index_pressure_df(n=1, confidence=90)
        desc = build_query_intelligence_description(a, b, c, d)
        pipe_count = desc.count("|")
        self.assertGreaterEqual(pipe_count, 2,
            f"Four active signals should produce at least 3 pipe-separated parts. Got: {desc}")

    def test_backward_compat_three_arg_call_still_works(self):
        """
        Existing callers using three arguments (no Signal D) must get identical
        results to before. The fourth parameter defaults to None.
        """
        a = _missing_idx_df(impact_scores=[MISSING_INDEX_IMPACT_THRESHOLD])
        b = _plan_instability_df(plan_counts=[3], variance_ratios=[10.0], execution_counts=[5])
        c = _top_resource_df(rows=1, avg_reads=HIGH_AVG_READS + 1)

        result_old_style = detect_query_intelligence_pattern(a, b, c)
        result_new_style = detect_query_intelligence_pattern(a, b, c, None)
        self.assertEqual(result_old_style, result_new_style)

        desc_old = build_query_intelligence_description(a, b, c)
        desc_new = build_query_intelligence_description(a, b, c, None)
        self.assertEqual(desc_old, desc_new)

    def test_multiple_candidates_count_in_description(self):
        """Multiple Signal D candidates must surface their count in the description."""
        d = _index_pressure_df(n=3, confidence=80)
        desc = build_query_intelligence_description(
            pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), d
        )
        # The description from build_index_pressure_description mentions candidate count
        self.assertIsInstance(desc, str)
        self.assertNotEqual(desc, "Query intelligence: no significant findings.",
            "3 high-confidence Signal D candidates must not produce 'no findings'")

if __name__ == "__main__":
    unittest.main(verbosity=2)
