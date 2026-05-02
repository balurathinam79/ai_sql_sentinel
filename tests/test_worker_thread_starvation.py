"""
tests/test_worker_thread_starvation.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for Detector 16: SQL Server Worker Thread Starvation.
No database connection required — all tests construct DataFrames directly.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
import pandas as pd

from AI_SQL_Analyzer.detectors.worker_thread_starvation import (
    detect_worker_thread_starvation_pattern,
    build_worker_thread_starvation_description,
    THREADPOOL_WAITER_THRESHOLD,
    SAT_WARN_PCT,
    SAT_CRIT_PCT,
    SAT_SCHEDULER_MIN_PCT,
)


# ── DataFrame helpers ──────────────────────────────────────────────────────────

def _waiters_df(
    n: int = 1,
    wait_type: str = "THREADPOOL",
    session_ids: list = None,
    wait_duration_ms: list = None,
    parallel_worker_count: list = None,
    blocking_session_id: list = None,
) -> pd.DataFrame:
    """Build a waiters DataFrame with n rows."""
    if session_ids is None:
        session_ids = list(range(55, 55 + n))
    rows = []
    for i in range(n):
        rows.append({
            "session_id":            session_ids[i] if i < len(session_ids) else 55 + i,
            "wait_duration_ms":      (wait_duration_ms[i] if wait_duration_ms and i < len(wait_duration_ms) else 2000 + i * 500),
            "wait_type":             wait_type,
            "resource_description":  f"threadpool id=0x{i:08x}",
            "status":                None,
            "command":               None,
            "blocking_session_id":   (blocking_session_id[i] if blocking_session_id and i < len(blocking_session_id) else 0),
            "cpu_time":              None,
            "total_elapsed_time":    None,
            "dop":                   None,
            "parallel_worker_count": (parallel_worker_count[i] if parallel_worker_count and i < len(parallel_worker_count) else None),
            "database_name":         "OpsInsights",
            "login_name":            f"user_{i}",
            "host_name":             f"host_{i}",
            "program_name":          "TestApp",
            "sql_text":              f"SELECT {i}",
        })
    return pd.DataFrame(rows)


def _schedulers_df(
    n: int = 4,
    work_queue_counts: list = None,
    sat_pcts: list = None,
    active_workers: list = None,
    current_workers: list = None,
) -> pd.DataFrame:
    """Build a schedulers DataFrame with n VISIBLE ONLINE schedulers."""
    rows = []
    for i in range(n):
        active  = active_workers[i]  if active_workers  and i < len(active_workers)  else 12
        current = current_workers[i] if current_workers and i < len(current_workers) else 16
        wq      = work_queue_counts[i] if work_queue_counts and i < len(work_queue_counts) else 0
        sat     = sat_pcts[i] if sat_pcts and i < len(sat_pcts) else (active / current if current > 0 else 0.0)
        rows.append({
            "scheduler_id":         i,
            "active_workers_count":  active,
            "current_workers_count": current,
            "work_queue_count":      wq,
            "runnable_tasks_count":  0,
            "is_idle":               False,
            "sat_pct":               sat,
            "severity":              "CRITICAL" if sat >= SAT_CRIT_PCT else ("WARNING" if sat >= SAT_WARN_PCT else "OK"),
        })
    return pd.DataFrame(rows)


def _sys_info_df(
    max_workers_count: int = 512,
    scheduler_count: int = 4,
    total_active: int = 48,
    total_associated: int = 64,
) -> pd.DataFrame:
    return pd.DataFrame([{
        "max_workers_count":       max_workers_count,
        "scheduler_count":         scheduler_count,
        "online_scheduler_count":  scheduler_count,
        "total_active_workers":    total_active,
        "total_associated_workers": total_associated,
        "sqlserver_start_time":    "2025-01-01 00:00:00",
    }])


# ── Constants ─────────────────────────────────────────────────────────────────

class TestConstants(unittest.TestCase):
    def test_threadpool_waiter_threshold(self):
        self.assertEqual(THREADPOOL_WAITER_THRESHOLD, 1)

    def test_sat_warn_pct(self):
        self.assertEqual(SAT_WARN_PCT, 0.85)

    def test_sat_crit_pct(self):
        self.assertEqual(SAT_CRIT_PCT, 0.95)

    def test_sat_scheduler_min_pct(self):
        self.assertEqual(SAT_SCHEDULER_MIN_PCT, 0.25)

    def test_crit_greater_than_warn(self):
        self.assertGreater(SAT_CRIT_PCT, SAT_WARN_PCT)

    def test_sat_scheduler_min_pct_range(self):
        """Must be a fraction between 0 and 1."""
        self.assertGreater(SAT_SCHEDULER_MIN_PCT, 0.0)
        self.assertLess(SAT_SCHEDULER_MIN_PCT, 1.0)


# ── detect_worker_thread_starvation_pattern — None and Empty ─────────────────

class TestDetectNoneAndEmpty(unittest.TestCase):
    def test_both_none_returns_false(self):
        self.assertFalse(detect_worker_thread_starvation_pattern(None, None))

    def test_waiters_none_returns_false(self):
        self.assertFalse(detect_worker_thread_starvation_pattern(None, _schedulers_df()))

    def test_schedulers_none_returns_false(self):
        self.assertFalse(detect_worker_thread_starvation_pattern(_waiters_df(), None))

    def test_both_empty_returns_false(self):
        self.assertFalse(detect_worker_thread_starvation_pattern(
            pd.DataFrame(), pd.DataFrame()
        ))

    def test_empty_waiters_returns_false(self):
        self.assertFalse(detect_worker_thread_starvation_pattern(
            pd.DataFrame(), _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        ))

    def test_empty_schedulers_returns_false(self):
        self.assertFalse(detect_worker_thread_starvation_pattern(
            _waiters_df(), pd.DataFrame()
        ))


# ── Signal A — THREADPOOL waiter requirement ──────────────────────────────────

class TestSignalA(unittest.TestCase):
    def test_threadpool_waiter_fires(self):
        sched = _schedulers_df(work_queue_counts=[2, 0, 0, 0])
        self.assertTrue(detect_worker_thread_starvation_pattern(_waiters_df(), sched))

    def test_wrong_wait_type_does_not_fire(self):
        """LCK_M_X waiters must not trigger D16."""
        sched = _schedulers_df(work_queue_counts=[2, 0, 0, 0])
        wrong = _waiters_df(wait_type="LCK_M_X")
        self.assertFalse(detect_worker_thread_starvation_pattern(wrong, sched))

    def test_pageiolatch_does_not_fire(self):
        """PAGEIOLATCH is D11, not D16."""
        sched = _schedulers_df(work_queue_counts=[2, 0, 0, 0])
        wrong = _waiters_df(wait_type="PAGEIOLATCH_EX")
        self.assertFalse(detect_worker_thread_starvation_pattern(wrong, sched))

    def test_multiple_threadpool_waiters_fires(self):
        sched = _schedulers_df(work_queue_counts=[5, 2, 1, 0])
        self.assertTrue(detect_worker_thread_starvation_pattern(
            _waiters_df(n=5), sched
        ))


# ── Signal B — work_queue_count requirement ───────────────────────────────────

class TestSignalB(unittest.TestCase):
    def test_work_queue_zero_does_not_fire(self):
        """Signal A present, but all work_queue_count = 0: must not fire."""
        sched = _schedulers_df(work_queue_counts=[0, 0, 0, 0])
        self.assertFalse(detect_worker_thread_starvation_pattern(_waiters_df(), sched))

    def test_work_queue_one_on_single_scheduler_fires(self):
        sched = _schedulers_df(work_queue_counts=[1, 0, 0, 0])
        self.assertTrue(detect_worker_thread_starvation_pattern(_waiters_df(), sched))

    def test_work_queue_on_multiple_schedulers_fires(self):
        sched = _schedulers_df(work_queue_counts=[3, 2, 1, 0])
        self.assertTrue(detect_worker_thread_starvation_pattern(_waiters_df(), sched))

    def test_null_work_queue_treated_as_zero(self):
        """NaN in work_queue_count must be treated as 0 — fillna(0) expected."""
        sched = _schedulers_df(work_queue_counts=[0, 0, 0, 0])
        sched["work_queue_count"] = float("nan")
        self.assertFalse(detect_worker_thread_starvation_pattern(_waiters_df(), sched))


# ── Both signals required ────────────────────────────────────────────────────

class TestBothSignalsRequired(unittest.TestCase):
    def test_signal_a_only_does_not_fire(self):
        """THREADPOOL waiters without any queue pressure must not fire."""
        sched = _schedulers_df(work_queue_counts=[0, 0, 0, 0])
        self.assertFalse(detect_worker_thread_starvation_pattern(_waiters_df(), sched))

    def test_signal_b_only_does_not_fire(self):
        """Queue pressure without THREADPOOL waiters must not fire."""
        sched = _schedulers_df(work_queue_counts=[5, 3, 2, 1])
        self.assertFalse(detect_worker_thread_starvation_pattern(pd.DataFrame(), sched))

    def test_both_signals_fires(self):
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        self.assertTrue(detect_worker_thread_starvation_pattern(_waiters_df(), sched))

    def test_high_saturation_without_queue_does_not_fire(self):
        """Even critical scheduler saturation alone must not fire without queue."""
        sched = _schedulers_df(
            work_queue_counts=[0, 0, 0, 0],
            active_workers=[15, 15, 15, 15],
            current_workers=[16, 16, 16, 16],
        )
        self.assertFalse(detect_worker_thread_starvation_pattern(_waiters_df(), sched))


# ── Scheduler saturation filtering ───────────────────────────────────────────

class TestSchedulerFiltering(unittest.TestCase):
    def test_zero_current_workers_does_not_crash(self):
        """
        Schedulers with current_workers_count = 0 should not cause division errors.
        sat_pct = 0.0 for such rows (NULLIF handles this in SQL; test the Python layer).
        """
        sched = pd.DataFrame([{
            "scheduler_id": 0,
            "active_workers_count": 0,
            "current_workers_count": 0,
            "work_queue_count": 3,
            "runnable_tasks_count": 0,
            "is_idle": True,
            "sat_pct": 0.0,
            "severity": "OK",
        }])
        # Should not raise and should return True (work_queue_count > 0 + THREADPOOL waiter)
        result = detect_worker_thread_starvation_pattern(_waiters_df(), sched)
        self.assertTrue(result)

    def test_mixed_saturation_levels_fires(self):
        """One saturated scheduler + queue pressure + THREADPOOL waiter fires."""
        sched = _schedulers_df(
            n=4,
            work_queue_counts=[0, 0, 2, 0],
            active_workers=[5, 8, 15, 3],
            current_workers=[16, 16, 16, 16],
        )
        self.assertTrue(detect_worker_thread_starvation_pattern(_waiters_df(), sched))


# ── build_worker_thread_starvation_description ────────────────────────────────

class TestBuildDescriptionNoneAndEmpty(unittest.TestCase):
    def test_both_none_returns_default(self):
        desc = build_worker_thread_starvation_description(None, None)
        self.assertIn("no significant findings", desc)

    def test_both_empty_returns_default(self):
        desc = build_worker_thread_starvation_description(
            pd.DataFrame(), pd.DataFrame()
        )
        self.assertIn("no significant findings", desc)

    def test_returns_string(self):
        self.assertIsInstance(
            build_worker_thread_starvation_description(None, None), str
        )

    def test_no_exception_on_none(self):
        try:
            build_worker_thread_starvation_description(None, None)
        except Exception as e:
            self.fail(f"Raised unexpected exception: {e}")


class TestBuildDescriptionWaiterSection(unittest.TestCase):
    def test_waiter_count_in_description(self):
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(_waiters_df(n=3), sched)
        self.assertIn("3", desc)

    def test_threadpool_keyword_in_description(self):
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(_waiters_df(), sched)
        self.assertIn("THREADPOOL", desc)

    def test_max_wait_in_description(self):
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(
            _waiters_df(wait_duration_ms=[8500]), sched
        )
        self.assertIn("8,500", desc)

    def test_pipe_separated_when_multiple_parts(self):
        sched = _schedulers_df(work_queue_counts=[3, 2, 1, 0])
        desc = build_worker_thread_starvation_description(_waiters_df(), sched)
        self.assertIn("|", desc)


class TestBuildDescriptionSchedulerSection(unittest.TestCase):
    def test_work_queue_count_in_description(self):
        sched = _schedulers_df(work_queue_counts=[5, 3, 0, 0])
        desc = build_worker_thread_starvation_description(_waiters_df(), sched)
        self.assertIn("8", desc)  # total queue = 5+3

    def test_scheduler_count_in_description(self):
        sched = _schedulers_df(n=4, work_queue_counts=[2, 0, 0, 0])
        desc = build_worker_thread_starvation_description(_waiters_df(), sched)
        self.assertIn("4", desc)

    def test_critical_scheduler_count_in_description(self):
        sched = _schedulers_df(
            n=4,
            work_queue_counts=[3, 2, 0, 0],
            active_workers=[15, 15, 5, 5],
            current_workers=[16, 16, 16, 16],
        )
        desc = build_worker_thread_starvation_description(_waiters_df(), sched)
        self.assertIn("critical", desc.lower())


class TestBuildDescriptionSysInfo(unittest.TestCase):
    def test_max_workers_in_description(self):
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(
            _waiters_df(), sched, _sys_info_df(max_workers_count=512)
        )
        self.assertIn("512", desc)

    def test_ceiling_pct_in_description(self):
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(
            _waiters_df(), sched,
            _sys_info_df(max_workers_count=512, total_active=256)
        )
        self.assertIn("50.0%", desc)

    def test_none_sys_info_does_not_raise(self):
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        try:
            build_worker_thread_starvation_description(_waiters_df(), sched, None)
        except Exception as e:
            self.fail(f"Raised unexpected exception with None sys_info: {e}")


class TestBuildDescriptionRootCauseIndicators(unittest.TestCase):
    def test_parallel_fan_out_detected(self):
        """parallel_worker_count > 1 must surface as parallelism indicator."""
        waiters = _waiters_df(n=2, parallel_worker_count=[8, 4])
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(waiters, sched)
        self.assertIn("parallel", desc.lower())

    def test_blocking_indicator_detected(self):
        """blocking_session_id > 0 must surface as blocking chain indicator."""
        waiters = _waiters_df(n=2, blocking_session_id=[72, 72])
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(waiters, sched)
        self.assertIn("blocking", desc.lower())

    def test_no_parallel_when_all_none(self):
        """No parallel indicator when parallel_worker_count is all None."""
        waiters = _waiters_df(n=2, parallel_worker_count=[None, None])
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(waiters, sched)
        # Parallel section should not appear
        self.assertNotIn("fan-out", desc.lower())

    def test_no_blocking_when_all_zero(self):
        """No blocking indicator when all blocking_session_id = 0."""
        waiters = _waiters_df(n=2, blocking_session_id=[0, 0])
        sched = _schedulers_df(work_queue_counts=[3, 0, 0, 0])
        desc = build_worker_thread_starvation_description(waiters, sched)
        self.assertNotIn("Blocking indicator", desc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
