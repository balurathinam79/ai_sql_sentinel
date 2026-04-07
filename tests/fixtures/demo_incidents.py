"""
tests/fixtures/demo_incidents.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Phase 5 — Demo mode fixtures.

Seven realistic synthetic incidents covering every detector type.
No database connection required — all data is statically defined here.

Used by:
  detect_issues.py --demo          → runs AI against these incidents
  detect_issues.py --demo --no-ai  → prints prompts without API calls
  tests/test_integration_demo.py   → validates AI response quality

All data is synthetic. No real login names, server names, hostnames, or
query text. Login names follow the post-sanitisation format (user_XXXXXXXX)
so the demo output looks exactly like a real sanitised run.

Incident inventory:
  1. job_slowdown      — Daily_ETL_Load 340% slower, CDC blocking suspected
  2. contention_lock_blocking — Report_Refresh blocked by OLTP writes
  3. job_slowdown      — Trending early-warning: Invoice_Archive_Job
  4. deadlock          — Two SPIDs contesting dbo.Orders (read/write inversion)
  5. memory_pressure   — 4 sessions on RESOURCE_SEMAPHORE, server RAM 94%
  6. cpu_pressure      — 8 sessions SOS_SCHEDULER_YIELD, avg CPU 88%
  7. long_running_execution — SPID 72, 87 min elapsed, blocking 3 others
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

# ── Reference timestamp — all events anchored to this ─────────────────────────
_NOW = datetime(2026, 3, 13, 6, 45, 0)


# ─────────────────────────────────────────────────────────────────────────────
# Helper builders
# ─────────────────────────────────────────────────────────────────────────────

def _block_df(sessions: list[dict]) -> pd.DataFrame:
    """Build a blocking DataFrame matching the schema of get_blocking_and_lock_evidence()."""
    return pd.DataFrame(sessions)


def _resource_df_with_attrs(rows: list[dict], attrs: dict) -> pd.DataFrame:
    """Build a resource DataFrame and attach attrs dict."""
    df = pd.DataFrame(rows)
    for k, v in attrs.items():
        df.attrs[k] = v
    return df


def _lr_df(sessions: list[dict], attrs: dict) -> pd.DataFrame:
    """Build a long-running execution DataFrame with pre-scored rows."""
    df = pd.DataFrame(sessions)
    df.attrs.update(attrs)
    return df


# ─────────────────────────────────────────────────────────────────────────────
# Incident 1 — Job Slowdown: Daily_ETL_Load 340% slower
# Root cause: CDC log scan holding the transaction log open (WRITELOG cascade)
# ─────────────────────────────────────────────────────────────────────────────

_INCIDENT_1_BLOCK = _block_df([
    {
        "session_id": 55, "blocking_session_id": 0,
        "wait_type": "WRITELOG", "wait_time": 124000,
        "status": "suspended", "command": "INSERT",
        "db_name": "OpsInsights",
        "login_name": "user_a1b2c3d4", "host_name": "host_[REDACTED]",
        "program_name": "ETL_Pipeline_v2",
    },
    {
        "session_id": 72, "blocking_session_id": 55,
        "wait_type": "LCK_M_X", "wait_time": 98000,
        "status": "suspended", "command": "UPDATE",
        "db_name": "OpsInsights",
        "login_name": "user_b2c3d4e5", "host_name": "host_[REDACTED]",
        "program_name": "Daily_ETL_Proc",
    },
])

INCIDENT_1 = {
    "issue_type":   "job_slowdown",
    "job_name":     "Daily_ETL_Load",
    "current":      1420.0,
    "baseline":     240.0,
    "event_start":  _NOW - timedelta(minutes=24),
    "event_end":    _NOW,
    "query_data":   pd.DataFrame({
        "query_id":              [1042],
        "baseline_duration_ms":  [890.0],
        "current_duration_ms":   [4200.0],
        "baseline_plan":         [88],
        "current_plan":          [88],
        "baseline_plan_count":   [1],
        "current_plan_count":    [1],
    }),
    "block_df":     _INCIDENT_1_BLOCK,
    "resource_df":  pd.DataFrame(),
    "blocking_timing_note": (
        "Concurrent: blocking active during job execution window "
        f"({(_NOW - timedelta(minutes=24)).strftime('%H:%M')} – {_NOW.strftime('%H:%M')})"
    ),
    "description": (
        "Job 'Daily_ETL_Load' is 340% slower than baseline. "
        "Current=1420s Baseline=240s (recent_runs=3, baseline_runs=28). "
        "WRITELOG waits and LCK_M_X blocking present during job window."
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# Incident 2 — Lock Contention: Report_Refresh blocked by OLTP writes
# Root cause: Reporting query and OLTP INSERT competing on dbo.SalesFact
# ─────────────────────────────────────────────────────────────────────────────

_INCIDENT_2_BLOCK = _block_df([
    {
        "session_id": 88, "blocking_session_id": 0,
        "wait_type": "LCK_M_IS", "wait_time": 44000,
        "status": "suspended", "command": "SELECT",
        "db_name": "OpsInsights",
        "login_name": "user_c3d4e5f6", "host_name": "host_[REDACTED]",
        "program_name": "Report_Svc",
    },
    {
        "session_id": 103, "blocking_session_id": 88,
        "wait_type": "LCK_M_X", "wait_time": 31000,
        "status": "suspended", "command": "INSERT",
        "db_name": "OpsInsights",
        "login_name": "user_d4e5f6a7", "host_name": "host_[REDACTED]",
        "program_name": "OLTP_Ingest",
    },
])

INCIDENT_2 = {
    "issue_type":   "contention_lock_blocking",
    "job_name":     "REALTIME_CONTENTION",
    "current":      0.0,
    "baseline":     0.0,
    "event_start":  _NOW - timedelta(minutes=5),
    "event_end":    _NOW,
    "query_data":   pd.DataFrame(),
    "block_df":     _INCIDENT_2_BLOCK,
    "resource_df":  pd.DataFrame(),
    "blocking_timing_note": "",
    "description":  "Real-time contention: blocking/lock waits active in DMV snapshot.",
}


# ─────────────────────────────────────────────────────────────────────────────
# Incident 3 — Trending Job: Invoice_Archive_Job (early warning)
# Root cause: data volume growth — archive job processing 40% more rows/day
# ─────────────────────────────────────────────────────────────────────────────

INCIDENT_3 = {
    "issue_type":   "job_slowdown",
    "job_name":     "Invoice_Archive_Job",
    "current":      310.0,
    "baseline":     220.0,
    "event_start":  _NOW - timedelta(minutes=5),
    "event_end":    _NOW,
    "query_data":   pd.DataFrame(),
    "block_df":     pd.DataFrame(),
    "resource_df":  pd.DataFrame(),
    "blocking_timing_note": "",
    "description": (
        "Job 'Invoice_Archive_Job' is trending slower: slope=8.2s/run "
        "over last 11 runs. Latest=310s vs period avg=220s (41% above avg). "
        "Not yet at 2x threshold — flagged for early review."
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# Incident 4 — Deadlock: dbo.Orders contested by two SPIDs
# Root cause: UPDATE→SELECT vs SELECT→UPDATE access order inversion
# ─────────────────────────────────────────────────────────────────────────────

_DEADLOCK_DF = _resource_df_with_attrs(
    rows=[{
        "deadlock_time":    _NOW - timedelta(minutes=2),
        "victim_process_id": 72,
        "spid_1":           72,
        "spid_2":           55,
        "contested_object": "dbo.Orders",
        "login_1":          "user_a1b2c3d4",
        "login_2":          "user_b2c3d4e5",
        "query_1":          "UPDATE dbo.Orders SET status='P' WHERE order_id= [TRUNCATED]",
        "query_2":          "SELECT o.order_id FROM dbo.Orders o JOIN dbo.Cust [TRUNCATED]",
        "deadlock_graph_xml": "<deadlock><victim-list><victimProcess id='p72'/></victim-list></deadlock>",
        "db_name":          "OpsInsights",
    }],
    attrs={},
)

INCIDENT_4 = {
    "issue_type":   "deadlock",
    "job_name":     "DEADLOCK_EVENT",
    "current":      0.0,
    "baseline":     0.0,
    "event_start":  _NOW - timedelta(minutes=2),
    "event_end":    _NOW - timedelta(minutes=2),
    "query_data":   pd.DataFrame(),
    "block_df":     pd.DataFrame(),
    "resource_df":  _DEADLOCK_DF,
    "blocking_timing_note": "",
    "description": (
        "Deadlock detected: 1 event(s) in last 2 hours. "
        "Circular lock dependency — SQL Server killed one session as victim (error 1205). "
        "Contested object: dbo.Orders."
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# Incident 5 — Memory Pressure: RESOURCE_SEMAPHORE, server at 94%
# Root cause: memory grant starvation — large sorts without adequate max server memory
# ─────────────────────────────────────────────────────────────────────────────

_MEMORY_DF = _resource_df_with_attrs(
    rows=[
        {
            "session_id": 72, "wait_type": "RESOURCE_SEMAPHORE",
            "wait_time": 34000, "cpu_time": 120, "total_elapsed_time": 180000,
            "requested_memory_kb": 524288, "granted_memory_kb": 0,
            "login_name": "user_a1b2c3d4", "host_name": "host_[REDACTED]",
        },
        {
            "session_id": 88, "wait_type": "RESOURCE_SEMAPHORE",
            "wait_time": 28000, "cpu_time": 90, "total_elapsed_time": 140000,
            "requested_memory_kb": 262144, "granted_memory_kb": 0,
            "login_name": "user_b2c3d4e5", "host_name": "host_[REDACTED]",
        },
        {
            "session_id": 103, "wait_type": "RESOURCE_SEMAPHORE",
            "wait_time": 19000, "cpu_time": 60, "total_elapsed_time": 95000,
            "requested_memory_kb": 131072, "granted_memory_kb": 0,
            "login_name": "user_c3d4e5f6", "host_name": "host_[REDACTED]",
        },
        {
            "session_id": 115, "wait_type": "RESOURCE_SEMAPHORE",
            "wait_time": 11000, "cpu_time": 40, "total_elapsed_time": 55000,
            "requested_memory_kb": 65536, "granted_memory_kb": 0,
            "login_name": "user_d4e5f6a7", "host_name": "host_[REDACTED]",
        },
    ],
    attrs={
        "server_memory_pct":     94.0,
        "available_physical_kb": 839680,   # ~820 MB
    },
)

INCIDENT_5 = {
    "issue_type":   "memory_pressure",
    "job_name":     "MEMORY_PRESSURE",
    "current":      0.0,
    "baseline":     0.0,
    "event_start":  _NOW,
    "event_end":    _NOW,
    "query_data":   pd.DataFrame(),
    "block_df":     pd.DataFrame(),
    "resource_df":  _MEMORY_DF,
    "blocking_timing_note": "",
    "description": (
        "Memory grant pressure: 4 session(s) waiting on RESOURCE_SEMAPHORE. "
        "Server memory: 94% used, 820MB available. "
        "Queries waiting for RAM before they can execute — low cpu_time, high elapsed_time."
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# Incident 6 — CPU Saturation: avg 88%, max 97%
# Root cause: missing index on high-volume table causing full scans under concurrent load
# ─────────────────────────────────────────────────────────────────────────────

_CPU_DF = _resource_df_with_attrs(
    rows=[
        {
            "session_id": 55, "wait_type": "SOS_SCHEDULER_YIELD",
            "cpu_time": 280000, "total_elapsed_time": 310000,
            "logical_reads": 48200000, "login_name": "user_a1b2c3d4",
        },
        {
            "session_id": 72, "wait_type": "SOS_SCHEDULER_YIELD",
            "cpu_time": 240000, "total_elapsed_time": 265000,
            "logical_reads": 39100000, "login_name": "user_b2c3d4e5",
        },
        {
            "session_id": 88, "wait_type": "SOS_SCHEDULER_YIELD",
            "cpu_time": 190000, "total_elapsed_time": 210000,
            "logical_reads": 31800000, "login_name": "user_c3d4e5f6",
        },
        {
            "session_id": 103, "wait_type": "CXPACKET",
            "cpu_time": 150000, "total_elapsed_time": 185000,
            "logical_reads": 22400000, "login_name": "user_d4e5f6a7",
        },
    ],
    attrs={
        "avg_sql_cpu_pct": 88.0,
        "max_sql_cpu_pct": 97.0,
        "cpu_samples":     28,
    },
)

INCIDENT_6 = {
    "issue_type":   "cpu_pressure",
    "job_name":     "CPU_PRESSURE",
    "current":      0.0,
    "baseline":     0.0,
    "event_start":  _NOW,
    "event_end":    _NOW,
    "query_data":   pd.DataFrame(),
    "block_df":     pd.DataFrame(),
    "resource_df":  _CPU_DF,
    "blocking_timing_note": "",
    "description": (
        "CPU saturation: SQL Server averaging 88% CPU (max 97%). "
        "4 session(s) with SOS_SCHEDULER_YIELD or high cpu_time. "
        "Server-wide slowdown — all jobs affected, not a single job regression."
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# Incident 7 — Long-Running Execution: SPID 72, 87 min, blocking 3 others
# Root cause: uncommitted transaction holding row locks during batch ETL
# D8 score: +3 (elapsed>60m) +2 (blocking_others) +2 (open_tx) +2 (LCK_M_X) = 9 → CRITICAL
# ─────────────────────────────────────────────────────────────────────────────

_LR_DF = _lr_df(
    sessions=[
        {
            "session_id":            72,
            "blocking_session_id":   0,
            "status":                "suspended",
            "command":               "UPDATE",
            "wait_type":             "LCK_M_X",
            "wait_time":             5220000,
            "total_elapsed_time":    5220000,   # 87 minutes
            "cpu_time":              840000,
            "logical_reads":         12400000,
            "writes":                180000,
            "open_transaction_count": 1,
            "db_name":               "OpsInsights",
            "login_name":            "user_a1b2c3d4",
            "host_name":             "host_[REDACTED]",
            "program_name":          "ETL_Batch_Proc",
            "sql_text_prefix":       "UPDATE dbo.OrderItems SET processed_flag = 1 WHERE",
            "object_name":           "usp_Process_OrderItems",
            "is_blocking_others":    1,
            "severity_score":        9,
            "severity":              "CRITICAL",
            "reason_flags":          "elapsed_gt_60m, blocking_other_sessions, open_transaction, critical_wait_LCK_M_X, high_logical_reads_12M, high_writes_180000",
        },
        {
            "session_id":            88,
            "blocking_session_id":   72,
            "status":                "suspended",
            "command":               "SELECT",
            "wait_type":             "LCK_M_S",
            "wait_time":             3120000,
            "total_elapsed_time":    3240000,   # 54 minutes
            "cpu_time":              12000,
            "logical_reads":         840,
            "writes":                0,
            "open_transaction_count": 0,
            "db_name":               "OpsInsights",
            "login_name":            "user_b2c3d4e5",
            "host_name":             "host_[REDACTED]",
            "program_name":          "Report_Svc",
            "sql_text_prefix":       "SELECT oi.order_id, oi.qty FROM dbo.OrderItems oi",
            "object_name":           "",
            "is_blocking_others":    0,
            "severity_score":        5,
            "severity":              "CRITICAL",
            "reason_flags":          "elapsed_gt_60m, blocked_by_session_72, elevated_wait_LCK_M_S",
        },
    ],
    attrs={
        "alertable_count":       2,
        "critical_count":        2,
        "warning_count":         0,
        "max_elapsed_ms":        5220000,
        "max_elapsed_min":       87.0,
        "blocking_others_count": 1,
    },
)

INCIDENT_7 = {
    "issue_type":   "long_running_execution",
    "job_name":     "LONG_RUNNING_EXECUTION",
    "current":      0.0,
    "baseline":     0.0,
    "event_start":  _NOW - timedelta(minutes=87),
    "event_end":    _NOW,
    "query_data":   pd.DataFrame(),
    "block_df":     pd.DataFrame(),
    "resource_df":  _LR_DF,
    "blocking_timing_note": "",
    "description": (
        "Long-running execution: 2 high-risk active session(s) — 2 CRITICAL, 0 WARNING. "
        "Longest running: 87.0 min elapsed. 1 session(s) blocking others."
    ),
}



# ── Incident 8 — Detector 9: Query Intelligence ───────────────────────────────
# Synthetic evidence: one high-impact missing index + one plan-instability query
# + three top resource consumers. Represents a server with structural query issues
# that keep causing slow jobs and blocking but are never directly caught by D1–D8.

import datetime as _dt

_QI_MISSING_IDX = pd.DataFrame({
    "database_name":      ["OpsInsights"],
    "table_name":         ["dbo.OrderLines"],
    "equality_columns":   ["[CustomerID], [OrderDate]"],
    "inequality_columns": ["[Status]"],
    "included_columns":   ["[OrderTotal], [LineCount]"],
    "impact_score":       [4_820_000],
    "user_seeks":         [48200],
    "user_scans":         [3100],
    "avg_improvement_pct": [87.0],
    "last_user_seek":     [pd.Timestamp("2026-03-15 06:42:11")],
    "sample_query_text":  ["SELECT ol.OrderTotal FROM dbo.OrderLines ol WHERE ol.Customer"],
})

_QI_PLAN_INSTAB = pd.DataFrame({
    "query_id":             [1042],
    "query_hash":           ["0xA3F2C8D1"],
    "plan_count":           [4],
    "best_plan_avg_ms":     [120.0],
    "worst_plan_avg_ms":    [4800.0],
    "plan_variance_ratio":  [40.0],
    "total_executions":     [1842],
    "max_avg_logical_reads": [284000],
    "query_text_sample":    ["SELECT o.OrderID, o.CustomerID FROM dbo.Orders o WHERE o.Status="],
})

_QI_TOP_RESOURCE = pd.DataFrame({
    "total_logical_reads": [92_400_000, 48_200_000, 31_000_000],
    "total_cpu_ms":        [184_000, 96_400, 62_000],
    "total_elapsed_ms":    [210_000, 110_000, 71_000],
    "execution_count":     [18420, 9640, 6200],
    "avg_logical_reads":   [5016, 5000, 5000],
    "avg_cpu_ms":          [10, 10, 10],
    "avg_elapsed_ms":      [11, 11, 11],
    "last_execution_time": [pd.Timestamp("2026-03-15 06:58:00")] * 3,
    "query_text_sample":   [
        "SELECT c.CustomerID, c.Name FROM dbo.Customers c WHERE c.Region=",
        "UPDATE dbo.Sessions SET last_active=GETDATE() WHERE SessionToken=",
        "SELECT TOP 100 o.OrderID FROM dbo.Orders o WHERE o.Status='P'",
    ],
    "database_name":       ["OpsInsights"] * 3,
})

_QI_COMBINED = pd.concat(
    [_QI_MISSING_IDX, _QI_PLAN_INSTAB, _QI_TOP_RESOURCE],
    ignore_index=True,
)
_QI_COMBINED.attrs["missing_index_count"]    = 1
_QI_COMBINED.attrs["plan_instability_count"] = 1
_QI_COMBINED.attrs["top_resource_count"]     = 3

INCIDENT_8 = {
    "issue_type":   "query_intelligence",
    "job_name":     "QUERY_INTELLIGENCE",
    "current":      0.0,
    "baseline":     0.0,
    "event_start":  _NOW,
    "event_end":    _NOW,
    "query_data":   pd.DataFrame(),
    "block_df":     pd.DataFrame(),
    "resource_df":  _QI_COMBINED,
    "blocking_timing_note": "",
    "description": (
        "1 high-impact missing index suggestion(s). "
        "Top: table='dbo.OrderLines' impact=4,820,000 avg_improvement=87%. | "
        "1 query/queries with unstable plans. "
        "Top: 4 plans, variance=40x (1,842 executions). | "
        "Top 3 resource-consuming queries account for 171,600,000 total logical reads in last 24h."
    ),
}


# ── Incident 9 — Detector 10: tempdb Pressure ────────────────────────────────

_TD_SESSIONS = pd.DataFrame({
    "session_id":      [72, 84],
    "total_tempdb_mb": [1_820, 920],
    "internal_obj_mb": [1_600, 800],
    "user_obj_mb":     [220, 120],
    "login_name":      ["user_a1b2c3d4", "user_b2c3d4e5"],
    "host_name":       ["host_[REDACTED]", "host_[REDACTED]"],
    "program_name":    ["ETL_Load_Process", "ReportGenerator"],
    "command":         ["SELECT", "SELECT"],
    "wait_type":       ["ASYNC_IO_COMPLETION", "ASYNC_IO_COMPLETION"],
    "elapsed_ms":      [420_000, 210_000],
    "database_name":   ["OpsInsights", "OpsInsights"],
})
_TD_SESSIONS.attrs["version_store_mb"] = 0

_TD_LATCHES = pd.DataFrame({
    "session_id":    [91, 92, 93, 94],
    "wait_type":     ["PAGELATCH_EX"] * 4,
    "wait_time":     [850, 720, 640, 590],
    "wait_resource": ["2:1:1", "2:1:1", "2:1:2", "2:1:3"],
    "elapsed_ms":    [18_000, 15_000, 12_000, 9_000],
    "login_name":    ["user_c3d4e5f6"] * 4,
    "host_name":     ["host_[REDACTED]"] * 4,
    "command":       ["INSERT"] * 4,
    "database_name": ["tempdb"] * 4,
})

_TD_COMBINED = pd.concat([_TD_SESSIONS, _TD_LATCHES], ignore_index=True)
_TD_COMBINED.attrs["version_store_mb"] = 0
_TD_COMBINED.attrs["session_count"]    = 2
_TD_COMBINED.attrs["pagelatch_count"]  = 4

INCIDENT_9 = {
    "issue_type":   "tempdb_pressure",
    "job_name":     "TEMPDB_PRESSURE",
    "current":      0.0,
    "baseline":     0.0,
    "event_start":  _NOW,
    "event_end":    _NOW,
    "query_data":   pd.DataFrame(),
    "block_df":     pd.DataFrame(),
    "resource_df":  _TD_COMBINED,
    "blocking_timing_note": "",
    "description": (
        "2 session(s) using >=500MB of tempdb. Largest: 1,820MB — likely sort/hash spill. | "
        "4 session(s) waiting on tempdb allocation page latches (PAGELATCH_EX/UP on '2:*') "
        "— insufficient tempdb file count for CPU core count."
    ),
}


# ── Incident 10 — Detector 11: Storage I/O Saturation ────────────────────────

_IO_FILES = pd.DataFrame({
    "database_name":      ["OpsInsights", "ReportDB"],
    "physical_name":      ["C:\Data\OpsInsights.mdf", "C:\Data\ReportDB.mdf"],
    "logical_name":       ["OpsInsights_data", "ReportDB_data"],
    "avg_read_stall_ms":  [48.0, 62.0],
    "avg_write_stall_ms": [22.0, 31.0],
    "avg_total_stall_ms": [35.0, 46.5],
    "num_of_reads":       [840_000, 1_200_000],
    "num_of_writes":      [210_000, 380_000],
    "io_stall_read":      [40_320_000, 74_400_000],
    "io_stall_write":     [4_620_000, 11_780_000],
    "size_mb":            [20_480, 40_960],
})

_IO_LATCHES = pd.DataFrame({
    "session_id":    [55, 56, 57, 58, 59],
    "wait_type":     ["PAGEIOLATCH_EX", "PAGEIOLATCH_SH", "PAGEIOLATCH_EX",
                      "PAGEIOLATCH_SH", "PAGEIOLATCH_EX"],
    "wait_time":     [4200, 3800, 3100, 2700, 2400],
    "wait_resource": ["5:1:8842", "5:1:9120", "6:1:4482",
                      "5:1:8843", "6:1:4483"],
    "elapsed_ms":    [62_000, 58_000, 44_000, 38_000, 31_000],
    "logical_reads": [420_000, 380_000, 310_000, 280_000, 240_000],
    "login_name":    ["user_d4e5f6a7"] * 5,
    "host_name":     ["host_[REDACTED]"] * 5,
    "program_name":  ["SSRS_Reporting"] * 5,
    "database_name": ["OpsInsights", "OpsInsights", "ReportDB",
                      "OpsInsights", "ReportDB"],
})

_IO_COMBINED = pd.concat([_IO_FILES, _IO_LATCHES], ignore_index=True)
_IO_COMBINED.attrs["stalled_file_count"] = 2
_IO_COMBINED.attrs["pagelatch_count"]    = 5

INCIDENT_10 = {
    "issue_type":   "io_saturation",
    "job_name":     "IO_SATURATION",
    "current":      0.0,
    "baseline":     0.0,
    "event_start":  _NOW,
    "event_end":    _NOW,
    "query_data":   pd.DataFrame(),
    "block_df":     pd.DataFrame(),
    "resource_df":  _IO_COMBINED,
    "blocking_timing_note": "",
    "description": (
        "2 data file(s) exceeding stall threshold (>20ms). "
        "Worst: db='ReportDB' read=62ms write=31ms avg per IO. | "
        "5 session(s) waiting on PAGEIOLATCH (PAGEIOLATCH_EX/SH) "
        "— storage I/O pressure confirmed live."
    ),
}

# ─────────────────────────────────────────────────────────────────────────────
# Public export
# ─────────────────────────────────────────────────────────────────────────────

DEMO_INCIDENTS: list[dict] = [
    INCIDENT_1,
    INCIDENT_2,
    INCIDENT_3,
    INCIDENT_4,
    INCIDENT_5,
    INCIDENT_6,
    INCIDENT_7,
    INCIDENT_8,
    INCIDENT_9,
    INCIDENT_10,
]


def get_demo_issues() -> list[dict]:
    """
    Return DEMO_INCIDENTS in the format expected by the main analysis loop
    in detect_issues.py — matching what register_issue() produces.

    Adds the fields that are populated after register_issue() but before
    analyze_with_ai(): job_memory_summary, run_context_summary.
    """
    issues = []
    for inc in DEMO_INCIDENTS:
        issue = dict(inc)
        issue.setdefault("job_memory_summary",  "")
        issue.setdefault("run_context_summary", "")
        issue.setdefault("blocking_timing_note", "")
        issues.append(issue)
    return issues
