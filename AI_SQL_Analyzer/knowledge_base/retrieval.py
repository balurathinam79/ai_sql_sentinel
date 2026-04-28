"""
Runbook retrieval via PostgreSQL + pgvector.

Moved from detect_issues.py (Phase 2.5) with no behavior change.
"""

from __future__ import annotations

from typing import Any

# ── Compound runbook routing ───────────────────────────────────────────────────
# When multiple detectors fire in the same time window, the correlation engine
# surfaces concurrent issue_types. This table deterministically promotes a
# compound-pattern runbook to the top of retrieval results when a known
# multi-signal combination is detected.
#
# Design decisions:
# - frozenset keys: order-independent matching (blocking+long_running ==
#   long_running+blocking regardless of which fired first).
# - Values are (issue_type, title_fragment) tuples. The title_fragment is used
#   as a secondary filter in the SQL query so the correct compound runbook is
#   promoted even when multiple runbooks share the same issue_type.
# - Compound routing runs BEFORE vector search. If a match is found, the
#   compound runbook is prepended to the top_k results from vector search.
#   The caller still gets up to top_k runbooks — the compound one does not
#   consume a slot, it is additive (capped at top_k + 1 total).
# - If the compound runbook is not found in the database (e.g. after a schema
#   wipe before --force reload), the function falls back to vector search only.
COMPOUND_RUNBOOK_RULES: dict[frozenset, tuple[str, str]] = {
    frozenset({"blocking", "long_running_execution"}): (
        "blocking",
        "Uncommitted Transaction Blocking Log Truncation",
    ),
    frozenset({"job_performance", "blocking"}): (
        "job_performance",
        "Job Slowdown Caused Entirely by Blocking",
    ),
    frozenset({"cpu_pressure", "query_intelligence"}): (
        "cpu_pressure",
        "CPU Spike Caused by Plan Regression",
    ),
    frozenset({"memory_pressure", "tempdb_pressure"}): (
        "memory_pressure",
        "Memory Grant Undershoot Causing tempdb Spill",
    ),
    frozenset({"cdc_log_pressure", "io_saturation"}): (
        "cdc_log_pressure",
        "CDC Log Scan Lag Caused by Storage I/O Saturation",
    ),
    frozenset({"wal_replication", "pg_table_bloat"}): (
        "wal_replication",
        "WAL Replication Lag Driven by Table Bloat",
    ),
}


def retrieve_relevant_runbooks(
    *,
    issue_description: str,
    issue_type: str = None,
    top_k: int = 3,
    min_similarity: float = 0.40,
    issue_type_to_runbook_type: dict | None = None,
    connect_postgres_fn=None,
    min_similarity_overrides: dict | None = None,
    concurrent_issue_types: list[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Vector-search the runbooks table using pgvector cosine similarity.

    issue_type pre-filtering: if provided, restricts the search to runbooks
    tagged with that category BEFORE doing vector similarity. This keeps results
    relevant and prevents cross-category contamination.

    min_similarity threshold: runbooks below 0.40 similarity are noise — they
    actively mislead diagnosis. Better to get zero runbooks than a wrong one.

    min_similarity_overrides: optional dict mapping issue_type -> float.
    When the alert_quality feedback loop identifies a detector with a high
    false-positive rate, the caller passes a raised threshold for that
    issue_type so only stronger runbook matches reach the AI.
    Example: {"blocking": 0.55} raises the floor from 0.40 to 0.55 for
    blocking incidents. Overrides only raise the threshold — they never lower
    it below the default, and they do not suppress the detector itself.

    concurrent_issue_types: optional list of other issue_types that fired in
    the same detection window (from the correlation engine). When this list
    forms a known compound pattern in COMPOUND_RUNBOOK_RULES, the matching
    compound runbook is deterministically promoted to the top of results before
    vector search runs. This ensures the AI receives multi-signal guidance
    alongside single-signal runbooks.

    Returns: [{title, content, similarity}, ...]
    Falls back to [] gracefully if Postgres/pgvector is unavailable.
    """
    if not issue_description or not issue_description.strip():
        return []

    # Apply per-issue_type similarity override if provided.
    # Only raise the threshold — never lower it below the caller-supplied default.
    effective_min_similarity = min_similarity
    if (min_similarity_overrides
            and issue_type
            and issue_type in min_similarity_overrides):
        override = float(min_similarity_overrides[issue_type])
        # Clamp to [default, 1.0]: overrides must not undo noise-rejection.
        effective_min_similarity = min(max(override, min_similarity), 1.0)

    # Map detector issue_type to the runbook taxonomy.
    # The mapping value may be a single string or a list of strings.
    # A list means the detector can surface runbooks from multiple sub-scenario
    # categories — e.g. contention_lock_blocking reaches both "blocking" and
    # "data_loading_contention" so the vector search can pick the best fit.
    mapping = issue_type_to_runbook_type or {}
    runbook_type_raw = mapping.get(issue_type) if issue_type else None
    runbook_types: list[str] | None = (
        runbook_type_raw if isinstance(runbook_type_raw, list)
        else ([runbook_type_raw] if runbook_type_raw is not None else None)
    )

    # ── Compound runbook routing ───────────────────────────────────────────────
    # When the correlation engine surfaces concurrent_issue_types, check whether
    # this issue_type combined with any concurrent type matches a known compound
    # pattern. If so, fetch the compound runbook deterministically and prepend
    # it to the vector search results.
    #
    # Why deterministic: vector similarity alone may not reliably distinguish
    # "blocking" (single signal) from "blocking + long_running_execution"
    # (compound signal requiring different fix guidance). A wrong runbook is
    # actively harmful — the compound routing ensures the right one surfaces.
    compound_runbook: dict[str, Any] | None = None
    if concurrent_issue_types and issue_type:
        # Build the full set: this issue_type + all concurrent ones
        full_signal_set = frozenset({issue_type} | set(concurrent_issue_types))
        # Check every compound rule — a subset match is sufficient
        # (a 3-way concurrent signal should still match 2-way compound rules)
        for rule_key, (rb_issue_type, rb_title_fragment) in COMPOUND_RUNBOOK_RULES.items():
            if rule_key.issubset(full_signal_set):
                # Store match details — compound runbook fetched inside the
                # main try block where the DB connection is already open.
                compound_runbook = {
                    "_fetch_issue_type": rb_issue_type,
                    "_fetch_title_fragment": rb_title_fragment,
                }
                break  # First match wins — rules are ordered by priority above

    try:
        # Local import to keep module lightweight and avoid hard dependency if unused.
        from AI_SQL_Analyzer.knowledge_base.embeddings import get_embedding_model
        model = get_embedding_model()
        if model is None:
            # Embedding model unavailable (offline / not installed).
            # embeddings.py already printed a warning — return silently.
            return []
        query_embedding = model.encode(issue_description).tolist()
        embedding_str = "[" + ",".join(map(str, query_embedding)) + "]"

        if connect_postgres_fn is None:
            raise RuntimeError("connect_postgres_fn not provided")

        conn = connect_postgres_fn()
        cur = conn.cursor()

        # ── Fetch compound runbook if a rule matched ───────────────────────────
        # Direct title-fragment lookup — no embedding needed, deterministic.
        fetched_compound: dict[str, Any] | None = None
        if compound_runbook:
            try:
                cur.execute(
                    """
                    SELECT title, content,
                           1.0 AS similarity  -- deterministic promotion, not similarity-scored
                    FROM runbooks
                    WHERE issue_type = %s
                      AND title ILIKE %s
                    LIMIT 1
                    """,
                    (
                        compound_runbook["_fetch_issue_type"],
                        f"%{compound_runbook['_fetch_title_fragment']}%",
                    ),
                )
                row = cur.fetchone()
                if row:
                    fetched_compound = {
                        "title": row[0],
                        "content": row[1],
                        "similarity": 1.0,  # surfaced deterministically, not by cosine
                    }
            except Exception as ce:
                # Compound lookup failure is non-fatal — fall through to vector search.
                print(f"ℹ️  Compound runbook lookup skipped: {ce}")

        # pgvector HNSW index requires ORDER BY <distance_op> directly.
        # We filter by distance threshold before ordering, then compute
        # similarity in the projection for the caller.
        distance_threshold = 1.0 - float(effective_min_similarity)

        if runbook_types is None:
            # No type filter — search across all runbooks
            cur.execute(
                """
                SELECT
                    title,
                    content,
                    1 - (embedding <=> %s::vector) AS similarity
                FROM runbooks
                WHERE (embedding <=> %s::vector) <= %s
                ORDER BY embedding <=> %s::vector ASC
                LIMIT %s
                """,
                (embedding_str, embedding_str, distance_threshold,
                 embedding_str, int(top_k)),
            )
        else:
            # Type filter: use IN (...) so a list of runbook categories is
            # searched as a single ranked query. The vector similarity then
            # picks the best match across all allowed categories.
            placeholders = ", ".join(["%s"] * len(runbook_types))
            cur.execute(
                f"""
                SELECT
                    title,
                    content,
                    1 - (embedding <=> %s::vector) AS similarity
                FROM runbooks
                WHERE issue_type IN ({placeholders})
                  AND (embedding <=> %s::vector) <= %s
                ORDER BY embedding <=> %s::vector ASC
                LIMIT %s
                """,
                (embedding_str, *runbook_types,
                 embedding_str, distance_threshold,
                 embedding_str, int(top_k)),
            )

        rows = cur.fetchall()
        conn.close()

        vector_results = [
            {
                "title": r[0],
                "content": r[1],
                "similarity": float(r[2]) if r[2] is not None else 0.0,
            }
            for r in rows
        ]

        # Prepend compound runbook if found, deduplicating by title.
        # The compound runbook is additive — it does not displace vector results.
        # Cap at top_k + 1 to avoid overwhelming the prompt context.
        if fetched_compound:
            # Deduplicate: skip if the same runbook was already returned by vector search.
            already_present = any(
                r["title"] == fetched_compound["title"] for r in vector_results
            )
            if not already_present:
                return [fetched_compound] + vector_results[:top_k]

        return vector_results

    except Exception as e:
        print(f"⚠️  Runbook retrieval skipped (Postgres/pgvector not available): {e}")
        return []
