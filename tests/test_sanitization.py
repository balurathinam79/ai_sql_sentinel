"""
tests/test_sanitization.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for all three sanitization functions.

Security contract:
  • login_name / login_1 / login_2 → hashed to "user_XXXXXXXX" (8 hex chars)
  • host_name → "host_[REDACTED]"
  • program_name → server patterns masked
  • query text → truncated to 80 chars + "[TRUNCATED]" suffix
  • sanitize_server_context → strips non-allow-listed columns

Module under test:
    AI_SQL_Analyzer.ai.sanitization
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import hashlib
import os
import unittest
import pandas as pd

from AI_SQL_Analyzer.ai.sanitization import (
    sanitize_block_df,
    sanitize_resource_df,
    sanitize_server_context,
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _expected_hash(login: str) -> str:
    return "user_" + hashlib.sha256(login.encode("utf-8")).hexdigest()[:8]


def _block_df(**kwargs):
    defaults = {
        "login_name": ["alice", "bob"],
        "host_name":  ["SERVER01", "SERVER02"],
        "program_name": ["SSMS", "REPORT_SERVER01"],
        "wait_type":  ["LCK_M_S", "PAGEIOLATCH"],
        "blocking_session_id": [0, 55],
    }
    defaults.update(kwargs)
    return pd.DataFrame(defaults)


def _deadlock_df():
    return pd.DataFrame({
        "login_1": ["alice"],
        "login_2": ["bob"],
        "query_1": ["SELECT * FROM dbo.Orders WHERE ssn = '123-45-6789' AND amount > 0 AND status = 'active' AND region = 'US'"],
        "query_2": ["UPDATE dbo.Orders SET status = 'done' WHERE id = 42 AND flag = 1"],
        "contested_object": ["dbo.Orders"],
    })


def _session_df():
    return pd.DataFrame({
        "login_name": ["charlie"],
        "host_name":  ["APPSERVER01"],
        "cpu_time":   [5000],
    })


def _server_ctx_df():
    return pd.DataFrame({
        "db_name":             ["SalesDB", "HRData"],
        "active_sessions":     [10, 3],
        "total_cpu_ms":        [50000, 1200],
        "total_logical_reads": [800000, 20000],
        "sessions_with_waits": [2, 0],
        "avg_log_write_ms":    [1.2, 0.8],
        "secret_column":       ["PRIVATE", "ALSO_PRIVATE"],  # must be stripped
    })


# ─────────────────────────────────────────────────────────────────────────────
# sanitize_block_df
# ─────────────────────────────────────────────────────────────────────────────

class TestSanitizeBlockDf(unittest.TestCase):

    def test_none_returns_none(self):
        self.assertIsNone(sanitize_block_df(None))

    def test_empty_df_returns_empty(self):
        result = sanitize_block_df(pd.DataFrame())
        self.assertEqual(len(result), 0)

    def test_login_name_hashed(self):
        df = _block_df()
        result = sanitize_block_df(df)
        self.assertEqual(result["login_name"].iloc[0], _expected_hash("alice"))
        self.assertEqual(result["login_name"].iloc[1], _expected_hash("bob"))

    def test_login_hash_is_consistent(self):
        """Same login always produces the same token across calls."""
        df1 = sanitize_block_df(_block_df(login_name=["alice", "alice"]))
        self.assertEqual(df1["login_name"].iloc[0], df1["login_name"].iloc[1])

    def test_empty_login_becomes_anon(self):
        df = pd.DataFrame({
            "login_name": ["", None],
            "host_name":  ["H1", "H2"],
            "program_name": ["App", "App"],
        })
        result = sanitize_block_df(df)
        self.assertTrue(all(v == "user_ANON" for v in result["login_name"]))

    def test_host_name_redacted(self):
        df = _block_df()
        result = sanitize_block_df(df)
        self.assertTrue(all(v == "host_[REDACTED]" for v in result["host_name"]))

    def test_program_name_server_pattern_masked(self):
        """Strings matching [A-Z]{2,}\d{2,} inside program_name are replaced."""
        df = _block_df(program_name=["REPORT_SERVER01", "SSMS"])
        result = sanitize_block_df(df)
        # SERVER01 → [SERVER]
        self.assertNotIn("SERVER01", result["program_name"].iloc[0])
        self.assertIn("[SERVER]", result["program_name"].iloc[0])

    def test_original_df_not_mutated(self):
        df = _block_df()
        original_login = df["login_name"].iloc[0]
        sanitize_block_df(df)
        self.assertEqual(df["login_name"].iloc[0], original_login)

    def test_missing_optional_columns_are_skipped(self):
        """A DataFrame with only wait_type must not raise KeyError."""
        df = pd.DataFrame({"wait_type": ["LCK_M_S"]})
        result = sanitize_block_df(df)
        self.assertIsNotNone(result)


# ─────────────────────────────────────────────────────────────────────────────
# sanitize_resource_df — deadlock path
# ─────────────────────────────────────────────────────────────────────────────

class TestSanitizeResourceDfDeadlock(unittest.TestCase):

    def test_none_returns_none(self):
        self.assertIsNone(sanitize_resource_df(None, "deadlock"))

    def test_empty_df_returns_empty(self):
        df = pd.DataFrame()
        self.assertEqual(len(sanitize_resource_df(df, "deadlock")), 0)

    def test_login_1_and_login_2_hashed(self):
        df = _deadlock_df()
        result = sanitize_resource_df(df, "deadlock")
        self.assertEqual(result["login_1"].iloc[0], _expected_hash("alice"))
        self.assertEqual(result["login_2"].iloc[0], _expected_hash("bob"))

    def test_long_query_truncated_to_80_chars(self):
        df = _deadlock_df()
        result = sanitize_resource_df(df, "deadlock")
        q = result["query_1"].iloc[0]
        # Must end with [TRUNCATED] and original text must be cut
        self.assertIn("[TRUNCATED]", q)
        # The visible SQL portion must not exceed 80 chars
        sql_part = q.replace(" [TRUNCATED]", "")
        self.assertLessEqual(len(sql_part), 80)

    def test_short_query_not_truncated(self):
        short_q = "SELECT TOP 1 id FROM dbo.Orders"
        df = pd.DataFrame({
            "login_1": ["u"], "login_2": ["v"],
            "query_1": [short_q], "query_2": [short_q],
            "contested_object": ["dbo.Orders"],
        })
        result = sanitize_resource_df(df, "deadlock")
        self.assertNotIn("[TRUNCATED]", result["query_1"].iloc[0])

    def test_original_not_mutated(self):
        df = _deadlock_df()
        orig = df["login_1"].iloc[0]
        sanitize_resource_df(df, "deadlock")
        self.assertEqual(df["login_1"].iloc[0], orig)


# ─────────────────────────────────────────────────────────────────────────────
# sanitize_resource_df — memory / CPU path
# ─────────────────────────────────────────────────────────────────────────────

class TestSanitizeResourceDfSession(unittest.TestCase):

    def test_memory_pressure_login_hashed(self):
        df = _session_df()
        result = sanitize_resource_df(df, "memory_pressure")
        self.assertEqual(result["login_name"].iloc[0], _expected_hash("charlie"))

    def test_cpu_pressure_host_redacted(self):
        df = _session_df()
        result = sanitize_resource_df(df, "cpu_pressure")
        self.assertEqual(result["host_name"].iloc[0], "host_[REDACTED]")

    def test_non_deadlock_path_no_query_truncation(self):
        """The non-deadlock path must not touch query_1 / query_2."""
        df = pd.DataFrame({
            "login_name": ["alice"],
            "host_name":  ["SRV01"],
            "query_1":    ["SELECT * FROM dbo.LongTable WHERE something = 'value'"],
        })
        result = sanitize_resource_df(df, "cpu_pressure")
        self.assertIn("SELECT", result["query_1"].iloc[0])


# ─────────────────────────────────────────────────────────────────────────────
# sanitize_server_context
# ─────────────────────────────────────────────────────────────────────────────

class TestSanitizeServerContext(unittest.TestCase):

    ALLOWED = {"db_name", "active_sessions", "total_cpu_ms",
               "total_logical_reads", "sessions_with_waits", "avg_log_write_ms"}

    def test_none_returns_none(self):
        self.assertIsNone(sanitize_server_context(None))

    def test_empty_df_returned_unchanged(self):
        df = pd.DataFrame()
        self.assertTrue(sanitize_server_context(df).empty)

    def test_allowed_columns_preserved(self):
        df = _server_ctx_df()
        result = sanitize_server_context(df)
        for col in self.ALLOWED:
            self.assertIn(col, result.columns)

    def test_forbidden_column_stripped(self):
        df = _server_ctx_df()
        result = sanitize_server_context(df)
        self.assertNotIn("secret_column", result.columns)

    def test_row_count_unchanged(self):
        df = _server_ctx_df()
        result = sanitize_server_context(df)
        self.assertEqual(len(result), len(df))

    def test_mask_db_names_env_var(self):
        """When MASK_DB_NAMES=true the db_name column is hashed."""
        df = _server_ctx_df()
        os.environ["MASK_DB_NAMES"] = "true"
        try:
            result = sanitize_server_context(df)
            self.assertTrue(all(v.startswith("db_") for v in result["db_name"]))
            self.assertNotIn("SalesDB", result["db_name"].values)
        finally:
            os.environ["MASK_DB_NAMES"] = "false"

    def test_original_df_not_mutated(self):
        df = _server_ctx_df()
        orig_val = df["secret_column"].iloc[0]
        sanitize_server_context(df)
        self.assertEqual(df["secret_column"].iloc[0], orig_val)


if __name__ == "__main__":
    unittest.main(verbosity=2)
