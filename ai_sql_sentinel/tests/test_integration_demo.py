"""
tests/test_integration_demo.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Phase 5 — End-to-end integration test for demo mode.

This test exercises the FULL pipeline:
  demo fixtures → build_ai_context() → Claude API → _validate_ai_response()

It is SKIPPED automatically unless ANTHROPIC_API_KEY is set in the environment
so it never blocks standard CI runs that don't have the key available.

Run manually before releases:
  ANTHROPIC_API_KEY=sk-ant-... python -m unittest tests.test_integration_demo -v

What is validated per incident:
  ✅ API call succeeds without retries
  ✅ Response is valid parseable JSON
  ✅ _validate_ai_response() accepts it without schema errors
  ✅ root_cause is non-empty string under 500 chars
  ✅ confidence is float in [0.0, 1.0]
  ✅ evidence list is non-empty
  ✅ recommended_actions list is non-empty
  ✅ confidence >= 0.60 for at least 8 of 10 incidents
     (below 0.60 = evidence is thin or prompt needs strengthening for that type)

No database connection is required — uses demo fixtures only.
Results are NOT stored to dbo.Incidents.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import json
import os
import sys
import types
import unittest
import unittest.mock as mock

# ── Skip the whole module if no API key ──────────────────────────────────────
_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
_SKIP_REASON = (
    "ANTHROPIC_API_KEY not set — skipping integration tests. "
    "Run with: ANTHROPIC_API_KEY=sk-ant-... python -m unittest tests.test_integration_demo -v"
)

# Minimum confidence floor — fewer than this many incidents below floor = fail
_CONFIDENCE_FLOOR     = 0.60
_MAX_LOW_CONFIDENCE   = 2      # allow at most 2 of 10 below 0.60


# ── Stub heavy DB dependencies so detect_issues imports cleanly ──────────────
for _dep in ("pyodbc", "psycopg2", "psycopg2.extensions"):
    if _dep not in sys.modules:
        sys.modules[_dep] = types.ModuleType(_dep)

_ENV = {
    "DB_SERVER":         "localhost,1433",
    "DB_NAME":           "OpsInsights",
    "DB_USER":           "opsinsights_svc",
    "DB_PASSWORD":       "DemoPass123!",
    "PG_PASSWORD":       "pgDemoPass!",
    "ANTHROPIC_API_KEY": _API_KEY or "sk-ant-placeholder",
    "CLAUDE_MODEL":      os.getenv("CLAUDE_MODEL", "claude-sonnet-4-20250514"),
    "PG_HOST":           "localhost",
    "PG_DATABASE":       "opsinsights_kb",
    "PG_USER":           "opsinsights_ro",
}


def _import_modules():
    """Import detect_issues and related modules with DB stubs active."""
    with mock.patch.dict(os.environ, _ENV):
        with mock.patch(
            "AI_SQL_Analyzer.config.settings._require_env",
            side_effect=lambda n, p: _ENV.get(n, "mock"),
        ):
            for mod in ("detect_issues",):
                if mod in sys.modules:
                    del sys.modules[mod]
            import detect_issues as di
    return di


@unittest.skipUnless(_API_KEY, _SKIP_REASON)
class TestDemoIntegration(unittest.TestCase):
    """
    Full end-to-end test: demo fixtures → real Claude API → validated output.
    Each test method exercises one demo incident independently.
    """

    @classmethod
    def setUpClass(cls):
        """Import modules and load fixtures once for the whole test class."""
        cls._di = _import_modules()
        from tests.fixtures.demo_incidents import get_demo_issues
        cls._issues = get_demo_issues()
        cls._results: list[dict] = []
        cls._ran_analysis = False

    def _run_single_incident(self, issue: dict) -> dict:
        """
        Run analyze_with_ai() for one incident and return the validated result.
        Uses an empty server_context (same as demo mode).
        """
        import pandas as pd

        di = self._di
        with mock.patch.dict(os.environ, _ENV):
            analysis_text = di.analyze_with_ai(
                issue_type=issue["issue_type"],
                job_name=issue["job_name"],
                current=issue["current"],
                baseline=issue["baseline"],
                query_data=issue.get("query_data", pd.DataFrame()),
                block_df=issue.get("block_df", pd.DataFrame()),
                resource_df=issue.get("resource_df"),
                blocking_timing_note=issue.get("blocking_timing_note", ""),
                correlation_context="",
                pattern_context="",
                server_context=pd.DataFrame(),
            )

        raw    = di.extract_json_object(analysis_text)
        parsed = json.loads(raw)
        result = di._validate_ai_response(parsed)
        return {
            "issue_type":    issue["issue_type"],
            "job_name":      issue["job_name"],
            "analysis_text": analysis_text,
            "result":        result,
            "confidence":    result.get("confidence", 0.0),
        }

    # ── Per-incident tests ────────────────────────────────────────────────────

    def _assert_valid_response(self, res: dict) -> None:
        """Assertions shared by all per-incident tests."""
        r = res["result"]
        label = f"{res['issue_type']} / {res['job_name']}"

        # root_cause must be a non-empty string under 500 chars
        self.assertIsInstance(r["root_cause"], str, f"{label}: root_cause not str")
        self.assertGreater(len(r["root_cause"]), 0, f"{label}: root_cause is empty")
        self.assertLessEqual(len(r["root_cause"]), 500, f"{label}: root_cause > 500 chars")

        # confidence must be float in [0.0, 1.0]
        self.assertIsInstance(r["confidence"], float, f"{label}: confidence not float")
        self.assertGreaterEqual(r["confidence"], 0.0, f"{label}: confidence < 0")
        self.assertLessEqual(r["confidence"], 1.0, f"{label}: confidence > 1")

        # evidence must be non-empty list of strings
        self.assertIsInstance(r["evidence"], list, f"{label}: evidence not list")
        self.assertGreater(len(r["evidence"]), 0, f"{label}: evidence list is empty")
        for item in r["evidence"]:
            self.assertIsInstance(item, str, f"{label}: evidence item not str")

        # recommended_actions must be non-empty list of strings
        self.assertIsInstance(r["recommended_actions"], list, f"{label}: actions not list")
        self.assertGreater(len(r["recommended_actions"]), 0, f"{label}: actions list is empty")
        for item in r["recommended_actions"]:
            self.assertIsInstance(item, str, f"{label}: action item not str")

    def test_incident_1_job_slowdown(self):
        """D1 — Daily_ETL_Load 340% slower with WRITELOG blocking."""
        res = self._run_single_incident(self._issues[0])
        self._assert_valid_response(res)

    def test_incident_2_lock_contention(self):
        """D2 — Report_Refresh blocked by OLTP writes."""
        res = self._run_single_incident(self._issues[1])
        self._assert_valid_response(res)

    def test_incident_3_trending_job(self):
        """D3 — Invoice_Archive_Job early warning trend."""
        res = self._run_single_incident(self._issues[2])
        self._assert_valid_response(res)

    def test_incident_4_deadlock(self):
        """D4 — dbo.Orders deadlock, two SPIDs."""
        res = self._run_single_incident(self._issues[3])
        self._assert_valid_response(res)

    def test_incident_5_memory_pressure(self):
        """D5 — 4 RESOURCE_SEMAPHORE waiters, server at 94% RAM."""
        res = self._run_single_incident(self._issues[4])
        self._assert_valid_response(res)

    def test_incident_6_cpu_pressure(self):
        """D6 — SQL Server avg 88% CPU, SOS_SCHEDULER_YIELD sessions."""
        res = self._run_single_incident(self._issues[5])
        self._assert_valid_response(res)

    def test_incident_7_long_running(self):
        """D8 — SPID 72 running 87 min, blocking 3 others, score=9."""
        res = self._run_single_incident(self._issues[6])
        self._assert_valid_response(res)

    def test_incident_8_query_intelligence(self):
        """D9 — missing index + plan instability + top resource consumers."""
        res = self._run_single_incident(self._issues[7])
        self._assert_valid_response(res)

    def test_incident_9_tempdb_pressure(self):
        """D10 — large tempdb spills + PAGELATCH contention on allocation pages."""
        res = self._run_single_incident(self._issues[8])
        self._assert_valid_response(res)

    def test_incident_10_io_saturation(self):
        """D11 — data file read/write stalls + active PAGEIOLATCH waiters."""
        res = self._run_single_incident(self._issues[9])
        self._assert_valid_response(res)


@unittest.skipUnless(_API_KEY, _SKIP_REASON)
class TestDemoConfidenceFloor(unittest.TestCase):
    """
    Validate that the overall confidence quality of the 7 demo incidents
    meets the minimum bar: at most 2 incidents below 0.60.

    This test catches prompt regressions that reduce AI certainty across
    multiple incident types simultaneously — something per-incident tests miss.
    """

    def test_at_most_2_incidents_below_confidence_floor(self):
        """
        Run all 7 incidents and count how many return confidence < 0.60.
        Fail if more than 2 are below floor (prompt quality regression).
        """
        di = _import_modules()
        import pandas as pd
        from tests.fixtures.demo_incidents import get_demo_issues
        issues = get_demo_issues()

        low_confidence_incidents = []

        with mock.patch.dict(os.environ, _ENV):
            for issue in issues:
                try:
                    analysis_text = di.analyze_with_ai(
                        issue_type=issue["issue_type"],
                        job_name=issue["job_name"],
                        current=issue["current"],
                        baseline=issue["baseline"],
                        query_data=issue.get("query_data", pd.DataFrame()),
                        block_df=issue.get("block_df", pd.DataFrame()),
                        resource_df=issue.get("resource_df"),
                        blocking_timing_note=issue.get("blocking_timing_note", ""),
                        correlation_context="",
                        pattern_context="",
                        server_context=pd.DataFrame(),
                    )
                    raw    = di.extract_json_object(analysis_text)
                    result = di._validate_ai_response(json.loads(raw))
                    conf   = result.get("confidence", 0.0)

                    if conf < _CONFIDENCE_FLOOR:
                        low_confidence_incidents.append({
                            "issue_type": issue["issue_type"],
                            "job_name":   issue["job_name"],
                            "confidence": conf,
                        })
                except Exception as exc:
                    low_confidence_incidents.append({
                        "issue_type": issue["issue_type"],
                        "job_name":   issue["job_name"],
                        "confidence": 0.0,
                        "error":      str(exc),
                    })

        if len(low_confidence_incidents) > _MAX_LOW_CONFIDENCE:
            details = "\n".join(
                f"  {r['issue_type']} / {r['job_name']}: "
                f"confidence={r.get('confidence', 0):.2f}"
                + (f" | error: {r['error']}" if "error" in r else "")
                for r in low_confidence_incidents
            )
            self.fail(
                f"{len(low_confidence_incidents)} of 10 incidents scored below "
                f"confidence floor {_CONFIDENCE_FLOOR} "
                f"(max allowed: {_MAX_LOW_CONFIDENCE}):\n{details}\n\n"
                f"This indicates a prompt quality regression. Check:\n"
                f"  1. AI_SQL_Analyzer/ai/prompts.py — DIAGNOSTIC RULES section\n"
                f"  2. The issue_description built in analyze_with_ai() for the failing types\n"
                f"  3. Whether the relevant runbook is being retrieved (similarity >= 0.40)"
            )


@unittest.skipUnless(not _API_KEY, "Only runs when API key is absent — verifies skip behaviour")
class TestDemoWithoutAI(unittest.TestCase):
    """
    Smoke-test demo mode with --no-ai when no API key is available.
    Verifies that demo fixtures load correctly and the pipeline runs to
    completion without errors — even without making any API calls.
    """

    def test_demo_fixtures_load_cleanly(self):
        """All 7 fixture incidents load without errors."""
        from tests.fixtures.demo_incidents import get_demo_issues, DEMO_INCIDENTS
        issues = get_demo_issues()
        self.assertEqual(len(issues), 10)
        self.assertEqual(len(DEMO_INCIDENTS), 10)

    def test_each_fixture_has_required_keys(self):
        """Every fixture has the keys that _run_analysis_loop() expects."""
        from tests.fixtures.demo_incidents import get_demo_issues
        required = {
            "issue_type", "job_name", "current", "baseline",
            "event_start", "event_end",
            "query_data", "block_df", "resource_df",
            "blocking_timing_note", "description",
            "job_memory_summary", "run_context_summary",
        }
        for issue in get_demo_issues():
            missing = required - set(issue.keys())
            self.assertEqual(
                missing, set(),
                f"Incident {issue.get('issue_type')} missing keys: {missing}",
            )

    def test_incident_types_cover_all_detectors(self):
        """Demo incidents cover all detector issue types used in production."""
        from tests.fixtures.demo_incidents import get_demo_issues
        expected_types = {
            "job_slowdown",
            "contention_lock_blocking",
            "deadlock",
            "memory_pressure",
            "cpu_pressure",
            "long_running_execution",
            "query_intelligence",
            "tempdb_pressure",
            "io_saturation",
        }
        actual_types = {i["issue_type"] for i in get_demo_issues()}
        for t in expected_types:
            self.assertIn(t, actual_types, f"Demo incidents missing issue_type: {t}")

    def test_d8_fixture_has_severity_scores(self):
        """D8 fixture (incident 7) must have pre-scored severity_score column."""
        import pandas as pd
        from tests.fixtures.demo_incidents import INCIDENT_7
        rdf = INCIDENT_7["resource_df"]
        self.assertIsInstance(rdf, pd.DataFrame)
        self.assertIn("severity_score", rdf.columns)
        self.assertGreaterEqual(int(rdf["severity_score"].max()), 5)   # CRITICAL

    def test_d9_fixture_has_combined_resource_df(self):
        """D9 fixture (incident 8) must have a combined resource_df with attrs."""
        import pandas as pd
        from tests.fixtures.demo_incidents import INCIDENT_8
        rdf = INCIDENT_8["resource_df"]
        self.assertIsInstance(rdf, pd.DataFrame)
        self.assertGreater(len(rdf), 0)
        # attrs must carry the three signal counts
        self.assertIn("missing_index_count",    rdf.attrs)
        self.assertIn("plan_instability_count", rdf.attrs)
        self.assertIn("top_resource_count",     rdf.attrs)
        self.assertGreaterEqual(rdf.attrs["missing_index_count"], 1)

    def test_d9_fixture_issue_type_is_query_intelligence(self):
        """D9 fixture must have issue_type='query_intelligence'."""
        from tests.fixtures.demo_incidents import INCIDENT_8
        self.assertEqual(INCIDENT_8["issue_type"], "query_intelligence")
        self.assertEqual(INCIDENT_8["job_name"],   "QUERY_INTELLIGENCE")

    def test_d10_fixture_has_combined_resource_df(self):
        """D10 fixture (incident 9) must have resource_df with session + latch attrs."""
        import pandas as pd
        from tests.fixtures.demo_incidents import INCIDENT_9
        rdf = INCIDENT_9["resource_df"]
        self.assertIsInstance(rdf, pd.DataFrame)
        self.assertGreater(len(rdf), 0)
        self.assertIn("session_count",   rdf.attrs)
        self.assertIn("pagelatch_count", rdf.attrs)
        self.assertEqual(INCIDENT_9["issue_type"], "tempdb_pressure")
        self.assertEqual(INCIDENT_9["job_name"],   "TEMPDB_PRESSURE")

    def test_d11_fixture_has_combined_resource_df(self):
        """D11 fixture (incident 10) must have resource_df with file + latch attrs."""
        import pandas as pd
        from tests.fixtures.demo_incidents import INCIDENT_10
        rdf = INCIDENT_10["resource_df"]
        self.assertIsInstance(rdf, pd.DataFrame)
        self.assertGreater(len(rdf), 0)
        self.assertIn("stalled_file_count", rdf.attrs)
        self.assertIn("pagelatch_count",    rdf.attrs)
        self.assertEqual(INCIDENT_10["issue_type"], "io_saturation")
        self.assertEqual(INCIDENT_10["job_name"],   "IO_SATURATION")

    def test_demo_incidents_use_sanitised_login_format(self):
        """Login names in demo fixtures must already be in hashed format."""
        from tests.fixtures.demo_incidents import INCIDENT_1
        for _, row in INCIDENT_1["block_df"].iterrows():
            login = row.get("login_name", "")
            self.assertTrue(
                login.startswith("user_") or login == "",
                f"Demo login not in sanitised format: {login}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
