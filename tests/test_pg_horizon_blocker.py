"""
tests/test_pg_horizon_blocker.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for Detector 15: PostgreSQL Visibility Horizon Blocker.
No database connection required — all tests construct DataFrames directly.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
import pandas as pd

from AI_SQL_Analyzer.detectors.pg_horizon_blocker import (
    detect_pg_horizon_blocker_pattern,
    build_pg_horizon_blocker_description,
    SLOT_XMIN_WARN_THRESHOLD,
    SLOT_CATALOG_XMIN_WARN_THRESHOLD,
    SLOT_WAL_ACTIVE_SUPPRESS_BYTES,
    PREP_XID_WARN_THRESHOLD,
    PREP_AGE_HOURS_WARN,
    MXID_WARN_THRESHOLD,
    MXID_CRIT_THRESHOLD,
)


# ── DataFrame helpers ──────────────────────────────────────────────────────────

def _empty_evidence() -> dict[str, pd.DataFrame]:
    return {
        "stale_slots":      pd.DataFrame(),
        "prepared_xacts":   pd.DataFrame(),
        "mxid_risk_tables": pd.DataFrame(),
        "settings":         pd.DataFrame(),
    }


def _slot_df(
    slot_name: str = "test_slot",
    slot_type: str = "logical",
    active: bool = False,
    xmin_age: int = None,
    catalog_xmin_age: int = None,
    retained_wal_bytes: int = 1_073_741_824,  # 1GB default — does not suppress
    severity: str = "WARNING",
) -> pd.DataFrame:
    return pd.DataFrame([{
        "slot_name":          slot_name,
        "slot_type":          slot_type,
        "database":           "testdb",
        "plugin":             "pgoutput",
        "active":             active,
        "xmin":               None if xmin_age is None else "100",
        "catalog_xmin":       None if catalog_xmin_age is None else "200",
        "xmin_age":           xmin_age,
        "catalog_xmin_age":   catalog_xmin_age,
        "inactive_since":     None,
        "inactive_hours":     None,
        "retained_wal_bytes": retained_wal_bytes,
        "severity":           severity,
    }])


def _prepared_xact_df(
    gid: str = "test_txn",
    xid_age: int = 600_000,
    hours_old: float = 2.0,
    owner: str = "app_user",
    database: str = "testdb",
    severity: str = "WARNING",
) -> pd.DataFrame:
    return pd.DataFrame([{
        "gid":      gid,
        "prepared": None,
        "owner":    owner,
        "database": database,
        "xid":      "12345",
        "xid_age":  xid_age,
        "hours_old": hours_old,
        "severity": severity,
    }])


def _mxid_df(
    table_name: str = "public.orders",
    mxid_age: int = 600_000_000,
    mxids_until_limit: int = 1_500_000_000,
    table_size_mb: float = 1024.0,
    severity: str = "WARNING",
) -> pd.DataFrame:
    schema, _, tbl = table_name.partition(".")
    return pd.DataFrame([{
        "schema_name":        schema or "public",
        "table_name":         tbl or table_name,
        "mxid_age":           mxid_age,
        "mxids_until_limit":  mxids_until_limit,
        "relminmxid":         "5000",
        "table_size_mb":      table_size_mb,
        "severity":           severity,
    }])


def _vac_df_with_wraparound() -> pd.DataFrame:
    """Simulate D13 firing with a WRAPAROUND row."""
    return pd.DataFrame([{
        "signal_type":  "WRAPAROUND",
        "table_name":   "public.events",
        "xid_age":      1_600_000_000,
        "severity":     "CRITICAL",
    }])


def _vac_df_lag_only() -> pd.DataFrame:
    """Simulate D13 firing with LAG only (no WRAPAROUND)."""
    return pd.DataFrame([{
        "signal_type": "LAG",
        "table_name":  "public.sessions",
        "xid_age":     0,
        "severity":    "WARNING",
    }])


def _evidence_with_slot(**kwargs) -> dict[str, pd.DataFrame]:
    ev = _empty_evidence()
    ev["stale_slots"] = _slot_df(**kwargs)
    return ev


def _evidence_with_prep(**kwargs) -> dict[str, pd.DataFrame]:
    ev = _empty_evidence()
    ev["prepared_xacts"] = _prepared_xact_df(**kwargs)
    return ev


def _evidence_with_mxid(**kwargs) -> dict[str, pd.DataFrame]:
    ev = _empty_evidence()
    ev["mxid_risk_tables"] = _mxid_df(**kwargs)
    return ev


# ── Constants ─────────────────────────────────────────────────────────────────

class TestConstants(unittest.TestCase):
    def test_slot_xmin_warn(self):
        self.assertEqual(SLOT_XMIN_WARN_THRESHOLD, 1_000_000)

    def test_slot_catalog_xmin_warn(self):
        self.assertEqual(SLOT_CATALOG_XMIN_WARN_THRESHOLD, 500_000)

    def test_slot_catalog_xmin_tighter_than_xmin(self):
        """catalog_xmin threshold must be tighter (lower) than xmin threshold."""
        self.assertLess(SLOT_CATALOG_XMIN_WARN_THRESHOLD, SLOT_XMIN_WARN_THRESHOLD)

    def test_slot_wal_suppress_bytes(self):
        self.assertEqual(SLOT_WAL_ACTIVE_SUPPRESS_BYTES, 524_288_000)

    def test_prep_xid_warn(self):
        self.assertEqual(PREP_XID_WARN_THRESHOLD, 500_000)

    def test_prep_age_hours(self):
        self.assertEqual(PREP_AGE_HOURS_WARN, 1)

    def test_mxid_warn(self):
        self.assertEqual(MXID_WARN_THRESHOLD, 500_000_000)

    def test_mxid_crit(self):
        self.assertEqual(MXID_CRIT_THRESHOLD, 1_500_000_000)

    def test_mxid_crit_greater_than_warn(self):
        self.assertGreater(MXID_CRIT_THRESHOLD, MXID_WARN_THRESHOLD)


# ── detect_pg_horizon_blocker_pattern ─────────────────────────────────────────

class TestDetectNoneAndEmpty(unittest.TestCase):
    def test_none_evidence_returns_false(self):
        self.assertFalse(detect_pg_horizon_blocker_pattern(None))

    def test_all_empty_returns_false(self):
        self.assertFalse(detect_pg_horizon_blocker_pattern(_empty_evidence()))

    def test_empty_slots_empty_prep_empty_mxid_false(self):
        ev = _empty_evidence()
        ev["stale_slots"]      = pd.DataFrame()
        ev["prepared_xacts"]   = pd.DataFrame()
        ev["mxid_risk_tables"] = pd.DataFrame()
        self.assertFalse(detect_pg_horizon_blocker_pattern(ev))


class TestDetectSignalA(unittest.TestCase):
    def test_stale_slot_fires(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_slot(xmin_age=1_500_000)
        ))

    def test_stale_slot_catalog_xmin_fires(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_slot(catalog_xmin_age=600_000)
        ))

    def test_empty_slots_does_not_fire(self):
        ev = _empty_evidence()
        ev["stale_slots"] = pd.DataFrame()
        self.assertFalse(detect_pg_horizon_blocker_pattern(ev))

    def test_multiple_slots_fires(self):
        ev = _empty_evidence()
        ev["stale_slots"] = pd.concat([
            _slot_df(slot_name="slot_1", xmin_age=1_200_000),
            _slot_df(slot_name="slot_2", xmin_age=900_000),
        ], ignore_index=True)
        self.assertTrue(detect_pg_horizon_blocker_pattern(ev))


class TestDetectSignalB(unittest.TestCase):
    def test_prepared_xact_fires(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_prep(xid_age=600_000, hours_old=2.0)
        ))

    def test_prepared_xact_old_xid_fires(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_prep(xid_age=1_000_000, hours_old=0.5)
        ))

    def test_empty_prepared_xacts_does_not_fire(self):
        ev = _empty_evidence()
        ev["prepared_xacts"] = pd.DataFrame()
        self.assertFalse(detect_pg_horizon_blocker_pattern(ev))


class TestDetectSignalC(unittest.TestCase):
    def test_mxid_risk_fires(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_mxid(mxid_age=600_000_000)
        ))

    def test_mxid_critical_fires(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_mxid(mxid_age=1_800_000_000, severity="CRITICAL")
        ))

    def test_empty_mxid_tables_does_not_fire(self):
        ev = _empty_evidence()
        ev["mxid_risk_tables"] = pd.DataFrame()
        self.assertFalse(detect_pg_horizon_blocker_pattern(ev))


class TestDetectAllSignalsTogether(unittest.TestCase):
    def test_all_three_signals_fire(self):
        ev = {
            "stale_slots":      _slot_df(xmin_age=1_500_000),
            "prepared_xacts":   _prepared_xact_df(xid_age=600_000),
            "mxid_risk_tables": _mxid_df(mxid_age=700_000_000),
            "settings":         pd.DataFrame(),
        }
        self.assertTrue(detect_pg_horizon_blocker_pattern(ev))

    def test_only_signal_a_fires(self):
        ev = _empty_evidence()
        ev["stale_slots"] = _slot_df(xmin_age=1_500_000)
        self.assertTrue(detect_pg_horizon_blocker_pattern(ev))

    def test_only_signal_b_fires(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_prep()
        ))

    def test_only_signal_c_fires(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_mxid()
        ))


class TestDetectD13Correlation(unittest.TestCase):
    """vac_df does not affect the detection bool — only the description severity."""

    def test_with_d13_wraparound_still_returns_true(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_slot(xmin_age=1_500_000),
            vac_df=_vac_df_with_wraparound(),
        ))

    def test_without_d13_still_returns_true(self):
        self.assertTrue(detect_pg_horizon_blocker_pattern(
            _evidence_with_slot(xmin_age=1_500_000),
            vac_df=None,
        ))

    def test_empty_evidence_with_d13_still_false(self):
        """D13 state does not cause D15 to fire when no evidence exists."""
        self.assertFalse(detect_pg_horizon_blocker_pattern(
            _empty_evidence(),
            vac_df=_vac_df_with_wraparound(),
        ))


# ── build_pg_horizon_blocker_description ──────────────────────────────────────

class TestBuildDescriptionNoneAndEmpty(unittest.TestCase):
    def test_none_returns_default(self):
        desc = build_pg_horizon_blocker_description(None)
        self.assertIn("no significant findings", desc)

    def test_all_empty_returns_default(self):
        desc = build_pg_horizon_blocker_description(_empty_evidence())
        self.assertIn("no significant findings", desc)

    def test_returns_string(self):
        self.assertIsInstance(
            build_pg_horizon_blocker_description(_empty_evidence()), str
        )


class TestBuildDescriptionSignalA(unittest.TestCase):
    def test_slot_name_in_description(self):
        ev = _evidence_with_slot(slot_name="replica_slot_1", xmin_age=1_500_000)
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("replica_slot_1", desc)

    def test_signal_a_label_present(self):
        ev = _evidence_with_slot(xmin_age=1_500_000)
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("Signal A", desc)

    def test_xmin_age_in_description(self):
        ev = _evidence_with_slot(xmin_age=1_500_000)
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("xmin_age", desc)

    def test_candidate_action_wording(self):
        """Fix SQL must be framed as candidate action, not immediate command."""
        ev = _evidence_with_slot(xmin_age=1_500_000)
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("Candidate action", desc)

    def test_catalog_xmin_wording(self):
        ev = _evidence_with_slot(catalog_xmin_age=600_000)
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("catalog_xmin", desc)

    def test_count_in_description(self):
        ev = _empty_evidence()
        ev["stale_slots"] = pd.concat([
            _slot_df(slot_name="slot_1", xmin_age=1_500_000),
            _slot_df(slot_name="slot_2", xmin_age=1_200_000),
        ], ignore_index=True)
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("2", desc)

    def test_pipe_separated_when_multiple_signals(self):
        ev = {
            "stale_slots":      _slot_df(xmin_age=1_500_000),
            "prepared_xacts":   _prepared_xact_df(),
            "mxid_risk_tables": pd.DataFrame(),
            "settings":         pd.DataFrame(),
        }
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("|", desc)


class TestBuildDescriptionSignalB(unittest.TestCase):
    def test_gid_in_description(self):
        ev = _evidence_with_prep(gid="xa_txn_12345")
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("xa_txn_12345", desc)

    def test_signal_b_label_present(self):
        desc = build_pg_horizon_blocker_description(_evidence_with_prep())
        self.assertIn("Signal B", desc)

    def test_xid_age_in_description(self):
        ev = _evidence_with_prep(xid_age=750_000)
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("xid_age", desc)

    def test_candidate_action_wording(self):
        """Prepared xact resolution must be framed as candidate action."""
        desc = build_pg_horizon_blocker_description(_evidence_with_prep())
        self.assertIn("Candidate action", desc)

    def test_data_loss_warning_present(self):
        """Description must warn not to resolve without confirming intent."""
        desc = build_pg_horizon_blocker_description(_evidence_with_prep())
        self.assertIn("confirming intent", desc)


class TestBuildDescriptionSignalC(unittest.TestCase):
    def test_table_name_in_description(self):
        ev = _evidence_with_mxid(table_name="public.accounts")
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("accounts", desc)

    def test_signal_c_label_present(self):
        desc = build_pg_horizon_blocker_description(_evidence_with_mxid())
        self.assertIn("Signal C", desc)

    def test_mxid_age_in_description(self):
        ev = _evidence_with_mxid(mxid_age=750_000_000)
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("mxid_age", desc)

    def test_no_direct_alter_table_command(self):
        """
        Signal C description must NOT present ALTER TABLE as an immediate fix.
        It should say 'DBA review' or 'candidate action'.
        """
        desc = build_pg_horizon_blocker_description(_evidence_with_mxid())
        # Must not say "Fix: ALTER TABLE" (direct command framing)
        self.assertNotIn("Fix: ALTER TABLE", desc)
        # Must say candidate/review framing
        self.assertTrue(
            "Candidate" in desc or "DBA review" in desc or "autovacuum" in desc,
            f"Expected candidate/review language in: {desc}"
        )


class TestBuildDescriptionD13Correlation(unittest.TestCase):
    def test_d13_wraparound_adds_critical_prefix(self):
        ev = _evidence_with_slot(xmin_age=1_500_000)
        desc = build_pg_horizon_blocker_description(ev, vac_df=_vac_df_with_wraparound())
        self.assertIn("CRITICAL", desc)
        self.assertIn("D13", desc)

    def test_d13_lag_only_no_critical_prefix(self):
        """LAG-only D13 should not trigger the CRITICAL escalation prefix."""
        ev = _evidence_with_slot(xmin_age=1_500_000)
        desc_with_d13 = build_pg_horizon_blocker_description(ev, vac_df=_vac_df_lag_only())
        desc_without   = build_pg_horizon_blocker_description(ev, vac_df=None)
        # D13 LAG should not prepend the CRITICAL D13 prefix
        self.assertFalse(
            desc_with_d13.startswith("CRITICAL — D13"),
            "LAG-only D13 should not trigger the CRITICAL D13 prefix"
        )
        # Both descriptions should have Signal A content
        self.assertIn("Signal A", desc_with_d13)
        self.assertIn("Signal A", desc_without)

    def test_no_d13_no_critical_prefix(self):
        ev = _evidence_with_slot(xmin_age=1_500_000)
        desc = build_pg_horizon_blocker_description(ev, vac_df=None)
        self.assertFalse(desc.startswith("CRITICAL — D13"))

    def test_d13_empty_df_no_critical_prefix(self):
        ev = _evidence_with_slot(xmin_age=1_500_000)
        desc = build_pg_horizon_blocker_description(ev, vac_df=pd.DataFrame())
        self.assertFalse(desc.startswith("CRITICAL — D13"))


class TestBuildDescriptionRetainsContent(unittest.TestCase):
    def test_no_signal_raises_no_exception(self):
        """All three signals absent — must return default string, not raise."""
        try:
            build_pg_horizon_blocker_description(_empty_evidence())
        except Exception as e:
            self.fail(f"Raised unexpected exception: {e}")

    def test_none_evidence_raises_no_exception(self):
        try:
            build_pg_horizon_blocker_description(None)
        except Exception as e:
            self.fail(f"Raised unexpected exception: {e}")

    def test_all_three_signals_all_appear_in_description(self):
        ev = {
            "stale_slots":      _slot_df(xmin_age=1_500_000),
            "prepared_xacts":   _prepared_xact_df(),
            "mxid_risk_tables": _mxid_df(),
            "settings":         pd.DataFrame(),
        }
        desc = build_pg_horizon_blocker_description(ev)
        self.assertIn("Signal A", desc)
        self.assertIn("Signal B", desc)
        self.assertIn("Signal C", desc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
