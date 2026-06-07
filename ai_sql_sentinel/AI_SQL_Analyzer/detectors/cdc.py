import pandas as pd

def detect_cdc_log_pressure_pattern(cdc_df: pd.DataFrame) -> bool:
    """
    Returns True if ANY of the following conditions are met:
      - A CDC scan session is STUCK_ACTIVE (currently open > 5 min, zero commands)
      - A CDC scan session is STUCK_COMPLETED (completed but 0 commands — chronic)
      - A CDC scan session is IDLE_HOLDING (open > 60s with zero transactions)
      - Log write latency exceeds 5ms average on any database log file
        (5ms is the established SQL Server I/O health threshold for log writes;
         healthy log writes are consistently < 2ms on modern storage)

    If cdc_df is empty (CDC not enabled or non-SQL-Server engine), returns False —
    the detector is completely silent.
    """
    if cdc_df is None or len(cdc_df) == 0:
        return False

    has_problematic_scan = False
    if "scan_status" in cdc_df.columns:
        has_problematic_scan = cdc_df["scan_status"].isin(
            ["STUCK_ACTIVE", "STUCK_COMPLETED", "IDLE_HOLDING"]
        ).any()

    max_write_ms     = cdc_df.attrs.get("max_avg_write_ms", 0.0)
    has_log_pressure = float(max_write_ms) > 5.0

    return bool(has_problematic_scan or has_log_pressure)
