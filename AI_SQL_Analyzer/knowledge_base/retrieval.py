"""
Runbook retrieval via PostgreSQL + pgvector.

Moved from detect_issues.py (Phase 2.5) with no behavior change.
"""

from __future__ import annotations

from typing import Any

def retrieve_relevant_runbooks(
    *,
    issue_description: str,
    issue_type: str = None,
    top_k: int = 3,
    min_similarity: float = 0.40,
    issue_type_to_runbook_type: dict | None = None,
    connect_postgres_fn=None,
    min_similarity_overrides: dict | None = None,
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

        return [
            {
                "title": r[0],
                "content": r[1],
                "similarity": float(r[2]) if r[2] is not None else 0.0,
            }
            for r in rows
        ]

    except Exception as e:
        print(f"⚠️  Runbook retrieval skipped (Postgres/pgvector not available): {e}")
        return []
