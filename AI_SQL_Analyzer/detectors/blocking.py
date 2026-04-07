import pandas as pd

def detect_refresh_contention_pattern(block_df: pd.DataFrame) -> bool:
    """
    Returns True if active lock waits (LCK_M_*) or blocked sessions are present.
    Intentionally broad — false positives are better than false negatives at triage time.
    Downstream AI analysis filters to the likely root cause.
    """
    if block_df is None or len(block_df) == 0:
        return False

    wait_types = block_df["wait_type"].fillna("").astype(str)
    has_lock_wait = wait_types.str.startswith("LCK_M_").any()

    blocking_ids = block_df["blocking_session_id"].fillna(0)
    try:
        blocking_ids = blocking_ids.astype(int)
    except Exception:
        blocking_ids = pd.to_numeric(blocking_ids, errors="coerce").fillna(0).astype(int)

    has_blocking = (blocking_ids > 0).any()
    return bool(has_lock_wait or has_blocking)
