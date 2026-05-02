"""
AI_SQL_Analyzer/detectors/worker_thread_starvation.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detector 16 (SQL Server): Worker Thread Starvation

WHAT THIS DETECTOR CATCHES
---------------------------
SQL Server maintains a pool of worker threads. When that pool is exhausted,
new requests cannot be assigned a worker and queue in the scheduler's work
queue. The server appears "frozen" — CPU may be modest, but no new work is
being serviced. This is reported as THREADPOOL wait type in DMVs.

Classic presentation: queries that never start executing, SQL Agent job
failures, login timeouts, intermittent errors 17884 ("new queries not picked
up by a worker thread") or 8642 ("insufficient thread resources for parallel
query"), while CPU is moderate and no obvious single blocking head is visible.

WHY THIS IS NOT COVERED BY EXISTING DETECTORS
----------------------------------------------
  D2 (blocking): detects LCK_M_* lock waits. Can be a cause of starvation
    but does not detect the starvation state itself.
  D6 (cpu_pressure): uses RING_BUFFER_SCHEDULER_MONITOR (historical averages).
    Thread starvation can occur at moderate CPU — a ring-buffer CPU reading
    does not show current work_queue_count or worker saturation.
  D8 (long_running_execution): THREADPOOL appears in D8's elevated-wait
    scoring list, but D8 only examines sessions already running for 30+
    minutes. Worker starvation can cause an outage in 60-90 seconds — tasks
    waiting for a worker never appear as "long-running" at all because they
    have not been assigned a worker yet.

This detector is server-wide (not session-centric), live-only, and fires on
scheduler-level evidence — different DMV, different abstraction layer.

SIGNALS
-------
Signal A — Live THREADPOOL waiters
  sys.dm_os_waiting_tasks WHERE wait_type = 'THREADPOOL'.
  These are tasks that exist but cannot run because no worker is available.
  Fires when >= THREADPOOL_WAITER_THRESHOLD such tasks exist AND
  session_id IS NOT NULL AND session_id > 50 (excludes system tasks and
  internal scheduler background tasks).

Signal B — Scheduler work queue pressure
  sys.dm_os_schedulers WHERE status = 'VISIBLE ONLINE' AND scheduler_id < 255.
  Fires when work_queue_count > 0 on any scheduler AND at least
  SAT_WARN_PCT fraction of VISIBLE ONLINE schedulers are saturated
  (active_workers_count / current_workers_count >= SAT_WARN_PCT).
  Saturation is computed only on schedulers with current_workers_count > 0
  to avoid dividing by zero or misclassifying idle schedulers.

Signal C — Worker ceiling context
  sys.dm_os_sys_info.max_workers_count: the instance-level worker ceiling.
  sys.dm_os_schedulers aggregate: total active vs total associated workers.
  Not a firing signal on its own — provides context for the AI prompt
  showing how close the instance is to its worker limit.

FIRING LOGIC — high-confidence only
-------------------------------------
The detector fires only when BOTH primary signals are present simultaneously:
  (Signal A: live THREADPOOL waiters >= THREADPOOL_WAITER_THRESHOLD)
  AND
  (Signal B: work_queue_count > 0 on at least one scheduler)

Requiring both prevents false positives from:
  - transient THREADPOOL blips during worker thread ramp-up after idle periods
    (a few milliseconds, no work queue pressure)
  - stale scheduler queue counts without real blocked tasks

SAT_WARN_PCT (scheduler saturation) is used to elevate severity in the
description but is NOT required to fire. This prevents missing events on
instances with many schedulers where only a few are saturated but the
work queue is non-zero.

WHAT IT DOES NOT DUPLICATE
---------------------------
  D2 (blocking): if blocking is the root cause, D2 will ALSO fire, showing
    the blocking chain. The AI receives both signals: D16 identifies the
    outage state; D2 identifies the probable cause.
  D6 (cpu_pressure): CPU saturation and thread starvation can co-occur but
    are separate conditions. D6 fires on ring-buffer CPU averages; D16 fires
    on current scheduler work queues.
  D8 (long_running_execution): D8 catches sessions already executing for 30+
    minutes. D16 catches the failure mode where no new work executes at all.

AVAILABILITY / PERMISSIONS
---------------------------
  sys.dm_os_waiting_tasks  — requires VIEW SERVER STATE
  sys.dm_os_schedulers     — requires VIEW SERVER STATE
  sys.dm_exec_requests     — requires VIEW SERVER STATE
  sys.dm_exec_sessions     — requires VIEW SERVER STATE
  sys.dm_exec_sql_text     — requires VIEW SERVER STATE (via OUTER APPLY)
  sys.dm_os_sys_info       — requires VIEW SERVER STATE
  All already held by opsinsights_svc under existing grant.

THRESHOLDS
----------
  THREADPOOL_WAITER_THRESHOLD = 1    live THREADPOOL user tasks to confirm starvation
  SAT_WARN_PCT                = 0.85 fraction of scheduler workers active = warning
  SAT_CRIT_PCT                = 0.95 fraction of scheduler workers active = critical
  SAT_SCHEDULER_MIN_PCT       = 0.25 fraction of online schedulers that must be
                                     saturated to escalate description severity
                                     (scales with scheduler count, avoids the
                                     MIN_SATURATED_SCHEDULERS = 2 fixed-count trap)
"""

from __future__ import annotations

import pandas as pd

THREADPOOL_WAITER_THRESHOLD = 1     # live user THREADPOOL tasks needed to fire
SAT_WARN_PCT                = 0.85  # active/total worker ratio = warning saturation
SAT_CRIT_PCT                = 0.95  # active/total worker ratio = critical saturation
SAT_SCHEDULER_MIN_PCT       = 0.25  # fraction of online schedulers that must be saturated
                                    # to report elevated severity (scales with core count)


def detect_worker_thread_starvation_pattern(
    waiters_df: pd.DataFrame,
    schedulers_df: pd.DataFrame,
) -> bool:
    """
    Returns True when BOTH primary signals are present simultaneously:
      Signal A: >= THREADPOOL_WAITER_THRESHOLD live user THREADPOOL tasks
      Signal B: work_queue_count > 0 on at least one VISIBLE ONLINE scheduler

    Requiring both prevents false positives from transient worker ramp-up
    (THREADPOOL blips without queue pressure) or stale counters.
    Never raises.
    """
    if waiters_df is None or schedulers_df is None:
        return False

    # Signal A: live user THREADPOOL tasks
    signal_a = (
        len(waiters_df) >= THREADPOOL_WAITER_THRESHOLD
        and "wait_type" in waiters_df.columns
        and bool((waiters_df["wait_type"] == "THREADPOOL").any())
    )
    if not signal_a:
        return False

    # Signal B: work queued on at least one scheduler
    if "work_queue_count" not in schedulers_df.columns or len(schedulers_df) == 0:
        return False
    signal_b = bool(schedulers_df["work_queue_count"].fillna(0).gt(0).any())

    return signal_b


def get_worker_thread_starvation_evidence(db_password: str) -> dict[str, pd.DataFrame]:
    """
    Returns dict with keys:
        "waiters"    — Signal A: live THREADPOOL waiters (user sessions only)
                       Columns: session_id, wait_duration_ms, wait_type,
                       resource_description, status, command, blocking_session_id,
                       cpu_time, total_elapsed_time, dop, parallel_worker_count,
                       database_name, login_name, host_name, program_name, sql_text
        "schedulers" — Signal B: VISIBLE ONLINE scheduler state
                       Columns: scheduler_id, active_workers_count,
                       current_workers_count, work_queue_count,
                       runnable_tasks_count, is_idle, sat_pct, severity
        "sys_info"   — Signal C: instance worker ceiling context
                       Columns: max_workers_count, scheduler_count,
                       online_scheduler_count, total_active_workers,
                       total_associated_workers, sqlserver_start_time

    Live-only — sys.dm_os_waiting_tasks, sys.dm_os_schedulers reflect current
    instant. Never raises; returns empty DataFrames on any failure.
    """
    from AI_SQL_Analyzer.data_sources.connections import connect_to_sql_server

    empty: dict[str, pd.DataFrame] = {
        "waiters":    pd.DataFrame(),
        "schedulers": pd.DataFrame(),
        "sys_info":   pd.DataFrame(),
    }

    try:
        conn = connect_to_sql_server(db_password)
    except Exception as e:
        print(f"  ⚠️  worker_thread_starvation: DB connection failed ({e})")
        return empty

    result = dict(empty)

    # ── Signal A: live THREADPOOL waiters (user sessions only) ───────────────
    # session_id IS NOT NULL guards against internal system tasks.
    # session_id > 50 excludes SQL Server background sessions.
    # LEFT JOIN to dm_exec_requests: a task waiting for a worker may not yet
    # have an entry in dm_exec_requests — that is precisely the failure mode.
    # dop and parallel_worker_count are SQL Server 2016+ columns. The project
    # declares SQL Server 2016+ as the minimum supported version so they are
    # selected directly without version guards. On older instances they would
    # return NULL via the LEFT JOIN when er has no matching row; no cast needed.
    try:
        result["waiters"] = pd.read_sql("""
        SELECT
            wt.session_id,
            wt.wait_duration_ms,
            wt.wait_type,
            wt.resource_description,
            er.status,
            er.command,
            er.blocking_session_id,
            er.cpu_time,
            er.total_elapsed_time,
            er.dop,
            er.parallel_worker_count,
            DB_NAME(er.database_id)             AS database_name,
            es.login_name,
            es.host_name,
            es.program_name,
            SUBSTRING(txt.text, 1, 500)         AS sql_text
        FROM sys.dm_os_waiting_tasks wt
        LEFT JOIN sys.dm_exec_requests er
            ON wt.session_id = er.session_id
        LEFT JOIN sys.dm_exec_sessions es
            ON wt.session_id = es.session_id
        OUTER APPLY sys.dm_exec_sql_text(er.sql_handle) AS txt
        WHERE wt.wait_type = N'THREADPOOL'
          AND wt.session_id IS NOT NULL
          AND wt.session_id > 50
        ORDER BY wt.wait_duration_ms DESC;
        """, conn)
    except Exception as e:
        print(f"  ⚠️  worker_thread_starvation: waiters query failed ({e})")
        result["waiters"] = pd.DataFrame()

    # ── Signal B: VISIBLE ONLINE scheduler saturation ────────────────────────
    # scheduler_id < 255 excludes the DAC scheduler (255) and hidden schedulers.
    # status = 'VISIBLE ONLINE' excludes OFFLINE or HIDDEN schedulers whose
    # current_workers_count = 0 would distort the saturation ratio.
    # sat_pct computed in SQL to keep Python logic simple.
    # CASE WHEN current_workers_count = 0 produces NULL sat_pct for schedulers
    # with zero workers (idle/offline), handled by ISNULL(..., 0.0).
    try:
        result["schedulers"] = pd.read_sql("""
        SELECT
            scheduler_id,
            active_workers_count,
            current_workers_count,
            work_queue_count,
            runnable_tasks_count,
            is_idle,
            ISNULL(
                CAST(active_workers_count AS float)
                / NULLIF(current_workers_count, 0),
                0.0
            )                               AS sat_pct,
            CASE
                WHEN ISNULL(
                    CAST(active_workers_count AS float)
                    / NULLIF(current_workers_count, 0), 0.0
                ) >= 0.95 THEN 'CRITICAL'
                WHEN ISNULL(
                    CAST(active_workers_count AS float)
                    / NULLIF(current_workers_count, 0), 0.0
                ) >= 0.85 THEN 'WARNING'
                ELSE 'OK'
            END                             AS severity
        FROM sys.dm_os_schedulers
        WHERE scheduler_id < 255
          AND status = N'VISIBLE ONLINE'
        ORDER BY work_queue_count DESC, sat_pct DESC;
        """, conn)
    except Exception as e:
        print(f"  ⚠️  worker_thread_starvation: schedulers query failed ({e})")
        result["schedulers"] = pd.DataFrame()

    # ── Signal C: instance worker ceiling and aggregate totals ────────────────
    try:
        result["sys_info"] = pd.read_sql("""
        SELECT
            si.max_workers_count,
            si.scheduler_count,
            (
                SELECT COUNT(*)
                FROM sys.dm_os_schedulers
                WHERE scheduler_id < 255
                  AND status = N'VISIBLE ONLINE'
            )                               AS online_scheduler_count,
            (
                SELECT SUM(active_workers_count)
                FROM sys.dm_os_schedulers
                WHERE scheduler_id < 255
                  AND status = N'VISIBLE ONLINE'
            )                               AS total_active_workers,
            (
                SELECT SUM(current_workers_count)
                FROM sys.dm_os_schedulers
                WHERE scheduler_id < 255
                  AND status = N'VISIBLE ONLINE'
            )                               AS total_associated_workers,
            si.sqlserver_start_time
        FROM sys.dm_os_sys_info si;
        """, conn)
    except Exception as e:
        print(f"  ⚠️  worker_thread_starvation: sys_info query failed ({e})")
        result["sys_info"] = pd.DataFrame()

    try:
        conn.close()
    except Exception:
        pass

    return result


def build_worker_thread_starvation_description(
    waiters_df: pd.DataFrame,
    schedulers_df: pd.DataFrame,
    sys_info_df: pd.DataFrame = None,
) -> str:
    """
    Build human-readable description for register_issue() and the AI prompt.
    Includes: live waiter count, worst scheduler saturation, worker ceiling
    context, parallel worker concentration, and probable root-cause indicators.
    """
    if (waiters_df is None or len(waiters_df) == 0) and (
        schedulers_df is None or len(schedulers_df) == 0
    ):
        return "Worker thread starvation: no significant findings."

    parts = []

    # Waiter summary
    n_waiters = len(waiters_df) if waiters_df is not None else 0
    if n_waiters > 0:
        max_wait = int(waiters_df["wait_duration_ms"].fillna(0).max())
        parts.append(
            f"{n_waiters} live THREADPOOL waiter(s) — tasks queued with no worker available. "
            f"Longest wait: {max_wait:,}ms."
        )

    # Scheduler saturation summary
    if schedulers_df is not None and len(schedulers_df) > 0:
        total_sched  = len(schedulers_df)
        warn_count   = int((schedulers_df["sat_pct"].fillna(0) >= SAT_WARN_PCT).sum())
        crit_count   = int((schedulers_df["sat_pct"].fillna(0) >= SAT_CRIT_PCT).sum())
        total_queue  = int(schedulers_df["work_queue_count"].fillna(0).sum())
        sat_min_count = max(1, int(total_sched * SAT_SCHEDULER_MIN_PCT))

        if total_queue > 0:
            parts.append(
                f"Scheduler work queue: {total_queue} task(s) waiting across "
                f"{total_sched} online scheduler(s). "
                f"{crit_count} critical (>= 95% workers active), "
                f"{warn_count} warning (>= 85%)."
            )

    # Worker ceiling context
    if sys_info_df is not None and len(sys_info_df) > 0:
        row = sys_info_df.iloc[0]
        max_w   = int(row.get("max_workers_count", 0) or 0)
        active  = int(row.get("total_active_workers", 0) or 0)
        assoc   = int(row.get("total_associated_workers", 0) or 0)
        if max_w > 0 and assoc > 0:
            pct_ceiling = round(100.0 * active / max_w, 1)
            parts.append(
                f"Instance worker ceiling: {active}/{max_w} workers active "
                f"({pct_ceiling}% of max_worker_threads). "
                f"Associated workers: {assoc}."
            )

    # Parallel worker concentration — likely root cause indicator
    if waiters_df is not None and len(waiters_df) > 0:
        parallel_cols = [c for c in ["parallel_worker_count", "dop"] if c in waiters_df.columns]
        if parallel_cols and waiters_df[parallel_cols[0]].notna().any():
            top_parallel = int(waiters_df[parallel_cols[0]].fillna(0).max())
            parallel_sessions = int((waiters_df[parallel_cols[0]].fillna(0) > 1).sum())
            if parallel_sessions > 0:
                parts.append(
                    f"Parallelism indicator: {parallel_sessions} waiter(s) show "
                    f"parallel_worker_count > 1 (max: {top_parallel}). "
                    f"Parallel fan-out may be consuming worker pool."
                )

        # Blocking indicator
        if "blocking_session_id" in waiters_df.columns:
            blocked = int(
                waiters_df["blocking_session_id"].fillna(0).astype(int).gt(0).sum()
            )
            if blocked > 0:
                parts.append(
                    f"Blocking indicator: {blocked} waiter(s) have blocking_session_id > 0. "
                    f"A blocking chain may be occupying workers."
                )

    if not parts:
        return "Worker thread starvation: evidence collected but no significant pattern."

    return " | ".join(parts)
