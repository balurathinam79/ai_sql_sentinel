import pandas as pd

def detect_deadlock_pattern(deadlock_df: pd.DataFrame) -> bool:
    """Returns True if any deadlocks in last 2 hours."""
    return deadlock_df is not None and len(deadlock_df) > 0
