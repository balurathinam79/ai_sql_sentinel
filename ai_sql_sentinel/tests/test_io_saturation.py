"""
tests/test_io_saturation.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for Detector 11: Storage I/O Saturation.
No database connection required.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
import pandas as pd

from AI_SQL_Analyzer.detectors.io_saturation import (
    detect_io_saturation_pattern,
    build_io_saturation_description,
    READ_STALL_MS_THRESHOLD,
    WRITE_STALL_MS_THRESHOLD,
    PAGEIOLATCH_WAITER_THRESHOLD,
    MIN_IO_COUNT,
)


def _file_stats_df(read_stalls=None, write_stalls=None, db_names=None):
    n = max(len(read_stalls or [1]), len(write_stalls or [1]))
    rs = (read_stalls or [5.0]*n)[:n]
    ws = (write_stalls or [5.0]*n)[:n]
    return pd.DataFrame({
        "database_name":      (db_names or ["OpsInsights"]*n)[:n],
        "physical_name":      [f"C:\\Data\\DB_{i}.mdf" for i in range(n)],
        "logical_name":       [f"DB_data{i}" for i in range(n)],
        "avg_read_stall_ms":  rs,
        "avg_write_stall_ms": ws,
        "avg_total_stall_ms": [(r+w)/2 for r,w in zip(rs,ws)],
        "num_of_reads":       [10_000]*n,
        "num_of_writes":      [5_000]*n,
        "io_stall_read_ms":   [r*10_000 for r in rs],
        "io_stall_write_ms":  [w*5_000 for w in ws],
        "size_mb":            [10_240]*n,
    })


def _empty_file_df():
    return pd.DataFrame(columns=["database_name","physical_name","logical_name",
        "avg_read_stall_ms","avg_write_stall_ms","avg_total_stall_ms",
        "num_of_reads","num_of_writes","io_stall_read_ms","io_stall_write_ms","size_mb"])


def _pageiolatch_df(rows=0):
    if rows == 0:
        return pd.DataFrame(columns=["session_id","wait_type","wait_time",
            "wait_resource","elapsed_ms","logical_reads","login_name","host_name",
            "program_name","database_name"])
    return pd.DataFrame({
        "session_id":    list(range(70, 70+rows)),
        "wait_type":     ["PAGEIOLATCH_EX"]*rows,
        "wait_time":     [2000+i*500 for i in range(rows)],
        "wait_resource": [f"5:1:{i*1000+100}" for i in range(rows)],
        "elapsed_ms":    [45_000]*rows,
        "logical_reads": [250_000]*rows,
        "login_name":    ["user_c3d4e5f6"]*rows,
        "host_name":     ["host_[REDACTED]"]*rows,
        "program_name":  ["ReportServer"]*rows,
        "database_name": ["OpsInsights"]*rows,
    })


class TestConstants(unittest.TestCase):
    def test_read_stall_threshold(self):     self.assertEqual(READ_STALL_MS_THRESHOLD, 20)
    def test_write_stall_threshold(self):    self.assertEqual(WRITE_STALL_MS_THRESHOLD, 20)
    def test_pageiolatch_threshold(self):    self.assertEqual(PAGEIOLATCH_WAITER_THRESHOLD, 5)
    def test_min_io_count(self):             self.assertEqual(MIN_IO_COUNT, 100)


class TestSignalA(unittest.TestCase):
    def test_read_above_threshold_triggers(self):
        df = _file_stats_df(read_stalls=[READ_STALL_MS_THRESHOLD+1])
        self.assertTrue(detect_io_saturation_pattern(df, pd.DataFrame()))
    def test_read_at_threshold_does_not_trigger(self):
        """Threshold is >, not >=."""
        df = _file_stats_df(read_stalls=[READ_STALL_MS_THRESHOLD])
        self.assertFalse(detect_io_saturation_pattern(df, pd.DataFrame()))
    def test_read_below_threshold_false(self):
        df = _file_stats_df(read_stalls=[READ_STALL_MS_THRESHOLD-1])
        self.assertFalse(detect_io_saturation_pattern(df, pd.DataFrame()))
    def test_write_above_threshold_triggers(self):
        df = _file_stats_df(read_stalls=[5.0], write_stalls=[WRITE_STALL_MS_THRESHOLD+1])
        self.assertTrue(detect_io_saturation_pattern(df, pd.DataFrame()))
    def test_write_at_threshold_false(self):
        df = _file_stats_df(read_stalls=[5.0], write_stalls=[WRITE_STALL_MS_THRESHOLD])
        self.assertFalse(detect_io_saturation_pattern(df, pd.DataFrame()))
    def test_multiple_files_one_exceeds(self):
        df = _file_stats_df(read_stalls=[5.0, READ_STALL_MS_THRESHOLD+10, 3.0])
        self.assertTrue(detect_io_saturation_pattern(df, pd.DataFrame()))
    def test_all_healthy_false(self):
        df = _file_stats_df(read_stalls=[3.0, 4.0], write_stalls=[2.0, 3.0])
        self.assertFalse(detect_io_saturation_pattern(df, pd.DataFrame()))
    def test_empty_false(self):
        self.assertFalse(detect_io_saturation_pattern(_empty_file_df(), pd.DataFrame()))
    def test_none_false(self):
        self.assertFalse(detect_io_saturation_pattern(None, pd.DataFrame()))


class TestSignalB(unittest.TestCase):
    def test_at_threshold_triggers(self):
        self.assertTrue(detect_io_saturation_pattern(_empty_file_df(), _pageiolatch_df(rows=PAGEIOLATCH_WAITER_THRESHOLD)))
    def test_above_threshold_triggers(self):
        self.assertTrue(detect_io_saturation_pattern(_empty_file_df(), _pageiolatch_df(rows=PAGEIOLATCH_WAITER_THRESHOLD+3)))
    def test_below_threshold_false(self):
        self.assertFalse(detect_io_saturation_pattern(_empty_file_df(), _pageiolatch_df(rows=PAGEIOLATCH_WAITER_THRESHOLD-1)))
    def test_empty_false(self):
        self.assertFalse(detect_io_saturation_pattern(_empty_file_df(), pd.DataFrame()))
    def test_none_false(self):
        self.assertFalse(detect_io_saturation_pattern(_empty_file_df(), None))


class TestDetectPattern(unittest.TestCase):
    def test_both_none_false(self):   self.assertFalse(detect_io_saturation_pattern(None, None))
    def test_both_empty_false(self):  self.assertFalse(detect_io_saturation_pattern(_empty_file_df(), pd.DataFrame()))
    def test_a_alone_triggers(self):
        f = _file_stats_df(read_stalls=[READ_STALL_MS_THRESHOLD+5])
        self.assertTrue(detect_io_saturation_pattern(f, pd.DataFrame()))
    def test_b_alone_triggers(self):
        self.assertTrue(detect_io_saturation_pattern(_empty_file_df(), _pageiolatch_df(rows=PAGEIOLATCH_WAITER_THRESHOLD)))
    def test_both_triggers(self):
        f = _file_stats_df(read_stalls=[READ_STALL_MS_THRESHOLD+5])
        p = _pageiolatch_df(rows=PAGEIOLATCH_WAITER_THRESHOLD)
        self.assertTrue(detect_io_saturation_pattern(f, p))


class TestBuildDescription(unittest.TestCase):
    def test_both_empty_default(self):
        desc = build_io_saturation_description(_empty_file_df(), pd.DataFrame())
        self.assertIn("saturation", desc.lower())
    def test_stalled_file_in_description(self):
        f = _file_stats_df(read_stalls=[READ_STALL_MS_THRESHOLD+10], db_names=["ReportDB"])
        desc = build_io_saturation_description(f, pd.DataFrame())
        self.assertIn("stall", desc.lower())
    def test_worst_db_in_description(self):
        f = _file_stats_df(read_stalls=[READ_STALL_MS_THRESHOLD+10], db_names=["ReportDB"])
        desc = build_io_saturation_description(f, pd.DataFrame())
        self.assertIn("ReportDB", desc)
    def test_pagelatch_in_description(self):
        desc = build_io_saturation_description(_empty_file_df(), _pageiolatch_df(rows=PAGEIOLATCH_WAITER_THRESHOLD))
        self.assertIn("pageiolatch", desc.lower())
    def test_pipe_separated(self):
        f = _file_stats_df(read_stalls=[READ_STALL_MS_THRESHOLD+5])
        p = _pageiolatch_df(rows=PAGEIOLATCH_WAITER_THRESHOLD)
        self.assertIn("|", build_io_saturation_description(f, p))
    def test_healthy_files_silent(self):
        f = _file_stats_df(read_stalls=[3.0], write_stalls=[2.0])
        desc = build_io_saturation_description(f, pd.DataFrame())
        self.assertEqual(desc, "I/O saturation: no significant findings.")
    def test_none_does_not_raise(self):
        desc = build_io_saturation_description(None, None)
        self.assertIsInstance(desc, str)


if __name__ == "__main__":
    unittest.main(verbosity=2)
