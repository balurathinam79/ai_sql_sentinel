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
    TEMPDB_FILE_PCT_CRITICAL,
    NET_GROWTH_MB_THRESHOLD,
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


def _file_space_df(rows=0, pct_used=None):
    """Signal C: tempdb file at or above TEMPDB_FILE_PCT_CRITICAL."""
    if rows == 0:
        return pd.DataFrame(columns=["file_id","file_name","physical_name",
            "size_mb","used_mb","free_mb","pct_used"])
    pct = pct_used if pct_used is not None else TEMPDB_FILE_PCT_CRITICAL
    return pd.DataFrame({
        "file_id":       list(range(1, 1+rows)),
        "file_name":     [f"tempdev{i}" for i in range(1, 1+rows)],
        "physical_name": [f"C:\\tempdb\\tempdev{i}.ndf" for i in range(1, 1+rows)],
        "size_mb":       [8192]*rows,
        "used_mb":       [int(8192 * pct / 100)]*rows,
        "free_mb":       [int(8192 * (100 - pct) / 100)]*rows,
        "pct_used":      [pct]*rows,
    })


def _net_growth_df(rows=0, net_mb=None):
    """Signal D: sessions accumulating tempdb space >= NET_GROWTH_MB_THRESHOLD."""
    if rows == 0:
        return pd.DataFrame(columns=["session_id","net_tempdb_mb","user_obj_alloc_mb",
            "internal_obj_alloc_mb","login_name","host_name","program_name",
            "session_status","command","wait_type","elapsed_sec","database_name"])
    mb = net_mb if net_mb is not None else NET_GROWTH_MB_THRESHOLD + 50
    return pd.DataFrame({
        "session_id":             list(range(70, 70+rows)),
        "net_tempdb_mb":          [mb]*rows,
        "user_obj_alloc_mb":      [mb]*rows,
        "internal_obj_alloc_mb":  [0]*rows,
        "login_name":             ["user_c3d4e5f6"]*rows,
        "host_name":              ["host_[REDACTED]"]*rows,
        "program_name":           ["ETL_Staging"]*rows,
        "session_status":         ["sleeping"]*rows,
        "command":                ["AWAITING COMMAND"]*rows,
        "wait_type":              [None]*rows,
        "elapsed_sec":            [3600]*rows,
        "database_name":          ["OpsInsights"]*rows,
    })


class TestConstants(unittest.TestCase):
    def test_session_threshold(self):       self.assertEqual(SESSION_TEMPDB_MB_THRESHOLD, 500)
    def test_version_store_critical(self):  self.assertEqual(VERSION_STORE_MB_CRITICAL, 10_000)
    def test_pagelatch_threshold(self):     self.assertEqual(PAGELATCH_WAITER_THRESHOLD, 3)
    def test_file_pct_critical(self):       self.assertEqual(TEMPDB_FILE_PCT_CRITICAL, 85)
    def test_net_growth_threshold(self):    self.assertEqual(NET_GROWTH_MB_THRESHOLD, 100)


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


class TestSignalC(unittest.TestCase):
    """Signal C: tempdb file capacity >= TEMPDB_FILE_PCT_CRITICAL."""

    def test_file_at_critical_pct_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            file_space_df=_file_space_df(rows=1, pct_used=TEMPDB_FILE_PCT_CRITICAL),
        ))

    def test_file_above_critical_pct_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            file_space_df=_file_space_df(rows=1, pct_used=95),
        ))

    def test_file_below_critical_pct_no_fire(self):
        # below threshold — file_space_df should be empty (query filters at DB level)
        self.assertFalse(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            file_space_df=_file_space_df(rows=0),
        ))

    def test_none_file_space_does_not_crash(self):
        self.assertFalse(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(), file_space_df=None,
        ))

    def test_multiple_files_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            file_space_df=_file_space_df(rows=4, pct_used=90),
        ))


class TestSignalD(unittest.TestCase):
    """Signal D: session net accumulation >= NET_GROWTH_MB_THRESHOLD."""

    def test_net_growth_at_threshold_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            net_growth_df=_net_growth_df(rows=1, net_mb=NET_GROWTH_MB_THRESHOLD),
        ))

    def test_net_growth_above_threshold_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            net_growth_df=_net_growth_df(rows=1, net_mb=500),
        ))

    def test_net_growth_empty_no_fire(self):
        # below threshold — net_growth_df should be empty (query filters at DB level)
        self.assertFalse(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            net_growth_df=_net_growth_df(rows=0),
        ))

    def test_none_net_growth_does_not_crash(self):
        self.assertFalse(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(), net_growth_df=None,
        ))

    def test_multiple_sessions_accumulating_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            net_growth_df=_net_growth_df(rows=3, net_mb=200),
        ))


class TestDetectPattern(unittest.TestCase):
    def test_both_none_false(self):   self.assertFalse(detect_tempdb_pressure_pattern(None, None))
    def test_both_empty_false(self):  self.assertFalse(detect_tempdb_pressure_pattern(pd.DataFrame(), pd.DataFrame()))
    def test_a_alone_triggers(self):  self.assertTrue(detect_tempdb_pressure_pattern(_session_df(rows=1), pd.DataFrame()))
    def test_b_alone_triggers(self):  self.assertTrue(detect_tempdb_pressure_pattern(pd.DataFrame(), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD)))
    def test_c_alone_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            file_space_df=_file_space_df(rows=1),
        ))
    def test_d_alone_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            net_growth_df=_net_growth_df(rows=1),
        ))
    def test_both_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(_session_df(rows=1), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD)))
    def test_all_four_triggers(self):
        self.assertTrue(detect_tempdb_pressure_pattern(
            _session_df(rows=1), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD),
            file_space_df=_file_space_df(rows=1),
            net_growth_df=_net_growth_df(rows=1),
        ))
    def test_all_empty_false(self):
        self.assertFalse(detect_tempdb_pressure_pattern(
            pd.DataFrame(), pd.DataFrame(),
            file_space_df=pd.DataFrame(),
            net_growth_df=pd.DataFrame(),
        ))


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

    def test_file_capacity_in_description(self):
        desc = build_tempdb_pressure_description(
            pd.DataFrame(), pd.DataFrame(),
            file_space_df=_file_space_df(rows=1, pct_used=90),
        )
        self.assertIn("capacity", desc.lower())
        self.assertIn("1101", desc)

    def test_net_growth_in_description(self):
        desc = build_tempdb_pressure_description(
            pd.DataFrame(), pd.DataFrame(),
            net_growth_df=_net_growth_df(rows=1, net_mb=250),
        )
        self.assertIn("accumul", desc.lower())

    def test_pipe_separated(self):
        desc = build_tempdb_pressure_description(_session_df(rows=1), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD))
        self.assertIn("|", desc)

    def test_all_four_signals_pipe_separated(self):
        desc = build_tempdb_pressure_description(
            _session_df(rows=1), _pagelatch_df(rows=PAGELATCH_WAITER_THRESHOLD),
            file_space_df=_file_space_df(rows=1),
            net_growth_df=_net_growth_df(rows=1),
        )
        self.assertEqual(desc.count("|"), 3)  # 4 signals = 3 pipe separators

    def test_none_does_not_raise(self):
        desc = build_tempdb_pressure_description(None, None)
        self.assertIsInstance(desc, str)

    def test_none_with_new_signals_does_not_raise(self):
        desc = build_tempdb_pressure_description(None, None, None, None)
        self.assertIsInstance(desc, str)


if __name__ == "__main__":
    unittest.main(verbosity=2)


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
