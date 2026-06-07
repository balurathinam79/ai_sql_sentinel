"""
Embeddings loader for runbook retrieval.

Moved from detect_issues.py (Phase 2.5) with no behavior change.

Offline / restricted-network safety:  if sentence-transformers is not
installed or the model cannot be loaded (no cache, no internet), the
function returns None.  Callers must check for None and skip embedding-
based retrieval gracefully — they should NOT raise.
"""

from __future__ import annotations

# NOTE: keep model cached per process (same as detect_issues.py)
_EMBEDDING_MODEL = None
_EMBEDDING_UNAVAILABLE = False   # set True on first failed load — avoids
                                  # re-attempting on every call in the same run


def get_embedding_model():
    """
    Lazy-load the SentenceTransformer model once per process.

    Returns the model on success, or None if:
      - sentence-transformers is not installed
      - the model file is not cached and internet is unavailable
      - any other load error

    Callers must handle the None return:
        model = get_embedding_model()
        if model is None:
            return []   # skip KB retrieval gracefully
    """
    global _EMBEDDING_MODEL, _EMBEDDING_UNAVAILABLE

    if _EMBEDDING_MODEL is not None:
        return _EMBEDDING_MODEL

    if _EMBEDDING_UNAVAILABLE:
        return None

    try:
        from sentence_transformers import SentenceTransformer
        _EMBEDDING_MODEL = SentenceTransformer("all-MiniLM-L6-v2")  # 384 dims
        return _EMBEDDING_MODEL
    except ImportError:
        print(
            "⚠️  sentence-transformers not installed — runbook retrieval disabled.\n"
            "    Install with:  pip install sentence-transformers"
        )
        _EMBEDDING_UNAVAILABLE = True
        return None
    except Exception as exc:
        print(
            f"⚠️  Could not load embedding model — runbook retrieval disabled.\n"
            f"    Reason: {exc}\n"
            f"    On restricted networks: pre-download the model and set\n"
            f"    SENTENCE_TRANSFORMERS_HOME to the cached model directory."
        )
        _EMBEDDING_UNAVAILABLE = True
        return None
