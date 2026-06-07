"""
tests/test_retrieval.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Unit tests for runbook retrieval logic.

All Postgres and embedding model calls are mocked — no real connections needed.

Module under test:
    AI_SQL_Analyzer.knowledge_base.retrieval → retrieve_relevant_runbooks
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import unittest
import unittest.mock as mock
import numpy as np

from AI_SQL_Analyzer.knowledge_base.retrieval import retrieve_relevant_runbooks

# Minimal issue_type mapping (mirrors detect_issues.py)
_MAPPING = {
    "job_slowdown":             "job_performance",
    "contention_lock_blocking": ["blocking", "data_loading_contention"],
    "deadlock":                 "deadlock",
    "memory_pressure":          "memory_pressure",
    "cpu_pressure":             "cpu_pressure",
    "cdc_log_pressure":         "cdc_log_pressure",
}


def _make_pg_fn(rows):
    """Return a mock connect_postgres_fn whose cursor returns `rows`."""
    cur = mock.MagicMock()
    cur.fetchall.return_value = rows
    conn = mock.MagicMock()
    conn.cursor.return_value = cur
    return mock.MagicMock(return_value=conn)


def _make_embed_fn(dim=384):
    """Return a mock embedding model that produces a numpy zero vector."""
    model = mock.MagicMock()
    model.encode.return_value = np.zeros(dim)
    return model


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestRetrieveRelevantRunbooks(unittest.TestCase):

    def _call(self, description, issue_type=None, top_k=3, min_similarity=0.40,
              pg_rows=None):
        if pg_rows is None:
            pg_rows = [
                ("Blocking runbook", "Content about blocking", 0.85),
            ]
        pg_fn = _make_pg_fn(pg_rows)
        embed_model = _make_embed_fn()

        with mock.patch(
            "AI_SQL_Analyzer.knowledge_base.embeddings.get_embedding_model",
            return_value=embed_model,
        ):
            return retrieve_relevant_runbooks(
                issue_description=description,
                issue_type=issue_type,
                top_k=top_k,
                min_similarity=min_similarity,
                issue_type_to_runbook_type=_MAPPING,
                connect_postgres_fn=pg_fn,
            )

    # ── Basic functionality ───────────────────────────────────────────────────

    def test_empty_description_returns_empty(self):
        result = retrieve_relevant_runbooks(
            issue_description="",
            issue_type="deadlock",
            issue_type_to_runbook_type=_MAPPING,
            connect_postgres_fn=_make_pg_fn([]),
        )
        self.assertEqual(result, [])

    def test_whitespace_only_description_returns_empty(self):
        result = retrieve_relevant_runbooks(
            issue_description="   ",
            issue_type="deadlock",
            issue_type_to_runbook_type=_MAPPING,
            connect_postgres_fn=_make_pg_fn([]),
        )
        self.assertEqual(result, [])

    def test_successful_retrieval_returns_dicts(self):
        rows = [
            ("Deadlock runbook", "Fix deadlocks by reducing lock scope", 0.92),
        ]
        result = self._call("Deadlock detected", issue_type="deadlock", pg_rows=rows)
        self.assertEqual(len(result), 1)
        self.assertIn("title",      result[0])
        self.assertIn("content",    result[0])
        self.assertIn("similarity", result[0])

    def test_result_titles_match_db_rows(self):
        rows = [
            ("Runbook A", "Content A", 0.90),
            ("Runbook B", "Content B", 0.75),
        ]
        result = self._call("Blocking waits", issue_type="contention_lock_blocking", pg_rows=rows)
        titles = [r["title"] for r in result]
        self.assertIn("Runbook A", titles)
        self.assertIn("Runbook B", titles)

    def test_similarity_converted_to_float(self):
        rows = [("Title", "Content", "0.88")]  # returned as string from cursor
        result = self._call("CPU spike", issue_type="cpu_pressure", pg_rows=rows)
        self.assertIsInstance(result[0]["similarity"], float)

    # ── Issue-type filtering ──────────────────────────────────────────────────

    def test_list_runbook_types_uses_in_query(self):
        """contention_lock_blocking maps to a list → SQL uses IN (...)."""
        pg_fn = _make_pg_fn([("Contention", "Details", 0.80)])
        embed_model = _make_embed_fn()
        with mock.patch(
            "AI_SQL_Analyzer.knowledge_base.embeddings.get_embedding_model",
            return_value=embed_model,
        ):
            retrieve_relevant_runbooks(
                issue_description="Blocking chain detected",
                issue_type="contention_lock_blocking",
                issue_type_to_runbook_type=_MAPPING,
                connect_postgres_fn=pg_fn,
            )
        cursor = pg_fn.return_value.cursor.return_value
        call_args = cursor.execute.call_args
        sql = call_args.args[0] if call_args.args else call_args[0][0]
        self.assertIn("IN", sql)

    def test_unknown_issue_type_searches_all(self):
        """An issue_type not in the mapping searches without type filter."""
        pg_fn = _make_pg_fn([("Generic", "Content", 0.7)])
        embed_model = _make_embed_fn()
        with mock.patch(
            "AI_SQL_Analyzer.knowledge_base.embeddings.get_embedding_model",
            return_value=embed_model,
        ):
            retrieve_relevant_runbooks(
                issue_description="Unknown issue",
                issue_type="completely_unknown_type",
                issue_type_to_runbook_type=_MAPPING,
                connect_postgres_fn=pg_fn,
            )
        cursor = pg_fn.return_value.cursor.return_value
        call_args = cursor.execute.call_args
        sql = call_args.args[0] if call_args.args else call_args[0][0]
        self.assertNotIn("IN", sql)

    # ── Graceful degradation ──────────────────────────────────────────────────

    def test_postgres_unavailable_returns_empty(self):
        """If connect_postgres raises, retrieve must return [] silently."""
        def _bad_pg():
            raise ConnectionError("pg down")

        embed_model = _make_embed_fn()
        with mock.patch(
            "AI_SQL_Analyzer.knowledge_base.embeddings.get_embedding_model",
            return_value=embed_model,
        ):
            result = retrieve_relevant_runbooks(
                issue_description="Deadlock detected",
                issue_type="deadlock",
                issue_type_to_runbook_type=_MAPPING,
                connect_postgres_fn=_bad_pg,
            )
        self.assertEqual(result, [])

    def test_no_connect_fn_provided_returns_empty(self):
        embed_model = _make_embed_fn()
        with mock.patch(
            "AI_SQL_Analyzer.knowledge_base.embeddings.get_embedding_model",
            return_value=embed_model,
        ):
            result = retrieve_relevant_runbooks(
                issue_description="Deadlock detected",
                issue_type="deadlock",
                issue_type_to_runbook_type=_MAPPING,
                connect_postgres_fn=None,
            )
        self.assertEqual(result, [])

    def test_embedding_error_returns_empty(self):
        """If the embedding model raises, retrieve must return [] silently."""
        bad_model = mock.MagicMock()
        bad_model.encode.side_effect = RuntimeError("model failed")

        with mock.patch(
            "AI_SQL_Analyzer.knowledge_base.embeddings.get_embedding_model",
            return_value=bad_model,
        ):
            result = retrieve_relevant_runbooks(
                issue_description="Some issue",
                issue_type="deadlock",
                issue_type_to_runbook_type=_MAPPING,
                connect_postgres_fn=_make_pg_fn([]),
            )
        self.assertEqual(result, [])

    # ── top_k and row count ───────────────────────────────────────────────────

    def test_top_k_passed_to_query(self):
        pg_fn = _make_pg_fn([])
        embed_model = _make_embed_fn()
        with mock.patch(
            "AI_SQL_Analyzer.knowledge_base.embeddings.get_embedding_model",
            return_value=embed_model,
        ):
            retrieve_relevant_runbooks(
                issue_description="Test",
                issue_type="deadlock",
                top_k=5,
                issue_type_to_runbook_type=_MAPPING,
                connect_postgres_fn=pg_fn,
            )
        cursor = pg_fn.return_value.cursor.return_value
        call_args = cursor.execute.call_args
        # top_k=5 must appear somewhere in the params tuple (second argument)
        params = call_args.args[1] if call_args.args else call_args[0][1]
        self.assertIn(5, params)

    def test_empty_pg_result_returns_empty_list(self):
        result = self._call("Memory pressure", issue_type="memory_pressure", pg_rows=[])
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
