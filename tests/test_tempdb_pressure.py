"""
tests/test_tempdb_pressure.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for Detector 10: tempdb Pressure.
No database connection required.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
import pandas as pd

from AI_SQL_Analyzer.detectors.tempdb_pressure import (
    detect_tempdb_pressure_pattern,
    build_tempdb_pressure_description,
    SESSION_TEMPDB_MB_THRESHOLD,
    VERSION_STORE_MB_CRITICAL,
    PAGELATCH_WAITER_THRESHOLD,
)


def _session_df(rows=0, version_store_mb=0):
    if rows == 0:
        df = pd.DataFrame(columns=["session_id","total_tempdb_mb","internal_obj_mb",
            "user_obj_mb","login_name","host_name","program_name","command",
            "wait_type","elapsed_ms","database_name"])
        df.attrs["version_store_mb"] = version_store_mb
        return df
    df = pd.DataFrame({
        "session_id":      list(range(51, 51+rows)),
        "total_tempdb_mb": [SESSION_TEMPDB_MB_THRESHOLD+100+i*50 for i in range(rows)],
        "internal_obj_mb": [SESSION_TEMPDB_MB_THRESHOLD+50]*rows,
        "user_obj_mb":     [50]*rows,
        "login_name":      ["user_a1b2c3d4"]*rows,
        "host_name":       ["host_[REDACTED]"]*rows,
        "program_name":    ["ETL_Process"]*rows,
        "command":         ["SELECT"]*rows,
        "wait_type":       ["ASYNC_IO_COMPLETION"]*rows,
        "elapsed_ms":      [120_000]*rows,
        "database_name":   ["OpsInsights"]*rows,
    })
    df.attrs["version_store_mb"] = version_store_mb
    return df


def _pagelatch_df(rows=0):
    if rows == 0:
        return pd.DataFrame(columns=["session_id","wait_type","wait_time",
            "wait_resource","elapsed_ms","login_name","host_name","command","database_name"])
    return pd.DataFrame({
        "session_id":    list(range(60, 60+rows)),
        "wait_type":     ["PAGELATCH_EX"]*rows,
        "wait_time":     [500+i*100 for i in range(rows)],
        "wait_resource": ["2:1:1"]*rows,
        "elapsed_ms":    [30_000]*rows,
        "login_name":    ["user_b2c3d4e5"]*rows,
        "host_name":     ["host_[REDACTED]"]*rows,
        "command":       ["INSERT"]*rows,
        "database_name": ["tempdb"]*rows,
    })


class TestConstants(unittest.TestCase):
    def test_session_threshold(self):      self.assertEqual(SESSION_TEMPDB_MB_THRESHOLD, 500)
    def test_version_store_critical(self): self.assertEqual(VERSION_STORE_MB_CRITICAL, 10_000)
    def test_pagelatch_threshold(self):    self.assertEqual(PAGELATCH_WAITER_THRESHOLD, 3)


class TestSignalA(unittest.TestCase):
    def test_session_above_threshold_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(_session_df(rows=1), pd.DataFrame()))
    def test_multiple_sessions_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(_session_df(rows=3), pd.DataFrame()))
    def test_empty_no_version_store_false(self):
        self.assertFalse(detect_tempdb_pressure_pattern(_session_df(rows=0, version_store_mb=0), pd.DataFrame()))
    def test_version_store_critical_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            _session_df(rows=0, version_store_mb=VERSION_STORE_MB_CRITICAL), pd.DataFrame()
        ))
    def test_version_store_below_critical_false(self):
        self.assertFalse(detect_tempdb_pressure_pattern(
            _session_df(rows=0, version_store_mb=VERSION_STORE_MB_CRITICAL-1), pd.DataFrame()
        ))
    def test_none_session_does_not_crash(self):
        self.assertFalse(detect_tempdb_pressure_pattern(None, pd.DataFrame()))


class TestSignalB(unittest.TestCase):
    def test_at_threshold_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(pd.DataFrame(), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD)))
    def test_above_threshold_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(pd.DataFrame(), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD+2)))
    def test_below_threshold_false(self):
        self.assertFalse(detect_tempdb_pressure_pattern(pd.DataFrame(), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD-1)))
    def test_empty_pagelatch_false(self):
        self.assertFalse(detect_tempdb_pressure_pattern(pd.DataFrame(), pd.DataFrame()))
    def test_none_pagelatch_does_not_crash(self):
        self.assertFalse(detect_tempdb_pressure_pattern(pd.DataFrame(), None))


class TestDetectPattern(unittest.TestCase):
    def test_both_none_false(self):   self.assertFalse(detect_tempdb_pressure_pattern(None, None))
    def test_both_empty_false(self):  self.assertFalse(detect_tempdb_pressure_pattern(pd.DataFrame(), pd.DataFrame()))
    def test_a_alone_triggers(self):  self.assertTrue(detect_tempdb_pressure_pattern(_session_df(rows=1), pd.DataFrame()))
    def test_b_alone_triggers(self):  self.assertTrue(detect_tempdb_pressure_pattern(pd.DataFrame(), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD)))
    def test_both_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(_session_df(rows=1), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD)))


class TestBuildDescription(unittest.TestCase):
    def test_both_empty_default(self):
        desc = build_tempdb_pressure_description(pd.DataFrame(), pd.DataFrame())
        self.assertIn("tempdb pressure", desc.lower())
    def test_session_in_description(self):
        desc = build_tempdb_pressure_description(_session_df(rows=2), pd.DataFrame())
        self.assertIn("session", desc.lower())
    def test_version_store_in_description(self):
        desc = build_tempdb_pressure_description(
            _session_df(rows=0, version_store_mb=VERSION_STORE_MB_CRITICAL), pd.DataFrame()
        )
        self.assertIn("version store", desc.lower())
    def test_pagelatch_in_description(self):
        desc = build_tempdb_pressure_description(pd.DataFrame(), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD))
        self.assertIn("pagelatch", desc.lower())
    def test_pipe_separated(self):
        desc = build_tempdb_pressure_description(_session_df(rows=1), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD))
        self.assertIn("|", desc)
    def test_none_does_not_raise(self):
        desc = build_tempdb_pressure_description(None, None)
        self.assertIsInstance(desc, str)


if __name__ == "__main__":
    unittest.main(verbosity=2)
