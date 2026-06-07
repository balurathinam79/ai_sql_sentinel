"""
tests/test_detectors.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for pure detector pattern functions (Detectors 2, 4, 5, 6, 7).
No database connection required — all tests run with synthetic DataFrames.

Modules under test:
    AI_SQL_Analyzer.detectors.blocking   → detect_refresh_contention_pattern
    AI_SQL_Analyzer.detectors.resources  → detect_memory_pressure_pattern
                                         → detect_cpu_pressure_pattern
    AI_SQL_Analyzer.detectors.cdc        → detect_cdc_log_pressure_pattern
    AI_SQL_Analyzer.detectors.deadlocks  → detect_deadlock_pattern

NOTE: Detectors 9, 10, 11 each have their own dedicated test files:
    tests/test_query_intelligence.py  — D9 (three signals, threshold boundaries)
    tests/test_tempdb_pressure.py     — D10 (session usage + page latch signals)
    tests/test_io_saturation.py       — D11 (file stall + PAGEIOLATCH signals)
Each has multiple signals with separate thresholds — dedicated files keep
the logic clear and the boundary tests readable.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
import pandas as pd

from AI_SQL_Analyzer.detectors.blocking import detect_refresh_contention_pattern
from AI_SQL_Analyzer.detectors.resources import (
    detect_memory_pressure_pattern,
    detect_cpu_pressure_pattern,
)
from AI_SQL_Analyzer.detectors.cdc import detect_cdc_log_pressure_pattern
from AI_SQL_Analyzer.detectors.deadlocks import detect_deadlock_pattern


# ─────────────────────────────────────────────────────────────────────────────
# Helper builders
# ─────────────────────────────────────────────────────────────────────────────

def _block_df(wait_types=None, blocking_ids=None):
    """Build a minimal blocking DataFrame."""
    n = max(len(wait_types or []), len(blocking_ids or []), 1)
    return pd.DataFrame({
        "wait_type":          (wait_types or [""] * n)[:n],
        "blocking_session_id": (blocking_ids or [0] * n)[:n],
    })


def _cpu_df(avg_pct=0, max_pct=0, samples=10, sessions=0):
    """Build a CPU pressure DataFrame with attrs."""
    rows = [{"login_name": "u", "cpu_time": 1000} for _ in range(sessions)]
    df = pd.DataFrame(rows) if rows else pd.DataFrame(columns=["login_name", "cpu_time"])
    df.attrs["avg_sql_cpu_pct"] = avg_pct
    df.attrs["max_sql_cpu_pct"] = max_pct
    df.attrs["cpu_samples"]     = samples
    return df


def _mem_df(sessions=0, mem_pct=50):
    """Build a memory pressure DataFrame with attrs."""
    rows = [{"login_name": "u", "wait_time_ms": 100} for _ in range(sessions)]
    df = pd.DataFrame(rows) if rows else pd.DataFrame(columns=["login_name", "wait_time_ms"])
    df.attrs["server_memory_pct"]   = mem_pct
    df.attrs["available_physical_kb"] = (100 - mem_pct) * 1024
    return df


def _cdc_df(statuses=None, max_write_ms=0.0):
    """Build a CDC scan DataFrame with attrs."""
    if statuses:
        df = pd.DataFrame({"scan_status": statuses})
    else:
        df = pd.DataFrame(columns=["scan_status"])
    df.attrs["max_avg_write_ms"] = max_write_ms
    df.attrs["top_stall_db"]     = "TestDB"
    return df


def _deadlock_df(count=0):
    """Build a deadlocks DataFrame."""
    if count == 0:
        return pd.DataFrame(columns=["deadlock_time", "contested_object"])
    from datetime import datetime
    return pd.DataFrame({
        "deadlock_time":    [datetime(2026, 3, 10, 12, 0, 0)] * count,
        "contested_object": ["dbo.Orders"] * count,
    })


# ─────────────────────────────────────────────────────────────────────────────
# detect_refresh_contention_pattern
# ─────────────────────────────────────────────────────────────────────────────

class TestBlockingDetector(unittest.TestCase):

    def test_none_returns_false(self):
        self.assertFalse(detect_refresh_contention_pattern(None))

    def test_empty_df_returns_false(self):
        self.assertFalse(detect_refresh_contention_pattern(pd.DataFrame()))

    def test_lck_wait_type_triggers(self):
        df = _block_df(wait_types=["LCK_M_S"], blocking_ids=[0])
        self.assertTrue(detect_refresh_contention_pattern(df))

    def test_lck_m_x_triggers(self):
        df = _block_df(wait_types=["LCK_M_X"], blocking_ids=[0])
        self.assertTrue(detect_refresh_contention_pattern(df))

    def test_blocking_session_id_positive_triggers(self):
        df = _block_df(wait_types=["PAGEIOLATCH_SH"], blocking_ids=[42])
        self.assertTrue(detect_refresh_contention_pattern(df))

    def test_no_lock_no_blocking_returns_false(self):
        df = _block_df(wait_types=["SLEEP"], blocking_ids=[0])
        self.assertFalse(detect_refresh_contention_pattern(df))

    def test_null_wait_type_handled(self):
        df = pd.DataFrame({
            "wait_type": [None, "LCK_M_S"],
            "blocking_session_id": [0, 0],
        })
        self.assertTrue(detect_refresh_contention_pattern(df))

    def test_mixed_blocking_ids_triggers(self):
        """At least one positive blocking_session_id should trigger."""
        df = _block_df(wait_types=["SLEEP", "SLEEP"], blocking_ids=[0, 7])
        self.assertTrue(detect_refresh_contention_pattern(df))

    def test_string_blocking_ids_coerced(self):
        """Blocking IDs stored as strings must still be detected."""
        df = pd.DataFrame({
            "wait_type": ["SLEEP"],
            "blocking_session_id": ["55"],
        })
        self.assertTrue(detect_refresh_contention_pattern(df))


# ─────────────────────────────────────────────────────────────────────────────
# detect_memory_pressure_pattern
# ─────────────────────────────────────────────────────────────────────────────

class TestMemoryPressureDetector(unittest.TestCase):

    def test_none_returns_false(self):
        self.assertFalse(detect_memory_pressure_pattern(None))

    def test_empty_df_no_high_pct_returns_false(self):
        df = _mem_df(sessions=0, mem_pct=50)
        self.assertFalse(detect_memory_pressure_pattern(df))

    def test_active_waiters_triggers(self):
        df = _mem_df(sessions=3, mem_pct=70)
        self.assertTrue(detect_memory_pressure_pattern(df))

    def test_high_memory_pct_no_waiters_triggers(self):
        """93% used with zero RESOURCE_SEMAPHORE waiters still triggers."""
        df = _mem_df(sessions=0, mem_pct=93)
        self.assertTrue(detect_memory_pressure_pattern(df))

    def test_exactly_92_pct_no_waiters_returns_false(self):
        """The threshold is >92, not >=92."""
        df = _mem_df(sessions=0, mem_pct=92)
        self.assertFalse(detect_memory_pressure_pattern(df))

    def test_single_waiter_triggers(self):
        df = _mem_df(sessions=1, mem_pct=60)
        self.assertTrue(detect_memory_pressure_pattern(df))


# ─────────────────────────────────────────────────────────────────────────────
# detect_cpu_pressure_pattern
# ─────────────────────────────────────────────────────────────────────────────

class TestCpuPressureDetector(unittest.TestCase):

    def test_none_returns_false(self):
        self.assertFalse(detect_cpu_pressure_pattern(None))

    def test_insufficient_samples_returns_false(self):
        """Fewer than 5 samples → no signal (avoid spike false-positives)."""
        df = _cpu_df(avg_pct=90, max_pct=95, samples=4)
        self.assertFalse(detect_cpu_pressure_pattern(df))

    def test_avg_above_80_triggers(self):
        df = _cpu_df(avg_pct=81, max_pct=85, samples=10)
        self.assertTrue(detect_cpu_pressure_pattern(df))

    def test_avg_exactly_80_returns_false(self):
        """Threshold is >80, not >=80."""
        df = _cpu_df(avg_pct=80, max_pct=80, samples=10)
        self.assertFalse(detect_cpu_pressure_pattern(df))

    def test_max_above_95_triggers_even_with_low_avg(self):
        """A spike above 95% is an incident even if avg is modest."""
        df = _cpu_df(avg_pct=60, max_pct=96, samples=10)
        self.assertTrue(detect_cpu_pressure_pattern(df))

    def test_max_exactly_95_returns_false(self):
        """Threshold is >95 for max spike."""
        df = _cpu_df(avg_pct=60, max_pct=95, samples=10)
        self.assertFalse(detect_cpu_pressure_pattern(df))

    def test_exactly_5_samples_is_sufficient(self):
        df = _cpu_df(avg_pct=85, max_pct=90, samples=5)
        self.assertTrue(detect_cpu_pressure_pattern(df))

    def test_low_cpu_and_no_spike_returns_false(self):
        df = _cpu_df(avg_pct=40, max_pct=60, samples=20)
        self.assertFalse(detect_cpu_pressure_pattern(df))

    # ── PostgreSQL cpu_inference='indirect' path ──────────────────────────────

    def _pg_cpu_df(self, active_sessions=0, autovacuum_workers=0):
        """Build a PostgreSQL CPU DataFrame with cpu_inference='indirect' attrs."""
        df = pd.DataFrame(columns=["session_id", "command"])
        df.attrs["cpu_inference"]       = "indirect"
        df.attrs["active_sessions"]     = active_sessions
        df.attrs["autovacuum_workers"]  = autovacuum_workers
        df.attrs["avg_sql_cpu_pct"]     = 0.0   # always 0 for PG
        df.attrs["max_sql_cpu_pct"]     = 0.0
        df.attrs["cpu_samples"]         = 10    # enough samples
        return df

    def test_pg_indirect_high_active_sessions_triggers(self):
        """PostgreSQL path: active_sessions > 10 must trigger."""
        df = self._pg_cpu_df(active_sessions=11, autovacuum_workers=0)
        self.assertTrue(detect_cpu_pressure_pattern(df))

    def test_pg_indirect_exactly_10_sessions_returns_false(self):
        """Threshold is > 10 (strictly greater), not >= 10."""
        df = self._pg_cpu_df(active_sessions=10, autovacuum_workers=0)
        self.assertFalse(detect_cpu_pressure_pattern(df))

    def test_pg_indirect_high_autovacuum_triggers(self):
        """PostgreSQL path: autovacuum_workers > 3 must trigger."""
        df = self._pg_cpu_df(active_sessions=0, autovacuum_workers=4)
        self.assertTrue(detect_cpu_pressure_pattern(df))

    def test_pg_indirect_exactly_3_autovacuum_returns_false(self):
        """Threshold is > 3 (strictly greater), not >= 3."""
        df = self._pg_cpu_df(active_sessions=0, autovacuum_workers=3)
        self.assertFalse(detect_cpu_pressure_pattern(df))

    def test_pg_indirect_both_signals_trigger(self):
        """Both signals high — must trigger (OR condition)."""
        df = self._pg_cpu_df(active_sessions=15, autovacuum_workers=5)
        self.assertTrue(detect_cpu_pressure_pattern(df))

    def test_pg_indirect_zero_both_returns_false(self):
        """No pressure signals — must return False."""
        df = self._pg_cpu_df(active_sessions=0, autovacuum_workers=0)
        self.assertFalse(detect_cpu_pressure_pattern(df))

    def test_pg_indirect_cpu_pct_zero_does_not_block_trigger(self):
        """
        PG always reports avg_sql_cpu_pct=0. The indirect path must NOT
        use the SQL Server cpu_samples < 5 guard — PG has cpu_samples=10
        (a pseudo-value) but avg/max are both 0, so SQL Server path would
        always return False. The cpu_inference attr routes around this.
        """
        df = self._pg_cpu_df(active_sessions=12, autovacuum_workers=0)
        # avg_sql_cpu_pct = 0, max_sql_cpu_pct = 0 — would be False on SS path
        self.assertEqual(df.attrs["avg_sql_cpu_pct"], 0.0)
        # But indirect path reads active_sessions = 12 > 10 → True
        self.assertTrue(detect_cpu_pressure_pattern(df))

    def test_pg_no_cpu_inference_attr_falls_through_to_sqlserver_path(self):
        """
        A DataFrame without cpu_inference attr falls through to the SQL Server
        path. avg_sql_cpu_pct=0, samples=10 → False. This is the correct
        fallback — it prevents PG data accidentally triggering SS thresholds.
        """
        df = _cpu_df(avg_pct=0, max_pct=0, samples=10)  # no cpu_inference attr
        self.assertFalse(detect_cpu_pressure_pattern(df))


# ─────────────────────────────────────────────────────────────────────────────
# detect_cdc_log_pressure_pattern
# ─────────────────────────────────────────────────────────────────────────────

class TestCdcLogPressureDetector(unittest.TestCase):

    def test_none_returns_false(self):
        self.assertFalse(detect_cdc_log_pressure_pattern(None))

    def test_empty_df_returns_false(self):
        self.assertFalse(detect_cdc_log_pressure_pattern(pd.DataFrame()))

    def test_stuck_active_triggers(self):
        df = _cdc_df(statuses=["STUCK_ACTIVE"], max_write_ms=1.0)
        self.assertTrue(detect_cdc_log_pressure_pattern(df))

    def test_stuck_completed_triggers(self):
        df = _cdc_df(statuses=["STUCK_COMPLETED"], max_write_ms=1.0)
        self.assertTrue(detect_cdc_log_pressure_pattern(df))

    def test_idle_holding_triggers(self):
        df = _cdc_df(statuses=["IDLE_HOLDING"], max_write_ms=1.0)
        self.assertTrue(detect_cdc_log_pressure_pattern(df))

    def test_high_log_latency_alone_triggers(self):
        """Log write latency > 5ms triggers even with healthy scan status."""
        df = _cdc_df(statuses=["ACTIVE"], max_write_ms=6.0)
        self.assertTrue(detect_cdc_log_pressure_pattern(df))

    def test_exactly_5ms_does_not_trigger(self):
        """Threshold is >5ms, not >=5ms."""
        df = _cdc_df(statuses=["ACTIVE"], max_write_ms=5.0)
        self.assertFalse(detect_cdc_log_pressure_pattern(df))

    def test_normal_status_low_latency_returns_false(self):
        df = _cdc_df(statuses=["ACTIVE"], max_write_ms=2.0)
        self.assertFalse(detect_cdc_log_pressure_pattern(df))

    def test_df_without_scan_status_column_still_checks_latency(self):
        """If CDC scan data has no scan_status column, latency check still works."""
        df = pd.DataFrame({"other_col": [1, 2]})
        df.attrs["max_avg_write_ms"] = 10.0
        self.assertTrue(detect_cdc_log_pressure_pattern(df))

    def test_mixed_statuses_some_problematic(self):
        df = _cdc_df(statuses=["ACTIVE", "STUCK_ACTIVE", "ACTIVE"], max_write_ms=1.0)
        self.assertTrue(detect_cdc_log_pressure_pattern(df))


# ─────────────────────────────────────────────────────────────────────────────
# detect_deadlock_pattern
# ─────────────────────────────────────────────────────────────────────────────

class TestDeadlockDetector(unittest.TestCase):

    def test_none_returns_false(self):
        self.assertFalse(detect_deadlock_pattern(None))

    def test_empty_df_returns_false(self):
        self.assertFalse(detect_deadlock_pattern(_deadlock_df(0)))

    def test_single_deadlock_triggers(self):
        self.assertTrue(detect_deadlock_pattern(_deadlock_df(1)))

    def test_multiple_deadlocks_triggers(self):
        self.assertTrue(detect_deadlock_pattern(_deadlock_df(5)))




# ─────────────────────────────────────────────────────────────────────────────
# AI prompt engine branching — build_ai_context(engine=)
# ─────────────────────────────────────────────────────────────────────────────

class TestBuildAiContextEngineBranching(unittest.TestCase):
    """
    Verifies build_ai_context() uses the correct engine-specific persona
    and never mixes SQL Server and PostgreSQL vocabulary.

    These tests do NOT call the LLM — they only assert on the returned
    prompt string, which is deterministic given the same input.
    """

    def _base_kwargs(self):
        return dict(
            SANITIZE_SENSITIVE_FIELDS=False,
            issue_type="memory_pressure",
            job_name="TEST_JOB",
            current=300.0,
            baseline=100.0,
            pct_slower=200.0,
            query_data=pd.DataFrame(),
            block_df=pd.DataFrame(),
            job_memory_summary="",
            run_context_summary="",
            resource_df=pd.DataFrame(),
            blocking_timing_note="",
            correlation_context="",
            pattern_context="",
            server_context=pd.DataFrame(),
            runbooks=[],
            issue_description="test incident",
        )

    def _get_prompt(self, engine):
        from AI_SQL_Analyzer.ai.prompts import build_ai_context
        return build_ai_context(**self._base_kwargs(), engine=engine)

    def test_sqlserver_prompt_contains_sql_server_persona(self):
        """SQL Server persona must be present in sqlserver prompt."""
        prompt = self._get_prompt("sqlserver")
        self.assertIn("SQL Server", prompt)

    def test_postgresql_prompt_contains_postgresql_persona(self):
        """PostgreSQL persona must be present in postgresql prompt."""
        prompt = self._get_prompt("postgresql")
        self.assertIn("PostgreSQL", prompt)

    def test_postgresql_prompt_forbids_sqlserver_dba(self):
        """
        The PostgreSQL prompt must NOT say 'SQL Server performance engineer'.
        A misidentified persona causes the AI to apply SQL Server fixes to PG.
        """
        prompt = self._get_prompt("postgresql")
        self.assertNotIn(
            "SQL Server performance engineer", prompt,
            "PostgreSQL prompt must not open with a SQL Server DBA persona"
        )

    def test_sqlserver_prompt_forbids_postgresql_persona(self):
        """Regression guard: SQL Server prompt must not say 'PostgreSQL DBA'."""
        prompt = self._get_prompt("sqlserver")
        self.assertNotIn(
            "You are a senior PostgreSQL DBA", prompt,
            "SQL Server prompt must not contain the PostgreSQL DBA persona"
        )

    def test_postgresql_prompt_forbids_resource_semaphore_as_instruction(self):
        """
        RESOURCE_SEMAPHORE is a SQL Server wait type that does not exist in PG.
        It appears once in the prohibition clause ('do not use RESOURCE_SEMAPHORE')
        which is correct and intentional. What must NOT appear is RESOURCE_SEMAPHORE
        as an active diagnostic instruction — i.e. "If wait_type = RESOURCE_SEMAPHORE".
        The prohibition mention is safe and actually helps the AI avoid the mistake.
        """
        prompt = self._get_prompt("postgresql")
        # The term may appear in the prohibition list but must NOT be a positive rule
        self.assertNotIn(
            "If wait_type = RESOURCE_SEMAPHORE", prompt,
            "PostgreSQL prompt must not instruct AI to diagnose RESOURCE_SEMAPHORE waits"
        )
        self.assertNotIn(
            "memory grant", prompt,
            "PostgreSQL prompt must not reference SQL Server memory grant semantics"
        )

    def test_postgresql_prompt_forbids_sos_scheduler_yield_as_instruction(self):
        """
        SOS_SCHEDULER_YIELD is SQL Server only.
        It appears in the prohibition clause, which is correct.
        It must NOT appear as an active diagnostic rule.
        """
        prompt = self._get_prompt("postgresql")
        self.assertNotIn(
            "If wait_type = SOS_SCHEDULER_YIELD", prompt,
            "PostgreSQL prompt must not instruct AI to diagnose SOS_SCHEDULER_YIELD"
        )

    def test_postgresql_prompt_forbids_sp_cdc_scan_as_instruction(self):
        """
        sp_cdc_scan is a SQL Server CDC stored proc.
        It appears in the prohibition clause of the PG persona, which is correct.
        It must NOT appear as an active recommended action.
        """
        prompt = self._get_prompt("postgresql")
        # Appears in "do not use sp_cdc_scan" — that's fine
        # Must NOT appear as "Check sp_cdc_scan" (positive instruction)
        self.assertNotIn(
            "Check sp_cdc_scan", prompt,
            "PostgreSQL prompt must not recommend sp_cdc_scan as an action"
        )
        self.assertNotIn(
            "EXEC sys.sp_cdc", prompt,
            "PostgreSQL prompt must not recommend CDC stored procedures"
        )

    def test_postgresql_prompt_contains_pg_stat_activity(self):
        """pg_stat_activity is the primary PG monitoring view — must appear in PG rules."""
        prompt = self._get_prompt("postgresql")
        self.assertIn(
            "pg_stat_activity", prompt,
            "PostgreSQL prompt must reference pg_stat_activity"
        )

    def test_default_engine_is_sqlserver(self):
        """
        Backward compatibility: build_ai_context() with no engine= argument
        must produce a SQL Server prompt — existing callers must be unaffected.
        """
        from AI_SQL_Analyzer.ai.prompts import build_ai_context
        prompt = build_ai_context(**self._base_kwargs())  # no engine= kwarg
        self.assertIn("SQL Server", prompt)
        self.assertNotIn("You are a senior PostgreSQL DBA", prompt)

    def test_output_is_string(self):
        """Both engines must return a non-empty string."""
        for engine in ("sqlserver", "postgresql"):
            prompt = self._get_prompt(engine)
            self.assertIsInstance(prompt, str)
            self.assertGreater(len(prompt), 100)

    def test_json_output_requirements_present_both_engines(self):
        """Both prompts must instruct the AI to return JSON with the required keys."""
        for engine in ("sqlserver", "postgresql"):
            prompt = self._get_prompt(engine)
            self.assertIn("root_cause", prompt)
            self.assertIn("confidence", prompt)
            self.assertIn("recommended_actions", prompt)


# ─────────────────────────────────────────────────────────────────────────────
# PG_ISSUE_TYPE_TO_RUNBOOK_TYPE — mapping completeness and correctness
# ─────────────────────────────────────────────────────────────────────────────

class TestPgRunbookMapping(unittest.TestCase):
    """
    Verifies PG_ISSUE_TYPE_TO_RUNBOOK_TYPE in detect_issues.py contains the
    correct mappings for all PostgreSQL detector issue types.

    Key correctness constraints:
      - cdc_log_pressure → 'wal_replication' (NOT 'cdc_log_pressure' which is SS)
      - memory_pressure  → 'pg_memory_pressure' (NOT 'memory_pressure' which is SS)
      - cpu_pressure     → 'pg_cpu_pressure'
      - query_intelligence → 'pg_query_performance'
      - tempdb_pressure  → 'pg_temp_pressure'
      - io_saturation    → 'pg_io_performance'

    The mapping values are the runbook issue_type keys that must exist in the
    runbooks table. A wrong mapping = zero runbook retrieval for that detector.
    """

    @classmethod
    def setUpClass(cls):
        import os, sys, types, unittest.mock as mock
        for _dep in ("pyodbc", "psycopg2", "psycopg2.extensions",
                     "anthropic", "sentence_transformers"):
            if _dep not in sys.modules:
                sys.modules[_dep] = types.ModuleType(_dep)
        _ENV = {
            "DB_SERVER": "localhost", "DB_NAME": "OpsInsights",
            "DB_USER": "svc", "DB_PASSWORD": "pw",
            "PG_PASSWORD": "pgpw", "ANTHROPIC_API_KEY": "sk",
            "CLAUDE_MODEL": "m", "PG_HOST": "h",
            "PG_DATABASE": "db", "PG_USER": "u",
        }
        with mock.patch.dict(os.environ, _ENV):
            with mock.patch("AI_SQL_Analyzer.config.settings._require_env",
                            side_effect=lambda n, p: _ENV.get(n, "mock")):
                if "detect_issues" in sys.modules:
                    del sys.modules["detect_issues"]
                import detect_issues as _di
        cls.mapping = _di.PG_ISSUE_TYPE_TO_RUNBOOK_TYPE

    def _flat_values(self):
        """Flatten list values to a set of all runbook type strings."""
        out = set()
        for v in self.mapping.values():
            if isinstance(v, list):
                out.update(v)
            else:
                out.add(v)
        return out

    def test_cdc_log_pressure_maps_to_wal_replication(self):
        """
        cdc_log_pressure → 'wal_replication' is the most critical mapping.
        The wrong value ('cdc_log_pressure') would retrieve a SQL Server CDC
        runbook full of sp_cdc_scan instructions for a PostgreSQL WAL incident.
        """
        self.assertEqual(
            self.mapping.get("cdc_log_pressure"), "wal_replication",
            "cdc_log_pressure must map to 'wal_replication', not 'cdc_log_pressure'"
        )

    def test_memory_pressure_maps_to_pg_memory_pressure(self):
        """memory_pressure → 'pg_memory_pressure' (bgwriter, not RESOURCE_SEMAPHORE)."""
        self.assertEqual(self.mapping.get("memory_pressure"), "pg_memory_pressure")

    def test_cpu_pressure_maps_to_pg_cpu_pressure(self):
        self.assertEqual(self.mapping.get("cpu_pressure"), "pg_cpu_pressure")

    def test_query_intelligence_maps_to_pg_query_performance(self):
        self.assertEqual(self.mapping.get("query_intelligence"), "pg_query_performance")

    def test_tempdb_pressure_maps_to_pg_temp_pressure(self):
        self.assertEqual(self.mapping.get("tempdb_pressure"), "pg_temp_pressure")

    def test_io_saturation_maps_to_pg_io_performance(self):
        self.assertEqual(self.mapping.get("io_saturation"), "pg_io_performance")

    def test_long_running_execution_uses_shared_runbook(self):
        """long_running_execution is engine-neutral — same runbook for both engines."""
        self.assertEqual(
            self.mapping.get("long_running_execution"), "long_running_execution"
        )

    def test_no_sqlserver_specific_values(self):
        """
        No PG mapping value should be a SQL Server runbook type.
        SQL Server types: 'cdc_log_pressure', 'memory_pressure', 'cpu_pressure',
        'tempdb_pressure', 'io_performance'.
        """
        ss_only_types = {"cdc_log_pressure", "memory_pressure", "cpu_pressure",
                         "tempdb_pressure", "io_performance"}
        pg_values = self._flat_values()
        # 'memory_pressure' must NOT appear as a PG mapping value
        # ('pg_memory_pressure' should appear instead)
        bad_mappings = ss_only_types & pg_values
        self.assertEqual(
            bad_mappings, set(),
            f"PG mapping contains SQL Server runbook types: {bad_mappings}. "
            "These would retrieve SQL Server CDC/memory/CPU runbooks for PG incidents."
        )

    def test_all_pg_detector_issue_types_are_mapped(self):
        """Every issue_type fired by _run_postgresql_detection must be mapped."""
        pg_issue_types = {
            "contention_lock_blocking", "deadlock", "memory_pressure",
            "cpu_pressure", "cdc_log_pressure", "long_running_execution",
            "query_intelligence", "tempdb_pressure", "io_saturation",
        }
        unmapped = pg_issue_types - set(self.mapping.keys())
        self.assertEqual(
            unmapped, set(),
            f"PostgreSQL detector issue types not in PG_ISSUE_TYPE_TO_RUNBOOK_TYPE: {unmapped}"
        )

if __name__ == "__main__":
    unittest.main(verbosity=2)
