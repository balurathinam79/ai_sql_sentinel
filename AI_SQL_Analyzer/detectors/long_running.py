"""
AI_SQL_Analyzer/detectors/long_running.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detector 8: High-Risk Active Execution Detector
issue_type: long_running_execution

DESIGN PHILOSOPHY
-----------------
This detector does NOT use historical baselining. There is no comparison to
past average runtimes, no fingerprinting, no percentile thresholds from stored
history. That would require broad collection of routine execution data, which
adds noise, storage overhead, and false expectations around what "normal" is.

Instead this is a severity-first, live-evidence detector. It fires only when
an active execution has crossed a hard time threshold AND shows at least one
concrete risk signal that indicates current operational impact.

"Abnormal" here means:
    An active execution has run long enough, in a risky enough state, that
    it deserves attention RIGHT NOW — regardless of whether it has ever run
    before or how it compared historically.

INDEPENDENT FROM OTHER DETECTORS
---------------------------------
This detector is self-contained. It queries its own DMVs directly and does
not consume output from:
  - detect_refresh_contention_pattern (Detector 2)
  - detect_memory_pressure_pattern   (Detector 5)
  - detect_cpu_pressure_pattern      (Detector 6)

Those detectors may explain WHY a session is slow. This detector identifies
THAT a session is dangerously long-running. They are complementary, not
redundant, and the AI analysis layer handles cross-referencing.

SEVERITY MODEL
--------------
Stage 1 — Candidate eligibility:
  Only consider active user requests that are:
  - Status 'running' or 'suspended' (not sleeping/background)
  - session_id > 50  (exclude SQL Server internal threads)
  - elapsed time > WARNING_THRESHOLD_MS (30 minutes)

Stage 2 — Severity scoring (0–10 scale, additive):
  Each signal adds to a severity score:
    +3  elapsed > CRITICAL_THRESHOLD_MS (60 minutes)
    +1  elapsed > WARNING_THRESHOLD_MS  (30 minutes, non-critical tier)
    +2  blocking_session_id > 0  (this session IS being blocked)
    +2  is_blocking_others       (this session is blocking others — most severe)
    +2  open_transaction_count > 0 (holding a transaction open)
    +2  wait_type in CRITICAL_WAIT_TYPES
    +1  wait_type in ELEVATED_WAIT_TYPES
    +1  logical_reads > HIGH_LOGICAL_READS  (10 million)
    +1  cpu_time > HIGH_CPU_TIME_MS (5 minutes CPU)
    +1  writes > HIGH_WRITES (100,000)
    -2  maintenance command penalty (BACKUP, DBCC, ALTER INDEX, etc.)

Stage 3 — Alert thresholds:
  score < 3 → ignore (not worth alerting on)
  score 3-4 → WARNING
  score 5+  → CRITICAL

DATA SOURCES (live DMVs only)
------------------------------
  sys.dm_exec_requests       — active session state, timing, waits, resources
  sys.dm_exec_sessions       — session metadata, program name, login
  sys.dm_exec_sql_text       — SQL text (via cross apply on sql_handle)

NOTE: This is a live-only detector. Historical mode (--date) returns an empty
DataFrame silently — the same pattern used by get_cross_database_pressure()
which also has no snapshot table. Active session state (dm_exec_requests) is
ephemeral: once the session ends its live state is gone, and snapshotting it
would require capturing the exact moment of the incident.
"""

from __future__ import annotations

import pandas as pd

# ── Severity thresholds ────────────────────────────────────────────────────────
WARNING_THRESHOLD_MS  = 30 * 60 * 1000   # 30 minutes in ms
CRITICAL_THRESHOLD_MS = 60 * 60 * 1000   # 60 minutes in ms

HIGH_LOGICAL_READS = 10_000_000          # 10 million logical reads
HIGH_CPU_TIME_MS   = 5 * 60 * 1000       # 5 minutes of CPU time (ms)
HIGH_WRITES        = 100_000             # 100k write operations

# Minimum severity score to surface an alert
SEVERITY_WARN_THRESHOLD     = 3
SEVERITY_CRITICAL_THRESHOLD = 5

# ── Wait type classification ──────────────────────────────────────────────────
# These wait types indicate genuine operational risk, not routine scheduling.
CRITICAL_WAIT_TYPES: frozenset[str] = frozenset({
    "LCK_M_X",                          # exclusive lock — blocking writers
    "LCK_M_U",                          # update lock — blocking concurrent updates
    "LCK_M_SCH_M",                      # schema modification lock — blocks ALL access
    "RESOURCE_SEMAPHORE",               # waiting for memory grant — may never get it
    "RESOURCE_SEMAPHORE_QUERY_COMPILE",
    "WRITELOG",                         # transaction log I/O under pressure
    "ASYNC_IO_COMPLETION",              # long async I/O — often storage pressure
})

ELEVATED_WAIT_TYPES: frozenset[str] = frozenset({
    "LCK_M_S",          # shared lock — high reader contention
    "LCK_M_IS",
    "LCK_M_IU",
    "PAGEIOLATCH_EX",   # data page I/O — disk-bound reads/writes
    "PAGEIOLATCH_SH",
    "PAGEIOLATCH_UP",
    "IO_COMPLETION",
    "CXPACKET",         # parallelism inter-thread synchronisation (elevated, not critical alone)
    "CXCONSUMER",
    "THREADPOOL",       # no worker threads available
})

# Wait types that are routine/benign and should NOT trigger elevated scoring.
# ASYNC_NETWORK_IO is explicitly here: this means the client is not reading
# results fast enough. It is a client-side problem, not a server resource problem —
# no scoring penalty is appropriate.
BENIGN_WAIT_TYPES: frozenset[str] = frozenset({
    "SLEEP",
    "WAITFOR",
    "BROKER_TO_FLUSH",
    "BROKER_TRANSMITTER",
    "CHECKPOINT_QUEUE",
    "DBMIRROR_EVENTS_QUEUE",
    "DISPATCHER_QUEUE_SEMAPHORE",
    "FILESTREAM_NULL",
    "FT_IFTS_SCHEDULER_IDLE_WAIT",
    "HADR_FILESTREAM_IOMGR_IOCOMPLETION",
    "HADR_WORK_QUEUE",
    "ONDEMAND_TASK_QUEUE",
    "REQUEST_FOR_DEADLOCK_SEARCH",
    "RESOURCE_QUEUE",
    "SERVER_IDLE_CHECK",
    "SLEEP_DBSTARTUP",
    "SLEEP_DCOMSTARTUP",
    "SLEEP_MASTERDBREADY",
    "SLEEP_MASTERMDREADY",
    "SLEEP_MASTERUPGRADED",
    "SLEEP_MSDBSTARTUP",
    "SLEEP_SYSTEMTASK",
    "SLEEP_TEMPDBSTARTUP",
    "SNI_HTTP_ACCEPT",
    "SP_SERVER_DIAGNOSTICS_SLEEP",
    "SQLTRACE_BUFFER_FLUSH",
    "SQLTRACE_INCREMENTAL_FLUSH_SLEEP",
    "XE_DISPATCHER_WAIT",
    "XE_TIMER_EVENT",
    "ASYNC_NETWORK_IO",     # client not reading results fast enough — advisory only
})

# Commands that are maintenance operations. We do NOT suppress these outright
# (a backup running for 3 hours IS worth knowing about) but we apply a -2 penalty
# to require a higher severity score before alerting — avoids routine maintenance
# noise while still surfacing genuinely problematic maintenance sessions.
MAINTENANCE_COMMANDS: frozenset[str] = frozenset({
    "BACKUP DATABASE",
    "BACKUP LOG",
    "RESTORE DATABASE",
    "RESTORE LOG",
    "DBCC CHECKDB",
    "DBCC CHECKTABLE",
    "DBCC INDEXDEFRAG",
    "ALTER INDEX",
    "UPDATE STATISTICS",
})


def detect_long_running_execution_pattern(lr_df: pd.DataFrame) -> bool:
    """
    Returns True if any active session meets the severity threshold for alerting.

    The DataFrame passed here must already be the result of
    get_long_running_execution_evidence() — i.e., it contains only candidates
    that survived Stage 1 eligibility filtering (elapsed > 30 min, user sessions)
    and has been scored by _score_session() so a 'severity_score' column exists.

    Returning True means at least one session hit SEVERITY_WARN_THRESHOLD (score >= 3).
    Empty DataFrame (no candidates) → False, with zero overhead.
    """
    if lr_df is None or len(lr_df) == 0:
        return False

    if "severity_score" not in lr_df.columns:
        return False

    return bool((lr_df["severity_score"] >= SEVERITY_WARN_THRESHOLD).any())


def _score_session(row: pd.Series) -> tuple[int, str, list[str]]:
    """
    Compute severity score for a single session row.

    Returns:
        (score, severity_label, reason_flags)

    reason_flags is a list of short strings that make the alert explainable,
    e.g. ["elapsed_gt_60m", "blocking_others", "open_transaction"].
    These are stored in the resource_df and surfaced in the AI prompt so the
    model does not have to re-derive them.
    """
    score        = 0
    reason_flags = []

    elapsed_ms = int(row.get("total_elapsed_time", 0) or 0)

    # ── Time thresholds (mutually exclusive — only the higher tier fires) ─────
    if elapsed_ms >= CRITICAL_THRESHOLD_MS:
        score += 3
        reason_flags.append("elapsed_gt_60m")
    elif elapsed_ms >= WARNING_THRESHOLD_MS:
        score += 1
        reason_flags.append("elapsed_gt_30m")

    # ── Blocking: is this session being blocked? ──────────────────────────────
    blocking_id = int(row.get("blocking_session_id", 0) or 0)
    if blocking_id > 0:
        score += 2
        reason_flags.append(f"blocked_by_session_{blocking_id}")

    # ── Blocking: is this session blocking others? ────────────────────────────
    is_blocking = bool(row.get("is_blocking_others", False))
    if is_blocking:
        score += 2
        reason_flags.append("blocking_other_sessions")

    # ── Open transaction ──────────────────────────────────────────────────────
    open_txn = int(row.get("open_transaction_count", 0) or 0)
    if open_txn > 0:
        score += 2
        reason_flags.append("open_transaction")

    # ── Wait type classification ──────────────────────────────────────────────
    wait_type = str(row.get("wait_type", "") or "").strip().upper()
    if wait_type and wait_type not in BENIGN_WAIT_TYPES:
        if wait_type in CRITICAL_WAIT_TYPES:
            score += 2
            reason_flags.append(f"critical_wait_{wait_type}")
        elif wait_type in ELEVATED_WAIT_TYPES:
            score += 1
            reason_flags.append(f"elevated_wait_{wait_type}")
        # Unrecognised wait type: score 0 (unknown ≠ dangerous)

    # ── Resource consumption signals ──────────────────────────────────────────
    logical_reads = int(row.get("logical_reads", 0) or 0)
    if logical_reads > HIGH_LOGICAL_READS:
        score += 1
        reason_flags.append(f"high_logical_reads_{logical_reads // 1_000_000}M")

    cpu_time_ms = int(row.get("cpu_time", 0) or 0)
    if cpu_time_ms > HIGH_CPU_TIME_MS:
        score += 1
        reason_flags.append("high_cpu_time")

    writes = int(row.get("writes", 0) or 0)
    if writes > HIGH_WRITES:
        score += 1
        reason_flags.append(f"high_writes_{writes}")

    # ── Maintenance command: apply penalty to raise the alerting bar ──────────
    # Maintenance is not suppressed (a 3-hour DBCC IS notable) but we require
    # a higher net score so routine nightly BACKUP/DBCC jobs don't fire warnings.
    command = str(row.get("command", "") or "").upper().strip()
    is_maintenance = any(command.startswith(m) for m in MAINTENANCE_COMMANDS)
    if is_maintenance:
        score = max(0, score - 2)
        reason_flags.append("maintenance_command_penalty")

    # ── Severity label ────────────────────────────────────────────────────────
    if score >= SEVERITY_CRITICAL_THRESHOLD:
        severity = "CRITICAL"
    elif score >= SEVERITY_WARN_THRESHOLD:
        severity = "WARNING"
    else:
        severity = "IGNORE"

    return score, severity, reason_flags
