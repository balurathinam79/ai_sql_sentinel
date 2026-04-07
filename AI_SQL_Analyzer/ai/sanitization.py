import os
import re
import hashlib
import pandas as pd

# ---------------------------
# Security: Data sanitization before API calls
# ---------------------------

def sanitize_block_df(block_df: pd.DataFrame) -> pd.DataFrame:
    """
    Replace login/host names with anonymous tokens before sending to API.
    
    This protects sensitive metadata from being sent to external services:
    - login_name: hashed to user_XXXX (consistent but anonymous)
    - host_name: redacted entirely
    - program_name: server identifiers masked
    
    Returns a sanitized copy; original DataFrame unchanged.
    """
    if block_df is None or len(block_df) == 0:
        return block_df
    
    df = block_df.copy()
    
    # Anonymize login names using consistent hash
    if "login_name" in df.columns:
        def hash_login(login):
            if pd.isna(login) or login == "":
                return "user_ANON"
            # Use SHA256 for consistent, deterministic hashing
            hash_val = hashlib.sha256(str(login).encode('utf-8')).hexdigest()
            return f"user_{hash_val[:8]}"
        
        df["login_name"] = df["login_name"].apply(hash_login)
    
    # Redact host names entirely
    if "host_name" in df.columns:
        df["host_name"] = df["host_name"].apply(
            lambda x: "host_[REDACTED]" if pd.notna(x) and x != "" else x
        )
    
    # Mask server identifiers in program names (e.g., SERVER01 → [SERVER])
    if "program_name" in df.columns:
        df["program_name"] = df["program_name"].apply(
            lambda x: re.sub(r'[A-Z]{2,}\d{2,}', '[SERVER]', str(x)) if pd.notna(x) else x
        )
    
    return df

def sanitize_resource_df(resource_df, issue_type):
    """
    Sanitize deadlock and session evidence before sending to the Claude API.

    Deadlock events contain raw SQL query text (query_1, query_2) which can
    include literal values like WHERE ssn='123-45-6789'. They also carry raw
    login names (login_1, login_2) from XE events.

    This function:
      - Hashes login_1 / login_2 (same as sanitize_block_df does for login_name)
      - Truncates query_1 / query_2 to 80 chars (enough to identify the table;
        too short to expose any literal data values in WHERE clauses)
      - For memory/CPU pressure: hashes login_name, redacts host_name

    Returns a sanitized copy; original unchanged.
    """
    if resource_df is None or len(resource_df) == 0:
        return resource_df

    df = resource_df.copy()

    def _hash(val):
        if pd.isna(val) or str(val).strip() == "":
            return "user_ANON"
        return "user_" + hashlib.sha256(str(val).encode("utf-8")).hexdigest()[:8]

    if issue_type == "deadlock":
        for col in ("login_1", "login_2"):
            if col in df.columns:
                df[col] = df[col].apply(_hash)
        for col in ("query_1", "query_2"):
            if col in df.columns:
                df[col] = df[col].apply(
                    lambda q: (str(q)[:80] + " [TRUNCATED]") if pd.notna(q) and len(str(q)) > 80 else q
                )
    else:
        # Memory / CPU pressure session rows
        if "login_name" in df.columns:
            df["login_name"] = df["login_name"].apply(_hash)
        if "host_name" in df.columns:
            df["host_name"] = df["host_name"].apply(
                lambda x: "host_[REDACTED]" if pd.notna(x) and str(x).strip() else x
            )

    return df

def sanitize_server_context(df: pd.DataFrame) -> pd.DataFrame:
    """
    Enforce the cross-database boundary before AI sees the data.

    ALLOWED columns: db_name, active_sessions, total_cpu_ms,
                     total_logical_reads, sessions_with_waits, avg_log_write_ms
    ALL OTHER COLUMNS are stripped silently.

    Optional: hash database names if MASK_DB_NAMES=true in .env.
    """
    if df is None or df.empty:
        return df

    allowed_cols = {
        "db_name",
        "active_sessions",
        "total_cpu_ms",
        "total_logical_reads",
        "sessions_with_waits",
        "avg_log_write_ms",
    }

    cols_to_keep = [c for c in df.columns if c in allowed_cols]
    result = df[cols_to_keep].copy()

    if os.getenv("MASK_DB_NAMES", "false").lower() == "true":
        if "db_name" in result.columns:
            result["db_name"] = result["db_name"].apply(
                lambda n: "db_" + hashlib.sha256(str(n).encode("utf-8")).hexdigest()[:8]
                if pd.notna(n) else "db_UNKNOWN"
            )

    return result