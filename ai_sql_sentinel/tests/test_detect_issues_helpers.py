"""
tests/test_detect_issues_helpers.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for pure helper functions defined in detect_issues.py.

These functions have ZERO external dependencies (no DB, no API):
    extract_json_object   — robustly extracts JSON from Claude responses
    summarize_job_memory  — formats incident history for prompt injection
    summarize_this_run    — formats run-level context for prompt injection
    register_issue        — packages a detection into the issues list

Heavy external dependencies (pyodbc, psycopg2, anthropic) are stubbed at the
sys.modules level so detect_issues.py can be imported in any environment.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import json
import os
import sys
import types
import unittest
import unittest.mock as mock
from datetime import datetime

import pandas as pd

# ── Stub heavy external dependencies BEFORE importing detect_issues ───────────
for _dep in ("pyodbc", "psycopg2", "psycopg2.extensions",
             "anthropic", "sentence_transformers"):
    if _dep not in sys.modules:
        sys.modules[_dep] = types.ModuleType(_dep)

_ENV = {
    "DB_SERVER":         "localhost,1433",
    "DB_NAME":           "OpsInsights",
    "DB_USER":           "opsinsights_svc",
    "DB_PASSWORD":       "SecurePass123!",
    "PG_PASSWORD":       "pgPass!",
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "CLAUDE_MODEL":      "claude-test",
    "PG_HOST":           "localhost",
    "PG_DATABASE":       "opsinsights_kb",
    "PG_USER":           "opsinsights_ro",
}

with mock.patch.dict(os.environ, _ENV):
    with mock.patch(
        "AI_SQL_Analyzer.config.settings._require_env",
        side_effect=lambda n, p: _ENV.get(n, "mock"),
    ):
        if "detect_issues" in sys.modules:
            del sys.modules["detect_issues"]
        import detect_issues as _di

_DI = _di


class TestExtractJsonObject(unittest.TestCase):

    def _x(self, text):
        return _DI.extract_json_object(text)

    def test_clean_json_passes_through(self):
        p = '{"root_cause":"blocking","confidence":0.9}'
        self.assertEqual(self._x(p), p)

    def test_whitespace_stripped(self):
        result = json.loads(self._x('  {"root_cause":"cpu"}  '))
        self.assertEqual(result["root_cause"], "cpu")

    def test_backtick_fenced(self):
        result = json.loads(self._x('```\n{"root_cause":"plan_regression"}\n```'))
        self.assertEqual(result["root_cause"], "plan_regression")

    def test_json_label_fenced(self):
        result = json.loads(self._x('```json\n{"root_cause":"deadlock"}\n```'))
        self.assertEqual(result["root_cause"], "deadlock")

    def test_uppercase_JSON_fenced(self):
        result = json.loads(self._x('```JSON\n{"confidence":0.75}\n```'))
        self.assertAlmostEqual(result["confidence"], 0.75)

    def test_prose_prefix_stripped(self):
        result = json.loads(self._x('Analysis: {"root_cause":"memory_pressure"}'))
        self.assertEqual(result["root_cause"], "memory_pressure")

    def test_trailing_text_stripped(self):
        result = json.loads(self._x('Done. {"root_cause":"cdc"} Check logs.'))
        self.assertEqual(result["root_cause"], "cdc")

    def test_empty_string_returns_fallback_json(self):
        # CHANGE 3: empty input now returns valid fallback JSON instead of ""
        # so store_incident() never crashes on a missing or empty AI response.
        import json
        result = self._x("")
        parsed = json.loads(result)          # must be valid JSON
        self.assertIn("root_cause", parsed)
        self.assertIn("confidence", parsed)

    def test_none_returns_fallback_json(self):
        # CHANGE 3: None input now returns valid fallback JSON instead of None
        # so callers never receive a non-string from extract_json_object().
        import json
        result = self._x(None)
        self.assertIsNotNone(result)
        parsed = json.loads(result)          # must be valid JSON
        self.assertIn("root_cause", parsed)

    def test_full_payload_parsed(self):
        payload = json.dumps({
            "root_cause": "Blocked by RESOURCE_SEMAPHORE",
            "confidence": 0.85,
            "evidence": ["Wait detected", "Sessions queued"],
            "recommended_actions": ["Increase memory", "Add hints"],
        })
        result = json.loads(self._x(payload))
        self.assertEqual(len(result["evidence"]), 2)
        self.assertEqual(len(result["recommended_actions"]), 2)


class TestSummarizeJobMemory(unittest.TestCase):

    def _hist(self, n=3):
        return pd.DataFrame({
            "created_at":       [datetime(2026, 3, i + 1, 12, 0) for i in range(n)],
            "incident_type":    ["job_slowdown"] * n,
            "root_cause":       [f"Cause {i}" for i in range(n)],
            "confidence_score": [0.8] * n,
        })

    def test_empty_returns_no_prior(self):
        self.assertIn("No prior incidents", _DI.summarize_job_memory("J", pd.DataFrame()))

    def test_none_returns_no_prior(self):
        self.assertIn("No prior incidents", _DI.summarize_job_memory("J", None))

    def test_count_in_output(self):
        self.assertIn("3 incident(s)", _DI.summarize_job_memory("J", self._hist(3)))

    def test_job_name_in_output(self):
        self.assertIn("ETL_Job", _DI.summarize_job_memory("ETL_Job", self._hist(1)))

    def test_type_distribution_shown(self):
        self.assertIn("job_slowdown", _DI.summarize_job_memory("J", self._hist(2)))

    def test_confidence_shown(self):
        self.assertIn("0.80", _DI.summarize_job_memory("J", self._hist(1)))

    def test_long_root_cause_truncated(self):
        df = pd.DataFrame({
            "created_at": [datetime(2026, 3, 1)], "incident_type": ["t"],
            "root_cause": ["A" * 200], "confidence_score": [0.9],
        })
        self.assertNotIn("A" * 200, _DI.summarize_job_memory("J", df))


class TestSummarizeThisRun(unittest.TestCase):

    def _iss(self, t, j):
        return {"issue_type": t, "job_name": j, "current": 300.0,
                "baseline": 150.0, "description": f"desc {t}"}

    def test_empty_returns_no_issues(self):
        self.assertIn("No other issues", _DI.summarize_this_run([]))

    def test_single_issue_listed(self):
        result = _DI.summarize_this_run([self._iss("job_slowdown", "ETL")])
        self.assertIn("ETL", result)

    def test_count_in_header(self):
        issues = [self._iss("job_slowdown", f"J{i}") for i in range(3)]
        self.assertIn("3 total", _DI.summarize_this_run(issues))

    def test_capped_at_10(self):
        issues = [self._iss("job_slowdown", f"J{i}") for i in range(15)]
        result = _DI.summarize_this_run(issues)
        self.assertIn("15 total", result)
        self.assertLessEqual(result.count("- job_slowdown"), 10)


class TestRegisterIssue(unittest.TestCase):

    def _reg(self, **kw):
        defaults = dict(
            issues=[], issue_type="job_slowdown", job_name="J",
            current=100.0, baseline=50.0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description="test",
        )
        defaults.update(kw)
        issues = defaults.pop("issues")
        _DI.register_issue(issues=issues, **defaults)
        return issues

    def test_appended(self):
        self.assertEqual(len(self._reg()), 1)

    def test_required_keys(self):
        issue = self._reg()[0]
        for k in ("issue_type", "job_name", "current", "baseline",
                  "query_data", "block_df", "resource_df", "description",
                  "job_memory_summary", "run_context_summary",
                  "event_start", "event_end"):
            self.assertIn(k, issue)

    def test_none_current_defaults_zero(self):
        issue = self._reg(current=None, baseline=None,
                          query_data=None, block_df=None)[0]
        self.assertEqual(issue["current"],  0.0)
        self.assertEqual(issue["baseline"], 0.0)

    def test_timestamps_stored(self):
        t0 = datetime(2026, 3, 10, 9, 0)
        t1 = datetime(2026, 3, 10, 9, 5)
        issue = self._reg(event_start=t0, event_end=t1)[0]
        self.assertEqual(issue["event_start"], t0)
        self.assertEqual(issue["event_end"],   t1)

    def test_memory_placeholders_empty(self):
        issue = self._reg()[0]
        self.assertEqual(issue["job_memory_summary"],  "")
        self.assertEqual(issue["run_context_summary"], "")

    def test_multiple_issues_independent(self):
        issues = []
        for i in range(3):
            _DI.register_issue(issues=issues, issue_type="job_slowdown",
                               job_name=f"Job_{i}", current=float(i*100),
                               baseline=50.0, query_data=pd.DataFrame(),
                               block_df=pd.DataFrame(), description=f"d{i}")
        self.assertEqual(len(issues), 3)
        self.assertEqual(issues[2]["job_name"], "Job_2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
