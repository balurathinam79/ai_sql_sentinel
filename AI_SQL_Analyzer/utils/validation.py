import pandas as pd

def querymetrics_has_jobname_column(conn) -> bool:
    """Schema guard — avoids injecting unrelated query regressions if column absent."""
    q = """
    SELECT CASE WHEN COL_LENGTH('dbo.QueryMetrics', 'job_name') IS NULL
                THEN 0 ELSE 1 END AS has_col;
    """
    try:
        v = pd.read_sql(q, conn).iloc[0]["has_col"]
        return bool(v)
    except Exception:
        return False
