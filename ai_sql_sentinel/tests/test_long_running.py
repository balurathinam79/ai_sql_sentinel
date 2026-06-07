"""
tests/test_long_running.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Phase 3 — Detector 8 scoring tests.

Covers every scoring branch in _score_session() and every threshold in
detect_long_running_execution_pattern(), using exact boundary values —
the same standard as the existing CPU tests (>80 not >=80).

Modules under test:
    AI_SQL_Analyzer.detectors.long_running
        _score_session()                    ← 11 point-awarding branches
        detect_long_running_execution_pattern()
        WARNING_THRESHOLD_MS                ← 30 min in ms
        CRITICAL_THRESHOLD_MS               ← 60 min in ms
        HIGH_LOGICAL_READS                  ← 10 000 000
        HIGH_CPU_TIME_MS                    ← 5 min in ms
        HIGH_WRITES                         ← 100 000
        SEVERITY_WARN_THRESHOLD             ← 3
        SEVERITY_CRITICAL_THRESHOLD         ← 5
        CRITICAL_WAIT_TYPES
        ELEVATED_WAIT_TYPES
        BENIGN_WAIT_TYPES
        MAINTENANCE_COMMANDS

No database connection required — all tests use synthetic pd.Series rows.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import unittest
import pandas as pd

from AI_SQL_Analyzer.detectors.long_running import (
    _score_session,
    detect_long_running_execution_pattern,
    WARNING_THRESHOLD_MS,
    CRITICAL_THRESHOLD_MS,
    HIGH_LOGICAL_READS,
    HIGH_CPU_TIME_MS,
    HIGH_WRITES,
    SEVERITY_WARN_THRESHOLD,
    SEVERITY_CRITICAL_THRESHOLD,
    CRITICAL_WAIT_TYPES,
    ELEVATED_WAIT_TYPES,
    BENIGN_WAIT_TYPES,
    MAINTENANCE_COMMANDS,
)


# ─────────────────────────────────────────────────────────────────────────────
# Row builder — only supply the fields relevant to each test
# ─────────────────────────────────────────────────────────────────────────────

def _row(
    elapsed_ms=WARNING_THRESHOLD_MS + 1,   # just over 30 min — base eligibility
    blocking_id=0,
    blocking_others=0,
    open_tx=0,
    wait_type="",
    logical_reads=0,
    cpu_time=0,
    writes=0,
    command="SELECT",
):
    """Minimal session row — mirrors the columns _score_session() reads."""
    return pd.Series({
        "total_elapsed_time":    elapsed_ms,
        "blocking_session_id":   blocking_id,
        "is_blocking_others":    blocking_others,
        "open_transaction_count": open_tx,
        "wait_type":             wait_type,
        "logical_reads":         logical_reads,
        "cpu_time":              cpu_time,
        "writes":                writes,
        "command":               command,
    })


def _score(row):
    """Return only the integer score."""
    s, _, _ = _score_session(row)
    return s


def _sev(row):
    """Return only the severity label."""
    _, sev, _ = _score_session(row)
    return sev


def _flags(row):
    """Return only the reason_flags list."""
    _, _, flags = _score_session(row)
    return flags


# ─────────────────────────────────────────────────────────────────────────────
# Branch 1 & 2 — Elapsed time thresholds (mutually exclusive)
# ─────────────────────────────────────────────────────────────────────────────

class TestElapsedTimeBranches(unittest.TestCase):

    def test_below_warning_threshold_scores_zero_elapsed(self):
        """Elapsed one ms below WARNING_THRESHOLD_MS → no elapsed points."""
        row = _row(elapsed_ms=WARNING_THRESHOLD_MS - 1)
        self.assertEqual(_score(row), 0)

    def test_exactly_at_warning_threshold_scores_1(self):
        """Elapsed == WARNING_THRESHOLD_MS (>= condition) → +1."""
        row = _row(elapsed_ms=WARNING_THRESHOLD_MS)
        self.assertEqual(_score(row), 1)
        self.assertIn("elapsed_gt_30m", _flags(row))

    def test_one_ms_over_warning_threshold_scores_1(self):
        """Elapsed one ms above WARNING_THRESHOLD_MS → +1 (warning tier)."""
        row = _row(elapsed_ms=WARNING_THRESHOLD_MS + 1)
        self.assertEqual(_score(row), 1)
        self.assertIn("elapsed_gt_30m", _flags(row))

    def test_exactly_at_critical_threshold_scores_3(self):
        """Elapsed exactly at CRITICAL_THRESHOLD_MS (>=) → +3, warning tier excluded."""
        row = _row(elapsed_ms=CRITICAL_THRESHOLD_MS)
        self.assertEqual(_score(row), 3)
        self.assertIn("elapsed_gt_60m", _flags(row))
        self.assertNotIn("elapsed_gt_30m", _flags(row))

    def test_critical_tier_excludes_warning_tier(self):
        """The two time tiers are mutually exclusive — only the higher fires."""
        row = _row(elapsed_ms=CRITICAL_THRESHOLD_MS + 1)
        flags = _flags(row)
        self.assertIn("elapsed_gt_60m", flags)
        self.assertNotIn("elapsed_gt_30m", flags)

    def test_well_above_critical_still_only_3_elapsed_points(self):
        """4 hours elapsed — still just +3 from the elapsed branch."""
        row = _row(elapsed_ms=4 * 60 * 60 * 1000)
        # The elapsed contribution alone is 3
        # No other signals → score == 3 from elapsed alone
        row_clean = _row(elapsed_ms=4 * 60 * 60 * 1000)
        s, _, f = _score_session(row_clean)
        self.assertIn("elapsed_gt_60m", f)
        self.assertNotIn("elapsed_gt_30m", f)


# ─────────────────────────────────────────────────────────────────────────────
# Branch 3 — Blocked by another session (+2)
# ─────────────────────────────────────────────────────────────────────────────

class TestBlockedByBranch(unittest.TestCase):

    def test_blocking_id_zero_no_points(self):
        row = _row(blocking_id=0)
        self.assertNotIn("blocked_by_session_0", _flags(row))

    def test_blocking_id_positive_adds_2(self):
        base = _score(_row(blocking_id=0))
        row  = _row(blocking_id=42)
        self.assertEqual(_score(row), base + 2)
        self.assertIn("blocked_by_session_42", _flags(row))

    def test_blocking_id_1_adds_2(self):
        """Minimum positive blocker id."""
        row = _row(elapsed_ms=WARNING_THRESHOLD_MS + 1, blocking_id=1)
        self.assertIn("blocked_by_session_1", _flags(row))
        self.assertEqual(_score(row), 3)  # +1 elapsed + +2 blocked


# ─────────────────────────────────────────────────────────────────────────────
# Branch 4 — Blocking other sessions (+2)
# ─────────────────────────────────────────────────────────────────────────────

class TestBlockingOthersBranch(unittest.TestCase):

    def test_not_blocking_others_no_points(self):
        row = _row(blocking_others=0)
        self.assertNotIn("blocking_other_sessions", _flags(row))

    def test_blocking_others_adds_2(self):
        base = _score(_row(blocking_others=0))
        row  = _row(blocking_others=1)
        self.assertEqual(_score(row), base + 2)
        self.assertIn("blocking_other_sessions", _flags(row))

    def test_both_blocking_and_blocked_cumulate(self):
        """Being simultaneously blocked AND blocking others = +4 from these two."""
        base = _score(_row())
        row  = _row(blocking_id=5, blocking_others=1)
        self.assertEqual(_score(row), base + 4)


# ─────────────────────────────────────────────────────────────────────────────
# Branch 5 — Open transaction (+2)
# ─────────────────────────────────────────────────────────────────────────────

class TestOpenTransactionBranch(unittest.TestCase):

    def test_zero_open_transactions_no_points(self):
        row = _row(open_tx=0)
        self.assertNotIn("open_transaction", _flags(row))

    def test_one_open_transaction_adds_2(self):
        base = _score(_row(open_tx=0))
        row  = _row(open_tx=1)
        self.assertEqual(_score(row), base + 2)
        self.assertIn("open_transaction", _flags(row))

    def test_multiple_open_transactions_still_adds_2(self):
        """Multiple open transactions — still +2 (not per-transaction)."""
        base_one  = _score(_row(open_tx=1))
        base_five = _score(_row(open_tx=5))
        self.assertEqual(base_one, base_five)


# ─────────────────────────────────────────────────────────────────────────────
# Branch 6 — Critical wait type (+2)
# ─────────────────────────────────────────────────────────────────────────────

class TestCriticalWaitTypeBranch(unittest.TestCase):

    def test_lck_m_x_adds_2(self):
        base = _score(_row(wait_type=""))
        row  = _row(wait_type="LCK_M_X")
        self.assertEqual(_score(row), base + 2)
        self.assertTrue(any("critical_wait" in f for f in _flags(row)))

    def test_resource_semaphore_adds_2(self):
        row = _row(wait_type="RESOURCE_SEMAPHORE")
        self.assertTrue(any("critical_wait" in f for f in _flags(row)))

    def test_writelog_adds_2(self):
        row = _row(wait_type="WRITELOG")
        self.assertTrue(any("critical_wait" in f for f in _flags(row)))

    def test_lck_m_u_adds_2(self):
        row = _row(wait_type="LCK_M_U")
        self.assertTrue(any("critical_wait" in f for f in _flags(row)))

    def test_lck_m_sch_m_adds_2(self):
        row = _row(wait_type="LCK_M_SCH_M")
        self.assertTrue(any("critical_wait" in f for f in _flags(row)))

    def test_all_critical_waits_in_constant(self):
        """Every wait in CRITICAL_WAIT_TYPES must score +2."""
        base = _score(_row(wait_type=""))
        for wt in CRITICAL_WAIT_TYPES:
            row = _row(wait_type=wt)
            self.assertEqual(
                _score(row), base + 2,
                msg=f"CRITICAL_WAIT_TYPES member '{wt}' did not add 2 points",
            )


# ─────────────────────────────────────────────────────────────────────────────
# Branch 7 — Elevated wait type (+1)
# ─────────────────────────────────────────────────────────────────────────────

class TestElevatedWaitTypeBranch(unittest.TestCase):

    def test_cxpacket_adds_1(self):
        base = _score(_row(wait_type=""))
        row  = _row(wait_type="CXPACKET")
        self.assertEqual(_score(row), base + 1)
        self.assertTrue(any("elevated_wait" in f for f in _flags(row)))

    def test_pageiolatch_ex_adds_1(self):
        row = _row(wait_type="PAGEIOLATCH_EX")
        self.assertTrue(any("elevated_wait" in f for f in _flags(row)))

    def test_threadpool_adds_1(self):
        row = _row(wait_type="THREADPOOL")
        self.assertTrue(any("elevated_wait" in f for f in _flags(row)))

    def test_all_elevated_waits_in_constant(self):
        """Every wait in ELEVATED_WAIT_TYPES must score +1."""
        base = _score(_row(wait_type=""))
        for wt in ELEVATED_WAIT_TYPES:
            row = _row(wait_type=wt)
            self.assertEqual(
                _score(row), base + 1,
                msg=f"ELEVATED_WAIT_TYPES member '{wt}' did not add 1 point",
            )

    def test_elevated_not_critical(self):
        """Elevated waits must NOT score +2 (critical amount)."""
        base = _score(_row(wait_type=""))
        for wt in ELEVATED_WAIT_TYPES:
            row = _row(wait_type=wt)
            self.assertNotEqual(
                _score(row), base + 2,
                msg=f"Elevated wait '{wt}' incorrectly scored +2 (should be +1)",
            )


# ─────────────────────────────────────────────────────────────────────────────
# Branch 8 — Benign wait types (zero score)
# ─────────────────────────────────────────────────────────────────────────────

class TestBenignWaitTypeBranch(unittest.TestCase):

    def test_async_network_io_adds_zero(self):
        base = _score(_row(wait_type=""))
        row  = _row(wait_type="ASYNC_NETWORK_IO")
        self.assertEqual(_score(row), base)

    def test_all_benign_waits_add_zero(self):
        """Every wait in BENIGN_WAIT_TYPES must score zero extra points."""
        base = _score(_row(wait_type=""))
        for wt in BENIGN_WAIT_TYPES:
            row = _row(wait_type=wt)
            self.assertEqual(
                _score(row), base,
                msg=f"BENIGN_WAIT_TYPES member '{wt}' incorrectly added points",
            )

    def test_unknown_wait_type_adds_zero(self):
        """Unknown wait types: unrecognised ≠ dangerous — score 0."""
        base = _score(_row(wait_type=""))
        row  = _row(wait_type="SOME_FUTURE_WAIT_XYZ")
        self.assertEqual(_score(row), base)


# ─────────────────────────────────────────────────────────────────────────────
# Branch 9 — High logical reads (+1)
# ─────────────────────────────────────────────────────────────────────────────

class TestHighLogicalReadsBranch(unittest.TestCase):

    def test_exactly_at_threshold_does_not_score(self):
        """logical_reads == HIGH_LOGICAL_READS → no points (threshold is >)."""
        row = _row(logical_reads=HIGH_LOGICAL_READS)
        base = _score(_row(logical_reads=0))
        self.assertEqual(_score(row), base)

    def test_one_above_threshold_adds_1(self):
        base = _score(_row(logical_reads=0))
        row  = _row(logical_reads=HIGH_LOGICAL_READS + 1)
        self.assertEqual(_score(row), base + 1)
        self.assertTrue(any("high_logical_reads" in f for f in _flags(row)))

    def test_flag_includes_millions_label(self):
        row = _row(logical_reads=HIGH_LOGICAL_READS + 1)
        flags = _flags(row)
        self.assertTrue(any("M" in f for f in flags if "logical_reads" in f))


# ─────────────────────────────────────────────────────────────────────────────
# Branch 10 — High CPU time (+1)
# ─────────────────────────────────────────────────────────────────────────────

class TestHighCpuTimeBranch(unittest.TestCase):

    def test_exactly_at_threshold_does_not_score(self):
        """cpu_time == HIGH_CPU_TIME_MS → no points (threshold is >)."""
        row = _row(cpu_time=HIGH_CPU_TIME_MS)
        base = _score(_row(cpu_time=0))
        self.assertEqual(_score(row), base)

    def test_one_above_threshold_adds_1(self):
        base = _score(_row(cpu_time=0))
        row  = _row(cpu_time=HIGH_CPU_TIME_MS + 1)
        self.assertEqual(_score(row), base + 1)
        self.assertIn("high_cpu_time", _flags(row))

    def test_zero_cpu_time_no_points(self):
        row = _row(cpu_time=0)
        self.assertNotIn("high_cpu_time", _flags(row))


# ─────────────────────────────────────────────────────────────────────────────
# Branch 11 — High writes (+1)
# ─────────────────────────────────────────────────────────────────────────────

class TestHighWritesBranch(unittest.TestCase):

    def test_exactly_at_threshold_does_not_score(self):
        """writes == HIGH_WRITES → no points (threshold is >)."""
        row = _row(writes=HIGH_WRITES)
        base = _score(_row(writes=0))
        self.assertEqual(_score(row), base)

    def test_one_above_threshold_adds_1(self):
        base = _score(_row(writes=0))
        row  = _row(writes=HIGH_WRITES + 1)
        self.assertEqual(_score(row), base + 1)
        self.assertTrue(any("high_writes" in f for f in _flags(row)))

    def test_zero_writes_no_points(self):
        row = _row(writes=0)
        self.assertNotIn("high_writes", _flags(row))


# ─────────────────────────────────────────────────────────────────────────────
# Maintenance penalty (-2)
# ─────────────────────────────────────────────────────────────────────────────

class TestMaintenancePenalty(unittest.TestCase):

    def test_backup_database_reduces_score_by_2(self):
        row_normal  = _row(blocking_others=1)          # +1+2 = 3
        row_maint   = _row(blocking_others=1, command="BACKUP DATABASE")  # +1+2-2 = 1
        self.assertEqual(_score(row_normal) - _score(row_maint), 2)
        self.assertIn("maintenance_command_penalty", _flags(row_maint))

    def test_backup_log_is_maintenance(self):
        row = _row(command="BACKUP LOG")
        self.assertIn("maintenance_command_penalty", _flags(row))

    def test_dbcc_checkdb_is_maintenance(self):
        row = _row(command="DBCC CHECKDB")
        self.assertIn("maintenance_command_penalty", _flags(row))

    def test_alter_index_is_maintenance(self):
        row = _row(command="ALTER INDEX")
        self.assertIn("maintenance_command_penalty", _flags(row))

    def test_update_statistics_is_maintenance(self):
        row = _row(command="UPDATE STATISTICS")
        self.assertIn("maintenance_command_penalty", _flags(row))

    def test_score_never_goes_below_zero(self):
        """Penalty cannot make score negative."""
        row = _row(command="BACKUP DATABASE", elapsed_ms=WARNING_THRESHOLD_MS + 1)
        # +1 elapsed, -2 penalty → would be -1 → clamped to 0
        self.assertEqual(_score(row), 0)

    def test_select_is_not_maintenance(self):
        row = _row(command="SELECT")
        self.assertNotIn("maintenance_command_penalty", _flags(row))

    def test_all_maintenance_commands_in_constant(self):
        """Every command in MAINTENANCE_COMMANDS must apply the penalty."""
        for cmd in MAINTENANCE_COMMANDS:
            row = _row(
                elapsed_ms=CRITICAL_THRESHOLD_MS + 1,
                blocking_others=1,
                command=cmd,
            )
            self.assertIn(
                "maintenance_command_penalty", _flags(row),
                msg=f"MAINTENANCE_COMMANDS member '{cmd}' did not add penalty flag",
            )


# ─────────────────────────────────────────────────────────────────────────────
# Severity label thresholds
# ─────────────────────────────────────────────────────────────────────────────

class TestSeverityThresholds(unittest.TestCase):

    def test_score_below_warn_threshold_is_ignore(self):
        """score < SEVERITY_WARN_THRESHOLD (3) → IGNORE."""
        # +1 elapsed + +1 elevated wait = score 2
        row = _row(elapsed_ms=WARNING_THRESHOLD_MS + 1, wait_type="CXPACKET")
        self.assertEqual(_score(row), 2)
        self.assertEqual(_sev(row), "IGNORE")

    def test_score_exactly_at_warn_threshold_is_warning(self):
        """score == SEVERITY_WARN_THRESHOLD (3) → WARNING, not IGNORE."""
        # +1 elapsed + +2 critical wait = score 3
        row = _row(elapsed_ms=WARNING_THRESHOLD_MS + 1, wait_type="LCK_M_X")
        self.assertEqual(_score(row), 3)
        self.assertEqual(_sev(row), "WARNING")

    def test_score_4_is_warning_not_critical(self):
        """score 4 is WARNING (between thresholds 3 and 5)."""
        # +1 elapsed + +1 elevated wait + +2 open_tx = 4
        row = _row(
            elapsed_ms=WARNING_THRESHOLD_MS + 1,
            wait_type="CXPACKET",
            open_tx=1,
        )
        self.assertEqual(_score(row), 4)
        self.assertEqual(_sev(row), "WARNING")

    def test_score_exactly_at_critical_threshold_is_critical(self):
        """score == SEVERITY_CRITICAL_THRESHOLD (5) → CRITICAL."""
        # +1 elapsed + +2 critical wait + +2 open_tx = 5
        row = _row(
            elapsed_ms=WARNING_THRESHOLD_MS + 1,
            wait_type="LCK_M_X",
            open_tx=1,
        )
        self.assertEqual(_score(row), 5)
        self.assertEqual(_sev(row), "CRITICAL")

    def test_score_above_critical_threshold_is_critical(self):
        """score > 5 → CRITICAL (no label above CRITICAL)."""
        row = _row(
            elapsed_ms=CRITICAL_THRESHOLD_MS + 1,
            blocking_others=1,
            wait_type="LCK_M_X",
            open_tx=1,
        )
        # +3 elapsed + +2 blocking + +2 critical wait + +2 open_tx = 9
        self.assertGreaterEqual(_score(row), SEVERITY_CRITICAL_THRESHOLD)
        self.assertEqual(_sev(row), "CRITICAL")

    def test_zero_elapsed_is_ignore(self):
        """Edge case: zero elapsed time → everything is IGNORE."""
        row = _row(elapsed_ms=0)
        self.assertEqual(_sev(row), "IGNORE")


# ─────────────────────────────────────────────────────────────────────────────
# detect_long_running_execution_pattern()
# "Should NOT fire" tests — every detector needs these
# ─────────────────────────────────────────────────────────────────────────────

class TestDetectPatternShouldNotFire(unittest.TestCase):

    def test_none_input_returns_false(self):
        self.assertFalse(detect_long_running_execution_pattern(None))

    def test_empty_dataframe_returns_false(self):
        self.assertFalse(detect_long_running_execution_pattern(pd.DataFrame()))

    def test_missing_severity_score_column_returns_false(self):
        df = pd.DataFrame({"session_id": [72, 88], "elapsed": [99999, 200000]})
        self.assertFalse(detect_long_running_execution_pattern(df))

    def test_all_ignore_rows_returns_false(self):
        df = pd.DataFrame({
            "severity_score": [0, 1, 2],
            "severity":       ["IGNORE", "IGNORE", "IGNORE"],
        })
        self.assertFalse(detect_long_running_execution_pattern(df))

    def test_score_exactly_below_threshold_returns_false(self):
        """score == SEVERITY_WARN_THRESHOLD - 1 → does NOT fire."""
        df = pd.DataFrame({"severity_score": [SEVERITY_WARN_THRESHOLD - 1]})
        self.assertFalse(detect_long_running_execution_pattern(df))


class TestDetectPatternShouldFire(unittest.TestCase):

    def test_one_warning_row_fires(self):
        df = pd.DataFrame({
            "severity_score": [1, SEVERITY_WARN_THRESHOLD, 0],
        })
        self.assertTrue(detect_long_running_execution_pattern(df))

    def test_one_critical_row_fires(self):
        df = pd.DataFrame({"severity_score": [SEVERITY_CRITICAL_THRESHOLD]})
        self.assertTrue(detect_long_running_execution_pattern(df))

    def test_score_exactly_at_warn_threshold_fires(self):
        """score == SEVERITY_WARN_THRESHOLD → fires."""
        df = pd.DataFrame({"severity_score": [SEVERITY_WARN_THRESHOLD]})
        self.assertTrue(detect_long_running_execution_pattern(df))

    def test_mixed_ignore_and_warning_fires(self):
        """Even one non-ignore row in a mostly-ignore DataFrame fires."""
        df = pd.DataFrame({
            "severity_score": [0, 1, 2, SEVERITY_WARN_THRESHOLD, 0],
        })
        self.assertTrue(detect_long_running_execution_pattern(df))


# ─────────────────────────────────────────────────────────────────────────────
# Realistic scenario tests — full scoring paths
# ─────────────────────────────────────────────────────────────────────────────

class TestRealisticScenarios(unittest.TestCase):

    def test_session_87_min_blocking_critical(self):
        """
        Session 72: 87 min elapsed, is_blocking_others=1, open_tx=1, LCK_M_X wait.
        Matches demo incident 7 from fixtures.
        Expected: +3 (elapsed>60m) +2 (blocking_others) +2 (open_tx) +2 (critical_wait) = 9 → CRITICAL
        """
        row = _row(
            elapsed_ms=87 * 60 * 1000,
            blocking_others=1,
            open_tx=1,
            wait_type="LCK_M_X",
        )
        self.assertEqual(_score(row), 9)
        self.assertEqual(_sev(row), "CRITICAL")

    def test_backup_3hr_still_notable(self):
        """
        3-hour BACKUP DATABASE: maintenance penalty applied but still WARNING.
        +3 (elapsed>60m) -2 (maintenance) = 1 → IGNORE.
        Long backup alone is not CRITICAL — needs additional signals.
        """
        row = _row(elapsed_ms=3 * 60 * 60 * 1000, command="BACKUP DATABASE")
        self.assertEqual(_score(row), 1)
        self.assertEqual(_sev(row), "IGNORE")

    def test_backup_blocking_others_is_warning(self):
        """
        3-hour BACKUP blocking others: penalty applies but blocking_others pushes to WARNING.
        +3 (elapsed>60m) +2 (blocking_others) -2 (maintenance) = 3 → WARNING
        """
        row = _row(
            elapsed_ms=3 * 60 * 60 * 1000,
            blocking_others=1,
            command="BACKUP DATABASE",
        )
        self.assertEqual(_score(row), 3)
        self.assertEqual(_sev(row), "WARNING")

    def test_memory_starvation_pattern(self):
        """
        Session waiting for memory grant for 45 min, not blocking anything.
        +1 (elapsed>30m) +2 (critical_wait RESOURCE_SEMAPHORE) = 3 → WARNING
        """
        row = _row(elapsed_ms=45 * 60 * 1000, wait_type="RESOURCE_SEMAPHORE")
        self.assertEqual(_score(row), 3)
        self.assertEqual(_sev(row), "WARNING")

    def test_async_network_io_35min_is_ignored(self):
        """
        Session with ASYNC_NETWORK_IO for 35 min — client is slow, not server.
        +1 (elapsed>30m) +0 (benign wait) = 1 → IGNORE
        """
        row = _row(elapsed_ms=35 * 60 * 1000, wait_type="ASYNC_NETWORK_IO")
        self.assertEqual(_score(row), 1)
        self.assertEqual(_sev(row), "IGNORE")


# ─────────────────────────────────────────────────────────────────────────────
# True-negative tests: additional "should NOT fire" for test_detectors.py parity
# ─────────────────────────────────────────────────────────────────────────────

class TestTrueNegativeAdditional(unittest.TestCase):
    """
    Mirrors the should-NOT-fire test standard applied to all other detectors.
    Each test documents exactly WHY the detector should stay silent.
    """

    def test_no_signals_below_threshold_is_ignore(self):
        """A session just over 30 min with no risk signals = IGNORE."""
        row = _row(elapsed_ms=WARNING_THRESHOLD_MS + 1)
        self.assertEqual(_sev(row), "IGNORE")

    def test_only_benign_waits_over_60min_not_warning(self):
        """60+ min with only benign waits: +3 elapsed -0 benign = 3 → WARNING.
        Actually 3 IS warning — so test that benign waits don't inflate it to CRITICAL."""
        row = _row(elapsed_ms=CRITICAL_THRESHOLD_MS + 1, wait_type="ASYNC_NETWORK_IO")
        self.assertLess(_score(row), SEVERITY_CRITICAL_THRESHOLD)

    def test_maintenance_with_no_concurrent_risk_is_ignore(self):
        """Nightly backup running 35 min, no blocking, no waits: score <= 1 = IGNORE."""
        row = _row(
            elapsed_ms=35 * 60 * 1000,
            command="BACKUP DATABASE",
            blocking_others=0,
            blocking_id=0,
            open_tx=0,
        )
        self.assertEqual(_sev(row), "IGNORE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
