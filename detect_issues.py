import os
import re
import sys
import json
import hashlib
import warnings
import argparse
from datetime import datetime, timedelta

import pyodbc
import pandas as pd
import anthropic
from AI_SQL_Analyzer.config.settings import load_runtime_config

import psycopg2

# Suppress pandas UserWarning about pyodbc connections — everything still works,
# pandas just prefers SQLAlchemy. This is cosmetic noise, not a functional issue.
warnings.filterwarnings(
    "ignore",
    message="pandas only supports SQLAlchemy connectable",
    category=UserWarning,
)

# Load credentials from .env file

CFG = load_runtime_config()

# ── SECURITY: Startup validation ─────────────────────────────────────────────
# Check all required secrets exist BEFORE opening any connections.
# If anything is missing the script exits here with a clear message.
def _require_env(name, purpose):
    from AI_SQL_Analyzer.config.settings import _require_env as _impl
    return _impl(name, purpose)

# PHASE 2 FIX: Use os.getenv() at module level instead of _require_env().
# _require_env() crashes before argparse runs, so a PostgreSQL-only deployment
# (no DB_PASSWORD set) would fail immediately with EnvironmentError before
# --engine could even be parsed. Validation now happens inside main() once
# the engine type is known from CLI arguments.
_DB_PASSWORD   = os.getenv("DB_PASSWORD", "")   # empty OK for postgresql-only deployments
_PG_PASSWORD   = os.getenv("PG_PASSWORD", "")   # validated inside main()

# Phase 2: holds the resolved target_id for this process run.
# Set once in main() after TargetContext registration. Every proxy wrapper
# passes this value explicitly so PostgreSQL incidents are never mis-attributed
# to the SQL Server target_id held in the module-level cache inside repository.py.
_CURRENT_TARGET_ID: int | None = None

# Phase 2: holds the resolved engine for this process run.
# Set once in main() alongside _CURRENT_TARGET_ID after TargetContext
# registration. Used by retrieve_relevant_runbooks() proxy to select
# the correct runbook mapping (SQL Server vs PostgreSQL) without
# needing access to _ctx, which is a local variable inside main().
_CURRENT_ENGINE: str = "sqlserver"

# ── AI client: lazily initialised so --no-ai works without ANTHROPIC_API_KEY ─
# _init_ai_client() is called only when AI analysis is actually needed.
# This means the script is fully runnable without an API key when --no-ai is set.
NO_AI_MODE = False            # set True by --no-ai flag in argparse


# Proxy variables so the rest of detect_issues.py remains unchanged
client = None
CLAUDE_MODEL = None

def _init_ai_client() -> None:
    """
    Proxy wrapper: initializes AI client in AI_SQL_Analyzer.ai.client
    and mirrors the values back into this module so existing code can keep using:
      - client
      - CLAUDE_MODEL
    """
    global client, CLAUDE_MODEL
    from AI_SQL_Analyzer.ai.client import _init_ai_client as _impl_init
    from AI_SQL_Analyzer.ai.client import client as _impl_client
    from AI_SQL_Analyzer.ai.client import CLAUDE_MODEL as _impl_model

    _impl_init()
    client = _impl_client
    CLAUDE_MODEL = _impl_model

# ---------------------------
# Phase 1: Historical mode flags
# ---------------------------
HISTORICAL_MODE = False
TARGET_DATE = None

# ---------------------------
# Security settings — HARDENED
# ---------------------------
# Sanitization is always ON. There is no env variable to turn it off.
# Sending raw login names or SQL fragments to an external API is never acceptable.
SANITIZE_SENSITIVE_FIELDS = True  # always True — not overridable via .env

# ---------------------------
# Cross-incident memory settings (configurable)
# ---------------------------
INCIDENT_LOOKBACK_DAYS = CFG.incident_lookback_days
INCIDENT_MEMORY_TOP_N  = CFG.incident_memory_top_n

# Temporal correlation window (minutes)
TEMPORAL_CORRELATION_MINUTES = CFG.temporal_correlation_minutes

# ---------------------------
# CRITICAL: Issue-type → runbook-type mapping
# Detector issue_type values MUST map to the issue_type values
# stored in the runbooks table, otherwise retrieval returns zero rows.
#
# Values can be a single string OR a list of strings.
# A list means the vector search runs against ALL listed runbook types so
# Claude can receive the most relevant runbook across multiple sub-scenarios
# of the same detection signal.
#
# data_loading_contention: reachable via contention_lock_blocking because
#   the detection signal is identical (LCK_M_* / blocking_session_id > 0).
#   The vector search naturally ranks it higher when program_name shows
#   ETL + reporting tools on the same fact table. No separate detector needed.
#
# io_performance: reachable via query_regression because I/O pressure
#   (PAGEIOLATCH, logical reads spike) manifests as query duration increase
#   with no plan change — the same signal query_regression detects.
#   The vector search scores it above query_performance runbooks when the
#   description mentions no plan change alongside the duration spike.
# ---------------------------
ISSUE_TYPE_TO_RUNBOOK_TYPE: dict[str, "str | list[str]"] = {
    "job_slowdown":             "job_performance",
    "contention_lock_blocking": ["blocking", "data_loading_contention"],
    "query_regression":         ["query_performance", "io_performance"],
    "plan_regression":          "plan_regression",
    # Resource pressure detectors (Detectors 4, 5, 6)
    "deadlock":                 "deadlock",
    "memory_pressure":          "memory_pressure",
    "cpu_pressure":             "cpu_pressure",
    # Detector 7: CDC log scan lag + transaction log I/O pressure
    "cdc_log_pressure":         "cdc_log_pressure",
    # Detector 8: High-risk active execution (live-only, severity-first)
    "long_running_execution":   "long_running_execution",
    # Detector 9: Query intelligence
    "query_intelligence":       ["query_performance", "io_performance"],
    # Detector 10: tempdb pressure — live-only
    "tempdb_pressure":          ["tempdb_pressure", "io_performance"],
    # Detector 11: Storage I/O saturation — live-only
    "io_saturation":            "io_performance",
    # Detector 14: Hot page / last-page insert latch contention — live-only
    "hot_page_latch_contention": "hot_page_latch_contention",
    # Detector 16: Worker thread starvation — live-only
    "worker_thread_starvation":  "worker_thread_starvation",
}

# ── PostgreSQL runbook type mapping ──────────────────────────────────────────
# Used when engine='postgresql' in _run_analysis_loop() → analyze_with_ai().
# Maps the same detector issue_type strings to PostgreSQL-specific runbook types.
# These types MUST have matching runbooks in setup_knowledge_base.py.
#
# Key differences from ISSUE_TYPE_TO_RUNBOOK_TYPE:
#  - cdc_log_pressure → wal_replication (WAL lag, not CDC scan sessions)
#  - memory_pressure  → pg_memory_pressure (bgwriter, not RESOURCE_SEMAPHORE)
#  - cpu_pressure     → pg_cpu_pressure (active sessions + autovacuum, not SOS_SCHEDULER_YIELD)
#  - query_intelligence → pg_query_performance (seq_scan + pg_stat_statements)
#  - tempdb_pressure  → pg_temp_pressure (work_mem spills, not SQL Server tempdb)
#  - io_saturation    → pg_io_performance (cache miss ratio, not file stall ms)
#  - blocking/deadlock/long_running_execution → shared runbooks (engine-neutral signals)
#  - job_slowdown / trending → not mapped (D1/D3 skipped for PostgreSQL targets)
PG_ISSUE_TYPE_TO_RUNBOOK_TYPE: dict[str, "str | list[str]"] = {
    "contention_lock_blocking": ["blocking", "pg_query_performance"],
    "deadlock":                 "blocking",
    "memory_pressure":          "pg_memory_pressure",
    "cpu_pressure":             "pg_cpu_pressure",
    "cdc_log_pressure":         "wal_replication",         # WAL replication lag
    "long_running_execution":   "long_running_execution",  # shared — engine-neutral
    "query_intelligence":       "pg_query_performance",
    "tempdb_pressure":          "pg_temp_pressure",
    "io_saturation":            "pg_io_performance",
    "pg_table_bloat":           "pg_table_bloat",
    "pg_vacuum_lag":            "pg_vacuum_lag",
    "pg_horizon_blocker":       "pg_horizon_blocker",   # D15 — visibility horizon blocker
}


def connect_to_sql_server():
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server as _impl
    return _impl(_DB_PASSWORD)  


# ---------------------------
# Security: Data sanitization before API calls
# ---------------------------

def sanitize_block_df(block_df: pd.DataFrame) -> pd.DataFrame:
    from AI_SQL_Analyzer.ai.sanitization import sanitize_block_df as _impl
    return _impl(block_df)

def sanitize_resource_df(resource_df, issue_type):
    from AI_SQL_Analyzer.ai.sanitization import sanitize_resource_df as _impl
    return _impl(resource_df, issue_type)


# ---------------------------
# Phase 2: Detection queries
# ---------------------------

def find_slow_jobs() -> pd.DataFrame:
    # Phase 2: pass _CURRENT_TARGET_ID so the correct target's job_history is queried.
    from AI_SQL_Analyzer.detectors.jobs import find_slow_jobs as _impl
    return _impl(_DB_PASSWORD, target_id=_CURRENT_TARGET_ID)


def find_trending_jobs() -> pd.DataFrame:
    # Phase 2: pass _CURRENT_TARGET_ID for correct target routing.
    from AI_SQL_Analyzer.detectors.jobs import find_trending_jobs as _impl
    return _impl(_DB_PASSWORD, target_id=_CURRENT_TARGET_ID)


def querymetrics_has_jobname_column(conn) -> bool:
    from AI_SQL_Analyzer.utils.validation import querymetrics_has_jobname_column as _impl
    return _impl(conn)

def get_query_context(job_name: str) -> pd.DataFrame:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import get_query_context as _impl
    return _impl(job_name, _DB_PASSWORD)

def get_blocking_and_lock_evidence() -> pd.DataFrame:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import get_blocking_and_lock_evidence as _impl
    return _impl(HISTORICAL_MODE, TARGET_DATE, _DB_PASSWORD)


# ---------------------------
# Phase 2.5: Resource pressure detectors
# These query system_health (built into every SQL Server since 2008 — no setup needed)
# and OS ring buffer DMVs. Zero configuration required.
#
# THE CORE INSIGHT: A slow query has one of two causes:
#   1. Doing too much work  → high cpu_time, high logical_reads (tuning problem)
#   2. Waiting for a resource → low cpu_time, high elapsed_time (pressure problem)
# Detectors 4-6 identify the three most common resource pressure causes from experience:
#   Locking (deadlocks), Memory (RESOURCE_SEMAPHORE), CPU saturation.
# ---------------------------

def get_deadlock_evidence() -> pd.DataFrame:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import get_deadlock_evidence as _impl
    return _impl(HISTORICAL_MODE, TARGET_DATE, _DB_PASSWORD)


def get_memory_pressure_evidence() -> pd.DataFrame:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import get_memory_pressure_evidence as _impl
    return _impl(HISTORICAL_MODE, TARGET_DATE, _DB_PASSWORD)


def get_cpu_pressure_evidence() -> pd.DataFrame:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import get_cpu_pressure_evidence as _impl
    return _impl(HISTORICAL_MODE, TARGET_DATE, _DB_PASSWORD)


def is_sql_server_with_cdc_enabled() -> bool:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import is_sql_server_with_cdc_enabled as _impl
    return _impl(_DB_PASSWORD)


def is_sql_server() -> bool:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import is_sql_server as _impl
    return _impl(_DB_PASSWORD)


def get_cdc_log_pressure_evidence() -> pd.DataFrame:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import get_cdc_log_pressure_evidence as _impl
    return _impl(HISTORICAL_MODE, TARGET_DATE, _DB_PASSWORD)

def get_cross_database_pressure() -> pd.DataFrame:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import get_cross_database_pressure as _impl
    return _impl(HISTORICAL_MODE, TARGET_DATE, _DB_PASSWORD)

def get_long_running_execution_evidence() -> pd.DataFrame:
    from AI_SQL_Analyzer.data_sources.sqlserver_live import get_long_running_execution_evidence as _impl
    return _impl(HISTORICAL_MODE, TARGET_DATE, _DB_PASSWORD)

def sanitize_server_context(df: pd.DataFrame) -> pd.DataFrame:
    from AI_SQL_Analyzer.ai.sanitization import sanitize_server_context as _impl
    return _impl(df)


def get_blocking_for_window(
    event_start: datetime,
    event_end: datetime,
    live_snapshot: pd.DataFrame,
    tolerance_minutes: int = None
) -> tuple[pd.DataFrame, str]:
    from AI_SQL_Analyzer.knowledge_base.correlation import get_blocking_for_window as _impl
    # Phase 2: passes target_id and temporal settings explicitly.
    return _impl(
        event_start=event_start,
        event_end=event_end,
        live_snapshot=live_snapshot,
        tolerance_minutes=tolerance_minutes,
        historical_mode=HISTORICAL_MODE,
        connect_to_sql_server_fn=connect_to_sql_server,
        target_id=_CURRENT_TARGET_ID,
        temporal_correlation_minutes=TEMPORAL_CORRELATION_MINUTES,
        utc_offset_hours=float(os.getenv("DB_UTC_OFFSET_HOURS", "0")),
    )


def correlate_issues_by_time(issues: list[dict], tolerance_minutes: int = None) -> list[list[int]]:
    if tolerance_minutes is None:
        tolerance_minutes = TEMPORAL_CORRELATION_MINUTES

    from AI_SQL_Analyzer.knowledge_base.correlation import correlate_issues_by_time as _impl
    return _impl(issues=issues, tolerance_minutes=tolerance_minutes)


def find_historical_patterns(issue_type: str, job_name: str, event_start: datetime = None) -> str:
    from AI_SQL_Analyzer.knowledge_base.correlation import find_historical_patterns as _impl
    # Phase 2: target_id ensures pattern queries hit the right target.
    return _impl(
        issue_type=issue_type,
        job_name=job_name,
        event_start=event_start,
        connect_to_sql_server_fn=connect_to_sql_server,
        target_id=_CURRENT_TARGET_ID,
    )


def build_correlation_context(issue_idx: int, group: list[int], all_issues: list[dict]) -> str:
    from AI_SQL_Analyzer.knowledge_base.correlation import build_correlation_context as _impl
    return _impl(issue_idx=issue_idx, group=group, all_issues=all_issues)


def detect_cdc_log_pressure_pattern(cdc_df: pd.DataFrame) -> bool:
    from AI_SQL_Analyzer.detectors.cdc import detect_cdc_log_pressure_pattern as _impl
    return _impl(cdc_df)


# ---------------------------
# Phase 1: Historical snapshot query functions
# ---------------------------
# When --date is provided, these replace live DMV queries by reading from
# the 4 snapshot tables populated by collect_snapshots.py.
# Each function returns a DataFrame in the SAME schema as its live counterpart.
# ---------------------------

def get_cdc_log_pressure_evidence_historical(target_date: datetime) -> pd.DataFrame:
    """
    Query SnapshotCdcLogPressure for a specific date.
    Returns DataFrame matching live get_cdc_log_pressure_evidence() schema,
    including attrs for max_avg_write_ms, top_stall_db, top_stall_ms.

    Fix 5: Added so --date historical mode replays CDC pressure from snapshot
    table instead of querying live sys.dm_cdc_log_scan_sessions (which only
    retains ~64 sessions and resets frequently on busy servers).
    """
    from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import get_cdc_log_pressure_evidence_historical as _impl
    return _impl(target_date, _DB_PASSWORD)


def get_blocking_evidence_historical(target_date: datetime) -> pd.DataFrame:
    """
    Query SnapshotBlocking table for a specific date.
    Returns DataFrame matching live get_blocking_and_lock_evidence() schema.
    """
    from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import get_blocking_evidence_historical as _impl
    return _impl(target_date, _DB_PASSWORD)

def get_deadlock_evidence_historical(target_date: datetime) -> pd.DataFrame:
    """
    Query SnapshotDeadlocks table for a specific date.
    Returns DataFrame matching live get_deadlock_evidence() schema.
    """
    from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import get_deadlock_evidence_historical as _impl
    return _impl(target_date, _DB_PASSWORD)


def get_memory_pressure_evidence_historical(target_date: datetime) -> pd.DataFrame:
    """
    Query SnapshotMemoryPressure table for a specific date.
    Returns DataFrame matching live get_memory_pressure_evidence() schema,
    including attrs for server_memory_pct and available_physical_kb.
    """
    from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import get_memory_pressure_evidence_historical as _impl
    return _impl(target_date, _DB_PASSWORD)

def get_cpu_pressure_evidence_historical(target_date: datetime) -> pd.DataFrame:
    """
    Query SnapshotCpuPressure table for a specific date.
    Returns DataFrame matching live get_cpu_pressure_evidence() schema,
    including attrs for avg_sql_cpu_pct, max_sql_cpu_pct, cpu_samples.
    """
    from AI_SQL_Analyzer.data_sources.sqlserver_snapshots import get_cpu_pressure_evidence_historical as _impl
    return _impl(target_date, _DB_PASSWORD)


def detect_deadlock_pattern(deadlock_df: pd.DataFrame) -> bool:
    """Returns True if any deadlocks in last 2 hours."""
    from AI_SQL_Analyzer.detectors.deadlocks import detect_deadlock_pattern as _impl
    return _impl(deadlock_df)


def detect_memory_pressure_pattern(memory_df: pd.DataFrame) -> bool:
    """Returns True if sessions are actively waiting for memory grants."""
    from AI_SQL_Analyzer.detectors.resources import detect_memory_pressure_pattern as _impl
    return _impl(memory_df)


def detect_cpu_pressure_pattern(cpu_df: pd.DataFrame) -> bool:
    """
    Returns True if SQL Server CPU is sustained above 80% OR spiked above 95%.
    Requires at least 5 samples to avoid false positives from momentary spikes.
    """
    from AI_SQL_Analyzer.detectors.resources import detect_cpu_pressure_pattern as _impl
    return _impl(cpu_df)


def detect_refresh_contention_pattern(block_df: pd.DataFrame) -> bool:
    """
    Returns True if active lock waits (LCK_M_*) or blocked sessions are present.
    Intentionally broad — false positives are better than false negatives at triage time.
    Downstream AI analysis filters to the likely root cause.
    """
    from AI_SQL_Analyzer.detectors.blocking import detect_refresh_contention_pattern as _impl
    return _impl(block_df)


def detect_long_running_execution_pattern(lr_df: pd.DataFrame) -> bool:
    """
    Returns True if any active session has severity_score >= SEVERITY_WARN_THRESHOLD.
    DataFrame must already be scored by get_long_running_execution_evidence().
    """
    from AI_SQL_Analyzer.detectors.long_running import detect_long_running_execution_pattern as _impl
    return _impl(lr_df)


# ── Detector 9 proxies ────────────────────────────────────────────────────────

def get_query_intelligence_evidence() -> dict:
    """Proxy: collect missing-index, plan-instability, and top-resource evidence."""
    from AI_SQL_Analyzer.detectors.query_intelligence import get_query_intelligence_evidence as _impl
    return _impl(_DB_PASSWORD)


def detect_query_intelligence_pattern(
    missing_idx_df, plan_instability_df, top_resource_df,
    index_pressure_df=None,      # Signal D — backward-compatible default
    stale_stats_df=None,         # Signal E — backward-compatible default
    implicit_convert_df=None,    # Signal F — backward-compatible default
    sampled_stats_quality_df=None, # Signal G — backward-compatible default
) -> bool:
    """Proxy: True if any D9 signal crosses its threshold (A/B/C/D/E/F/G)."""
    from AI_SQL_Analyzer.detectors.query_intelligence import detect_query_intelligence_pattern as _impl
    return _impl(missing_idx_df, plan_instability_df, top_resource_df,
                 index_pressure_df, stale_stats_df, implicit_convert_df,
                 sampled_stats_quality_df)


def build_query_intelligence_description(
    missing_idx_df, plan_instability_df, top_resource_df,
    index_pressure_df=None,      # Signal D — backward-compatible default
    stale_stats_df=None,         # Signal E — backward-compatible default
    implicit_convert_df=None,    # Signal F — backward-compatible default
    sampled_stats_quality_df=None, # Signal G — backward-compatible default
) -> str:
    """Proxy: build description string for register_issue() (Signals A/B/C/D/E/F/G)."""
    from AI_SQL_Analyzer.detectors.query_intelligence import build_query_intelligence_description as _impl
    return _impl(missing_idx_df, plan_instability_df, top_resource_df,
                 index_pressure_df, stale_stats_df, implicit_convert_df,
                 sampled_stats_quality_df)


# ── Detector 10 proxies ───────────────────────────────────────────────────────

def get_tempdb_pressure_evidence() -> dict:
    """Proxy: collect tempdb evidence — signals A, B, C, D."""
    from AI_SQL_Analyzer.detectors.tempdb_pressure import get_tempdb_pressure_evidence as _impl
    return _impl(_DB_PASSWORD)


def detect_tempdb_pressure_pattern(
    session_usage_df, pagelatch_df,
    file_space_df=None, net_growth_df=None,
) -> bool:
    """Proxy: True if any D10 signal (A/B/C/D) crosses its threshold."""
    from AI_SQL_Analyzer.detectors.tempdb_pressure import detect_tempdb_pressure_pattern as _impl
    return _impl(session_usage_df, pagelatch_df, file_space_df, net_growth_df)


def build_tempdb_pressure_description(
    session_usage_df, pagelatch_df,
    file_space_df=None, net_growth_df=None,
) -> str:
    """Proxy: build description string for register_issue()."""
    from AI_SQL_Analyzer.detectors.tempdb_pressure import build_tempdb_pressure_description as _impl
    return _impl(session_usage_df, pagelatch_df, file_space_df, net_growth_df)


# ── Detector 11 proxies ───────────────────────────────────────────────────────

def get_io_saturation_evidence() -> dict:
    """Proxy: collect data-file stall and PAGEIOLATCH evidence."""
    from AI_SQL_Analyzer.detectors.io_saturation import get_io_saturation_evidence as _impl
    return _impl(_DB_PASSWORD)


def detect_io_saturation_pattern(file_stats_df, pageiolatch_df) -> bool:
    """Proxy: True if any D11 signal crosses its threshold."""
    from AI_SQL_Analyzer.detectors.io_saturation import detect_io_saturation_pattern as _impl
    return _impl(file_stats_df, pageiolatch_df)


def build_io_saturation_description(file_stats_df, pageiolatch_df) -> str:
    """Proxy: build description string for register_issue()."""
    from AI_SQL_Analyzer.detectors.io_saturation import build_io_saturation_description as _impl
    return _impl(file_stats_df, pageiolatch_df)


# ── Detector 10 proxies (second block — kept for call-site compatibility) ──────

def get_tempdb_pressure_evidence() -> dict:  # noqa: F811
    """Proxy: collect tempdb evidence — signals A, B, C, D."""
    from AI_SQL_Analyzer.detectors.tempdb_pressure import get_tempdb_pressure_evidence as _impl
    return _impl(_DB_PASSWORD)


def detect_tempdb_pressure_pattern(  # noqa: F811
    session_usage_df, pagelatch_df,
    file_space_df=None, net_growth_df=None,
) -> bool:
    """Proxy: True if any D10 signal (A/B/C/D) crosses its threshold."""
    from AI_SQL_Analyzer.detectors.tempdb_pressure import detect_tempdb_pressure_pattern as _impl
    return _impl(session_usage_df, pagelatch_df, file_space_df, net_growth_df)


def build_tempdb_pressure_description(  # noqa: F811
    session_usage_df, pagelatch_df,
    file_space_df=None, net_growth_df=None,
) -> str:
    """Proxy: build description string for register_issue()."""
    from AI_SQL_Analyzer.detectors.tempdb_pressure import build_tempdb_pressure_description as _impl
    return _impl(session_usage_df, pagelatch_df, file_space_df, net_growth_df)


# ── Detector 11 proxies ───────────────────────────────────────────────────────

def get_io_saturation_evidence() -> dict:  # noqa: F811
    """Proxy: collect data-file stall and PAGEIOLATCH evidence."""
    from AI_SQL_Analyzer.detectors.io_saturation import get_io_saturation_evidence as _impl
    return _impl(_DB_PASSWORD)


def detect_io_saturation_pattern(file_stats_df, pageiolatch_df) -> bool:
    """Proxy: True if any D11 signal crosses its threshold."""
    from AI_SQL_Analyzer.detectors.io_saturation import detect_io_saturation_pattern as _impl
    return _impl(file_stats_df, pageiolatch_df)


def build_io_saturation_description(file_stats_df, pageiolatch_df) -> str:
    """Proxy: build description string for register_issue()."""
    from AI_SQL_Analyzer.detectors.io_saturation import build_io_saturation_description as _impl
    return _impl(file_stats_df, pageiolatch_df)


# ── Detector 14: Hot page / last-page insert latch contention ─────────────────
def get_hot_page_latch_evidence() -> dict:
    """Proxy: collect PAGELATCH_EX/SH evidence on user-database pages (not tempdb)."""
    from AI_SQL_Analyzer.detectors.hot_page_latch import get_hot_page_latch_evidence as _impl
    return _impl(_DB_PASSWORD)


def detect_hot_page_latch_pattern(hot_page_df) -> bool:
    """Proxy: True if any user-database page has >= HOT_PAGE_WAITER_THRESHOLD PAGELATCH waiters."""
    from AI_SQL_Analyzer.detectors.hot_page_latch import detect_hot_page_latch_pattern as _impl
    return _impl(hot_page_df)


def build_hot_page_latch_description(hot_page_df, waiters_df=None) -> str:
    """Proxy: build description string for register_issue()."""
    from AI_SQL_Analyzer.detectors.hot_page_latch import build_hot_page_latch_description as _impl
    return _impl(hot_page_df, waiters_df)


# ── Detector 16: Worker thread starvation — live-only ─────────────────────────
def get_worker_thread_starvation_evidence() -> dict:
    """Proxy: collect THREADPOOL waiter + scheduler saturation evidence."""
    from AI_SQL_Analyzer.detectors.worker_thread_starvation import (
        get_worker_thread_starvation_evidence as _impl,
    )
    return _impl(_DB_PASSWORD)


def detect_worker_thread_starvation_pattern(waiters_df, schedulers_df) -> bool:
    """Proxy: True when live THREADPOOL waiters AND scheduler work queue > 0."""
    from AI_SQL_Analyzer.detectors.worker_thread_starvation import (
        detect_worker_thread_starvation_pattern as _impl,
    )
    return _impl(waiters_df, schedulers_df)


def build_worker_thread_starvation_description(
    waiters_df, schedulers_df, sys_info_df=None
) -> str:
    """Proxy: build description string for register_issue()."""
    from AI_SQL_Analyzer.detectors.worker_thread_starvation import (
        build_worker_thread_starvation_description as _impl,
    )
    return _impl(waiters_df, schedulers_df, sys_info_df)


# --------------------------------------------
# Phase 2.5: Knowledge base (Runbooks) retrieval
# (PostgreSQL + pgvector)
# --------------------------------------------

_EMBEDDING_MODEL = None


def connect_postgres():
    """
    Connect to PostgreSQL using credentials from environment variables.

    Required .env variables:
      PG_HOST     — hostname (default: localhost)
      PG_PORT     — port     (default: 5432)
      PG_DATABASE — database (default: opsinsights_kb)
      PG_USER     — login    (default: opsinsights_ro — read-only role)
      PG_PASSWORD — validated at startup; no hardcoded default
      PG_SSLMODE  — ssl mode (default: require for non-localhost connections)
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_postgres as _impl
    return _impl(_PG_PASSWORD)


def get_embedding_model():
    """Wrapper to module implementation."""
    from AI_SQL_Analyzer.knowledge_base.embeddings import get_embedding_model as _impl
    return _impl()

def retrieve_relevant_runbooks(
    issue_description: str,
    issue_type: str = None,
    top_k: int = 3,
    min_similarity: float = 0.40,
) -> list[dict]:
    """Wrapper to module implementation (no behavior change)."""
    from AI_SQL_Analyzer.knowledge_base.retrieval import retrieve_relevant_runbooks as _impl
    # Phase 2: use the correct runbook mapping for the engine.
    # PostgreSQL incidents must retrieve PostgreSQL runbooks (pg_memory_pressure,
    # wal_replication etc.) not SQL Server runbooks (cdc_log_pressure, RESOURCE_SEMAPHORE).
    _active_mapping = (
        PG_ISSUE_TYPE_TO_RUNBOOK_TYPE
        if _CURRENT_ENGINE == "postgresql"
        else ISSUE_TYPE_TO_RUNBOOK_TYPE
    )
    return _impl(issue_description=issue_description, issue_type=issue_type, top_k=top_k, min_similarity=min_similarity, issue_type_to_runbook_type=_active_mapping, connect_postgres_fn=connect_postgres, )


# --------------------------------------------
# Cross-incident memory
# --------------------------------------------

def fetch_recent_incidents_for_job(job_name: str) -> pd.DataFrame:
    """Proxy → AI_SQL_Analyzer.knowledge_base.incident_memory."""
    from AI_SQL_Analyzer.knowledge_base.incident_memory import (
        fetch_recent_incidents_for_job as _impl,
    )
    # Phase 2: target_id ensures memory is read from the correct target.
    return _impl(
        job_name=job_name,
        connect_to_sql_server_fn=connect_to_sql_server,
        incident_memory_top_n=INCIDENT_MEMORY_TOP_N,
        incident_lookback_days=INCIDENT_LOOKBACK_DAYS,
        target_id=_CURRENT_TARGET_ID,
    )


def summarize_job_memory(job_name: str, job_memory_df: pd.DataFrame) -> str:
    """Proxy → AI_SQL_Analyzer.knowledge_base.incident_memory."""
    from AI_SQL_Analyzer.knowledge_base.incident_memory import (
        summarize_job_memory as _impl,
    )
    return _impl(
        job_name=job_name,
        job_memory_df=job_memory_df,
        lookback_days=INCIDENT_LOOKBACK_DAYS,
    )


def summarize_this_run(issues: list) -> str:
    """Proxy → AI_SQL_Analyzer.knowledge_base.incident_memory."""
    from AI_SQL_Analyzer.knowledge_base.incident_memory import (
        summarize_this_run as _impl,
    )
    return _impl(issues)


# ---------------------------
# Issue aggregator
# ---------------------------

def register_issue(
    issues: list,
    issue_type: str,
    job_name: str,
    current: float,
    baseline: float,
    query_data: pd.DataFrame,
    block_df: pd.DataFrame,
    description: str,
    resource_df: pd.DataFrame = None,   # deadlock / memory / CPU evidence
    event_start: datetime = None,  # NEW
    event_end: datetime = None,    # NEW
) -> None:
    """
    Package a detected problem into a common format.
    Memory fields are populated later (once, before the analysis loop).
    """
    issues.append({
        "issue_type":          issue_type,
        "job_name":            job_name,
        "current":             float(current)  if current  is not None else 0.0,
        "baseline":            float(baseline) if baseline is not None else 0.0,
        "query_data":          query_data  if query_data  is not None else pd.DataFrame(),
        "block_df":            block_df    if block_df    is not None else pd.DataFrame(),
        "resource_df":         resource_df if resource_df is not None else pd.DataFrame(),
        "description":         description,
        "job_memory_summary":  "",   # populated in main before analysis loop
        "run_context_summary": "",   # populated in main before analysis loop
        "event_start": event_start,     # NEW
        "event_end": event_end,         # NEW
    })


# ---------------------------
# Phase 3: AI analysis
# ---------------------------

def analyze_with_ai(
    issue_type: str,
    job_name: str,
    current: float,
    baseline: float,
    query_data: pd.DataFrame,
    block_df: pd.DataFrame,
    job_memory_summary: str = "",
    run_context_summary: str = "",
    resource_df: pd.DataFrame = None,   # deadlock / memory / CPU evidence
    blocking_timing_note: str = "",
    correlation_context: str = "",
    pattern_context: str = "",
    server_context: pd.DataFrame = None,
    engine: str = "sqlserver",          # Phase 2: controls prompt persona
) -> str:
    _init_ai_client()
    """
    Build a rich diagnostic prompt and call Claude.

    Prompt contains (in order):
      1. Role + diagnostic rules
      2. Incident summary (duration delta, pct_slower)
      3. Cross-incident memory (same job history)
      4. This-run context (other concurrent issues)
      5. Query regression detail (plan_id, plan_count, duration)
      6. Real-time blocking/lock DMV snapshot (sanitized)
      7. Resource pressure evidence (deadlock / memory / CPU)
      8. Relevant runbooks (RAG from pgvector, scoped to issue_type)
      9. JSON output requirements

    Returns raw text from Claude — caller must json.loads(extract_json_object(result)).
    """
    pct_slower = ((current / baseline) - 1) * 100 if baseline else 0.0

    # --- SECURITY: Sanitize sensitive fields if enabled ---
    # Always sanitize — SANITIZE_SENSITIVE_FIELDS is hardcoded True
    if block_df is not None and len(block_df) > 0:
        block_df = sanitize_block_df(block_df)
    if resource_df is not None and len(resource_df) > 0:
        resource_df = sanitize_resource_df(resource_df, issue_type)

    # --- Build issue_description for vector search ---
    # Phase 1 fix: Resource pressure issues (deadlock, memory_pressure, cpu_pressure)
    # use synthetic job names like "DEADLOCK_EVENT". Don't say "SQL Agent job 'DEADLOCK_EVENT'
    # ran 0% slower" — that's misleading. Instead, lead with the resource pressure signal.
    
    if issue_type in (
        "deadlock", "memory_pressure", "cpu_pressure",
        "cdc_log_pressure", "long_running_execution",
        "worker_thread_starvation",
    ):
        # Resource pressure path: description driven by resource evidence, not job duration.
        # Engine-branched so the vector search query uses the correct vocabulary —
        # a PostgreSQL WAL replication description must not contain SQL Server CDC terms.
        issue_description = f"{issue_type.replace('_', ' ').title()} detected. "

        _is_pg = (engine == "postgresql")

        if resource_df is not None and len(resource_df) > 0:
            if issue_type == "deadlock":
                if _is_pg:
                    mutual   = resource_df.attrs.get("mutual_waits", len(resource_df))
                    max_wait = resource_df.attrs.get("max_wait_seconds", 0.0)
                    obj      = resource_df.iloc[0].get("contested_object", "unknown") if len(resource_df) > 0 else "unknown"
                    issue_description += (
                        f"{mutual} mutual lock wait(s) detected in PostgreSQL. "
                        f"Sessions blocking each other — potential deadlock condition. "
                        f"Max wait: {max_wait:.0f}s. Contested relation: {obj}. "
                        f"Source: pg_stat_activity + pg_locks."
                    )
                else:
                    contested_obj = resource_df.iloc[0].get("contested_object", "unknown")
                    issue_description += (
                        f"{len(resource_df)} deadlock event(s) in observation window. "
                        f"Circular lock dependency — SQL Server killed victim session (error 1205). "
                        f"Contested object: {contested_obj}. "
                    )

            elif issue_type == "memory_pressure":
                if _is_pg:
                    maxwritten = resource_df.attrs.get("maxwritten_clean", 0)
                    fsync_ct   = resource_df.attrs.get("buffers_backend_fsync", 0)
                    level      = resource_df.attrs.get("memory_pressure_level", "MODERATE")
                    issue_description += (
                        f"PostgreSQL memory pressure level={level}. "
                        f"bgwriter: maxwritten_clean={maxwritten}, buffers_backend_fsync={fsync_ct}. "
                        f"{len(resource_df)} session(s) in BufferPin/IO wait. "
                        f"Source: pg_stat_bgwriter + pg_stat_activity."
                    )
                else:
                    mem_pct  = resource_df.attrs.get("server_memory_pct", 0)
                    avail_mb = resource_df.attrs.get("available_physical_kb", 0) // 1024
                    issue_description += (
                        f"{len(resource_df)} session(s) waiting on RESOURCE_SEMAPHORE. "
                        f"Server memory {mem_pct}% used, {avail_mb}MB available. "
                        f"Queries waiting for RAM grant before execution — "
                        f"low cpu_time, high elapsed_time signature."
                    )

            elif issue_type == "cpu_pressure":
                if _is_pg:
                    active  = resource_df.attrs.get("active_sessions", len(resource_df))
                    autovac = resource_df.attrs.get("autovacuum_workers", 0)
                    issue_description += (
                        f"PostgreSQL CPU pressure: {active} session(s) actively on CPU "
                        f"(no wait event), {autovac} autovacuum worker(s) running. "
                        f"Server-wide throughput degradation — all queries affected. "
                        f"Source: pg_stat_activity."
                    )
                else:
                    avg = resource_df.attrs.get("avg_sql_cpu_pct", 0)
                    mx  = resource_df.attrs.get("max_sql_cpu_pct", 0)
                    issue_description += (
                        f"SQL Server CPU avg={avg:.0f}% max={mx:.0f}%. "
                        f"{len(resource_df)} session(s) with SOS_SCHEDULER_YIELD or high cpu_time. "
                        f"Server-wide throughput degradation — all queries affected simultaneously."
                    )

            elif issue_type == "cdc_log_pressure":
                if _is_pg:
                    lag_bytes  = resource_df.attrs.get("max_lag_bytes", 0)
                    lag_secs   = resource_df.attrs.get("max_lag_seconds", 0.0)
                    inactive   = resource_df.attrs.get("inactive_slots", 0)
                    has_sync   = resource_df.attrs.get("has_sync_replica", False)
                    issue_description += (
                        f"WAL replication lag: {lag_bytes/1_000_000:.1f}MB / {lag_secs:.0f}s. "
                        f"Inactive replication slots: {inactive}. "
                        f"Has synchronous replica: {has_sync}. "
                        f"Source: pg_stat_replication + pg_replication_slots."
                    )
                else:
                    max_ms   = resource_df.attrs.get("max_avg_write_ms", 0.0)
                    top_db   = resource_df.attrs.get("top_stall_db", "unknown")
                    stuck_ct = 0
                    if "scan_status" in resource_df.columns:
                        stuck_ct = int(
                            resource_df["scan_status"]
                            .isin(["STUCK_ACTIVE", "STUCK_COMPLETED", "IDLE_HOLDING"])
                            .sum()
                        )
                    issue_description += (
                        f"{stuck_ct} stuck/idle CDC scan session(s) detected. "
                        f"Transaction log write latency {max_ms:.1f}ms avg on '{top_db}'. "
                        "CDC holding log open — causing WRITELOG waits for all concurrent DML workloads. "
                        "Prevents log truncation; cascades to CXCONSUMER and SOS_SCHEDULER_YIELD on downstream sessions."
                    )

            elif issue_type == "long_running_execution":
                alertable_ct  = resource_df.attrs.get("alertable_count", 0)
                critical_ct   = resource_df.attrs.get("critical_count", 0)
                warning_ct    = resource_df.attrs.get("warning_count", 0)
                max_elapsed   = resource_df.attrs.get("max_elapsed_min", 0.0)
                blocking_ct   = resource_df.attrs.get("blocking_others_count", 0)
                # Surface top reason_flags for the vector search so the runbook
                # retrieval encodes the specific risk signals, not just the issue type.
                top_flags = ""
                if "reason_flags" in resource_df.columns:
                    all_flags = (
                        resource_df[resource_df["severity"] != "IGNORE"]["reason_flags"]
                        .dropna()
                        .str.split(", ")
                        .explode()
                        .value_counts()
                        .head(4)
                        .index.tolist()
                    )
                    if all_flags:
                        top_flags = " Signals: " + ", ".join(all_flags) + "."
                issue_description += (
                    f"{alertable_ct} high-risk active session(s) — "
                    f"{critical_ct} CRITICAL, {warning_ct} WARNING. "
                    f"Longest running: {max_elapsed:.1f} min elapsed. "
                    f"{blocking_ct} session(s) blocking others.{top_flags}"
                )

            elif issue_type == "worker_thread_starvation":
                waiters     = resource_df.attrs.get("threadpool_waiter_count", 0)
                queue       = resource_df.attrs.get("total_work_queue", 0)
                saturated   = resource_df.attrs.get("saturated_schedulers", 0)
                max_workers = resource_df.attrs.get("max_workers_count", 0)
                issue_description += (
                    f"SQL Server worker thread starvation detected. "
                    f"{waiters} live THREADPOOL waiter(s) — tasks queued with no worker assigned. "
                    f"Scheduler work_queue_count total={queue}. "
                    f"{saturated} scheduler(s) at >=85% worker saturation. "
                    f"Instance max_workers_count={max_workers}. "
                    f"New requests may be queued without available workers — "
                    f"queries do not start, Agent jobs fail, logins may timeout."
                )
        # CRITICAL FIX 1: Removed the block that unconditionally overwrote
        # issue_description with a generic blocking/contention summary.
        # That code ran at the same indent level as the elif branches above,
        # meaning it always executed — replacing the resource-specific
        # description (deadlock detail, memory semaphore stats, CPU %, CDC lag)
        # with "Real-time blocking and lock contention detected." for EVERY
        # pressure issue type. Consequences:
        #   a) Runbook vector search encoded a blocking description for deadlock/
        #      memory/cpu/cdc issues → wrong runbook category retrieved, often
        #      failing the 0.40 similarity threshold entirely.
        #   b) The AI INCIDENT SUMMARY was "blocking detected" for CPU/memory/CDC
        #      pressure events, directly biasing root-cause analysis.
        # The block_df blocking evidence is still passed to the AI prompt via
        # the block_df argument and appears in its own evidence section.
    else:
        # Standard job slowdown path
        issue_description = (
            f"SQL Agent job '{job_name}' ran {pct_slower:.0f}% slower than baseline. "
            f"Current={current:.0f}s Baseline={baseline:.0f}s. "
        )
        if query_data is not None and len(query_data) > 0:
            parts = []
            for _, row in query_data.iterrows():
                bp = row.get("baseline_plan_count", 1)
                cp = row.get("current_plan_count", 1)
                stability = "plan stable" if cp == 1 else f"{cp} plan variants (possible sniffing)"
                parts.append(
                    f"Query {row['query_id']}: "
                    f"{row['baseline_duration_ms']:.0f}ms→{row['current_duration_ms']:.0f}ms, "
                    f"plan_id {row['baseline_plan']}→{row['current_plan']}, {stability}"
                )
            issue_description += "Query regressions: " + " | ".join(parts) + ". "

        if block_df is not None and len(block_df) > 0:
            issue_description += "Blocking/lock evidence present (LCK_M_* and/or blocking_session_id > 0)."

    # --- Retrieve runbooks scoped to this issue_type ---
    runbooks = retrieve_relevant_runbooks(
        issue_description=issue_description,
        issue_type=issue_type,
        top_k=3,
        min_similarity=0.40,
    )

    from AI_SQL_Analyzer.ai.prompts import build_ai_context as _build_ai_context

    context = _build_ai_context(
        SANITIZE_SENSITIVE_FIELDS=SANITIZE_SENSITIVE_FIELDS,
        issue_type=issue_type,
        job_name=job_name,
        current=current,
        baseline=baseline,
        pct_slower=pct_slower,
        query_data=query_data,
        block_df=block_df,
        job_memory_summary=job_memory_summary,
        run_context_summary=run_context_summary,
        resource_df=resource_df,
        blocking_timing_note=blocking_timing_note,
        correlation_context=correlation_context,
        pattern_context=pattern_context,
        server_context=server_context,
        runbooks=runbooks,
        engine=engine,                            # Phase 2: engine-aware prompt
    )

    return _call_ai_with_retries(context, issue_type, job_name)

def _call_ai_with_retries(context: str, issue_type: str, job_name: str) -> str:
    from AI_SQL_Analyzer.ai.client import call_claude_with_retries as _impl
    return _impl(
        client=client,
        model=CLAUDE_MODEL,
        context=context,
        issue_type=issue_type,
        job_name=job_name,
    )


def extract_json_object(text: str) -> str:
    """Proxy → AI_SQL_Analyzer.persistence.storage."""
    from AI_SQL_Analyzer.persistence.storage import extract_json_object as _impl
    return _impl(text)


def _validate_ai_response(result: dict) -> dict:
    """Proxy → AI_SQL_Analyzer.persistence.storage."""
    from AI_SQL_Analyzer.persistence.storage import _validate_ai_response as _impl
    return _impl(result)


def store_incident(
    incident_type: str,
    job_name: str,
    current: float,
    baseline: float,
    ai_analysis: str,
    event_start: datetime = None,
    event_end: datetime = None,
    concurrent_issues: list = None,
) -> int | None:
    """Proxy → AI_SQL_Analyzer.persistence.storage.
    Public signature is IDENTICAL to before — all call sites unchanged.
    Injects connect_to_sql_server, get_claude_model_fn, and target_id
    so storage.py never needs to import detect_issues.py.
    Phase 2: passes _CURRENT_TARGET_ID so PostgreSQL incidents are stored
    under the correct target_id instead of the SQL Server cached value.
    Phase 3: passes concurrent_issues for co-occurrence pattern detection.
    """
    from AI_SQL_Analyzer.persistence.storage import store_incident as _impl
    return _impl(
        incident_type=incident_type,
        job_name=job_name,
        current=current,
        baseline=baseline,
        ai_analysis=ai_analysis,
        connect_to_sql_server_fn=connect_to_sql_server,
        get_claude_model_fn=lambda: CLAUDE_MODEL,
        event_start=event_start,
        event_end=event_end,
        target_id=_CURRENT_TARGET_ID,  # Phase 2: explicit target_id
        concurrent_issues=concurrent_issues,  # Phase 3: co-occurrence storage
    )

# ─────────────────────────────────────────────────────────────────────────────
# Phase 1 & 2 helpers
# ─────────────────────────────────────────────────────────────────────────────

def _get_severity_score(issue: dict) -> int | None:
    """Proxy → AI_SQL_Analyzer.persistence.storage."""
    from AI_SQL_Analyzer.persistence.storage import _get_severity_score as _impl
    return _impl(issue)


def _record_alert_quality(
    issue_type: str,
    job_name: str,
    action: str,
    suppression_reason: str | None,
    incident_id: int | None,
    confidence_score: float | None,
    severity_score: int | None,
) -> None:
    """Proxy → AI_SQL_Analyzer.persistence.storage.
    Public signature is IDENTICAL to before — all call sites unchanged.
    Phase 2: passes _CURRENT_TARGET_ID so PostgreSQL alert quality records
    are stored under the correct target_id.
    """
    from AI_SQL_Analyzer.persistence.storage import _record_alert_quality as _impl
    return _impl(
        issue_type=issue_type,
        job_name=job_name,
        action=action,
        suppression_reason=suppression_reason,
        incident_id=incident_id,
        confidence_score=confidence_score,
        severity_score=severity_score,
        connect_to_sql_server_fn=connect_to_sql_server,
        target_id=_CURRENT_TARGET_ID,  # Phase 2: explicit target_id
    )


# ---------------------------
# Schema validation
# ---------------------------
# Constants kept here as public names so any code that ever imported them
# from detect_issues directly continues to work.
from AI_SQL_Analyzer.persistence.storage import (
    _REQUIRED_INCIDENTS_COLS,
    _INCIDENTS_DDL,
)


def validate_schema() -> None:
    """Proxy → AI_SQL_Analyzer.persistence.storage.
    Public signature is IDENTICAL to before — all call sites unchanged.
    """
    from AI_SQL_Analyzer.persistence.storage import validate_schema as _impl
    return _impl(connect_to_sql_server_fn=connect_to_sql_server)


# ─────────────────────────────────────────────────────────────────────────────
# Phase 5 helpers — demo mode and date-range replay
# These live outside main() so they can be imported by test_integration_demo.py
# without triggering the full CLI argument parser.
# ─────────────────────────────────────────────────────────────────────────────

def _run_analysis_loop(
    issues: list[dict],
    server_context_cached: pd.DataFrame,
    store_results: bool = True,
    engine: str = "sqlserver",          # Phase 2: controls AI prompt persona
) -> list[dict]:
    """
    Run the AI analysis loop over a pre-built issues list.

    Shared by the normal detection path, demo mode, and date-range replay.
    Returns a list of result dicts (one per issue, in order):
      {issue_type, job_name, analysis_text, result, confidence, incident_id}

    Parameters
    ----------
    issues            : list of issue dicts (from register_issue or demo fixtures)
    server_context_cached : sanitised cross-db DataFrame (may be empty)
    store_results     : if False (demo mode), skip store_incident() entirely
    engine            : 'sqlserver' | 'postgresql' — forwarded to analyze_with_ai()
                        so the AI prompt uses the correct persona and vocabulary.
    """
    if not issues:
        print("✅ No issues found.")
        return []

    print(f"🚨 Found {len(issues)} issue(s)\n")

    groups = correlate_issues_by_time(issues)
    run_results = []

    for i, issue in enumerate(issues):
        print("━" * 50)
        print(f"📊  Type:  {issue['issue_type']}")
        print(f"    Job:   {issue['job_name']}")
        print(f"    Desc:  {issue['description']}\n")

        if issue["issue_type"] == "contention_lock_blocking":
            print("⚠️  Pattern: ETL/report contention (blocking present in DMV snapshot).")
            print("   → Consult runbook: 'Blocking and Lock Contention'\n")

        # Suppression check (skipped in demo — demo incidents always proceed)
        if store_results:
            recent_for_job = fetch_recent_incidents_for_job(issue["job_name"])
            from AI_SQL_Analyzer.quality.suppression import should_suppress
            suppressed, suppress_reason = should_suppress(issue, recent_for_job)
            if suppressed:
                print(f"    ⏭️  Suppressed: {suppress_reason}\n")
                _record_alert_quality(
                    issue_type=issue["issue_type"],
                    job_name=issue["job_name"],
                    action="suppressed",
                    suppression_reason=suppress_reason,
                    incident_id=None,
                    confidence_score=None,
                    severity_score=_get_severity_score(issue),
                )
                run_results.append({
                    "issue_type": issue["issue_type"],
                    "job_name":   issue["job_name"],
                    "suppressed": True,
                    "reason":     suppress_reason,
                })
                continue

        my_group = next((g for g in groups if i in g), [i])
        pattern_context = ""
        if store_results:
            pattern_context = find_historical_patterns(
                issue["issue_type"], issue["job_name"], issue.get("event_start"),
            )
        correlation_context = build_correlation_context(i, my_group, issues)
        blocking_timing_note = issue.get("blocking_timing_note", "")

        # Build the concurrent issues payload from the correlation group.
        # This records which other issue types were firing at the same time
        # so future occurrences can detect co-occurrence patterns.
        concurrent_issues_payload = [
            {
                "issue_type": issues[j]["issue_type"],
                "job_name":   issues[j]["job_name"],
            }
            for j in my_group
            if j != i
        ]

        if NO_AI_MODE:
            print("ℹ️  AI analysis skipped (--no-ai mode).")
            print("   Runbook guidance above is still available for manual review.\n")
            analysis_text = (
                '{"root_cause": "AI analysis skipped (--no-ai mode)", '
                '"confidence": 0, "evidence": [], "recommended_actions": '
                '["Review runbook guidance printed above", '
                '"Re-run without --no-ai to get AI root cause analysis"]}'
            )
            incident_id = None
            if store_results:
                incident_id = store_incident(
                    issue["issue_type"], issue["job_name"],
                    issue["current"], issue["baseline"], analysis_text,
                    event_start=issue.get("event_start"),
                    event_end=issue.get("event_end"),
                    concurrent_issues=concurrent_issues_payload,
                )
                _record_alert_quality(
                    issue_type=issue["issue_type"], job_name=issue["job_name"],
                    action="fired", suppression_reason=None, incident_id=incident_id,
                    confidence_score=0.0, severity_score=_get_severity_score(issue),
                )
        else:
            _init_ai_client()
            print("🤖  Asking AI to analyze...\n")
            analysis_text = analyze_with_ai(
                issue_type=issue["issue_type"],
                job_name=issue["job_name"],
                current=issue["current"],
                baseline=issue["baseline"],
                query_data=issue["query_data"],
                block_df=issue["block_df"],
                resource_df=issue.get("resource_df"),
                blocking_timing_note=blocking_timing_note,
                correlation_context=correlation_context,
                pattern_context=pattern_context,
                server_context=server_context_cached,
                engine=engine,                       # Phase 2: correct AI persona
            )
            incident_id = None
            if store_results:
                incident_id = store_incident(
                    issue["issue_type"], issue["job_name"],
                    issue["current"], issue["baseline"], analysis_text,
                    event_start=issue.get("event_start"),
                    event_end=issue.get("event_end"),
                    concurrent_issues=concurrent_issues_payload,
                )
                _conf_for_aq = None
                try:
                    _conf_for_aq = _validate_ai_response(
                        json.loads(extract_json_object(analysis_text))
                    ).get("confidence")
                except Exception:
                    pass
                _record_alert_quality(
                    issue_type=issue["issue_type"], job_name=issue["job_name"],
                    action="fired", suppression_reason=None, incident_id=incident_id,
                    confidence_score=_conf_for_aq, severity_score=_get_severity_score(issue),
                )

            try:
                result = json.loads(extract_json_object(analysis_text))
                print("🔍  AI Analysis:")
                print(f"    Root Cause:  {result.get('root_cause', 'Unknown')}")
                print(f"    Confidence:  {result.get('confidence', 0) * 100:.0f}%")
                print("\n    Evidence:")
                for ev in result.get("evidence", []):
                    print(f"      • {ev}")
                print("\n    Recommended Actions:")
                for idx, action in enumerate(result.get("recommended_actions", []), start=1):
                    print(f"      {idx}. {action}")
            except Exception:
                print(f"Raw AI Response:\n{analysis_text}")

        try:
            parsed = _validate_ai_response(json.loads(extract_json_object(analysis_text)))
        except Exception:
            parsed = {"root_cause": "", "confidence": 0.0, "evidence": [], "recommended_actions": []}

        # ── Notifications ────────────────────────────────────────────────────
        # Fire after store_incident() so the incident_id is available.
        # Skipped in demo mode (store_results=False) — no real incident stored.
        # send_notifications() is a no-op when no webhook/SMTP is configured.
        if store_results and incident_id is not None:
            try:
                from notify import send_notifications
                send_notifications(issue, parsed)
            except Exception as _notify_exc:
                # Never let a notification failure abort the analysis loop
                print(f"  ⚠️  Notification error (non-fatal): {_notify_exc}")

        run_results.append({
            "issue_type":  issue["issue_type"],
            "job_name":    issue["job_name"],
            "suppressed":  False,
            "analysis":    analysis_text,
            "result":      parsed,
            "confidence":  parsed.get("confidence", 0.0),
            "incident_id": incident_id if store_results else None,
        })
        print()

    return run_results


def _run_demo_mode(no_ai: bool = False) -> int:
    """
    Phase 5: Run the full AI pipeline against 7 synthetic demo incidents.

    No database connection is required. Results are NOT stored.
    Combine with --no-ai to preview prompts without API calls.
    """
    global NO_AI_MODE
    NO_AI_MODE = no_ai

    print("━" * 60)
    print("  AI SQL Analyzer — DEMO MODE")
    print("  7 synthetic incidents | No database connection required")
    if no_ai:
        print("  --no-ai: prompts will be printed, no API calls made")
    print("━" * 60 + "\n")

    try:
        from tests.fixtures.demo_incidents import get_demo_issues
    except ImportError:
        # Try relative path for deployments where tests/ is not on sys.path
        import sys, os
        sys.path.insert(0, os.path.join(os.path.dirname(__file__)))
        from tests.fixtures.demo_incidents import get_demo_issues

    issues = get_demo_issues()
    server_context_empty = pd.DataFrame()

    _run_analysis_loop(issues, server_context_empty, store_results=False)

    print("━" * 60)
    print("  Demo complete — results were NOT stored to dbo.Incidents.")
    print("  Run without --demo to analyse your live SQL Server instance.")
    print("━" * 60)
    return 0


def _run_date_range(date_range_str: str, no_ai: bool = False) -> int:
    """
    Phase 5: Run historical analysis for each date in a START:END range.

    Format: YYYY-MM-DD:YYYY-MM-DD
    Results are stored to dbo.Incidents for each date (same as --date).
    Uses the same detection and analysis pipeline as the normal historical path.
    """
    global HISTORICAL_MODE, TARGET_DATE, NO_AI_MODE
    NO_AI_MODE = no_ai

    # ── Parse range ──────────────────────────────────────────────────────────
    try:
        parts = date_range_str.strip().split(":")
        if len(parts) != 2:
            raise ValueError("expected exactly one ':'")
        range_start = datetime.strptime(parts[0].strip(), "%Y-%m-%d")
        range_end   = datetime.strptime(parts[1].strip(), "%Y-%m-%d")
    except ValueError as exc:
        print(f"❌  Invalid --date-range format: '{date_range_str}'")
        print(f"   Expected YYYY-MM-DD:YYYY-MM-DD (e.g. 2026-02-11:2026-02-13)")
        print(f"   Parse error: {exc}")
        return 1

    if range_end < range_start:
        print(f"❌  --date-range end ({parts[1]}) is before start ({parts[0]})")
        return 1

    # Build list of dates to replay
    dates: list[datetime] = []
    current = range_start
    while current <= range_end:
        dates.append(current)
        current += timedelta(days=1)

    print(f"📅  Date-range replay: {parts[0]} → {parts[1]}  ({len(dates)} date(s))\n")

    # ── Preflight once (not per date) ────────────────────────────────────────
    if not is_sql_server():
        print("⚠️  Not connected to SQL Server — aborting date-range replay.")
        return 1
    validate_schema()
    print()

    # ── Replay each date ─────────────────────────────────────────────────────
    total_issues = 0
    for replay_date in dates:
        TARGET_DATE     = replay_date
        HISTORICAL_MODE = True
        label = replay_date.strftime("%Y-%m-%d")
        print(f"\n{'═' * 60}")
        print(f"  Replaying {label} ...")
        print(f"{'═' * 60}\n")

        issues: list[dict] = []

        # Shared evidence for this date
        blocking_snapshot     = get_blocking_and_lock_evidence()
        _raw_ctx              = get_cross_database_pressure()
        server_context_cached = sanitize_server_context(_raw_ctx)

        # ── Run all 8 detectors for this date ─────────────────────────────
        slow_jobs = find_slow_jobs()
        if slow_jobs is not None and len(slow_jobs) > 0:
            for _, row in slow_jobs.iterrows():
                event_start = row["run_date"]
                event_end   = row.get("run_end_date")
                if event_end is None and row.get("duration_seconds"):
                    event_end = event_start + timedelta(seconds=row["duration_seconds"])
                query_data = get_query_context(row["job_name"])
                scoped_block_df, timing_note = get_blocking_for_window(
                    event_start, event_end, blocking_snapshot
                )
                desc = (
                    f"Job '{row['job_name']}' is {row['pct_slower']:.0f}% slower than baseline. "
                    f"Current={row['current_duration']:.0f}s Baseline={row['baseline_duration']:.0f}s."
                )
                register_issue(
                    issues=issues, issue_type="job_slowdown",
                    job_name=row["job_name"],
                    current=row["current_duration"], baseline=row["baseline_duration"],
                    query_data=query_data, block_df=scoped_block_df, description=desc,
                    event_start=event_start, event_end=event_end,
                )
                issues[-1]["blocking_timing_note"] = timing_note

        if detect_refresh_contention_pattern(blocking_snapshot):
            register_issue(
                issues=issues, issue_type="contention_lock_blocking",
                job_name="REALTIME_CONTENTION", current=0, baseline=0,
                query_data=pd.DataFrame(), block_df=blocking_snapshot,
                description="Real-time contention: blocking/lock waits active in DMV snapshot.",
            )

        trending = find_trending_jobs()
        if trending is not None and len(trending) > 0:
            for _, row in trending.iterrows():
                desc = (
                    f"Job '{row['job_name']}' trending: slope={row['slope_seconds_per_run']:.1f}s/run. "
                    f"Latest={row['latest_duration_seconds']:.0f}s avg={row['period_avg_seconds']:.0f}s."
                )
                register_issue(
                    issues=issues, issue_type="job_slowdown",
                    job_name=row["job_name"],
                    current=row["latest_duration_seconds"], baseline=row["period_avg_seconds"],
                    query_data=get_query_context(row["job_name"]),
                    block_df=pd.DataFrame(), description=desc,
                )

        deadlock_df = get_deadlock_evidence()
        if detect_deadlock_pattern(deadlock_df):
            dl_time = None
            if "deadlock_time" in deadlock_df.columns and len(deadlock_df) > 0:
                t = deadlock_df.iloc[0]["deadlock_time"]
                dl_time = t.to_pydatetime() if hasattr(t, "to_pydatetime") else t
            register_issue(
                issues=issues, issue_type="deadlock", job_name="DEADLOCK_EVENT",
                current=0, baseline=0, query_data=pd.DataFrame(), block_df=pd.DataFrame(),
                description=f"Deadlock: {len(deadlock_df)} event(s). Object: {deadlock_df.iloc[0].get('contested_object','unknown')}.",
                resource_df=deadlock_df, event_start=dl_time, event_end=dl_time,
            )

        memory_df = get_memory_pressure_evidence()
        if detect_memory_pressure_pattern(memory_df):
            register_issue(
                issues=issues, issue_type="memory_pressure", job_name="MEMORY_PRESSURE",
                current=0, baseline=0, query_data=pd.DataFrame(), block_df=pd.DataFrame(),
                description=f"Memory pressure: {len(memory_df)} RESOURCE_SEMAPHORE waiter(s).",
                resource_df=memory_df, event_start=TARGET_DATE, event_end=TARGET_DATE,
            )

        cpu_df = get_cpu_pressure_evidence()
        if detect_cpu_pressure_pattern(cpu_df):
            register_issue(
                issues=issues, issue_type="cpu_pressure", job_name="CPU_PRESSURE",
                current=0, baseline=0, query_data=pd.DataFrame(), block_df=pd.DataFrame(),
                description=f"CPU pressure: avg={cpu_df.attrs.get('avg_sql_cpu_pct',0):.0f}%.",
                resource_df=cpu_df, event_start=TARGET_DATE, event_end=TARGET_DATE,
            )

        cdc_df = get_cdc_log_pressure_evidence()
        if detect_cdc_log_pressure_pattern(cdc_df):
            register_issue(
                issues=issues, issue_type="cdc_log_pressure", job_name="CDC_LOG_SCAN",
                current=0, baseline=0, query_data=pd.DataFrame(), block_df=pd.DataFrame(),
                description=f"CDC log pressure: {cdc_df.attrs.get('max_avg_write_ms',0):.1f}ms write latency.",
                resource_df=cdc_df, event_start=TARGET_DATE, event_end=TARGET_DATE,
            )
        # D8 is live-only — skipped in all historical replay


        # ── Detector 9: Query intelligence ─────────────────────────────────────
        # Fires in BOTH live and historical mode.
        # Signal D (index_pressure) is collected inside get_query_intelligence_evidence()
        # and passed through so the AI receives the complete index strategy picture
        # in one incident: tables that need indexes AND tables burdened by unused ones.
        # Signal E (stale_stats) and Signal F (implicit_conversions) added in v3.9.0.
        qi_evidence      = get_query_intelligence_evidence()
        qi_missing       = qi_evidence.get("missing_indexes",      pd.DataFrame())
        qi_plans         = qi_evidence.get("plan_instability",     pd.DataFrame())
        qi_top           = qi_evidence.get("top_resource",         pd.DataFrame())
        qi_idx_press     = qi_evidence.get("index_pressure",       pd.DataFrame())  # Signal D
        qi_stale_stats   = qi_evidence.get("stale_stats",          pd.DataFrame())  # Signal E
        qi_implicit_conv = qi_evidence.get("implicit_conversions", pd.DataFrame())  # Signal F
        qi_sampled_stats = qi_evidence.get("sampled_stats_quality", pd.DataFrame()) # Signal G
        if detect_query_intelligence_pattern(
            qi_missing, qi_plans, qi_top, qi_idx_press,
            qi_stale_stats, qi_implicit_conv, qi_sampled_stats,
        ):
            qi_desc = build_query_intelligence_description(
                qi_missing, qi_plans, qi_top, qi_idx_press,
                qi_stale_stats, qi_implicit_conv, qi_sampled_stats,
            )
            qi_combined = pd.concat(
                [df for df in [qi_missing, qi_plans, qi_top, qi_idx_press,
                                qi_stale_stats, qi_implicit_conv,
                                qi_sampled_stats] if len(df) > 0],
                ignore_index=True,
            )
            qi_combined.attrs["missing_index_count"]    = len(qi_missing)
            qi_combined.attrs["plan_instability_count"] = len(qi_plans)
            qi_combined.attrs["top_resource_count"]     = len(qi_top)
            qi_combined.attrs["index_pressure_count"]   = len(qi_idx_press)   # Signal D
            qi_combined.attrs["stale_stats_count"]      = len(qi_stale_stats)  # Signal E
            qi_combined.attrs["implicit_convert_count"] = len(qi_implicit_conv) # Signal F
            qi_combined.attrs["sampled_stats_count"]    = len(qi_sampled_stats) # Signal G
            register_issue(
                issues=issues,
                issue_type="query_intelligence",
                job_name="QUERY_INTELLIGENCE",
                current=0,
                baseline=0,
                query_data=pd.DataFrame(),
                block_df=pd.DataFrame(),
                description=qi_desc,
                resource_df=qi_combined,
                event_start=TARGET_DATE,
                event_end=TARGET_DATE,
            )
        # ── Detectors 10, 11, 14 are live-only — skipped in date-range replay ──
        # sys.dm_db_session_space_usage, sys.dm_io_virtual_file_stats, and
        # sys.dm_os_waiting_tasks reflect the current instant only. There is no
        # snapshot table for these signals. Running them in historical replay
        # always returns live (not historical) data, which is misleading in a
        # postmortem context and can produce duplicate incidents.

        results = _run_analysis_loop(issues, server_context_cached, store_results=True)
        total_issues += len([r for r in results if not r.get("suppressed")])
        print(f"\n  ✅  {label} complete — {len(issues)} issue(s) found, {len(results)} analysed.")

    print(f"\n{'═' * 60}")
    print(f"  Date-range replay complete.")
    print(f"  Dates: {len(dates)}  |  Total issues analysed: {total_issues}")
    print(f"{'═' * 60}")
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Phase 2: PostgreSQL detection path
# ─────────────────────────────────────────────────────────────────────────────

def _run_postgresql_detection(ctx, no_ai: bool = False) -> int:
    """
    Run all applicable detectors against a PostgreSQL monitored target.

    Architecture note — why this function exists separately from the SQL Server
    detection block in main():

    The SQL Server detection block reads live DMV data via sqlserver_live.py and
    calls 11 detectors. PostgreSQL has analogous but structurally different system
    views. Rather than branching inside every detector call in main(), a clean
    second path collects PostgreSQL evidence via postgresql_live.py and feeds the
    same detector pattern functions (blocking.py, resources.py etc.) with
    identically-named DataFrame columns. The AI analysis loop (_run_analysis_loop),
    suppression, storage, and notification are completely shared.

    Detectors skipped for PostgreSQL:
      D1 slow_jobs   — no SQL Agent job history (ctx.supports_agent_jobs = False)
      D3 trending    — no job history baseline

    D7 uses WAL replication evidence instead of CDC log pressure.
    D4 uses lock chain escalation instead of deadlock history capture.
    """
    global NO_AI_MODE
    NO_AI_MODE = no_ai

    from AI_SQL_Analyzer.data_sources.postgresql_live import (
        get_pg_blocking_evidence,
        get_pg_lock_chain_evidence,
        get_pg_memory_evidence,
        get_pg_cpu_evidence,
        get_pg_wal_replication_evidence,
        get_pg_long_running_evidence,
        get_pg_query_intelligence_evidence,
        get_pg_temp_usage_evidence,
        get_pg_io_saturation_evidence,
        get_pg_cross_database_pressure,
    )
    from AI_SQL_Analyzer.detectors.pg_maintenance import (
        get_pg_table_bloat_evidence,
        detect_table_bloat_pattern,
        build_table_bloat_description,
        get_pg_vacuum_lag_evidence,
        detect_vacuum_lag_pattern,
        build_vacuum_lag_description,
    )
    from AI_SQL_Analyzer.detectors.pg_horizon_blocker import (
        get_pg_horizon_blocker_evidence,
        detect_pg_horizon_blocker_pattern,
        build_pg_horizon_blocker_description,
    )
    from AI_SQL_Analyzer.detectors.blocking import detect_refresh_contention_pattern
    from AI_SQL_Analyzer.detectors.deadlocks import detect_deadlock_pattern
    from AI_SQL_Analyzer.detectors.resources import (
        detect_memory_pressure_pattern, detect_cpu_pressure_pattern,
    )
    from AI_SQL_Analyzer.detectors.cdc import detect_cdc_log_pressure_pattern
    from AI_SQL_Analyzer.detectors.long_running import detect_long_running_execution_pattern
    from AI_SQL_Analyzer.detectors.query_intelligence import (
        get_query_intelligence_evidence as _qi_shape,
        detect_query_intelligence_pattern,
        build_query_intelligence_description,
    )
    from AI_SQL_Analyzer.detectors.tempdb_pressure import (
        detect_tempdb_pressure_pattern, build_tempdb_pressure_description,
    )
    from AI_SQL_Analyzer.detectors.io_saturation import (
        detect_io_saturation_pattern, build_io_saturation_description,
    )

    mode_label = f"HISTORICAL ({TARGET_DATE.strftime('%Y-%m-%d')})" if HISTORICAL_MODE else "LIVE"
    print(f"🔍 PostgreSQL detection [{mode_label}] — target_id={ctx.target_id}\n")

    if SANITIZE_SENSITIVE_FIELDS:
        print("🔒 Security: Sensitive field sanitization ENABLED\n")

    validate_schema()

    issues: list[dict] = []

    # Server-level context — collected once, passed to all detectors
    _raw_ctx = get_pg_cross_database_pressure(ctx, HISTORICAL_MODE, TARGET_DATE)
    server_context_cached = sanitize_server_context(_raw_ctx)

    # D2 — Blocking and lock contention
    blocking_snapshot = get_pg_blocking_evidence(ctx, HISTORICAL_MODE, TARGET_DATE)
    if detect_refresh_contention_pattern(blocking_snapshot):
        register_issue(
            issues=issues, issue_type="contention_lock_blocking",
            job_name="REALTIME_CONTENTION", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=blocking_snapshot,
            description=(
                f"{blocking_snapshot.attrs.get('lock_count', len(blocking_snapshot))} "
                f"session(s) blocked. Max wait "
                f"{blocking_snapshot.attrs.get('max_wait_seconds', 0):.0f}s."
            ),
        )

    # D4 — Lock chain escalation (PostgreSQL deadlock equivalent)
    lock_chain_df = get_pg_lock_chain_evidence(ctx, HISTORICAL_MODE, TARGET_DATE)
    if detect_deadlock_pattern(lock_chain_df):
        register_issue(
            issues=issues, issue_type="deadlock",
            job_name="DEADLOCK_EVENT", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=(
                f"{lock_chain_df.attrs.get('mutual_waits', len(lock_chain_df))} "
                f"mutual lock wait(s) detected. "
                f"Max wait {lock_chain_df.attrs.get('max_wait_seconds', 0):.0f}s."
            ),
            resource_df=lock_chain_df,
        )

    # D5 — Memory pressure
    memory_df = get_pg_memory_evidence(ctx, HISTORICAL_MODE, TARGET_DATE)
    if detect_memory_pressure_pattern(memory_df):
        level = memory_df.attrs.get("memory_pressure_level", "MODERATE")
        register_issue(
            issues=issues, issue_type="memory_pressure",
            job_name="MEMORY_PRESSURE", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=(
                f"Memory pressure level: {level}. "
                f"maxwritten_clean={memory_df.attrs.get('maxwritten_clean', 0)}, "
                f"buffers_backend_fsync={memory_df.attrs.get('buffers_backend_fsync', 0)}."
            ),
            resource_df=memory_df,
        )

    # D6 — CPU pressure (inferred from active sessions + autovacuum)
    # Routes through detect_cpu_pressure_pattern() which now handles
    # cpu_inference='indirect' set by get_pg_cpu_evidence().
    cpu_df = get_pg_cpu_evidence(ctx, HISTORICAL_MODE, TARGET_DATE)
    if detect_cpu_pressure_pattern(cpu_df):
        active  = cpu_df.attrs.get("active_sessions", len(cpu_df))
        autovac = cpu_df.attrs.get("autovacuum_workers", 0)
        register_issue(
            issues=issues, issue_type="cpu_pressure",
            job_name="CPU_PRESSURE", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=(
                f"{active} session(s) actively on CPU, "
                f"{autovac} autovacuum worker(s) running."
            ),
            resource_df=cpu_df,
        )

    # D7 — WAL replication lag (PostgreSQL CDC equivalent)
    wal_df = get_pg_wal_replication_evidence(ctx, HISTORICAL_MODE, TARGET_DATE)
    lag_bytes = wal_df.attrs.get("max_lag_bytes", 0)
    lag_secs  = wal_df.attrs.get("max_lag_seconds", 0)
    inactive  = wal_df.attrs.get("inactive_slots", 0)
    if lag_bytes > 1_073_741_824 or lag_secs > 300 or inactive > 0:
        register_issue(
            issues=issues, issue_type="cdc_log_pressure",
            job_name="WAL_REPLICATION_LAG", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=(
                f"WAL replication lag: {lag_bytes/1e6:.1f} MB / {lag_secs:.0f}s. "
                f"Inactive replication slots: {inactive}."
            ),
            resource_df=wal_df,
        )

    # D8 — Long-running execution
    lr_df = get_pg_long_running_evidence(ctx, HISTORICAL_MODE, TARGET_DATE)
    if detect_long_running_execution_pattern(lr_df):
        alertable = lr_df[lr_df["severity"] != "IGNORE"].copy() if "severity" in lr_df.columns else lr_df
        register_issue(
            issues=issues, issue_type="long_running_execution",
            job_name="LONG_RUNNING_EXECUTION", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=(
                f"{lr_df.attrs.get('alertable_count', len(alertable))} long-running "
                f"session(s). Max elapsed {lr_df.attrs.get('max_elapsed_min', 0):.1f} min."
            ),
            resource_df=alertable,
        )

    # D9 — Query intelligence (pg_stat_statements + scored unused indexes)
    # unused_indexes key now returns scored candidates from index_pressure.py
    # (replaces shallow idx_scan=0 query that produced noise on every server).
    # stale_statistics (Signal E) passed directly to detect and build functions
    # so it correctly triggers the detector when it is the only signal firing.
    qi_evidence  = get_pg_query_intelligence_evidence(ctx)
    missing_idx  = qi_evidence.get("missing_indexes",  pd.DataFrame())
    plan_inst    = qi_evidence.get("plan_instability",  pd.DataFrame())
    top_res      = qi_evidence.get("top_resource",      pd.DataFrame())
    idx_press    = qi_evidence.get("unused_indexes",    pd.DataFrame())  # Signal D
    stale_stat   = qi_evidence.get("stale_statistics",  pd.DataFrame())  # Signal E
    if detect_query_intelligence_pattern(missing_idx, plan_inst, top_res, idx_press,
                                         stale_stat):
        qi_pg_desc = build_query_intelligence_description(
            missing_idx, plan_inst, top_res, idx_press,
            stale_stat,
        )
        qi_pg_combined = pd.concat(
            [df for df in [missing_idx, plan_inst, top_res, idx_press, stale_stat]
             if df is not None and len(df) > 0],
            ignore_index=True,
        )
        qi_pg_combined.attrs["missing_index_count"]    = len(missing_idx)
        qi_pg_combined.attrs["plan_instability_count"] = len(plan_inst)
        qi_pg_combined.attrs["top_resource_count"]     = len(top_res)
        qi_pg_combined.attrs["index_pressure_count"]   = len(idx_press)   # Signal D
        qi_pg_combined.attrs["stale_stat_count"]       = len(stale_stat)  # Signal E
        register_issue(
            issues=issues, issue_type="query_intelligence",
            job_name="QUERY_INTELLIGENCE", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=qi_pg_desc,
            resource_df=qi_pg_combined,
        )

    # D10 — Temporary space pressure
    # Filter to sessions actually spilling to disk (temp_bytes > 0) before passing
    # to the detector. Without this filter, detect_tempdb_pressure_pattern fires
    # on any non-empty DataFrame — i.e. any active session at all.
    temp_evidence = get_pg_temp_usage_evidence(ctx)
    _sess_raw = temp_evidence.get("session_usage", pd.DataFrame())
    if not _sess_raw.empty and "temp_bytes" in _sess_raw.columns:
        sess_df = _sess_raw[_sess_raw["temp_bytes"] > 0].copy()
    else:
        sess_df = _sess_raw
    latch_df = temp_evidence.get("page_latches", pd.DataFrame())
    if detect_tempdb_pressure_pattern(sess_df, latch_df):
        register_issue(
            issues=issues, issue_type="tempdb_pressure",
            job_name="TEMPDB_PRESSURE", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=build_tempdb_pressure_description(sess_df, latch_df),
        )

    # D11 — I/O saturation
    io_evidence = get_pg_io_saturation_evidence(ctx)
    file_df  = io_evidence.get("file_stats", pd.DataFrame())
    platch_df = io_evidence.get("page_latches", pd.DataFrame())
    if detect_io_saturation_pattern(file_df, platch_df):
        register_issue(
            issues=issues, issue_type="io_saturation",
            job_name="IO_SATURATION", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=build_io_saturation_description(file_df, platch_df),
        )

    # D12 — Table bloat (MVCC dead tuples on large write-heavy tables)
    bloat_df = get_pg_table_bloat_evidence(ctx)
    if detect_table_bloat_pattern(bloat_df):
        register_issue(
            issues=issues, issue_type="pg_table_bloat",
            job_name="TABLE_BLOAT", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=build_table_bloat_description(bloat_df),
            resource_df=bloat_df,
        )

    # D13 — Vacuum lag + XID wraparound risk
    vac_df = get_pg_vacuum_lag_evidence(ctx)
    if detect_vacuum_lag_pattern(vac_df):
        register_issue(
            issues=issues, issue_type="pg_vacuum_lag",
            job_name="VACUUM_LAG", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=build_vacuum_lag_description(vac_df),
            resource_df=vac_df,
        )

    # D15 — Visibility horizon blocker (stale slots / prepared xacts / MXID exhaustion)
    # vac_df passed for D13 correlation: escalates to CRITICAL when D13 WRAPAROUND active
    horizon_evidence = get_pg_horizon_blocker_evidence(ctx)
    if detect_pg_horizon_blocker_pattern(horizon_evidence, vac_df=vac_df):
        stale_slots    = horizon_evidence.get("stale_slots",      pd.DataFrame())
        prepared_xacts = horizon_evidence.get("prepared_xacts",   pd.DataFrame())
        mxid_tables    = horizon_evidence.get("mxid_risk_tables", pd.DataFrame())
        combined_df = pd.concat(
            [df for df in [stale_slots, prepared_xacts, mxid_tables] if len(df) > 0],
            ignore_index=True,
        )
        combined_df.attrs["stale_slot_count"]      = len(stale_slots)
        combined_df.attrs["prepared_xact_count"]   = len(prepared_xacts)
        combined_df.attrs["mxid_risk_count"]       = len(mxid_tables)
        combined_df.attrs["d13_wraparound_active"] = (
            vac_df is not None and len(vac_df) > 0
            and "WRAPAROUND" in vac_df.get("signal_type", pd.Series()).values
        )
        register_issue(
            issues=issues, issue_type="pg_horizon_blocker",
            job_name="HORIZON_BLOCKER", current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=build_pg_horizon_blocker_description(
                horizon_evidence, vac_df=vac_df
            ),
            resource_df=combined_df,
        )

    _run_analysis_loop(issues, server_context_cached, store_results=True, engine="postgresql")
    return 0


# ---------------------------
# Main
# ---------------------------

def main() -> int:
    global HISTORICAL_MODE, TARGET_DATE, NO_AI_MODE, _CURRENT_TARGET_ID, _CURRENT_ENGINE

    # Default to LIVE mode unless --date is provided
    HISTORICAL_MODE = False
    TARGET_DATE = None

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # Argparse — Phase 1 (existing) + Phase 2 (new target CLI args)
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    parser = argparse.ArgumentParser(
        description="AI SQL Analyzer — multi-engine performance detection",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python detect_issues.py                     # Live mode (query current DMV state)
  python detect_issues.py --date 2026-02-11   # Historical mode (replay snapshots from that date)

Historical mode requires:
  1. Snapshot tables created (run snapshot_tables.sql once)
  2. collect_snapshots.py scheduled every 5 minutes
  3. At least 1 day of snapshots accumulated
        """
    )
    parser.add_argument(
        '--date',
        type=str,
        metavar='YYYY-MM-DD',
        help='Historical date to analyze (queries snapshot tables instead of live DMVs)'
    )
    parser.add_argument(
        '--no-ai',
        action='store_true',
        default=False,
        help=(
            'Run detection, runbook retrieval, and incident storage without calling '
            'the Anthropic API. Useful when outbound API access is not permitted, '
            'for testing permissions, or when ANTHROPIC_API_KEY is not available. '
            'Incidents are stored with a placeholder analysis instead of AI output.'
        )
    )
    parser.add_argument(
        '--skip-preflight',
        action='store_true',
        default=False,
        help=(
            'Skip the preflight environment and schema validation step. '
            'Use only when preflight has already passed in this deployment '
            'and you want faster startup (e.g. in high-frequency scheduled runs).'
        )
    )
    parser.add_argument(
        '--quality-report',
        action='store_true',
        default=False,
        help=(
            'Print alert quality metrics for the lookback window and exit. '
            'No detection is run. Requires DB_SERVER/DB_PASSWORD in .env. '
            'Shows suppression rate, mean AI confidence, detector activity, '
            'repeat offenders, and precision (when operator feedback exists).'
        )
    )
    parser.add_argument(
        '--quality-days',
        type=int,
        default=30,
        metavar='N',
        help='Lookback window in days for --quality-report (default: 30).',
    )
    parser.add_argument(
        '--demo',
        action='store_true',
        default=False,
        help=(
            'Run AI analysis against 7 synthetic demo incidents. '
            'No database connection required. '
            'Use with --no-ai to print prompts without making API calls. '
            'Results are NOT stored to dbo.Incidents (demo mode is read-only). '
            'Example: python detect_issues.py --demo --no-ai'
        )
    )
    parser.add_argument(
        '--date-range',
        type=str,
        metavar='START:END',
        help=(
            'Replay a date range from snapshot history. '
            'Format: YYYY-MM-DD:YYYY-MM-DD (e.g. 2026-02-11:2026-02-13). '
            'Runs historical analysis for each date in the range sequentially. '
            'Requires snapshot tables to be populated for each date. '
            'Results are stored to dbo.Incidents for each date.'
        )
    )

    # ── Phase 2: Target engine and connection arguments ───────────────────────
    # These are optional. When absent the tool falls back to .env DB_* vars
    # (existing SQL Server behaviour — zero breaking change).
    parser.add_argument('--engine', choices=['sqlserver','postgresql'],
        help='Engine to monitor. When omitted: reads DB_* from .env (SQL Server).')
    parser.add_argument('--host', type=str,
        help='Target hostname (no embedded port). Required with --engine.')
    parser.add_argument('--port', type=int,
        help='Port. Default: 1433 for sqlserver, 5432 for postgresql.')
    parser.add_argument('--database', type=str,
        help='Database name on the target server. Required with --engine.')
    parser.add_argument('--user', type=str,
        help='Login / PostgreSQL role. Required with --engine.')
    parser.add_argument('--password-env', dest='password_env', type=str,
        help=('Name of environment variable holding the password. '
              'The variable NAME appears in process listings, never the password value. '
              'Example: --password-env CLIENTD_PG_PASSWORD  '
              'then: export CLIENTD_PG_PASSWORD=<password>  Required with --engine.'))
    parser.add_argument('--label', type=str,
        help=('Human-readable target name stored in monitored_targets. '
              'Allowed: A-Z a-z 0-9 space - _ .  Max 100 chars.'))
    parser.add_argument('--sslmode', type=str,
        choices=['require','disable','prefer','allow','verify-ca','verify-full'],
        help='PostgreSQL SSL mode. Default: require for remote, disable for localhost.')
    parser.add_argument('--utc-offset', dest='utc_offset', type=float, default=0.0,
        help='UTC offset hours of the monitored server (for --date replay). Default 0.')

    args = parser.parse_args()

    # ── Set mode flags ────────────────────────────────────────────────────────
    NO_AI_MODE = args.no_ai
    if NO_AI_MODE:
        print("ℹ️  --no-ai mode: detection and runbook retrieval active; AI analysis skipped.")
        print("   ANTHROPIC_API_KEY is not required in this mode.\n")

    # ── Phase 2: Build TargetContext from CLI args (or .env fallback) ─────────
    # _build_target_context() reads --engine/--host/--database/--user/
    # --password-env/--label/--sslmode/--utc-offset. When none are supplied it
    # falls back to DB_* env vars — existing SQL Server behaviour unchanged.
    # _validate_label() runs here; raises ValueError on unsafe label characters.
    from AI_SQL_Analyzer.data_sources.target_context import _build_target_context
    try:
        _ctx = _build_target_context(args)
    except (EnvironmentError, ValueError) as _ctx_err:
        print(f"❌  Target configuration error: {_ctx_err}")
        return 1

    # Validate that required credentials are present for the chosen engine
    if _ctx.engine == "sqlserver" and not (_ctx.password or _DB_PASSWORD):
        print("❌  DB_PASSWORD is required for SQL Server.")
        print("    Set DB_PASSWORD in .env or use --password-env VARNAME")
        return 1
    if not _PG_PASSWORD:
        print("❌  PG_PASSWORD is missing — cannot connect to the Neon repository.")
        print("    Add PG_PASSWORD to .env")
        return 1

    # Register the target in monitored_targets (uses the 4-column unique key).
    # Sets _ctx.target_id and _ctx.supports_* capability flags.
    from AI_SQL_Analyzer.data_sources.repository import ensure_target_registered_from_ctx
    try:
        ensure_target_registered_from_ctx(_ctx)
        _CURRENT_TARGET_ID = _ctx.target_id
        _CURRENT_ENGINE    = _ctx.engine  # Phase 2: used by retrieve_relevant_runbooks proxy
        print(f"ℹ️  Monitoring: engine={_ctx.engine}  target_id={_CURRENT_TARGET_ID}  "
              f"host={_ctx.host}  database={_ctx.database}\n")
    except Exception as _reg_err:
        print(f"❌  Failed to register target ({type(_reg_err).__name__}): {_reg_err}")
        print("    Check PG_HOST, PG_PORT, PG_DATABASE, PG_USER, PG_PASSWORD in .env")
        return 1


    # ── Quality report: print metrics and exit (no detection run) ─────────────
    if args.quality_report:
        # POST-MIGRATION: quality metrics now read from PostgreSQL repository
        # (public.alert_quality + public.incidents), not SQL Server dbo.* tables.
        from AI_SQL_Analyzer.data_sources.repository import connect_repository
        from AI_SQL_Analyzer.quality.metrics import print_quality_report
        _pg_conn = connect_repository()
        try:
            print_quality_report(_pg_conn, lookback_days=args.quality_days)
        finally:
            _pg_conn.close()
        return 0

    # ── Phase 5: Demo mode — no database connection required ──────────────────
    # Loads 7 synthetic incidents from tests/fixtures/demo_incidents.py and
    # runs the full AI analysis pipeline against them. Results are printed but
    # NOT stored to dbo.Incidents (read-only by design).
    # Use with --no-ai to preview prompts without making API calls.
    if args.demo:
        return _run_demo_mode(no_ai=args.no_ai)

    # ── Phase 5: Date-range historical replay ─────────────────────────────────
    # Runs historical analysis for each date in START:END range sequentially.
    # Results ARE stored to dbo.Incidents (same as normal historical mode).
    if args.date_range:
        return _run_date_range(args.date_range, no_ai=args.no_ai)

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # Preflight: validate environment + apply pending schema migrations
    # Runs before any detector or connection is used so problems surface
    # immediately with clear remediation instructions.
    # Skip with --skip-preflight if already validated in this deployment.
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    if not args.skip_preflight:
        try:
            from preflight_setup import run_preflight
            preflight_ok = run_preflight(
                apply=True,
                verbose=False,
                no_ai=args.no_ai,
                silent_on_pass=True,
                engine=getattr(_ctx, "engine", "sqlserver"),  # Phase 2: skip SQL Server checks for PG targets
                ctx=_ctx,  # Fix: pass TargetContext so PG monitored-target checks can connect
            )
            if not preflight_ok:
                print(
                    "\n❌  Preflight failed — resolve the issues above before running "
                    "detect_issues.py.\n"
                    "    Re-run preflight directly for full details:\n"
                    "        python preflight_setup.py --check-only\n"
                )
                return 1
        except ImportError:
            print("⚠️  preflight_setup.py not found — skipping preflight checks.")
            print("   To enable: ensure preflight_setup.py is in the same directory.\n")

    if args.date:
        try:
            TARGET_DATE = datetime.strptime(args.date, "%Y-%m-%d")
            HISTORICAL_MODE = True
        except ValueError:
            print(f"❌ Invalid date format: {args.date}")
            print(f"   Expected: YYYY-MM-DD (e.g., 2026-02-11)")
            return 1

    # ── Phase 2 engine routing ────────────────────────────────────────────────
    # When --engine postgresql is supplied, run the PostgreSQL detection path.
    # When --engine sqlserver or no --engine flag, run the existing SQL Server path.
    # Both paths converge at _run_analysis_loop() — AI, suppression, storage unchanged.
    if _ctx.engine == "postgresql":
        return _run_postgresql_detection(_ctx, no_ai=args.no_ai)

    # ── SQL Server path (existing behaviour) ──────────────────────────────────
    print("🔍 Scanning for performance issues...\n")
    if not is_sql_server():
        print("⚠️  Connected target does not appear to be SQL Server.")
        print("   Use --engine postgresql for PostgreSQL targets.")
        return 0
    else:
        print("✅ SQL Server detected (compatible: on-prem/Managed Instance)\n")

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # Header
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    mode_label = f"HISTORICAL ({TARGET_DATE.strftime('%Y-%m-%d')})" if HISTORICAL_MODE else "LIVE"
    print(f"🔍 Scanning for performance issues [{mode_label}]...\n")

    if SANITIZE_SENSITIVE_FIELDS:
        print("🔒 Security: Sensitive field sanitization ENABLED")
        print("   (login names, host names anonymized before API calls)\n")

    # Schema check: fail fast before running any detectors
    validate_schema()
    print()

    # Connection sanity-check: only runs when DEBUG=true in .env
    if os.getenv("DEBUG", "false").lower() == "true":
        _dbg_conn = connect_to_sql_server()
        print("DEBUG CONNECTION CHECK:")
        print(pd.read_sql("SELECT @@SERVERNAME AS servername, DB_NAME() AS db;", _dbg_conn))
        _dbg_conn.close()
        print()

    issues: list[dict] = []

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # Server-level caches: collect once, pass to all detectors
    # Both blocking and cross-db pressure are instance-level state.
    # Collecting them once avoids redundant DMV polls and ensures all
    # issues in this run see a consistent point-in-time snapshot.
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    blocking_snapshot = get_blocking_and_lock_evidence()
    
    if HISTORICAL_MODE:
        print(f"DEBUG: historical blocking rows = {len(blocking_snapshot)}")
        if len(blocking_snapshot) > 0:
            print(blocking_snapshot.head())
            print(
                "DEBUG: contention detector =",
                detect_refresh_contention_pattern(blocking_snapshot),
            )

    # Cross-database resource pressure: which databases are consuming
    # server CPU, memory, and log I/O that may be causing this job's slowdown.
    # Sanitized here so all downstream code receives the boundary-safe version.
    _raw_server_ctx     = get_cross_database_pressure()
    server_context_cached = sanitize_server_context(_raw_server_ctx)
    if not server_context_cached.empty:
        print(f'ℹ️  Server context: {len(server_context_cached)} database(s) with active sessions')


    # ── Detector 1: Jobs slower than 2x baseline ─────────────────────────────
    slow_jobs = find_slow_jobs()
    if slow_jobs is not None and len(slow_jobs) > 0:
        for _, row in slow_jobs.iterrows():
            event_start = row["run_date"]
            event_end = row.get("run_end_date")
            if event_end is None and row.get("duration_seconds"):
                event_end = event_start + timedelta(seconds=row["duration_seconds"])

            query_data = get_query_context(row["job_name"])
            
            # TIME-BOUND BLOCKING: Only pass blocking evidence that was concurrent
                          # with this specific job's execution window. Blocking that occurred
                          # before or after this window is not causal — do not send it to the AI.
            scoped_block_df, timing_note = get_blocking_for_window(
                               event_start, event_end, blocking_snapshot
            )
            desc = (
                f"Job '{row['job_name']}' is {row['pct_slower']:.0f}% slower than baseline. "
                f"Current={row['current_duration']:.0f}s Baseline={row['baseline_duration']:.0f}s "
                f"(recent_runs={row['recent_runs']}, baseline_runs={row['baseline_runs']})."
            )
            register_issue(
                issues=issues, issue_type="job_slowdown",
                job_name=row["job_name"],
                current=row["current_duration"], baseline=row["baseline_duration"],
                query_data=query_data, block_df=scoped_block_df,    # ← time-bounded to this job's window
                description=desc,
                event_start=event_start,
                event_end=event_end,
            )
            # Attach the timing verdict to the issue so the analysis loop can pass
            # it to analyze_with_ai() as blocking_timing_note.
            issues[-1]["blocking_timing_note"] = timing_note

    # ── Detector 2: Real-time lock/blocking contention ────────────────────────
    if detect_refresh_contention_pattern(blocking_snapshot):  # <-- use cached snapshot
        register_issue(
            issues=issues, issue_type="contention_lock_blocking",
            job_name="REALTIME_CONTENTION",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=blocking_snapshot,  # <-- cached snapshot
            description="Real-time contention: blocking/lock waits active in DMV snapshot.",
        )

    # ── Detector 3: Jobs trending toward threshold (early warning) ────────────
    trending = find_trending_jobs()
    if trending is not None and len(trending) > 0:
        for _, row in trending.iterrows():
            desc = (
                f"Job '{row['job_name']}' is trending slower: slope={row['slope_seconds_per_run']:.1f}s/run "
                f"over last {row['run_count']} runs. Latest={row['latest_duration_seconds']:.0f}s "
                f"vs period avg={row['period_avg_seconds']:.0f}s ({row['pct_above_avg']:.0f}% above avg). "
                f"Not yet at 2x threshold — flagged for early review."
            )
            register_issue(
                issues=issues, issue_type="job_slowdown",
                job_name=row["job_name"],
                current=row["latest_duration_seconds"],
                baseline=row["period_avg_seconds"],
                query_data=get_query_context(row["job_name"]),
                block_df=pd.DataFrame(),
                description=desc,
            )

    # ── Detector 4: Deadlocks (system_health XE — no setup needed) ───────────
    deadlock_df = get_deadlock_evidence()
    if detect_deadlock_pattern(deadlock_df):
        desc = (
            f"Deadlock detected: {len(deadlock_df)} event(s) in last 2 hours. "
            "Circular lock dependency — SQL Server killed one session as victim (error 1205). "
            f"Contested object: {deadlock_df.iloc[0].get('contested_object','unknown')}."
        )
        # event_start = time of the most recent deadlock (for temporal correlation)
        deadlock_event_time = None
        if "deadlock_time" in deadlock_df.columns and len(deadlock_df) > 0:
            deadlock_event_time = deadlock_df.iloc[0]["deadlock_time"]
            if hasattr(deadlock_event_time, 'to_pydatetime'):
                deadlock_event_time = deadlock_event_time.to_pydatetime()
        register_issue(
            issues=issues, issue_type="deadlock",
            job_name="DEADLOCK_EVENT",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=desc, resource_df=deadlock_df,
            event_start=deadlock_event_time,
            event_end=deadlock_event_time,   # point-in-time event
        )

    # ── Detector 5: Memory grant pressure (RESOURCE_SEMAPHORE) ───────────────
    memory_df = get_memory_pressure_evidence()
    if detect_memory_pressure_pattern(memory_df):
        mem_pct = memory_df.attrs.get("server_memory_pct", 0)
        avail   = memory_df.attrs.get("available_physical_kb", 0) // 1024
        desc = (
            f"Memory grant pressure: {len(memory_df)} session(s) waiting on RESOURCE_SEMAPHORE. "
            f"Server memory: {mem_pct}% used, {avail}MB available. "
            "Queries waiting for RAM before they can execute — low cpu_time, high elapsed_time."
        )
        # event_start = now for live mode; snapshot_time from historical data
        memory_event_time = datetime.now()
        if HISTORICAL_MODE and TARGET_DATE is not None:
            memory_event_time = TARGET_DATE
        register_issue(
            issues=issues, issue_type="memory_pressure",
            job_name="MEMORY_PRESSURE",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=desc, resource_df=memory_df,
            event_start=memory_event_time,
            event_end=memory_event_time,
        )

    # ── Detector 6: CPU saturation ────────────────────────────────────────────
    cpu_df = get_cpu_pressure_evidence()
    if detect_cpu_pressure_pattern(cpu_df):
        avg = cpu_df.attrs.get("avg_sql_cpu_pct", 0)
        mx  = cpu_df.attrs.get("max_sql_cpu_pct", 0)
        desc = (
            f"CPU saturation: SQL Server averaging {avg:.0f}% CPU (max {mx:.0f}%). "
            f"{len(cpu_df)} session(s) with SOS_SCHEDULER_YIELD or high cpu_time. "
            "Server-wide slowdown — all jobs affected, not a single job regression."
        )
        # event_start = now for live mode; snapshot_time from historical data
        cpu_event_time = datetime.now()
        if HISTORICAL_MODE and TARGET_DATE is not None:
            cpu_event_time = TARGET_DATE
        register_issue(
            issues=issues, issue_type="cpu_pressure",
            job_name="CPU_PRESSURE",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=desc, resource_df=cpu_df,
            event_start=cpu_event_time,
            event_end=cpu_event_time,
        )

    # ── Detector 7: CDC log scan lag + log I/O pressure ───────────────────────
    # Guard: is_sql_server_with_cdc_enabled() is called inside get_cdc_log_pressure_evidence()
    # so this is completely silent on non-SQL-Server engines or instances without CDC.
    cdc_df = get_cdc_log_pressure_evidence()
    if detect_cdc_log_pressure_pattern(cdc_df):
        max_ms   = cdc_df.attrs.get("max_avg_write_ms", 0.0)
        top_db   = cdc_df.attrs.get("top_stall_db", "unknown")
        stuck_ct = 0
        if "scan_status" in cdc_df.columns:
            stuck_ct = int(
                cdc_df["scan_status"]
                .isin(["STUCK_ACTIVE", "STUCK_COMPLETED", "IDLE_HOLDING"])
                .sum()
            )
        desc = (
            f"CDC log pressure: {stuck_ct} stuck/idle scan session(s) detected. "
            f"Log write latency {max_ms:.1f}ms avg on '{top_db}'. "
            "CDC holding transaction log open — WRITELOG waits cascading to all concurrent workloads. "
            "Prevents log truncation; downstream effect: CXCONSUMER and SOS_SCHEDULER_YIELD on other sessions."
        )
        # event_start = CDC scan start_time if available (most informative for correlation)
        cdc_event_time = datetime.now()
        if HISTORICAL_MODE and TARGET_DATE is not None:
            cdc_event_time = TARGET_DATE
        elif "start_time" in cdc_df.columns and len(cdc_df) > 0:
            t = cdc_df.iloc[0]["start_time"]
            if t is not None:
                cdc_event_time = t.to_pydatetime() if hasattr(t, 'to_pydatetime') else t
        register_issue(
            issues=issues, issue_type="cdc_log_pressure",
            job_name="CDC_LOG_SCAN",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=desc, resource_df=cdc_df,
            event_start=cdc_event_time,
            event_end=cdc_event_time,
        )

    # ── Detector 8: High-risk active execution ────────────────────────────────
    # Live-only: get_long_running_execution_evidence() returns empty DataFrame
    # in historical mode (active session state is ephemeral — no snapshot table).
    # Scoring is applied inside the evidence function so only alertable sessions
    # (WARNING/CRITICAL) need to be passed to the AI.
    lr_df = get_long_running_execution_evidence()
    if detect_long_running_execution_pattern(lr_df):
        alertable_ct = lr_df.attrs.get("alertable_count", 0)
        critical_ct  = lr_df.attrs.get("critical_count", 0)
        warning_ct   = lr_df.attrs.get("warning_count", 0)
        max_min      = lr_df.attrs.get("max_elapsed_min", 0.0)
        blocking_ct  = lr_df.attrs.get("blocking_others_count", 0)
        desc = (
            f"Long-running execution: {alertable_ct} high-risk active session(s) — "
            f"{critical_ct} CRITICAL, {warning_ct} WARNING. "
            f"Longest running: {max_min:.1f} min elapsed. "
            f"{blocking_ct} session(s) blocking others."
        )
        lr_event_time = datetime.now()
        # Pass only WARNING/CRITICAL rows to the AI — suppress IGNORE rows entirely
        alertable_df = lr_df[lr_df["severity"] != "IGNORE"].copy() if "severity" in lr_df.columns else lr_df
        register_issue(
            issues=issues, issue_type="long_running_execution",
            job_name="LONG_RUNNING_EXECUTION",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=desc, resource_df=alertable_df,
            event_start=lr_event_time,
            event_end=lr_event_time,
        )

    # ── Detector 9: Query intelligence ────────────────────────────────────────
    # Fires in BOTH live and historical mode (Query Store + plan cache are durable).
    qi_evidence      = get_query_intelligence_evidence()
    qi_missing       = qi_evidence.get("missing_indexes",       pd.DataFrame())
    qi_plans         = qi_evidence.get("plan_instability",      pd.DataFrame())
    qi_top           = qi_evidence.get("top_resource",          pd.DataFrame())
    qi_idx_press     = qi_evidence.get("index_pressure",        pd.DataFrame())  # Signal D
    qi_stale_stats   = qi_evidence.get("stale_stats",           pd.DataFrame())  # Signal E
    qi_implicit_conv = qi_evidence.get("implicit_conversions",  pd.DataFrame())  # Signal F
    qi_sampled_stats = qi_evidence.get("sampled_stats_quality", pd.DataFrame())  # Signal G
    if detect_query_intelligence_pattern(
        qi_missing, qi_plans, qi_top, qi_idx_press,
        qi_stale_stats, qi_implicit_conv, qi_sampled_stats,
    ):
        qi_desc = build_query_intelligence_description(
            qi_missing, qi_plans, qi_top, qi_idx_press,
            qi_stale_stats, qi_implicit_conv, qi_sampled_stats,
        )
        qi_combined = pd.concat(
            [df for df in [qi_missing, qi_plans, qi_top, qi_idx_press,
                           qi_stale_stats, qi_implicit_conv,
                           qi_sampled_stats] if len(df) > 0],
            ignore_index=True,
        )
        qi_combined.attrs["missing_index_count"]    = len(qi_missing)
        qi_combined.attrs["plan_instability_count"] = len(qi_plans)
        qi_combined.attrs["top_resource_count"]     = len(qi_top)
        qi_combined.attrs["index_pressure_count"]   = len(qi_idx_press)
        qi_combined.attrs["stale_stats_count"]      = len(qi_stale_stats)
        qi_combined.attrs["implicit_convert_count"] = len(qi_implicit_conv)
        qi_combined.attrs["sampled_stats_count"]    = len(qi_sampled_stats)  # Signal G
        register_issue(
            issues=issues, issue_type="query_intelligence",
            job_name="QUERY_INTELLIGENCE",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=qi_desc, resource_df=qi_combined,
        )

    # ── Detector 10: tempdb pressure — live-only ──────────────────────────────
    td_evidence   = get_tempdb_pressure_evidence()
    td_sessions   = td_evidence.get("session_usage", pd.DataFrame())
    td_latches    = td_evidence.get("page_latches",  pd.DataFrame())
    td_file_space = td_evidence.get("file_space",    pd.DataFrame())
    td_net_growth = td_evidence.get("net_growth",    pd.DataFrame())
    if detect_tempdb_pressure_pattern(td_sessions, td_latches, td_file_space, td_net_growth):
        td_desc = build_tempdb_pressure_description(td_sessions, td_latches, td_file_space, td_net_growth)
        td_combined = pd.concat(
            [df for df in [td_sessions, td_latches, td_file_space, td_net_growth] if len(df) > 0],
            ignore_index=True,
        )
        td_combined.attrs["version_store_mb"] = td_sessions.attrs.get("version_store_mb", 0) if len(td_sessions) > 0 else 0
        td_combined.attrs["session_count"]    = len(td_sessions)
        td_combined.attrs["pagelatch_count"]  = len(td_latches)
        td_combined.attrs["file_space_count"] = len(td_file_space)
        td_combined.attrs["net_growth_count"] = len(td_net_growth)
        td_combined.attrs["file_pct_max"]     = float(td_file_space.iloc[0].get("pct_used", 0)) if len(td_file_space) > 0 else 0.0
        register_issue(
            issues=issues, issue_type="tempdb_pressure",
            job_name="TEMPDB_PRESSURE",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=td_desc, resource_df=td_combined,
        )

    # ── Detector 11: storage I/O saturation — live-only ───────────────────────
    io_evidence = get_io_saturation_evidence()
    io_files    = io_evidence.get("file_stats",   pd.DataFrame())
    io_latches  = io_evidence.get("page_latches", pd.DataFrame())
    if detect_io_saturation_pattern(io_files, io_latches):
        io_desc = build_io_saturation_description(io_files, io_latches)
        io_combined = pd.concat(
            [df for df in [io_files, io_latches] if len(df) > 0],
            ignore_index=True,
        )
        io_combined.attrs["stalled_file_count"] = len(io_files)
        io_combined.attrs["pagelatch_count"]    = len(io_latches)
        register_issue(
            issues=issues, issue_type="io_saturation",
            job_name="IO_SATURATION",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=io_desc, resource_df=io_combined,
        )

    # ── Detector 14: hot page / last-page insert latch — live-only ─────
    hpl_evidence = get_hot_page_latch_evidence()
    hpl_pages    = hpl_evidence.get("hot_pages", pd.DataFrame())
    hpl_waiters  = hpl_evidence.get("waiters",   pd.DataFrame())
    if detect_hot_page_latch_pattern(hpl_pages):
        hpl_desc     = build_hot_page_latch_description(hpl_pages, hpl_waiters)
        hpl_combined = pd.concat(
            [df for df in [hpl_pages, hpl_waiters] if len(df) > 0],
            ignore_index=True,
        )
        hpl_combined.attrs["hot_page_count"]   = len(hpl_pages)
        hpl_combined.attrs["total_waiters"]    = len(hpl_waiters)
        hpl_combined.attrs["max_waiter_count"] = (
            int(hpl_pages.iloc[0].get("waiter_count", 0)) if len(hpl_pages) > 0 else 0
        )
        register_issue(
            issues=issues, issue_type="hot_page_latch_contention",
            job_name="HOT_PAGE_LATCH",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=hpl_desc, resource_df=hpl_combined,
        )

    # ── Detector 16: Worker thread starvation — live-only ─────────────────────
    wts_evidence   = get_worker_thread_starvation_evidence()
    wts_waiters    = wts_evidence.get("waiters",    pd.DataFrame())
    wts_schedulers = wts_evidence.get("schedulers", pd.DataFrame())
    wts_sys_info   = wts_evidence.get("sys_info",   pd.DataFrame())
    if detect_worker_thread_starvation_pattern(wts_waiters, wts_schedulers):
        wts_desc = build_worker_thread_starvation_description(
            wts_waiters, wts_schedulers, wts_sys_info
        )
        wts_combined = pd.concat(
            [df for df in [wts_waiters, wts_schedulers] if len(df) > 0],
            ignore_index=True,
        )
        wts_combined.attrs["threadpool_waiter_count"] = len(wts_waiters)
        wts_combined.attrs["total_work_queue"]        = int(
            wts_schedulers["work_queue_count"].fillna(0).sum()
        ) if len(wts_schedulers) > 0 else 0
        wts_combined.attrs["saturated_schedulers"]    = int(
            (wts_schedulers["sat_pct"].fillna(0) >= 0.85).sum()
        ) if len(wts_schedulers) > 0 else 0
        wts_combined.attrs["max_workers_count"]       = int(
            wts_sys_info.iloc[0].get("max_workers_count", 0)
        ) if len(wts_sys_info) > 0 else 0
        register_issue(
            issues=issues, issue_type="worker_thread_starvation",
            job_name="WORKER_THREAD_STARVATION",
            current=0, baseline=0,
            query_data=pd.DataFrame(), block_df=pd.DataFrame(),
            description=wts_desc, resource_df=wts_combined,
        )

    # ── No issues ─────────────────────────────────────────────────────────────
    _run_analysis_loop(issues, server_context_cached, store_results=True, engine="sqlserver")

if __name__ == "__main__":
    sys.exit(main())