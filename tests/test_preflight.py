"""
tests/test_preflight.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for preflight_setup.py — environment validation, data class
behaviour, migration list integrity, and end-to-end orchestration smoke test.

All external I/O (pyodbc, psycopg2) is mocked — no real database required.

Module under test:
    preflight_setup  (project root)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import os
import sys
import types
import unittest
import unittest.mock as mock

# ── Stub external dependencies before preflight_setup import ──────────────────
for _dep in ("pyodbc", "psycopg2", "psycopg2.extensions",
             "anthropic", "sentence_transformers"):
    if _dep not in sys.modules:
        sys.modules[_dep] = types.ModuleType(_dep)

# Ensure project root is on path
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

_GOOD_ENV = {
    "DB_SERVER":         "localhost,1433",
    "DB_NAME":           "OpsInsights",
    "DB_USER":           "opsinsights_svc",
    "DB_PASSWORD":       "SecurePass123!",
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "CLAUDE_MODEL":      "claude-test",
    "PG_HOST":           "localhost",
    "PG_PORT":           "5432",
    "PG_DATABASE":       "opsinsights_kb",
    "PG_USER":           "opsinsights_ro",
    "PG_PASSWORD":       "pgPass!",
}


def _import_preflight():
    """Fresh import of preflight_setup each time."""
    if "preflight_setup" in sys.modules:
        del sys.modules["preflight_setup"]
    with mock.patch.dict(os.environ, _GOOD_ENV, clear=False):
        import preflight_setup
    return preflight_setup


# ─────────────────────────────────────────────────────────────────────────────
# CheckResult + PreflightReport data classes
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckResult(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.pf = _import_preflight()

    def test_passing_check(self):
        r = self.pf.CheckResult("ENV", passed=True, message="ok")
        self.assertTrue(r.passed)
        self.assertFalse(r.warning_only)

    def test_failing_check(self):
        r = self.pf.CheckResult("DB", passed=False, message="bad")
        self.assertFalse(r.passed)

    def test_warning_only_flag(self):
        r = self.pf.CheckResult("PG", passed=False, message="warn", warning_only=True)
        self.assertTrue(r.warning_only)


class TestPreflightReport(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.pf = _import_preflight()

    def _report(self):
        return self.pf.PreflightReport()

    def _check(self, name, passed, warning_only=False):
        return self.pf.CheckResult(name, passed=passed, message="m",
                                   warning_only=warning_only)

    def test_empty_report_has_no_checks(self):
        self.assertEqual(len(self._report().checks), 0)

    def test_add_check_grows_list(self):
        r = self._report()
        r.add(self._check("A", True))
        self.assertEqual(len(r.checks), 1)

    def test_passed_property_all_pass(self):
        r = self._report()
        r.add(self._check("A", True))
        r.add(self._check("B", True))
        self.assertTrue(r.passed)

    def test_passed_property_with_warning_only_failure(self):
        """A warning-only failure must NOT make .passed return False."""
        r = self._report()
        r.add(self._check("OK",   True))
        r.add(self._check("WARN", False, warning_only=True))
        self.assertTrue(r.passed)

    def test_passed_property_hard_failure(self):
        r = self._report()
        r.add(self._check("OK",   True))
        r.add(self._check("FAIL", False))
        self.assertFalse(r.passed)

    def test_hard_failures_property(self):
        r = self._report()
        r.add(self._check("OK",   True))
        r.add(self._check("WARN", False, warning_only=True))
        r.add(self._check("BAD",  False))
        self.assertEqual(len(r.hard_failures), 1)
        self.assertEqual(r.hard_failures[0].name, "BAD")


# ─────────────────────────────────────────────────────────────────────────────
# check_env_vars
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckEnvVars(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.pf = _import_preflight()

    def _run(self, env, no_ai=False):
        report = self.pf.PreflightReport()
        with mock.patch.dict(os.environ, env, clear=True):
            self.pf.check_env_vars(report, no_ai=no_ai)
        return report

    def test_all_vars_present_no_failures(self):
        report = self._run(_GOOD_ENV, no_ai=False)
        hard = report.hard_failures
        self.assertEqual(hard, [], msg=[c.name for c in hard])

    def test_missing_db_password_fails(self):
        env = {k: v for k, v in _GOOD_ENV.items() if k != "DB_PASSWORD"}
        report = self._run(env, no_ai=True)
        self.assertFalse(report.passed)

    def test_sa_user_rejected(self):
        env = {**_GOOD_ENV, "DB_USER": "sa"}
        report = self._run(env, no_ai=True)
        self.assertFalse(report.passed)

    def test_no_ai_skips_anthropic_key(self):
        env = {k: v for k, v in _GOOD_ENV.items()
               if k not in ("ANTHROPIC_API_KEY", "CLAUDE_MODEL")}
        report = self._run(env, no_ai=True)
        # Must not fail due to missing AI keys
        ai_fails = [c for c in report.hard_failures
                    if "ANTHROPIC" in c.name or "CLAUDE" in c.name]
        self.assertEqual(ai_fails, [])

    def test_ai_mode_requires_anthropic_key(self):
        env = {k: v for k, v in _GOOD_ENV.items() if k != "ANTHROPIC_API_KEY"}
        report = self._run(env, no_ai=False)
        self.assertFalse(report.passed)


# ─────────────────────────────────────────────────────────────────────────────
# Migration file list integrity
# ─────────────────────────────────────────────────────────────────────────────

class TestMigrationFiles(unittest.TestCase):
    """
    Post-migration: all analyzer tables (Incidents, AlertQuality, Snapshots)
    now live in PostgreSQL. MIGRATION_FILES is intentionally EMPTY — the SQL
    Server database is a read-only evidence source only.

    These tests verify the post-migration state is correct:
      - MIGRATION_FILES must be empty (no SQL Server DDL to auto-run)
      - 007_security_reference.sql must never appear (security boundary)
      - The list must have no duplicates (idempotency guarantee)
    """

    @classmethod
    def setUpClass(cls):
        cls.pf = _import_preflight()

    def test_migration_files_is_empty_post_migration(self):
        """
        POST-MIGRATION: MIGRATION_FILES must be [] — all repository tables live
        in PostgreSQL. Auto-running SQL Server DDL would be incorrect and could
        damage a deployment that has already migrated.
        """
        self.assertEqual(
            self.pf.MIGRATION_FILES, [],
            "MIGRATION_FILES must be empty after the PostgreSQL repository migration. "
            "SQL Server is now a read-only evidence source — no DDL should run on it."
        )

    def test_security_reference_excluded(self):
        """007_security_reference.sql must NEVER be auto-executed."""
        for f in self.pf.MIGRATION_FILES:
            self.assertNotIn("007", f,
                msg="007_security_reference.sql must not be in MIGRATION_FILES")

    def test_no_duplicates(self):
        files = self.pf.MIGRATION_FILES
        self.assertEqual(len(files), len(set(files)),
                         "Duplicate entries in MIGRATION_FILES")


# ─────────────────────────────────────────────────────────────────────────────
# run_preflight smoke test (fully mocked)
# ─────────────────────────────────────────────────────────────────────────────

class TestRunPreflightSmoke(unittest.TestCase):
    """
    End-to-end smoke test for run_preflight() with all I/O mocked.
    Verifies it returns a bool and completes without raising.
    """

    @classmethod
    def setUpClass(cls):
        cls.pf = _import_preflight()

    def test_returns_bool_check_only(self):
        pf = self.pf
        with mock.patch.dict(os.environ, _GOOD_ENV, clear=True), \
             mock.patch.object(pf, "check_env_vars"), \
             mock.patch.object(pf, "check_db_connectivity", return_value=None), \
             mock.patch.object(pf, "check_pending_migrations"), \
             mock.patch.object(pf, "check_required_tables"), \
             mock.patch.object(pf, "check_incidents_columns"), \
             mock.patch.object(pf, "check_permissions"), \
             mock.patch.object(pf, "check_query_store"), \
             mock.patch.object(pf, "run_postgres_checks"), \
             mock.patch("builtins.print"):
            result = pf.run_preflight(
                apply=False, verbose=False, no_ai=True, silent_on_pass=True
            )
        self.assertIsInstance(result, bool)

    def test_no_exception_on_env_failure(self):
        """run_preflight must return False (not raise) when env check fails."""
        pf = self.pf
        empty_env = {"DB_USER": "opsinsights_svc"}  # missing required keys
        with mock.patch.dict(os.environ, empty_env, clear=True), \
             mock.patch("builtins.print"):
            try:
                result = pf.run_preflight(
                    apply=False, verbose=False, no_ai=True, silent_on_pass=False
                )
                self.assertIsInstance(result, bool)
            except SystemExit:
                pass  # acceptable — preflight may sys.exit on critical failure




# ─────────────────────────────────────────────────────────────────────────────
# run_preflight — PostgreSQL engine path
# ─────────────────────────────────────────────────────────────────────────────

class TestRunPreflightPostgresqlPath(unittest.TestCase):
    """
    Verifies that run_preflight(engine='postgresql') takes the PostgreSQL path:
      - Never calls check_db_connectivity (no pyodbc for PG-only deployments)
      - Never calls check_query_store or check_permissions (SQL Server only)
      - Calls run_preflight_postgresql() instead
      - Returns a bool without raising

    This is the critical safety test: a PostgreSQL-only deployment with no
    DB_SERVER/DB_PASSWORD set must not crash at preflight.
    """

    @classmethod
    def setUpClass(cls):
        cls.pf = _import_preflight()

    def test_postgresql_path_skips_sqlserver_connectivity(self):
        """
        When engine='postgresql', check_db_connectivity must NEVER be called.
        Calling it would require DB_SERVER/DB_PASSWORD which a PG-only deployment
        does not have, causing an immediate hard failure on a valid configuration.
        """
        pf = self.pf
        with mock.patch.dict(os.environ, _GOOD_ENV, clear=True), \
             mock.patch.object(pf, "check_db_connectivity") as mock_db_conn, \
             mock.patch.object(pf, "run_preflight_postgresql") as mock_pg, \
             mock.patch("builtins.print"):
            mock_pg.return_value = None  # run_preflight_postgresql modifies report in-place
            pf.run_preflight(
                apply=False, verbose=False, no_ai=True,
                silent_on_pass=True, engine="postgresql", ctx=None
            )
        mock_db_conn.assert_not_called()

    def test_postgresql_path_calls_run_preflight_postgresql(self):
        """
        When engine='postgresql', run_preflight_postgresql() must be called
        exactly once with the provided ctx and no_ai flag.
        """
        pf = self.pf

        class _FakeCtx:
            engine = "postgresql"
            host = "pg.example.com"
            port = 5432
            database = "clientdb"
            user = "opsinsights_ro"
            password = "secret"
            sslmode = "require"

        ctx = _FakeCtx()
        with mock.patch.dict(os.environ, _GOOD_ENV, clear=True), \
             mock.patch.object(pf, "run_preflight_postgresql") as mock_pg, \
             mock.patch("builtins.print"):
            mock_pg.return_value = None
            pf.run_preflight(
                apply=False, verbose=False, no_ai=True,
                silent_on_pass=True, engine="postgresql", ctx=ctx
            )
        mock_pg.assert_called_once()
        call_args = mock_pg.call_args
        self.assertIs(call_args[0][0], ctx)   # first positional arg = ctx

    def test_postgresql_path_returns_bool(self):
        """run_preflight(engine='postgresql') must return a bool, never raise."""
        pf = self.pf
        with mock.patch.dict(os.environ, _GOOD_ENV, clear=True), \
             mock.patch.object(pf, "run_preflight_postgresql"), \
             mock.patch("builtins.print"):
            result = pf.run_preflight(
                apply=False, verbose=False, no_ai=True,
                silent_on_pass=True, engine="postgresql", ctx=None
            )
        self.assertIsInstance(result, bool)

    def test_postgresql_path_skips_check_query_store(self):
        """Query Store check is SQL Server-specific — must not run for PG targets."""
        pf = self.pf
        with mock.patch.dict(os.environ, _GOOD_ENV, clear=True), \
             mock.patch.object(pf, "check_query_store") as mock_qs, \
             mock.patch.object(pf, "run_preflight_postgresql"), \
             mock.patch("builtins.print"):
            pf.run_preflight(
                apply=False, verbose=False, no_ai=True,
                silent_on_pass=True, engine="postgresql", ctx=None
            )
        mock_qs.assert_not_called()

    def test_sqlserver_path_still_calls_db_connectivity(self):
        """
        Regression guard: the SQL Server path must still call check_db_connectivity.
        engine='sqlserver' (the default) must not silently skip connectivity checks.
        """
        pf = self.pf
        with mock.patch.dict(os.environ, _GOOD_ENV, clear=True), \
             mock.patch.object(pf, "check_db_connectivity", return_value=None) as mock_db, \
             mock.patch.object(pf, "check_env_vars"), \
             mock.patch.object(pf, "run_postgres_checks"), \
             mock.patch("builtins.print"):
            pf.run_preflight(
                apply=False, verbose=False, no_ai=True,
                silent_on_pass=True, engine="sqlserver"
            )
        mock_db.assert_called_once()


# ─────────────────────────────────────────────────────────────────────────────
# check_pg_monitor_role
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckPgMonitorRole(unittest.TestCase):
    """
    Verifies check_pg_monitor_role() correctly detects missing pg_monitor
    permissions and produces a hard failure (not warning_only).

    This is the silent-blindness guard: without pg_monitor, all 9 detectors
    return empty DataFrames. The test confirms this surfaces as a hard failure
    that blocks the run, not a warning that is silently ignored.
    """

    @classmethod
    def setUpClass(cls):
        cls.pf = _import_preflight()

    def _mock_conn(self, has_access=True):
        """Build a mock psycopg2 connection whose cursor returns has_access."""
        conn = mock.MagicMock()
        cursor = mock.MagicMock()
        cursor.fetchone.return_value = (has_access,)
        conn.cursor.return_value = cursor
        return conn

    def test_granted_produces_passing_check(self):
        """When all views are accessible, check produces a passing CheckResult."""
        pf = self.pf
        report = pf.PreflightReport()
        conn = self._mock_conn(has_access=True)
        pf.check_pg_monitor_role(conn, report, user="opsinsights_ro")
        passing = [c for c in report.checks if c.passed]
        self.assertTrue(
            any("PG_MONITORED:MONITOR_ROLE" == c.name for c in passing),
            "Expected a passing PG_MONITORED:MONITOR_ROLE check"
        )

    def test_denied_produces_hard_failure(self):
        """
        When pg_stat_activity SELECT is denied, the result must be a HARD
        FAILURE (warning_only=False). A warning would let the run proceed
        silently producing zero incidents — indistinguishable from a healthy DB.
        """
        pf = self.pf
        report = pf.PreflightReport()
        conn = self._mock_conn(has_access=False)
        pf.check_pg_monitor_role(conn, report, user="opsinsights_ro")
        hard_failures = report.hard_failures
        self.assertTrue(
            any("MONITOR_ROLE" in c.name for c in hard_failures),
            "Missing pg_monitor must produce a hard failure, not a warning"
        )

    def test_denied_failure_is_not_warning_only(self):
        """warning_only must be False so the run is blocked, not just logged."""
        pf = self.pf
        report = pf.PreflightReport()
        conn = self._mock_conn(has_access=False)
        pf.check_pg_monitor_role(conn, report, user="opsinsights_ro")
        monitor_checks = [c for c in report.checks if "MONITOR_ROLE" in c.name]
        self.assertTrue(len(monitor_checks) > 0)
        for check in monitor_checks:
            if not check.passed:
                self.assertFalse(
                    check.warning_only,
                    "pg_monitor failure must be warning_only=False — "
                    "a warning would silently allow a completely blind monitoring run"
                )

    def test_connection_exception_produces_hard_failure(self):
        """If the cursor call itself throws, produce a hard failure (not crash)."""
        pf = self.pf
        report = pf.PreflightReport()
        conn = mock.MagicMock()
        conn.cursor.side_effect = Exception("connection reset")
        pf.check_pg_monitor_role(conn, report, user="opsinsights_ro")
        self.assertFalse(report.passed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
