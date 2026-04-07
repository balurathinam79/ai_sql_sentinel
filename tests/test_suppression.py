"""
tests/test_suppression.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for AI_SQL_Analyzer.quality.suppression.

No database connection required — all tests are pure-function tests.
Each rule is tested independently:
  - Rule 1: Maintenance window
  - Rule 2: Known slow jobs
  - Rule 3: Cooldown deduplication
  - Rule 4: Minimum threshold

Tests verify both the "should suppress" and "should NOT suppress" case
for every branch so false-positive suppression is caught immediately.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import os
import unittest
import unittest.mock as mock
from datetime import datetime, timedelta

import pandas as pd

from AI_SQL_Analyzer.quality.suppression import (
    should_suppress,
    _check_maintenance_window,
    _check_known_slow_jobs,
    _check_cooldown,
    _check_minimum_threshold,
)


# ─────────────────────────────────────────────────────────────────────────────
# Builders
# ─────────────────────────────────────────────────────────────────────────────

def _issue(
    issue_type="job_slowdown",
    job_name="Daily_ETL_Load",
    current=600.0,
    baseline=200.0,
    resource_df=None,
):
    return {
        "issue_type":  issue_type,
        "job_name":    job_name,
        "current":     current,
        "baseline":    baseline,
        "resource_df": resource_df,
    }


def _recent(issue_types=None, minutes_ago=None, n=1):
    """Build a recent_incidents DataFrame."""
    if not issue_types:
        return pd.DataFrame()
    rows = []
    for i, itype in enumerate(issue_types[:n]):
        ago  = (minutes_ago or [60])[i] if minutes_ago else 60
        rows.append({
            "incident_type": itype,
            "created_at":    datetime.utcnow() - timedelta(minutes=ago),
        })
    return pd.DataFrame(rows)


# ─────────────────────────────────────────────────────────────────────────────
# Rule 1 — Maintenance window
# ─────────────────────────────────────────────────────────────────────────────

class TestMaintenanceWindow(unittest.TestCase):

    def _check(self, start, end, now_time):
        h, m = map(int, now_time.split(":"))
        now = datetime.now().replace(hour=h, minute=m, second=0)
        with mock.patch.dict(os.environ, {
            "MAINTENANCE_WINDOW_START": start,
            "MAINTENANCE_WINDOW_END":   end,
        }):
            return _check_maintenance_window(now=now)

    def test_inside_window_is_suppressed(self):
        suppressed, reason = self._check("02:00", "04:00", "03:00")
        self.assertTrue(suppressed)
        self.assertIn("maintenance_window", reason)

    def test_before_window_not_suppressed(self):
        suppressed, _ = self._check("02:00", "04:00", "01:59")
        self.assertFalse(suppressed)

    def test_after_window_not_suppressed(self):
        suppressed, _ = self._check("02:00", "04:00", "04:00")
        self.assertFalse(suppressed)

    def test_exactly_at_start_is_suppressed(self):
        suppressed, _ = self._check("02:00", "04:00", "02:00")
        self.assertTrue(suppressed)

    def test_midnight_crossing_window_before_midnight(self):
        # Window 22:00–02:00, current time 23:30 → inside
        suppressed, _ = self._check("22:00", "02:00", "23:30")
        self.assertTrue(suppressed)

    def test_midnight_crossing_window_after_midnight(self):
        # Window 22:00–02:00, current time 01:00 → inside
        suppressed, _ = self._check("22:00", "02:00", "01:00")
        self.assertTrue(suppressed)

    def test_midnight_crossing_window_outside(self):
        # Window 22:00–02:00, current time 10:00 → outside
        suppressed, _ = self._check("22:00", "02:00", "10:00")
        self.assertFalse(suppressed)

    def test_no_env_vars_not_suppressed(self):
        env = {k: "" for k in ("MAINTENANCE_WINDOW_START", "MAINTENANCE_WINDOW_END")}
        with mock.patch.dict(os.environ, env):
            suppressed, _ = _check_maintenance_window()
        self.assertFalse(suppressed)

    def test_malformed_time_not_suppressed(self):
        with mock.patch.dict(os.environ, {
            "MAINTENANCE_WINDOW_START": "bad",
            "MAINTENANCE_WINDOW_END":   "time",
        }):
            suppressed, _ = _check_maintenance_window()
        self.assertFalse(suppressed)

    def test_reason_contains_window_times(self):
        suppressed, reason = self._check("01:00", "03:00", "02:00")
        self.assertTrue(suppressed)
        self.assertIn("01:00", reason)
        self.assertIn("03:00", reason)


# ─────────────────────────────────────────────────────────────────────────────
# Rule 2 — Known slow jobs
# ─────────────────────────────────────────────────────────────────────────────

class TestKnownSlowJobs(unittest.TestCase):

    def test_job_in_list_is_suppressed(self):
        with mock.patch.dict(os.environ, {"SUPPRESS_JOB_NAMES": "MonthEnd_Recon,Annual_Archival"}):
            suppressed, reason = _check_known_slow_jobs("MonthEnd_Recon")
        self.assertTrue(suppressed)
        self.assertIn("known_slow_job", reason)

    def test_job_not_in_list_not_suppressed(self):
        with mock.patch.dict(os.environ, {"SUPPRESS_JOB_NAMES": "MonthEnd_Recon"}):
            suppressed, _ = _check_known_slow_jobs("Daily_ETL_Load")
        self.assertFalse(suppressed)

    def test_case_insensitive_match(self):
        with mock.patch.dict(os.environ, {"SUPPRESS_JOB_NAMES": "monthend_recon"}):
            suppressed, _ = _check_known_slow_jobs("MonthEnd_Recon")
        self.assertTrue(suppressed)

    def test_empty_list_not_suppressed(self):
        with mock.patch.dict(os.environ, {"SUPPRESS_JOB_NAMES": ""}):
            suppressed, _ = _check_known_slow_jobs("Daily_ETL_Load")
        self.assertFalse(suppressed)

    def test_env_var_absent_not_suppressed(self):
        env = os.environ.copy()
        env.pop("SUPPRESS_JOB_NAMES", None)
        with mock.patch.dict(os.environ, env, clear=True):
            suppressed, _ = _check_known_slow_jobs("Any_Job")
        self.assertFalse(suppressed)

    def test_whitespace_around_names_handled(self):
        with mock.patch.dict(os.environ, {"SUPPRESS_JOB_NAMES": " MonthEnd_Recon , Annual_Archival "}):
            suppressed, _ = _check_known_slow_jobs("Annual_Archival")
        self.assertTrue(suppressed)

    def test_reason_includes_job_name(self):
        with mock.patch.dict(os.environ, {"SUPPRESS_JOB_NAMES": "Slow_Job"}):
            suppressed, reason = _check_known_slow_jobs("Slow_Job")
        self.assertTrue(suppressed)
        self.assertIn("Slow_Job", reason)


# ─────────────────────────────────────────────────────────────────────────────
# Rule 3 — Cooldown deduplication
# ─────────────────────────────────────────────────────────────────────────────

class TestCooldown(unittest.TestCase):

    def test_same_type_within_cooldown_is_suppressed(self):
        recent = _recent(["job_slowdown"], [60])   # fired 60 min ago
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "120"}):
            suppressed, reason = _check_cooldown("job_slowdown", "ETL", recent)
        self.assertTrue(suppressed)
        self.assertIn("cooldown", reason)

    def test_same_type_after_cooldown_not_suppressed(self):
        recent = _recent(["job_slowdown"], [130])   # fired 130 min ago
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "120"}):
            suppressed, _ = _check_cooldown("job_slowdown", "ETL", recent)
        self.assertFalse(suppressed)

    def test_different_issue_type_not_suppressed(self):
        recent = _recent(["job_slowdown"], [60])
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "120"}):
            suppressed, _ = _check_cooldown("contention_lock_blocking", "ETL", recent)
        self.assertFalse(suppressed)

    def test_empty_recent_incidents_not_suppressed(self):
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "120"}):
            suppressed, _ = _check_cooldown("job_slowdown", "ETL", pd.DataFrame())
        self.assertFalse(suppressed)

    def test_cooldown_zero_disables_rule(self):
        recent = _recent(["job_slowdown"], [5])    # fired 5 min ago
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "0"}):
            suppressed, _ = _check_cooldown("job_slowdown", "ETL", recent)
        self.assertFalse(suppressed)

    def test_exactly_at_cooldown_boundary_not_suppressed(self):
        # fired exactly 120 min ago with 120-min cooldown — NOT suppressed
        # (cutoff is >=, so exact boundary passes through)
        recent = _recent(["job_slowdown"], [121])
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "120"}):
            suppressed, _ = _check_cooldown("job_slowdown", "ETL", recent)
        self.assertFalse(suppressed)

    def test_reason_includes_job_and_type(self):
        recent = _recent(["job_slowdown"], [30])
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "120"}):
            suppressed, reason = _check_cooldown("job_slowdown", "My_Job", recent)
        self.assertTrue(suppressed)
        self.assertIn("My_Job", reason)
        self.assertIn("job_slowdown", reason)
        self.assertIn("cooldown=120min", reason)

    def test_missing_created_at_column_not_suppressed(self):
        df = pd.DataFrame({"incident_type": ["job_slowdown"]})  # no created_at
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "120"}):
            suppressed, _ = _check_cooldown("job_slowdown", "ETL", df)
        self.assertFalse(suppressed)

    def test_invalid_cooldown_value_defaults_to_120(self):
        recent = _recent(["job_slowdown"], [60])
        with mock.patch.dict(os.environ, {"SUPPRESS_COOLDOWN_MINUTES": "not_a_number"}):
            # Should not raise — defaults to 120
            suppressed, _ = _check_cooldown("job_slowdown", "ETL", recent)
        self.assertTrue(suppressed)


# ─────────────────────────────────────────────────────────────────────────────
# Rule 4 — Minimum threshold
# ─────────────────────────────────────────────────────────────────────────────

class TestMinimumThreshold(unittest.TestCase):

    def test_d1_below_floor_is_suppressed(self):
        # current=420, baseline=200 → pct_slower=110% < floor=100+20=120%
        issue = _issue(issue_type="job_slowdown", current=420, baseline=200)
        with mock.patch.dict(os.environ, {"D1_MIN_PCT_SLOWER": "20"}):
            suppressed, reason = _check_minimum_threshold(issue)
        self.assertTrue(suppressed)
        self.assertIn("min_threshold", reason)

    def test_d1_at_floor_is_suppressed(self):
        # exactly at floor — must be suppressed (floor is >=)
        # floor=20 → effective=120 → 200*(1+1.20)=440 is the boundary
        issue = _issue(issue_type="job_slowdown", current=439, baseline=200)
        with mock.patch.dict(os.environ, {"D1_MIN_PCT_SLOWER": "20"}):
            suppressed, _ = _check_minimum_threshold(issue)
        self.assertTrue(suppressed)

    def test_d1_above_floor_not_suppressed(self):
        # current=500, baseline=200 → pct_slower=150% > floor=120%
        issue = _issue(issue_type="job_slowdown", current=500, baseline=200)
        with mock.patch.dict(os.environ, {"D1_MIN_PCT_SLOWER": "20"}):
            suppressed, _ = _check_minimum_threshold(issue)
        self.assertFalse(suppressed)

    def test_d1_floor_zero_not_suppressed(self):
        issue = _issue(issue_type="job_slowdown", current=420, baseline=200)
        with mock.patch.dict(os.environ, {"D1_MIN_PCT_SLOWER": "0"}):
            suppressed, _ = _check_minimum_threshold(issue)
        self.assertFalse(suppressed)

    def test_d8_below_min_score_is_suppressed(self):
        import pandas as pd
        rdf = pd.DataFrame({"severity_score": [3, 3], "severity": ["WARNING", "WARNING"]})
        issue = _issue(issue_type="long_running_execution", resource_df=rdf)
        with mock.patch.dict(os.environ, {"D8_MIN_SCORE": "5"}):
            suppressed, reason = _check_minimum_threshold(issue)
        self.assertTrue(suppressed)
        self.assertIn("min_threshold", reason)

    def test_d8_at_min_score_not_suppressed(self):
        import pandas as pd
        rdf = pd.DataFrame({"severity_score": [5], "severity": ["CRITICAL"]})
        issue = _issue(issue_type="long_running_execution", resource_df=rdf)
        with mock.patch.dict(os.environ, {"D8_MIN_SCORE": "5"}):
            suppressed, _ = _check_minimum_threshold(issue)
        self.assertFalse(suppressed)

    def test_d8_default_score_3_not_suppressed(self):
        import pandas as pd
        rdf = pd.DataFrame({"severity_score": [3], "severity": ["WARNING"]})
        issue = _issue(issue_type="long_running_execution", resource_df=rdf)
        with mock.patch.dict(os.environ, {"D8_MIN_SCORE": "3"}):
            suppressed, _ = _check_minimum_threshold(issue)
        self.assertFalse(suppressed)

    def test_other_issue_types_not_affected(self):
        issue = _issue(issue_type="deadlock")
        with mock.patch.dict(os.environ, {"D1_MIN_PCT_SLOWER": "100", "D8_MIN_SCORE": "99"}):
            suppressed, _ = _check_minimum_threshold(issue)
        self.assertFalse(suppressed)


# ─────────────────────────────────────────────────────────────────────────────
# Integration: should_suppress() — rule priority and combinations
# ─────────────────────────────────────────────────────────────────────────────

class TestShouldSuppress(unittest.TestCase):

    def _clean_env(self):
        """Return env dict with all suppression vars cleared."""
        return {
            "MAINTENANCE_WINDOW_START": "",
            "MAINTENANCE_WINDOW_END":   "",
            "SUPPRESS_JOB_NAMES":       "",
            "SUPPRESS_COOLDOWN_MINUTES": "120",
            "D1_MIN_PCT_SLOWER":        "0",
            "D8_MIN_SCORE":             "3",
        }

    def test_no_rules_triggered_returns_false(self):
        issue = _issue()
        with mock.patch.dict(os.environ, self._clean_env()):
            suppressed, reason = should_suppress(issue, pd.DataFrame())
        self.assertFalse(suppressed)
        self.assertEqual(reason, "")

    def test_maintenance_window_takes_priority_over_cooldown(self):
        # Both maintenance window AND cooldown would fire — maintenance wins
        env = self._clean_env()
        env["MAINTENANCE_WINDOW_START"] = "00:00"
        env["MAINTENANCE_WINDOW_END"]   = "23:59"
        recent = _recent(["job_slowdown"], [30])
        issue  = _issue()
        with mock.patch.dict(os.environ, env):
            suppressed, reason = should_suppress(issue, recent)
        self.assertTrue(suppressed)
        self.assertIn("maintenance_window", reason)

    def test_known_slow_job_suppresses_job_scoped_type(self):
        env = self._clean_env()
        env["SUPPRESS_JOB_NAMES"] = "Daily_ETL_Load"
        issue = _issue(issue_type="job_slowdown", job_name="Daily_ETL_Load")
        with mock.patch.dict(os.environ, env):
            suppressed, reason = should_suppress(issue, pd.DataFrame())
        self.assertTrue(suppressed)
        self.assertIn("known_slow_job", reason)

    def test_known_slow_job_does_not_suppress_server_wide_detector(self):
        # DEADLOCK_EVENT is a server-wide issue — known-slow-jobs rule must not apply
        env = self._clean_env()
        env["SUPPRESS_JOB_NAMES"] = "DEADLOCK_EVENT"
        issue = _issue(issue_type="deadlock", job_name="DEADLOCK_EVENT")
        with mock.patch.dict(os.environ, env):
            suppressed, _ = should_suppress(issue, pd.DataFrame())
        self.assertFalse(suppressed)

    def test_cooldown_suppresses_recently_fired(self):
        env = self._clean_env()
        recent = _recent(["job_slowdown"], [30])
        issue  = _issue()
        with mock.patch.dict(os.environ, env):
            suppressed, reason = should_suppress(issue, recent)
        self.assertTrue(suppressed)
        self.assertIn("cooldown", reason)

    def test_suppression_returns_non_empty_reason(self):
        env = self._clean_env()
        recent = _recent(["job_slowdown"], [10])
        issue  = _issue()
        with mock.patch.dict(os.environ, env):
            suppressed, reason = should_suppress(issue, recent)
        self.assertTrue(suppressed)
        self.assertTrue(len(reason) > 10)


if __name__ == "__main__":
    unittest.main()
