"""
tests/test_pg_maintenance.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for Detectors D12 (pg_table_bloat) and D13 (pg_vacuum_lag).

No database connection required — all evidence DataFrames are constructed
directly from Python. Tests follow the same boundary-condition pattern as
test_tempdb_pressure.py and test_io_saturation.py.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
import pandas as pd

from AI_SQL_Analyzer.detectors.pg_maintenance import (
    # D12
    detect_table_bloat_pattern,
    build_table_bloat_description,
    MIN_TABLE_ROWS,
    MIN_DEAD_PCT,
    MIN_TABLE_SIZE_MB,
    MIN_WRITE_ACTIVITY,
    # D13
    detect_vacuum_lag_pattern,
    build_vacuum_lag_description,
    MIN_ANALYZE_HOURS,
    MIN_MOD_PCT,
    XID_WARN_THRESHOLD,
    XID_CRIT_THRESHOLD,
)


# ── Fixture helpers ───────────────────────────────────────────────────────────

def _bloat_df(rows: int = 1, dead_pct: float = None,
              table_size_mb: float = None,
              write_activity: int = None,
              n_live_tup: int = None) -> pd.DataFrame:
    """
    Build a synthetic table bloat DataFrame that mimics what
    get_pg_table_bloat_evidence() returns after SQL WHERE filtering.
    All rows already pass the four noise-suppression filters — the caller
    sets boundary values to test each threshold independently.
    """
    if rows == 0:
        df = pd.DataFrame(columns=[
            "schema_name", "table_name", "n_dead_tup", "n_live_tup",
            "dead_pct", "table_size_mb", "write_activity",
            "hours_since_vacuum", "last_autovacuum", "last_vacuum",
            "n_tup_hot_upd",
        ])
        df.attrs["bloat_table_count"] = 0
        df.attrs["max_dead_pct"]      = 0.0
        df.attrs["total_bloat_mb"]    = 0.0
        return df

    dp   = dead_pct      if dead_pct      is not None else MIN_DEAD_PCT
    tsz  = table_size_mb if table_size_mb is not None else float(MIN_TABLE_SIZE_MB)
    wa   = write_activity if write_activity is not None else MIN_WRITE_ACTIVITY
    nlive = n_live_tup  if n_live_tup    is not None else MIN_TABLE_ROWS

    df = pd.DataFrame({
        "schema_name":       ["public"] * rows,
        "table_name":        [f"orders_{i}" for i in range(rows)],
        "n_dead_tup":        [int(nlive * dp / 100)] * rows,
        "n_live_tup":        [nlive] * rows,
        "dead_pct":          [dp] * rows,
        "table_size_mb":     [tsz] * rows,
        "write_activity":    [wa] * rows,
        "hours_since_vacuum":[72.0] * rows,
        "last_autovacuum":   [None] * rows,
        "last_vacuum":       [None] * rows,
        "n_tup_hot_upd":     [500] * rows,
    })
    df.attrs["bloat_table_count"] = len(df)
    df.attrs["max_dead_pct"]      = float(df["dead_pct"].max())
    df.attrs["total_bloat_mb"]    = float(df["table_size_mb"].sum())
    return df


def _lag_df(rows: int = 1,
            signal_type: str = "LAG",
            mod_pct: float = None,
            hours_since_analyze: float = None,
            xid_age: int = None,
            severity: str = "WARNING") -> pd.DataFrame:
    """
    Build a synthetic vacuum lag DataFrame that mimics what
    get_pg_vacuum_lag_evidence() assembles from both sub-signals.
    signal_type must be "LAG" or "WRAPAROUND".
    """
    if rows == 0:
        df = pd.DataFrame(columns=[
            "schema_name", "table_name", "signal_type",
            "n_mod_since_analyze", "mod_pct", "hours_since_analyze",
            "table_size_mb", "xid_age", "xids_until_wraparound", "severity",
        ])
        df.attrs["lag_table_count"]     = 0
        df.attrs["wraparound_count"]    = 0
        df.attrs["critical_wraparound"] = 0
        return df

    mp   = mod_pct             if mod_pct             is not None else MIN_MOD_PCT
    hrs  = hours_since_analyze if hours_since_analyze is not None else float(MIN_ANALYZE_HOURS)
    xage = xid_age             if xid_age             is not None else XID_WARN_THRESHOLD

    row_data = {
        "schema_name":          ["public"] * rows,
        "table_name":           [f"events_{i}" for i in range(rows)],
        "signal_type":          [signal_type] * rows,
        "n_mod_since_analyze":  [int(MIN_TABLE_ROWS * mp / 100)] * rows,
        "mod_pct":              [mp] * rows,
        "hours_since_analyze":  [hrs] * rows,
        "table_size_mb":        [200.0] * rows,
        "xid_age":              [xage if signal_type == "WRAPAROUND" else None] * rows,
        "xids_until_wraparound":[max(0, 2_100_000_000 - xage)
                                  if signal_type == "WRAPAROUND" else None] * rows,
        "severity":             [severity] * rows,
    }
    df = pd.DataFrame(row_data)
    df.attrs["lag_table_count"]     = int((df["signal_type"] == "LAG").sum())
    df.attrs["wraparound_count"]    = int((df["signal_type"] == "WRAPAROUND").sum())
    df.attrs["critical_wraparound"] = int(
        ((df["signal_type"] == "WRAPAROUND") & (df["severity"] == "CRITICAL")).sum()
    )
    return df


# ── D12 constant tests ────────────────────────────────────────────────────────

class TestD12Constants(unittest.TestCase):
    def test_min_table_rows(self):    self.assertEqual(MIN_TABLE_ROWS, 50_000)
    def test_min_dead_pct(self):      self.assertEqual(MIN_DEAD_PCT, 20.0)
    def test_min_table_size_mb(self): self.assertEqual(MIN_TABLE_SIZE_MB, 50)
    def test_min_write_activity(self):self.assertEqual(MIN_WRITE_ACTIVITY, 10_000)


# ── D12 detect_table_bloat_pattern ───────────────────────────────────────────

class TestDetectTableBloatPattern(unittest.TestCase):
    """
    detect_table_bloat_pattern returns True for any non-empty DataFrame.
    The SQL WHERE clause pre-applies all four thresholds before Python sees
    the data — so any row present already crossed all thresholds.
    """
    def test_empty_df_returns_false(self):
        self.assertFalse(detect_table_bloat_pattern(_bloat_df(rows=0)))

    def test_none_returns_false(self):
        self.assertFalse(detect_table_bloat_pattern(None))

    def test_one_row_fires(self):
        self.assertTrue(detect_table_bloat_pattern(_bloat_df(rows=1)))

    def test_multiple_rows_fires(self):
        self.assertTrue(detect_table_bloat_pattern(_bloat_df(rows=5)))

    def test_at_exact_dead_pct_threshold_fires(self):
        # Detector fires at dead_pct = MIN_DEAD_PCT (SQL uses >=)
        self.assertTrue(detect_table_bloat_pattern(
            _bloat_df(rows=1, dead_pct=MIN_DEAD_PCT)
        ))

    def test_below_dead_pct_threshold_empty_df(self):
        # SQL WHERE filters these out before returning; empty DataFrame = False
        self.assertFalse(detect_table_bloat_pattern(_bloat_df(rows=0)))

    def test_at_min_table_size_fires(self):
        self.assertTrue(detect_table_bloat_pattern(
            _bloat_df(rows=1, table_size_mb=float(MIN_TABLE_SIZE_MB))
        ))

    def test_at_min_write_activity_fires(self):
        self.assertTrue(detect_table_bloat_pattern(
            _bloat_df(rows=1, write_activity=MIN_WRITE_ACTIVITY)
        ))

    def test_at_min_table_rows_fires(self):
        self.assertTrue(detect_table_bloat_pattern(
            _bloat_df(rows=1, n_live_tup=MIN_TABLE_ROWS)
        ))


# ── D12 build_table_bloat_description ────────────────────────────────────────

class TestBuildTableBloatDescription(unittest.TestCase):
    def test_empty_df_returns_default(self):
        desc = build_table_bloat_description(_bloat_df(rows=0))
        self.assertIn("no significant findings", desc.lower())

    def test_none_returns_default(self):
        desc = build_table_bloat_description(None)
        self.assertIn("no significant findings", desc.lower())

    def test_table_name_in_description(self):
        desc = build_table_bloat_description(_bloat_df(rows=1))
        self.assertIn("orders_0", desc)

    def test_dead_pct_in_description(self):
        desc = build_table_bloat_description(_bloat_df(rows=1, dead_pct=35.5))
        self.assertIn("35.5%", desc)

    def test_count_in_description(self):
        desc = build_table_bloat_description(_bloat_df(rows=3))
        self.assertIn("3", desc)

    def test_vacuum_recommended(self):
        desc = build_table_bloat_description(_bloat_df(rows=1))
        self.assertIn("VACUUM", desc)

    def test_total_size_in_description(self):
        desc = build_table_bloat_description(_bloat_df(rows=2, table_size_mb=500.0))
        self.assertIn("1000", desc)  # 2 × 500 MB total

    def test_write_activity_in_description(self):
        desc = build_table_bloat_description(_bloat_df(rows=1, write_activity=50_000))
        self.assertIn("50,000", desc)


# ── D13 constant tests ────────────────────────────────────────────────────────

class TestD13Constants(unittest.TestCase):
    def test_min_analyze_hours(self):   self.assertEqual(MIN_ANALYZE_HOURS, 48)
    def test_min_mod_pct(self):         self.assertEqual(MIN_MOD_PCT, 10.0)
    def test_xid_warn_threshold(self):  self.assertEqual(XID_WARN_THRESHOLD, 500_000_000)
    def test_xid_crit_threshold(self):  self.assertEqual(XID_CRIT_THRESHOLD, 1_500_000_000)


# ── D13 detect_vacuum_lag_pattern ─────────────────────────────────────────────

class TestDetectVacuumLagPattern(unittest.TestCase):
    def test_empty_df_returns_false(self):
        self.assertFalse(detect_vacuum_lag_pattern(_lag_df(rows=0)))

    def test_none_returns_false(self):
        self.assertFalse(detect_vacuum_lag_pattern(None))

    def test_lag_signal_fires(self):
        self.assertTrue(detect_vacuum_lag_pattern(
            _lag_df(rows=1, signal_type="LAG")
        ))

    def test_wraparound_signal_fires(self):
        self.assertTrue(detect_vacuum_lag_pattern(
            _lag_df(rows=1, signal_type="WRAPAROUND", xid_age=XID_WARN_THRESHOLD)
        ))

    def test_critical_wraparound_fires(self):
        self.assertTrue(detect_vacuum_lag_pattern(
            _lag_df(rows=1, signal_type="WRAPAROUND",
                    xid_age=XID_CRIT_THRESHOLD, severity="CRITICAL")
        ))

    def test_at_xid_warn_threshold_fires(self):
        self.assertTrue(detect_vacuum_lag_pattern(
            _lag_df(rows=1, signal_type="WRAPAROUND", xid_age=XID_WARN_THRESHOLD)
        ))

    def test_at_mod_pct_threshold_fires(self):
        self.assertTrue(detect_vacuum_lag_pattern(
            _lag_df(rows=1, signal_type="LAG", mod_pct=MIN_MOD_PCT)
        ))

    def test_at_analyze_hours_threshold_fires(self):
        self.assertTrue(detect_vacuum_lag_pattern(
            _lag_df(rows=1, signal_type="LAG",
                    hours_since_analyze=float(MIN_ANALYZE_HOURS))
        ))

    def test_multiple_lag_rows_fires(self):
        df = pd.concat([
            _lag_df(rows=1, signal_type="LAG"),
            _lag_df(rows=1, signal_type="LAG"),
        ], ignore_index=True)
        self.assertTrue(detect_vacuum_lag_pattern(df))

    def test_mixed_signals_fires(self):
        df = pd.concat([
            _lag_df(rows=1, signal_type="LAG"),
            _lag_df(rows=1, signal_type="WRAPAROUND",
                    xid_age=XID_WARN_THRESHOLD),
        ], ignore_index=True)
        self.assertTrue(detect_vacuum_lag_pattern(df))


# ── D13 build_vacuum_lag_description ─────────────────────────────────────────

class TestBuildVacuumLagDescription(unittest.TestCase):
    def test_empty_df_returns_default(self):
        desc = build_vacuum_lag_description(_lag_df(rows=0))
        self.assertIn("no significant findings", desc.lower())

    def test_none_returns_default(self):
        desc = build_vacuum_lag_description(None)
        self.assertIn("no significant findings", desc.lower())

    def test_lag_table_name_in_description(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=1, signal_type="LAG")
        )
        self.assertIn("events_0", desc)

    def test_lag_mod_pct_in_description(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=1, signal_type="LAG", mod_pct=25.5)
        )
        self.assertIn("25.5%", desc)

    def test_lag_hours_since_analyze_in_description(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=1, signal_type="LAG", hours_since_analyze=96.0)
        )
        self.assertIn("96", desc)

    def test_lag_statistics_warning_in_description(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=1, signal_type="LAG")
        )
        self.assertIn("stale", desc.lower())

    def test_wraparound_xid_age_in_description(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=1, signal_type="WRAPAROUND",
                    xid_age=XID_WARN_THRESHOLD)
        )
        self.assertIn("500,000,000", desc)

    def test_wraparound_warning_label_in_description(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=1, signal_type="WRAPAROUND",
                    xid_age=XID_WARN_THRESHOLD, severity="WARNING")
        )
        self.assertIn("WARNING", desc)

    def test_critical_wraparound_label_in_description(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=1, signal_type="WRAPAROUND",
                    xid_age=XID_CRIT_THRESHOLD, severity="CRITICAL")
        )
        self.assertIn("CRITICAL", desc)

    def test_vacuum_freeze_recommended_for_wraparound(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=1, signal_type="WRAPAROUND",
                    xid_age=XID_WARN_THRESHOLD)
        )
        self.assertIn("VACUUM FREEZE", desc)

    def test_pipe_separator_for_both_signals(self):
        df = pd.concat([
            _lag_df(rows=1, signal_type="LAG"),
            _lag_df(rows=1, signal_type="WRAPAROUND",
                    xid_age=XID_WARN_THRESHOLD),
        ], ignore_index=True)
        desc = build_vacuum_lag_description(df)
        self.assertIn("|", desc)

    def test_lag_count_in_description(self):
        df = pd.concat([
            _lag_df(rows=1, signal_type="LAG"),
            _lag_df(rows=1, signal_type="LAG"),
        ], ignore_index=True)
        desc = build_vacuum_lag_description(df)
        self.assertIn("2", desc)

    def test_wraparound_count_in_description(self):
        desc = build_vacuum_lag_description(
            _lag_df(rows=3, signal_type="WRAPAROUND",
                    xid_age=XID_WARN_THRESHOLD)
        )
        self.assertIn("3", desc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
