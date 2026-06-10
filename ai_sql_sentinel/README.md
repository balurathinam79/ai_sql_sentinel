# AI SQL Sentinel — Autonomous Performance Intelligence for SQL Server & PostgreSQL
### Autonomous Performance Intelligence for SQL Server and PostgreSQL

> **For the business overview and executive summary, see `AI_SQL_Analyzer_README_v3.docx`.**  
> This document is the complete technical reference for engineers, DBAs, and everyone on the team who builds, operates, or maintains this system.

---

## The Problem This Solves

Every team running SQL Server has experienced this: a job that normally takes four minutes has been running for forty. The on-call engineer logs in, runs queries manually, scrolls through wait stats, checks blocking chains, reads deadlock XML. Thirty minutes later they have a theory. Another twenty to confirm it. By the time a fix is in place, an hour is gone — and that was an easy one.

**AI SQL Sentinel eliminates that investigation.** The moment a problem surfaces it collects the same evidence your best DBA would gather, reasons through it using a structured diagnostic framework, and produces a plain-English root-cause diagnosis with specific, executable SQL steps — automatically, unattended, on a schedule.

The difference from every other SQL Server monitoring tool: they tell you *something is wrong*. This one tells you *why it is wrong and what to do about it*, grounded in evidence from your own server, not generic heuristics.

```
🚨 Found 1 issue

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📊  Type:  cdc_log_pressure
    Job:   CDC_LOG_SCAN
    Desc:  2 stuck/idle CDC scan session(s). Log write latency 18.3ms avg.

🤖  Asking AI to analyze...

🔍  AI Analysis:
    Root Cause:  CDC scan session stuck for 420s with 0 commands processed.
                 Transaction log held open — WRITELOG cascading to all concurrent DML.
    Confidence:  87%

    Evidence:
      • scan_status=STUCK_ACTIVE, duration=420s, command_count=0
      • avg_write_ms=18.3 on OpsInsights (threshold: 5ms)
      • WRITELOG waits on 4 concurrent sessions during job window

    Recommended Actions:
      1. EXEC sys.sp_cdc_stop_job 'capture'; EXEC sys.sp_cdc_start_job 'capture';
      2. Tune sp_cdc_change_job @maxtrans=2000, @maxscans=20
      3. Verify log disk throughput — avg_write_ms > 10ms indicates disk saturation

✅ AI analysis saved to Incidents
```

---

## How It Works — Technical Summary

At a high level, the system runs on a schedule (SQL Agent job or cron), reads DMVs in a read-only manner (`VIEW SERVER STATE` — no schema changes, no agents, no writes on the monitored server), and runs a set of detectors for blocking, deadlocks, job slowdowns vs baseline, memory and CPU pressure, CDC log scan sessions, tempdb pressure, I/O saturation, hot page latch contention, worker thread starvation / THREADPOOL exhaustion, and query-level signals including missing indexes, plan instability, unused high-cost indexes (write amplification), stale statistics, implicit type conversions, and sampled statistics quality anomalies.

The collected evidence is sanitised (login names hashed, host names redacted) and sent to the AI model alongside the closest matching runbooks retrieved via pgvector cosine similarity from a knowledge base of expert-written troubleshooting guides. When multiple detectors fire concurrently, compound runbooks are promoted deterministically — ensuring the AI receives "why these signals together mean X" guidance, not just individual-signal advice. Each incident also records which other issue types were firing concurrently in a `concurrent_issues` JSONB column; on future recurrences the system queries this history and surfaces co-occurrence patterns such as "3 of the last 4 deadlocks also had blocking active — likely causal." Each issue produces a structured JSON response with root cause, confidence score, evidence list, and executable SQL steps. Everything is stored in PostgreSQL for incident tracking and trend analysis.

Primary support is SQL Server 2016+ on-premises and Managed Instance. PostgreSQL 10+ is fully supported across 12 detectors including table bloat, XID wraparound risk, and visibility horizon blockers (stale replication slots, prepared transactions, MultiXact exhaustion). Azure SQL Database is validated separately — some DMVs and permissions differ from on-premises.

---

## Table of Contents

1. [Architecture Overview](#1-architecture-overview)
2. [Project Structure](#2-project-structure)
3. [Full Execution Flow](#3-full-execution-flow)
4. [The 16 Detectors](#4-the-16-detectors)
5. [Alert Quality — Phase 1 & 2](#5-alert-quality--phase-1--2)
6. [The AI Analysis Pipeline](#6-the-ai-analysis-pipeline)
7. [Historical Mode — `--date` and `--date-range`](#7-historical-mode----date-and---date-range)
8. [Demo Mode — `--demo`](#8-demo-mode----demo)
9. [Snapshot Collection — collect_snapshots.py](#9-snapshot-collection--collect_snapshotspy)
10. [Knowledge Base — setup_knowledge_base.py](#10-knowledge-base--setup_knowledge_basepy)
11. [Prerequisites & Installation](#11-prerequisites--installation)
12. [Configuration — .env Reference](#12-configuration--env-reference)
13. [Database Setup](#13-database-setup)
14. [Running the System](#14-running-the-system)
15. [Scheduling](#15-scheduling)
16. [Notifications](#16-notifications)
17. [Security Model](#17-security-model)
18. [Test Suite](#18-test-suite)
19. [Troubleshooting](#19-troubleshooting)
20. [Package Module Reference](#20-package-module-reference)
21. [PostgreSQL Engine — Phase 2 & 3](#21-postgresql-engine--phase-2--3)

---

## 1. Architecture Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                        SCHEDULED JOBS                           │
│                                                                 │
│  collect_snapshots.py          detect_issues.py                 │
│  (every 5 min)                 (on-demand or scheduled)         │
└──────────────┬──────────────────────────┬───────────────────────┘
               │                          │
               ▼                          ▼
┌──────────────────────┐    ┌─────────────────────────────────────┐
│   MONITORED SOURCES  │    │   DETECTION ENGINE                  │
│   (read-only)        │    │                                     │
│                      │◄───│  --engine sqlserver (default)       │
│  SQL SERVER          │    │    13 Detectors (D1–D11, D14, D16)  │
│  sys.dm_exec_*       │    │    VIEW SERVER STATE (base)         │
│  ring buffers        │    │    + stats visibility for D9 E/G    │
│  ring buffers        │    │                                     │
│  job history (msdb)  │    │  --engine postgresql                │
│                      │    │    12 PostgreSQL detectors:          │
│                      │    │    D2, D4–D13, D15                   │
│  PostgreSQL          │    │    pg_monitor role only             │
│  pg_stat_*           │    │                                     │
│  pg_stat_statements  │    │  Both engines share:                │
│  pg_class            │    │  • Suppression layer                │
│                      │    │  • AI analysis pipeline             │
│  Never written to.   │    │  • Alert quality (Phase 1/2)        │
│  No schema changes.  │    │  • pgvector runbook retrieval       │
└──────────────────────┘    └─────────────┬───────────────────────┘
                                          │ issues[]
                                          ▼
                    ┌────────────────────────────────────────────┐
                    │   SUPPRESSION LAYER (Phase 1)              │
                    │   cooldown · maintenance window ·          │
                    │   known-slow-jobs · min threshold          │
                    └─────────────┬──────────────────────────────┘
                                  │ unsuppressed issues[]
                                  ▼
                    ┌────────────────────────────────────────────┐
                    │   AI ANALYSIS PIPELINE                     │
                    │                                            │
                    │  1. Sanitize PII (hash logins/hosts)       │
                    │  2. Build issue_description                │
                    │  3. Retrieve runbooks (pgvector RAG)       │
                    │  4. Correlate issues by time window        │
                    │  5. Find historical patterns               │
                    │  6. Build structured prompt (9 parts)      │
                    │  7. Call LLMClient (provider-agnostic)     │
                    │  8. Parse + validate JSON response         │
                    │  9. Store to public.incidents (Neon PG)    │
                    │ 10. Record to public.alert_quality (Neon PG)│
                    └─────────────┬──────────────────────────────┘
                                  │
                     ┌────────────┴──────────────┐
                     ▼                           ▼
          ┌─────────────────────┐    ┌──────────────────────┐
          │  Neon PostgreSQL    │    │  Console / notify.py │
          │  opsinsights_kb     │    │  Slack / Email alert │
          │  • incidents        │    └──────────────────────┘
          │  • alert_quality    │
          │  • job_history      │
          │  • runbooks         │
          │  • snapshot_*       │
          └─────────────────────┘
```

**Three databases — distinct roles:**

| Database | Engine | Role |
|---|---|---|
| Monitored SQL Server | SQL Server (your server) | **Evidence source only** — read-only DMV queries. `opsinsights_svc` needs `VIEW SERVER STATE` + `SQLAgentReaderRole`. D9 Signals E and G additionally require `SELECT` on statistics columns (or `db_owner`/`db_ddladmin`) — without this they degrade silently to empty rowsets. Never written to. |
| Monitored PostgreSQL | PostgreSQL (any target) | **Evidence source only** — read-only `pg_stat_*` views via `pg_monitor`. Never written to. |
| `opsinsights_kb` on Neon | PostgreSQL + pgvector | **Log Capture + Knowledge Base** — ALL persistent storage: `incidents`, `alert_quality`, `job_history`, `query_metrics`, `snapshot_*` (6 tables), `runbooks`, `monitored_targets`, `schema_migrations`, `ingestion_watermarks`. All writes go here only. |

---

## 2. Project Structure

```
AI_SQL_Analyzer/                    ← project root
│
├── detect_issues.py                ← MAIN ENTRY POINT — run this
├── collect_snapshots.py            ← Snapshot collector (schedule every 5 min)
├── setup_knowledge_base.py         ← One-time: load runbooks into PostgreSQL
├── preflight_setup.py              ← Validates setup, applies schema migrations
├── notify.py                       ← Optional: Slack / email alerts
├── run_tests.py                    ← Test runner (532 tests, no DB required)
├── requirements.txt                ← Python dependencies
├── .env                            ← Credentials (never commit)
├── .gitignore
├── SECURITY.md                     ← Security reference: permissions & data handling
│
├── docs/
│   ├── CHANGES.md               ← Version history — what changed in each release and why
│   ├── TESTING.md               ← Test suite guide — all 532 tests, how to run, what each covers
│   └── LLM_PROMPT_STRUCTURE.md  ← Field-by-field annotation of what the AI receives
│
├── database/sqlserver/             ← Idempotent migration scripts (run in order)
│   └── 007_security_reference.sql  ← GRANT statements for opsinsights_svc + DBA verification query
│
├── database/sqlserver_archive/    ← Historical SQL Server migrations (archived — no longer applied)
│   ├── 001_create_incidents.sql   ← Archived — incidents now in Neon PostgreSQL
│   ├── 002_create_jobhistory_if_needed.sql  ← Archived — job_history now in Neon
│   ├── 003_create_snapshot_tables.sql       ← Archived — snapshots now in Neon
│   ├── 004_add_event_start_end_columns.sql
│   ├── 005_add_indexes.sql
│   ├── 006_create_schema_version.sql
│   ├── 008_create_or_alter_usp_ingest_jobhistory.sql
│   └── 009_create_alert_quality.sql  ← Archived — alert_quality now in Neon
│
├── SECURITY_login.sql              ← Create opsinsights_svc login (run as sysadmin)
├── Postgreql_object.sql            ← PostgreSQL schema (runbooks table + roles)
│
├── tests/
│   ├── test_long_running.py        ← 69 tests: every D8 scoring branch at boundary
│   ├── test_detectors.py           ← 65 tests: D2/D4/D5/D6/D7 pattern detectors (D9/D10/D11 each have dedicated test files)
│   ├── test_suppression.py         ← 40 tests: all 4 suppression rules
│   ├── test_detect_issues_helpers.py ← 27 tests: JSON parsing, AI validation, schema
│   ├── test_sanitization.py        ← 25 tests: PII sanitisation contracts
│   ├── test_preflight.py           ← 28 tests: environment validation, migrations
│   ├── test_quality_metrics.py     ← 29 tests: quality scorecard computation
│   ├── test_correlation.py         ← 15 tests: time-overlap grouping, blocking window
│   ├── test_retrieval.py           ← 12 tests: runbook retrieval, similarity threshold
│   ├── test_query_intelligence.py  ← 47 tests: D9 Signals A–G, thresholds, cardinality, stale stats, implicit conversion, sampled stats quality
│   ├── test_tempdb_pressure.py     ← 70 tests: D10 all four signals (A/B/C/D), file capacity, net growth
│   ├── test_io_saturation.py       ← 30 tests: D11 read/write stall thresholds, PAGEIOLATCH
│   ├── test_pg_maintenance.py      ← 46 tests: D12 table bloat + D13 vacuum lag + XID wraparound
│   ├── test_pg_horizon_blocker.py  ← D15 tests: Signal A/B/C pattern detection, description builder,
│   │                                  D13 correlation escalation, suppression logic, constants
│   ├── test_worker_thread_starvation.py ← D16 tests: THREADPOOL+queue firing logic, signal isolation,
│   │                                  scheduler saturation, description builder, constants
│   ├── test_integration_demo.py    ← 20 tests: end-to-end AI pipeline (skips without key)
│   └── fixtures/
│       └── demo_incidents.py       ← 7 synthetic incidents for --demo and integration tests
│
└── AI_SQL_Analyzer/                ← Modular package — all logic lives here
    ├── config/
    │   ├── settings.py             ← _require_env(), load_runtime_config()
    │   └── constants.py            ← ISSUE_TYPE_TO_RUNBOOK_TYPE map
    ├── data_sources/
    │   ├── connections.py          ← connect_to_sql_server(), connect_monitored_postgres_from_ctx(), connect_postgres()
    │   ├── sqlserver_live.py       ← SQL Server live DMV collectors (D1-D11)
    │   ├── sqlserver_snapshots.py  ← SQL Server historical snapshot readers
    │   ├── postgresql_live.py      ← PostgreSQL live evidence collectors (D2-D11, D12/D13/D15)
    │   ├── postgresql_snapshots.py ← PostgreSQL historical snapshot readers
    │   ├── repository.py           ← Neon repository: insert_snapshot_*, ensure_target_registered_from_ctx()
    │   └── target_context.py       ← TargetContext dataclass — host, engine, credentials, capability flags
    ├── detectors/
    │   ├── jobs.py                 ← find_slow_jobs(), find_trending_jobs() — D1 & D3
    │   ├── blocking.py             ← detect_refresh_contention_pattern() — D2
    │   ├── deadlocks.py            ← detect_deadlock_pattern() — D4
    │   ├── resources.py            ← detect_memory/cpu_pressure_pattern() — D5 & D6
    │   ├── cdc.py                  ← detect_cdc_log_pressure_pattern() — D7
    │   ├── long_running.py         ← detect_long_running_execution_pattern(), _score_session() — D8
    │   ├── query_intelligence.py   ← D9 orchestrator: Signals A/B/C/D/E/F/G (missing idx, plan instability, high-read, index pressure, stale stats, implicit conversion, sampled stats quality)
    │   ├── index_pressure.py       ← D9 Signal D scoring engine — unused high-cost indexes on write-heavy tables
    │   ├── tempdb_pressure.py      ← get_tempdb_pressure_evidence(), detect_tempdb_pressure_pattern() — D10
    │   ├── io_saturation.py        ← get_io_saturation_evidence(), detect_io_saturation_pattern() — D11
    │   ├── hot_page_latch.py       ← get_hot_page_latch_evidence(), detect_hot_page_latch_pattern() — D14
    │   │                              PAGELATCH_EX/SH on user-database pages (not tempdb, not I/O latches)
    │   ├── worker_thread_starvation.py ← get_worker_thread_starvation_evidence(), detect/build — D16
    │   │                              THREADPOOL waiters + scheduler work_queue_count + sat_pct
    │   ├── pg_maintenance.py       ← D12/D13 (PostgreSQL only): table bloat + vacuum lag + XID wraparound
    │   └── pg_horizon_blocker.py   ← D15 (PostgreSQL only): visibility horizon blocker — stale replication
    │                                  slots (xmin/catalog_xmin pinning), forgotten prepared transactions,
    │                                  and MultiXact ID (MXID) exhaustion risk
    ├── ai/
    │   ├── client.py               ← Claude client (delegates to LLMClient)
    │   ├── llm_client.py           ← LLMClient — provider-agnostic (anthropic/openai)
    │   ├── prompts.py              ← build_ai_context() — 9-section prompt builder
    │   └── sanitization.py         ← PII sanitisation before every API call
    ├── knowledge_base/
    │   ├── embeddings.py           ← Lazy SentenceTransformer loader (all-MiniLM-L6-v2)
    │   ├── retrieval.py            ← retrieve_relevant_runbooks() — pgvector cosine search
    │   ├── correlation.py          ← correlate_issues_by_time(), find_historical_patterns() (4-query:
    │   │                              recurring/server-wide/time-of-day/co-occurrence pattern),
    │   │                              build_correlation_context(), get_blocking_for_window()
    │   └── incident_memory.py      ← fetch_recent_incidents_for_job(), summarize_job_memory(),
    │                                  summarize_this_run()  [Group B refactor]
    ├── persistence/
    │   └── storage.py              ← extract_json_object(), _validate_ai_response(),
    │                                  store_incident(), _record_alert_quality(),
    │                                  validate_schema()  [Group A refactor]
    ├── quality/                    ← Phase 1 & 2 — alert quality
    │   ├── suppression.py          ← should_suppress() — 4 rules, pure function
    │   ├── metrics.py              ← compute_quality_report(), print_quality_report()
    │   └── feedback.py             ← record_feedback() — operator labelling CLI
    └── utils/
        └── validation.py           ← querymetrics_has_jobname_column()
```

> **Architecture principle:** `detect_issues.py` is orchestration only — thin proxy wrappers that delegate to `AI_SQL_Analyzer/`. All logic, all testable code lives in the package. Modules inside `AI_SQL_Analyzer/` must never import `detect_issues.py` (prevents circular imports). Functions that need connection or config objects receive them as injected callables from the proxy layer — this is how `storage.py` and `incident_memory.py` access the database without creating a circular dependency.

---

## 3. Full Execution Flow

```
python detect_issues.py [--date YYYY-MM-DD] [--no-ai] [--demo] [--date-range START:END]
                        [--quality-report [--quality-days N]] [--skip-preflight]
```

```
STARTUP
  │
  ├─ Load .env (python-dotenv)
  ├─ _require_env(): validate DB_PASSWORD, PG_PASSWORD at startup
  │   └─ Exits immediately if missing — no silent failures
  │
  ├─ Parse CLI args (argparse)
  │   ├─ --date YYYY-MM-DD    → HISTORICAL_MODE=True, TARGET_DATE
  │   ├─ --date-range S:E     → calls _run_date_range(), exits
  │   ├─ --no-ai              → NO_AI_MODE=True (skips API calls)
  │   ├─ --demo               → calls _run_demo_mode(), exits (no DB required)
  │   ├─ --quality-report     → prints metrics from public.alert_quality (Neon PG), exits
  │   └─ --skip-preflight     → skips preflight (use in high-freq scheduled runs)
  │
  ├─ [if --demo]         → _run_demo_mode(): loads tests/fixtures/demo_incidents.py,
  │                         runs full AI pipeline, does NOT store results
  ├─ [if --date-range]   → _run_date_range(): repeats detection loop per date
  ├─ [if --quality-report] → print_quality_report(), exit 0
  │
  ├─ preflight_setup.py → validate environment, apply pending migrations
  ├─ is_sql_server() → confirm SQL Server engine (exits gracefully on other engines)
  ├─ validate_schema() → confirm public.incidents (Neon PG) has all required columns
  │
EVIDENCE COLLECTION (once, shared across all detectors)
  │
  ├─ blocking_snapshot = get_blocking_and_lock_evidence()
  │   ├─ Live:       sys.dm_exec_requests JOIN sys.dm_exec_sessions
  │   │              WHERE blocking_session_id <> 0 OR wait_type LIKE 'LCK_M_%'
  │   └─ Historical: SELECT FROM public.snapshot_blocking (Neon PG) WHERE snapshot_time = TARGET_DATE
  │
  └─ server_context = get_cross_database_pressure()
      ├─ Aggregated CPU/reads/waits/log-latency per database (no query text, no logins)
      ├─ Sanitized immediately via sanitize_server_context()
      └─ Returns empty DataFrame in historical mode (no snapshot table for this)

DETECTOR PHASE (13 detectors run sequentially)
  │
  ├─ DETECTOR 1 — find_slow_jobs()                      [detectors/jobs.py]
  │   ├─ SQL: compare last-24h AVG duration vs P50 median of days -30 to -7
  │   ├─ Requires ≥10 baseline runs for statistical stability
  │   ├─ Threshold: current > baseline × 2 (200% of baseline)
  │   ├─ Returns run_date (event_start) and run_end_date (event_end) per job
  │   │   └─ run_end_date uses PERSISTED computed column; falls back to DATEADD if absent
  │   ├─ get_query_context(job_name) — Query Store regressions if QueryMetrics populated
  │   ├─ get_blocking_for_window(event_start, event_end) — time-scoped blocking only
  │   │   └─ Blocking that started after the job finished is NOT sent to the AI
  │   └─ register_issue(issues, "job_slowdown", event_start, event_end)
  │
  ├─ DETECTOR 2 — detect_refresh_contention_pattern()   [detectors/blocking.py]
  │   ├─ True if any row has wait_type LIKE 'LCK_M_%' OR blocking_session_id > 0
  │   ├─ Intentionally broad — false positives preferred over missed contention at triage
  │   └─ register_issue(issues, "contention_lock_blocking")
  │
  ├─ DETECTOR 3 — find_trending_jobs()                  [detectors/jobs.py]
  │   ├─ Linear regression on last-14-days durations (pure T-SQL window functions)
  │   ├─ slope = (n×Σ(xy) − Σx×Σy) / (n×Σ(x²) − (Σx)²)
  │   │   x = ROW_NUMBER() by run_date, y = duration_seconds
  │   ├─ Fires: positive slope AND latest ≥ 1.3× period avg AND ≤ 2.0× (not yet D1)
  │   ├─ Uses LAST_VALUE() for latest run — not MAX() which returns historical worst
  │   ├─ Requires ≥5 runs for regression stability
  │   └─ register_issue(issues, "job_slowdown") — early warning, no double-alert with D1
  │
  ├─ DETECTOR 4 — get_deadlock_evidence()               [data_sources/sqlserver_live.py]
  │   ├─ Live: parses system_health ring_buffer XML for xml_deadlock_report (last 2h)
  │   │   └─ Ring buffer ~256 events max; resets on SQL Server restart
  │   │      Historical mode uses public.snapshot_deadlocks in Neon PG (durable, survives restarts)
  │   ├─ True if any deadlock rows returned
  │   ├─ event_start = timestamp of most recent deadlock event
  │   └─ register_issue(issues, "deadlock", resource_df=deadlock_df)
  │
  ├─ DETECTOR 5 — get_memory_pressure_evidence()        [data_sources/sqlserver_live.py]
  │   ├─ Two queries combined:
  │   │   ├─ sys.dm_exec_requests: sessions with RESOURCE_SEMAPHORE wait
  │   │   └─ sys.dm_os_ring_buffers RING_BUFFER_RESOURCE_MONITOR: last 10 RAM snapshots
  │   │       → attrs: server_memory_pct, available_physical_kb
  │   ├─ True if active RESOURCE_SEMAPHORE waiters OR server_memory_pct > 92%
  │   └─ register_issue(issues, "memory_pressure", resource_df=memory_df)
  │
  ├─ DETECTOR 6 — get_cpu_pressure_evidence()           [data_sources/sqlserver_live.py]
  │   ├─ Two queries combined:
  │   │   ├─ sys.dm_os_ring_buffers RING_BUFFER_SCHEDULER_MONITOR: last 30 CPU% samples
  │   │   │   → attrs: avg_sql_cpu_pct, max_sql_cpu_pct, cpu_samples
  │   │   └─ sys.dm_exec_requests: sessions with SOS_SCHEDULER_YIELD / high cpu_time
  │   ├─ True if avg_sql_cpu_pct > 80% OR max > 95% (requires ≥5 samples to avoid spikes)
  │   └─ register_issue(issues, "cpu_pressure", resource_df=cpu_df)
  │
  ├─ DETECTOR 7 — get_cdc_log_pressure_evidence()       [data_sources/sqlserver_live.py]
  │   ├─ Guard: is_sql_server_with_cdc_enabled() — completely silent on CDC-off instances
  │   ├─ Two queries combined:
  │   │   ├─ sys.dm_cdc_log_scan_sessions: scan state classification
  │   │   │   STUCK_ACTIVE    = open >5min, command_count=0 (holding log, doing nothing)
  │   │   │   STUCK_COMPLETED = closed but 0 commands processed (chronic)
  │   │   │   IDLE_HOLDING    = open >60s, tran_count=0
  │   │   └─ sys.dm_io_virtual_file_stats(NULL,NULL) JOIN sys.master_files WHERE type='LOG'
  │   │       → attrs: max_avg_write_ms, top_stall_db, top_stall_ms, log_io_detail
  │   │       Note: (NULL,NULL) queries ALL files — targeting file_id=2 misses log files
  │   ├─ True if any problematic scan status OR max_avg_write_ms > 5.0ms
  │   └─ register_issue(issues, "cdc_log_pressure", resource_df=cdc_df)
  │
  └─ DETECTOR 8 — get_long_running_execution_evidence() [data_sources/sqlserver_live.py]
      ├─ Live-only — historical mode returns empty DataFrame silently
      │   (session state is ephemeral; same pattern as get_cross_database_pressure())
      ├─ Eligibility (applied in SQL):
      │   ├─ session_id > 50          — exclude SQL Server internal threads
      │   ├─ is_user_process = 1      — only user sessions
      │   ├─ status IN ('running','suspended')
      │   └─ total_elapsed_time > 1,800,000ms (30 min = WARNING_THRESHOLD_MS)
      ├─ Severity scoring per session (_score_session() in detectors/long_running.py):
      │   +3  elapsed ≥ CRITICAL_THRESHOLD_MS (60 min)
      │   +1  elapsed ≥ WARNING_THRESHOLD_MS  (30 min, mutually exclusive with +3)
      │   +2  blocking_session_id > 0
      │   +2  is_blocking_others = 1  (sub-query, not Python join — point-in-time accurate)
      │   +2  open_transaction_count > 0
      │   +2  wait_type in CRITICAL_WAIT_TYPES (LCK_M_X, RESOURCE_SEMAPHORE, WRITELOG…)
      │   +1  wait_type in ELEVATED_WAIT_TYPES (PAGEIOLATCH_*, CXPACKET, THREADPOOL…)
      │   +1  logical_reads > 10,000,000
      │   +1  cpu_time > 300,000ms (5 min)
      │   +1  writes > 100,000
      │   −2  maintenance command penalty (BACKUP, DBCC, ALTER INDEX, UPDATE STATISTICS…)
      │   ASYNC_NETWORK_IO → BENIGN_WAIT_TYPES → zero score (client-side issue)
      ├─ WARNING: score 3–4 | CRITICAL: score 5+
      ├─ Only WARNING/CRITICAL rows passed to AI (IGNORE rows filtered before register_issue)
      └─ register_issue(issues, "long_running_execution", resource_df=alertable_df)
  │
  └─ DETECTOR 9 — get_query_intelligence_evidence()    [detectors/query_intelligence.py]
      ├─ Live AND historical mode (plan cache + missing index DMVs accumulate since restart;
      │   Query Store history is fully durable)
      ├─ Signal A — Missing indexes:
      │   sys.dm_db_missing_index_details + _group_stats + _groups + sys.partitions (row count)
      │   + sys.stats + sys.dm_db_stats_properties (cardinality: avg_rows_per_step)
      │   Impact score = seeks × avg_cost × avg_improvement / 100
      │   Threshold: impact_score ≥ 100,000 AND table_row_count ≥ 1,000
      │   cardinality_warning fired when avg_rows_per_step > 10 (low selectivity)
      │   Returns: table, equality/inequality/include columns, impact score,
      │            table_row_count, avg_rows_per_step, cardinality_warning
      ├─ Signal B — Plan instability (requires Query Store):
      │   sys.query_store_query + _plan + _runtime_stats (last 7 days)
      │   Threshold: ≥3 distinct plans AND worst/best avg_duration ratio ≥ 10×
      │   AND ≥5 executions (avoids unreliable single-run stats)
      │   Returns: query hash, plan count, best/worst avg ms, variance ratio, query sample
      │   Graceful: if Query Store not enabled → empty DataFrame, prints info message
      ├─ Signal C — Top resource consumers:
      │   sys.dm_exec_query_stats + sys.dm_exec_sql_text (last 24h, ≥5 executions)
      │   Returns: top 10 by total_logical_reads — avg reads/cpu/elapsed per execution
      │   Excludes sys.* queries, cursor fetch overhead, system database queries
      ├─ Signal D — Unused high-cost indexes (index_pressure.py scoring engine):
      │   sys.dm_db_index_usage_stats + sys.dm_db_index_physical_stats + sys.indexes
      │   Threshold: table ≥ 100k rows, index ≥ 100MB, writes ≥ 50k, zero reads,
      │   confidence score ≥ 60/100 (additive scoring model)
      ├─ Signal E — Stale statistics:
      │   sys.stats CROSS APPLY sys.dm_db_stats_properties
      │   Threshold: modification_counter ≥ 10% of rows AND hours_since_update > 24h
      │   AND table ≥ 10,000 rows
      │   Permission note: requires SELECT on statistics columns or db_owner/db_ddladmin
      ├─ Signal F — Implicit type conversion warnings:
      │   sys.query_store_plan XML — TRY_CAST to XML, .exist() guard, .value() extract
      │   Fires when PlanAffectingConvert present AND executions ≥ 10 (last 7 days)
      │   Graceful: if Query Store not enabled → empty DataFrame, prints info message
      ├─ Signal G — Sampled statistics quality (low-sample histogram anomaly):
      │   sys.stats CROSS APPLY sys.dm_db_stats_properties
      │   CROSS APPLY sys.dm_db_stats_histogram (requires SQL Server 2016 SP1 CU2+, KB3204804)
      │   Fires when: sample_pct < 5% AND MAX(avg_range_rows) > MAX(equal_rows) × 2.0
      │   AND table ≥ 100,000 rows AND step_count ≥ 5
      │   Detects a DIFFERENT failure mode from Signal E: statistics may be recently updated
      │   (modification_counter near zero) but structurally misleading because the sample
      │   rate was too low to accurately represent the distinct value distribution.
      │   Root cause: SQL Server scales EQ_ROWS by rows/rows_sampled but does NOT scale
      │   DISTINCT_RANGE_ROWS — AVG_RANGE_ROWS inflates as tables grow organically.
      │   Fix: UPDATE STATISTICS WITH FULLSCAN or PERSIST_SAMPLE_PERCENT. Auto-update
      │   alone will NOT resolve this — it rebuilds at the same low sample rate.
      │   EXISTS(dm_db_partition_stats) guard prevents assertion error on SQL Server 2016
      │   SP1 CU2 with rowversion/string statistics (community-documented edge case).
      │   Graceful: silently skipped on pre-2016 SP1 CU2 builds (Invalid object caught)
      ├─ True if ANY signal has rows
      └─ register_issue(issues, "query_intelligence", resource_df=qi_combined)
          qi_combined.attrs carries missing_index_count, plan_instability_count,
          top_resource_count, index_pressure_count, stale_stats_count,
          implicit_convert_count, sampled_stats_count so the AI prompt renders
          each signal section separately
  │
  ├─ DETECTOR 10 — get_tempdb_pressure_evidence()        [detectors/tempdb_pressure.py]
  │   ├─ Live-only — tempdb state is ephemeral (same pattern as D8)
  │   ├─ Signal A: sys.dm_db_session_space_usage — sessions >= 500MB in tempdb
  │   │   + sys.dm_tran_version_store_space_usage — version store >= 10GB
  │   ├─ Signal B: sys.dm_exec_requests WHERE wait_type IN ('PAGELATCH_EX','PAGELATCH_UP')
  │   │            AND wait_resource LIKE '2:%' (tempdb allocation pages)
  │   │            >= PAGELATCH_WAITER_THRESHOLD (3) concurrent waiters
  │   ├─ Signal C: sys.dm_db_file_space_usage JOIN tempdb.sys.database_files
  │   │            any data file >= TEMPDB_FILE_PCT_CRITICAL (85%) used
  │   │            (error 1101/1105 risk if autogrowth disabled or disk full)
  │   ├─ Signal D: sys.dm_db_session_space_usage NET (alloc − dealloc) >= 100MB
  │   │            session accumulating space — open cursor / undropped temp table
  │   └─ register_issue(issues, "tempdb_pressure", resource_df=td_combined)
  │
  └─ DETECTOR 11 — get_io_saturation_evidence()          [detectors/io_saturation.py]
      ├─ Live-only — sys.dm_io_virtual_file_stats accumulates since last restart
      ├─ Signal A: data files (type=0, db_id > 4) with avg_read_stall_ms > 20
      │            or avg_write_stall_ms > 20 and num_of_ios >= MIN_IO_COUNT (100)
      ├─ Signal B: sys.dm_exec_requests WHERE wait_type IN ('PAGEIOLATCH_EX','PAGEIOLATCH_SH')
      │            AND database_id > 4 — >= 5 concurrent waiters
      └─ register_issue(issues, "io_saturation", resource_df=io_combined)
  │
  └─ DETECTOR 14 — get_hot_page_latch_evidence()         [detectors/hot_page_latch.py]
      ├─ Live-only — sys.dm_os_waiting_tasks reflects current instant only
      ├─ NOT D10 (tempdb PAGELATCH on '2:*'), NOT D11 (PAGEIOLATCH storage I/O):
      │   this is PAGELATCH_EX/SH on user-database B-tree pages already in buffer pool
      ├─ Two-step evidence collection:
      │   Step 1: sys.dm_os_waiting_tasks JOIN sys.dm_exec_requests JOIN sys.dm_exec_sessions
      │           WHERE wait_type IN ('PAGELATCH_EX','PAGELATCH_SH','PAGELATCH_UP')
      │             AND wait_resource NOT LIKE '2:%'    -- excludes tempdb (D10)
      │             AND database_id > 4                 -- excludes system databases
      │             AND session_id > 50                 -- excludes system sessions
      │             AND wait_duration_ms >= 100         -- HOT_PAGE_WAIT_MS_MIN
      │   Step 2 (only when Step 1 has rows): aggregate by wait_resource, resolve to
      │           object/index name via sys.dm_os_buffer_descriptors + sys.indexes
      │           PARSENAME(REPLACE(wait_resource, ':', '.'), N) parses dbid:fileid:pageid
      │           OBJECT_NAME(object_id, database_id) resolves cross-database
      │           sys.indexes is current-DB scoped — index_name NULL for other-DB pages
      ├─ Fires: any page with waiter_count >= HOT_PAGE_WAITER_THRESHOLD (3)
      ├─ Evidence includes: wait_resource, database_name, object_name, index_name,
      │   index_type_desc, page_type, waiter_count, max_wait_ms
      └─ register_issue(issues, "hot_page_latch_contention", resource_df=hpl_combined)
  │
  └─ DETECTOR 16 — get_worker_thread_starvation_evidence()  [detectors/worker_thread_starvation.py]
      ├─ Live-only — sys.dm_os_waiting_tasks + sys.dm_os_schedulers reflect current instant
      ├─ Fires only when BOTH signals present simultaneously (prevents transient ramp-up false positives):
      │   Signal A: sys.dm_os_waiting_tasks WHERE wait_type = 'THREADPOOL'
      │             AND session_id IS NOT NULL AND session_id > 50
      │   Signal B: sys.dm_os_schedulers WHERE status = 'VISIBLE ONLINE' AND scheduler_id < 255
      │             WITH work_queue_count > 0 on at least one scheduler
      ├─ Severity escalation: sat_pct (active_workers / current_workers) >= 0.85 on >= 25% of schedulers
      ├─ Evidence includes: waiter count, max_wait_ms, total work_queue depth,
      │   parallel_worker_count (parallel fan-out indicator), blocking_session_id (blocking chain),
      │   max_workers_count from sys.dm_os_sys_info (instance ceiling context)
      └─ register_issue(issues, "worker_thread_starvation", resource_df=wts_combined)

SUPPRESSION PHASE (Phase 1 — per issue, before any AI call)
  │
  └─ should_suppress(issue, recent_incidents) → (bool, reason_str)
      ├─ Rule 1: MAINTENANCE_WINDOW — suppresses non-critical alerts during configured hours
      │   .env: MAINTENANCE_WINDOW_START=02:00, MAINTENANCE_WINDOW_END=04:00
      │   Supports midnight-crossing windows (e.g. 22:00–02:00)
      │   Exempt (always fire): deadlock, memory_pressure, cpu_pressure,
      │   tempdb_pressure, io_saturation, hot_page_latch_contention,
      │   worker_thread_starvation
      ├─ Rule 2: KNOWN_SLOW_JOBS — permanent suppression for listed job names
      │   .env: SUPPRESS_JOB_NAMES=MonthEnd_Recon,Annual_Archival (case-insensitive)
      │   Applied only to job_slowdown and contention_lock_blocking (not server-wide)
      ├─ Rule 3: COOLDOWN — per job+type deduplication window
      │   .env: SUPPRESS_COOLDOWN_MINUTES=120 (default, set 0 to disable)
      │   Same job+type fired 60 min ago with 120-min cooldown → suppressed
      ├─ Rule 4: MINIMUM_THRESHOLD — per-detector floor above built-in minimum
      │   .env: D1_MIN_PCT_SLOWER=0 (default), D8_MIN_SCORE=3 (default)
      └─ Every suppression logged to ops_audit.log + INSERT into public.alert_quality (Neon PG)

ANALYSIS PHASE (per unsuppressed issue)
  │
  ├─ correlate_issues_by_time(issues) — union-find: groups issues whose time
  │   windows overlap within TEMPORAL_CORRELATION_MINUTES tolerance
  │
  └─ For each issue:
      ├─ find_historical_patterns(issue_type, job_name, event_start)
      │   ├─ Query 1: same job + same issue type in last 30 days → recurring flag
      │   ├─ Query 2: same issue type, all jobs in last 30 days → server-wide flag
      │   ├─ Query 3: same job at same hour-of-day → scheduled conflict flag
      │   └─ Query 4: unnest concurrent_issues JSONB from past incidents → co-occurrence
      │               frequencies (e.g. "blocking appeared 3/4 times alongside deadlock")
      │               Requires migration 005_concurrent_issues.sql. Degrades gracefully
      │               (empty result) if column does not exist yet.
      │
      ├─ build_correlation_context() — lists concurrent issues in same time group
      │
      ├─ concurrent_issues_payload — built from correlation group (my_group):
      │   [{issue_type, job_name}, ...] for all co-firing issues except self.
      │   Passed to store_incident() so future Query 4 runs have data to analyse.
      │
      └─ analyze_with_ai() [or --no-ai placeholder]
          ├─ Sanitize: hash logins/hosts, truncate SQL text, strip server identifiers
          ├─ Build issue_description (resource issues lead with signal, not "0% slower")
          ├─ retrieve_relevant_runbooks() — pgvector cosine (min_similarity=0.40, top_k=3)
          │   Pre-filtered by ISSUE_TYPE_TO_RUNBOOK_TYPE mapping
          ├─ build_ai_context() — 9-section structured prompt
          ├─ LLMClient.complete() — provider-agnostic, 3 retries with exponential backoff
          ├─ extract_json_object() — handles clean/fenced/prose-prefixed JSON responses
          └─ _validate_ai_response() — schema enforcement, confidence normalisation (87→0.87)

STORAGE PHASE
  ├─ store_incident() → INSERT INTO public.incidents (Neon PostgreSQL)
  │   concurrent_issues JSONB column written with co-firing issue types from
  │   this run's correlation group — feeds Query 4 on future occurrences
  │   ai_analysis_raw TEXT column written with complete model response text —
  │   preserved verbatim for DBA review and future runbook improvement
  └─ _record_alert_quality() → INSERT INTO public.alert_quality (Neon PostgreSQL)
```

---

## 4. The 16 Detectors

| # | Name | Trigger | Evidence Source | Synthetic Job Name |
|---|---|---|---|---|
| 1 | Job Slowdown | Current avg > 2× P50 baseline (≥10 runs) | `public.job_history` (Neon PG) | Actual job name |
| 2 | Lock Contention | Active `LCK_M_*` or `blocking_session_id > 0` | `sys.dm_exec_requests` | `REALTIME_CONTENTION` |
| 3 | Trending Jobs | Positive slope + ≥1.3× period avg, ≤2.0× | `public.job_history` (Neon PG) | Actual job name |
| 4 | Deadlocks | Any deadlock event in last 2 hours | `system_health` ring buffer | `DEADLOCK_EVENT` |
| 5 | Memory Pressure | `RESOURCE_SEMAPHORE` waiters or RAM > 92% | `sys.dm_exec_requests` + OS ring buffer | `MEMORY_PRESSURE` |
| 6 | CPU Saturation | Avg SQL CPU > 80% or max > 95% (≥5 samples) | `RING_BUFFER_SCHEDULER_MONITOR` | `CPU_PRESSURE` |
| 7 | CDC Log Pressure | Stuck CDC scan or log write latency > 5ms | `sys.dm_cdc_log_scan_sessions` + `sys.dm_io_virtual_file_stats` | `CDC_LOG_SCAN` |
| 8 | Long-Running Execution | Active session ≥ 30 min with severity score ≥ 3 | `sys.dm_exec_requests` + `sys.dm_exec_sessions` | `LONG_RUNNING_EXECUTION` |
| 9 | Query Intelligence | Signal A: missing index (impact ≥ 100k, row count ≥ 1k, cardinality check via avg_rows_per_step), OR Signal B: plan instability (≥3 plans, ≥10× variance), OR Signal C: high-read queries (>50k avg reads/exec), OR Signal D: unused high-cost indexes on write-heavy tables, OR Signal E: stale statistics (mod_pct ≥ 10% AND >24h), OR Signal F: implicit type conversion in Query Store plan XML, OR Signal G: low-sample histogram anomaly (sample_pct < 5% AND avg_range_to_eq_ratio > 2.0x — statistics recently updated but structurally misleading; requires SQL Server 2016 SP1 CU2+) | `sys.dm_db_missing_index_*` + `sys.partitions` + `sys.stats` + `sys.dm_db_stats_properties` + `sys.dm_db_stats_histogram` + `sys.dm_exec_query_stats` + `sys.query_store_*` (plan XML for Signal F) | `QUERY_INTELLIGENCE` |
| 10 | tempdb Pressure | Session ≥ 500MB spill (Signal A), OR version store ≥ 10GB (Signal A), OR ≥ 3 PAGELATCH waiters on alloc pages (Signal B), OR any data file ≥ 85% used (Signal C), OR session holding ≥ 100MB net (Signal D) | `sys.dm_db_session_space_usage` + `sys.dm_tran_version_store_space_usage` + `sys.dm_exec_requests` + `sys.dm_db_file_space_usage` + `tempdb.sys.database_files` | `TEMPDB_PRESSURE` |
| 11 | Storage I/O Saturation | Data file read or write stall > 20ms avg per IO, OR ≥ 5 PAGEIOLATCH_EX/SH waiters on user database data pages | `sys.dm_io_virtual_file_stats` + `sys.dm_exec_requests` | `IO_SATURATION` |
| D14 | Hot Page Latch Contention (SQL Server) | ≥ 3 concurrent `PAGELATCH_EX`/`PAGELATCH_SH` waiters on the **same** user-database page (`wait_resource NOT LIKE '2:%'`, `database_id > 4`, `wait_duration_ms ≥ 100`). Resolves page to object/index name via `sys.dm_os_buffer_descriptors`. | `sys.dm_os_waiting_tasks` + `sys.dm_exec_requests` + `sys.dm_os_buffer_descriptors` + `sys.indexes` | `HOT_PAGE_LATCH` |
| D16 | Worker Thread Starvation **(SQL Server)** | Live `THREADPOOL` waiters (`session_id > 50`, `IS NOT NULL`) **AND** `work_queue_count > 0` on any `VISIBLE ONLINE` scheduler (`scheduler_id < 255`) — both required. Severity escalation: `sat_pct ≥ 0.85` on ≥ 25% of online schedulers. Evidence includes parallel fan-out (`parallel_worker_count`) and blocking chain indicators. | `sys.dm_os_waiting_tasks` + `sys.dm_os_schedulers` + `sys.dm_exec_requests` + `sys.dm_os_sys_info` | `WORKER_THREAD_STARVATION` |
| D12 | Table Bloat **(PostgreSQL only)** | dead_pct ≥ 20% AND table ≥ 50k rows AND ≥ 50MB AND ≥ 10k writes — MVCC dead tuple accumulation | `pg_stat_user_tables.n_dead_tup` | `TABLE_BLOAT` |
| D13 | Vacuum Lag + XID Wraparound **(PostgreSQL only)** | Sub-A: n_mod_since_analyze > 10% AND hours_since_analyze > 48h. Sub-B: age(relfrozenxid) > 500M XIDs (CRITICAL: > 1.5B) | `pg_stat_user_tables` + `pg_class.relfrozenxid` | `VACUUM_LAG` |
| D15 | Visibility Horizon Blocker **(PostgreSQL only)** | Signal A: replication slot `age(xmin)` or `age(catalog_xmin)` above adaptive threshold (50%/25% of `autovacuum_freeze_max_age`). Signal B: `pg_prepared_xacts` xid_age > 25% of freeze age OR waiting > 1h. Signal C: `mxid_age(relminmxid)` > 50% of `autovacuum_multixact_freeze_max_age`. Adaptive: thresholds computed from `pg_settings`. | `pg_replication_slots` + `pg_prepared_xacts` + `pg_class.relminmxid` + `pg_settings` | `HORIZON_BLOCKER` |

### Detector 3 — Trending Jobs: the slope calculation

```
slope = (n × Σ(xy) − Σx × Σy) / (n × Σ(x²) − (Σx)²)
```

`x` = run number (ROW_NUMBER by run_date), `y` = duration_seconds. Implemented entirely in T-SQL window functions — no Python-side aggregation. Fires when slope > 0 AND latest run ≥ 1.3× period average AND ≤ 2.0×. Uses `LAST_VALUE()` for the latest run — not `MAX()`, which would return the historical worst rather than the most recent. Surfaces slow-burn degradation 2–5 days before it becomes an incident.

### Detector 8 — Severity scoring: why multiple signals are required

A session running for 90 minutes alone scores 3 (WARNING). A backup running for 3 hours scores 1 (IGNORE — maintenance penalty applied). A session running 87 minutes while blocking three others and holding an open transaction scores 9 (CRITICAL). The design requires *concurrent* risk signals before a high-severity alert fires — preventing routine maintenance from generating noise while still surfacing genuinely dangerous sessions.

### Wait type diagnostic guide

| Wait Type | Meaning | Relevant Detector |
|---|---|---|
| `LCK_M_*` | Session waiting for a lock held by another session | D2 (contention) + D8 (long-running) |
| `RESOURCE_SEMAPHORE` | Session waiting for memory grant before executing | D5 (memory) + D8 |
| `SOS_SCHEDULER_YIELD` | Thread gave up CPU quantum — scheduler overloaded | D6 (CPU) |
| `WRITELOG` | Session waiting for log write to complete | D7 (CDC) or heavy DML |
| `CXCONSUMER` | Parallel query thread waiting — often downstream of CDC stall | D7 (cascade) |
| `PAGELATCH_EX/SH` | Exclusive/shared latch on an in-memory page — multiple threads competing for same B-tree page | D10 Signal B (tempdb `2:*` pages) · D14 (user-database pages) |
| `PAGEIOLATCH_EX/SH` | Waiting for a page to load from disk into buffer pool | D11 Signal B (user database data pages) |
| `THREADPOOL` | Task queued — no worker thread available in the instance pool | D16 (worker thread starvation). Also appears in D8 elevated-wait scoring, but D8 requires 30 min elapsed; D16 detects the server-wide failure in seconds |
| `ASYNC_NETWORK_IO` | Client not consuming results fast enough — server not at fault | D8: BENIGN (zero score) |

**Key diagnostic rule:** `cpu_time << elapsed_time` with no blocking = memory starvation (D5). `cpu_time ≈ elapsed_time` = genuinely doing work (D6 or query tuning). This distinction is baked into the AI prompt's diagnostic rules.

### Detector 9 — Query Intelligence: seven signals (v3.9.0 + Signal G)

Detector 9 answers a different question from the other detectors: not "what is failing right now" but "what structural problems are causing these failures to recur."

**Bugs fixed in v3.3.1:**
- Signal A: removed erroneous LEFT JOIN to `sys.dm_exec_cached_plans` (no link predicate — near-Cartesian product on busy servers)
- Signal A: corrected impact formula to `avg_total_user_cost × avg_user_impact × (seeks + scans) / 100` (previous version omitted `avg_total_user_cost`, understating scores 10–10,000×). Threshold recalibrated from 1,000,000 → 100,000 for the correct formula.
- Signal B: inner subquery now aggregates `query_store_runtime_stats` per `plan_id` for the 7-day window before computing cross-plan variance, preventing stale intervals from inflating the ratio.
- Signal C: replaced `SELECT TOP (?)` (invalid T-SQL) with `SELECT TOP 10` (literal). Added `WHERE avg_logical_reads > HIGH_AVG_READS` so Signal C only fires on genuinely expensive queries, not on every healthy server with any plan cache entries.

**Added in v3.9.0:**
- Signal A: `sys.partitions` join suppresses tables < 1,000 rows. `sys.dm_db_stats_properties` adds `avg_rows_per_step` cardinality proxy — when > 10, column has low selectivity and `cardinality_warning` fires to prevent useless index recommendations.
- Signal D: index pressure — unused high-cost indexes on write-heavy tables (delegated to `index_pressure.py` scoring engine with additive confidence model)
- Signal E: stale statistics — `modification_counter ≥ 10%` of rows AND not updated in 24h AND table ≥ 10,000 rows. Stale stats cause wrong cardinality → wrong join order → wrong memory grants.
- Signal F: implicit type conversion — `sys.query_store_plan` XML parsed for `PlanAffectingConvert` warnings using TRY_CAST + .exist() guard + .value() extract. These force full table scans and cannot be fixed by adding an index.

**Signal G — Sampled statistics quality (low-sample histogram anomaly):**
- Detects statistics that are **recently updated but structurally misleading** — a distinct failure mode from Signal E (stale statistics). Signal E fires when data changed and statistics were not updated (`modification_counter` high). Signal G fires when statistics were updated recently but the **sample rate was too low** to accurately represent the distinct value distribution — `modification_counter` may be zero and Signal G still fires.
- Root cause: SQL Server scales `EQ_ROWS` (point estimate frequency) by `rows/rows_sampled` during sampled statistics generation, but does **not** scale `DISTINCT_RANGE_ROWS`. Since `AVG_RANGE_ROWS = RANGE_ROWS / DISTINCT_RANGE_ROWS`, the numerator is scaled but the denominator is not — `AVG_RANGE_ROWS` inflates progressively as tables grow organically and effective sampling rates fall.
- Detection query: `sys.stats` CROSS APPLY `sys.dm_db_stats_properties` CROSS APPLY `sys.dm_db_stats_histogram`, aggregating `MAX(average_range_rows)` and `MAX(equal_rows)` per statistics object. Fires when `sample_pct < 5%` AND `max_avg_range_rows > max_equal_rows × 2.0` AND `table ≥ 100,000 rows` AND `step_count ≥ 5`.
- The ratio threshold of 2.0 was validated: this is a high-risk anomaly, not a mathematically impossible event. Some legitimate distributions can produce ratios > 2×; FULLSCAN and re-evaluation is the correct next step, not an automatic alarm. Ratio interpretation: 2–5× elevated risk; 5–10× high risk; >10× very high risk — plans almost certainly degraded.
- Fix path: `UPDATE STATISTICS <table> <stats_name> WITH FULLSCAN` — or `WITH SAMPLE 20 PERCENT, PERSIST_SAMPLE_PERCENT = ON` when FULLSCAN is not operationally feasible. **Auto-update alone will NOT fix Signal G** — it rebuilds at the same low sample rate.
- `EXISTS(sys.dm_db_partition_stats WHERE row_count > 0)` guard is required to prevent an assertion error documented in community reports on SQL Server 2016 SP1 CU2 and SQL Server 2017 early builds when `sys.dm_db_stats_histogram` is queried on statistics with `rowversion` or certain string types.
- Availability: `sys.dm_db_stats_histogram` requires **SQL Server 2016 SP1 CU2+** (KB3204804). Silently skipped on earlier builds (Invalid object name caught). Same permissions as Signal E: `SELECT` on statistics columns, or `db_owner`/`db_ddladmin`/`sysadmin`.
- New runbook added to knowledge base: `Query Intelligence — Signal G: Low-Sample Histogram Anomaly (Structurally Misleading Statistics)` — includes ratio interpretation table, the explicit Signal E vs Signal G distinction, and the `PERSIST_SAMPLE_PERCENT` option.

Thresholds for Signal G: `SAMPLED_STATS_MIN_ROWS = 100,000` · `SAMPLED_STATS_MAX_SAMPLE_PCT = 5.0%` · `SAMPLED_STATS_AVG_RANGE_RATIO = 2.0` · `SAMPLED_STATS_MIN_STEPS = 5`

If Query Store is not enabled, Signals B and F return empty — D9 still fires on Signals A, C, D, E, or G alone.

### Detector 10 — tempdb Pressure: four signals

Detector 10 fires when tempdb is under pressure — a server-wide stall where every query slows simultaneously, CPU is moderate, and no blocking exists. None of D1–D9 catches this.

**Signal A** — session/task space usage and version store:
- Any session allocating ≥ 500MB to tempdb (sort/hash spill from wrong cardinality estimate)
- Version store ≥ 10GB (long-running snapshot transaction blocking cleanup — queries traverse long version chains)

**Signal B** — PAGELATCH contention on tempdb allocation pages:
- ≥ 3 sessions simultaneously waiting on PAGELATCH_EX/UP with `wait_resource LIKE '2:%'`
- Structural configuration problem: too few tempdb files for the CPU core count. Fix: add tempdb data files (one per core, up to 8).

**Signal C** — tempdb file capacity approaching maximum:
- Any tempdb data file ≥ 85% of its configured maximum size (`sys.dm_db_file_space_usage`)
- If autogrowth is disabled or the disk is full, the next allocation fails with error 1101/1105 — stopping ALL writes to tempdb. Fires before the critical event to allow time to act.

**Signal D** — session net accumulation (unexplained growth):
- Any session holding ≥ 100MB net tempdb space (alloc − dealloc) without an active spill
- Common causes: open cursor never closed, global temp table (`##name`) not dropped, ETL process creating staging tables mid-process and stalling. Lower threshold (100MB) than Signal A (500MB) to catch gradual accumulation.

**What it does not duplicate:** D5 (RESOURCE_SEMAPHORE — waiting to start) vs D10 (spill during execution). D10 is live-only — tempdb state is ephemeral.

### Detector 11 — Storage I/O Saturation: two signals

Detector 11 fires when the underlying storage for SQL Server data files is saturated — failing disk, overloaded SAN, undersized storage tier. ALL queries slow simultaneously. None of D1–D10 catches data file I/O saturation.

**Signal A** — data file stall times:
- Any user database data file with avg read or write stall > 20ms per IO (the established SQL Server I/O health boundary: < 5ms healthy, 5–20ms degraded, > 20ms saturated)
- Only data files (type = 0); excludes log files (D7's domain) and tempdb (D10's domain)

**Signal B** — active PAGEIOLATCH waiters:
- ≥ 5 sessions simultaneously waiting on PAGEIOLATCH_EX or PAGEIOLATCH_SH on user database data pages
- Live confirmation that storage pressure is active right now, not just historically

**What it does not duplicate:** D7 (log files under CDC pressure) vs D11 (data files, all databases). D10 (PAGELATCH on tempdb alloc pages `2:*`) vs D11 (PAGEIOLATCH on user data pages, `database_id > 4`). D14 (PAGELATCH on user-database B-tree pages already in buffer pool) vs D11 (PAGEIOLATCH — pages being loaded from disk). D11 is live-only.

### Detector 14 — Hot Page / Last-Page Insert Latch Contention (SQL Server only)

Detector 14 fires when multiple threads compete for an exclusive in-memory page latch (`PAGELATCH_EX`) on the same user-database B-tree page — the classic "last-page insert" pattern on clustered indexes with a sequentially increasing key (IDENTITY, datetime, sequential GUID). On systems with 16+ CPU cores, throughput plateaus or drops as concurrency increases rather than scaling.

**Critical three-way distinction — PAGELATCH vs PAGEIOLATCH:**

| Wait prefix | What it means | Root cause | Fix | Detector |
|---|---|---|---|---|
| `PAGELATCH_*` on `'2:*'` | In-memory tempdb allocation page contention | Too few tempdb files | Add tempdb data files (1 per CPU core, up to 8) | D10 Signal B |
| `PAGELATCH_*` on user DB pages | In-memory B-tree page contention (hot page) | Sequential key clustered index | Schema redesign: hash partitioning, non-sequential keys | **D14** |
| `PAGEIOLATCH_*` | Pages being loaded from disk | Storage I/O saturation | Faster disk, SAN tuning | D11 Signal B |

**Signal A — concurrent PAGELATCH waiters on same user-database page:**
- Source: `sys.dm_os_waiting_tasks` (task-level, more accurate than `sys.dm_exec_requests` for waiter counts on a single page — captures individual parallel thread waiters)
- Fires: ≥ `HOT_PAGE_WAITER_THRESHOLD` (3) sessions on the same `wait_resource` page
- `wait_resource NOT LIKE '2:%'` — excludes tempdb. `database_id > 4` — excludes system databases. `wait_duration_ms ≥ 100` — excludes transient latches.
- Page resolved to object and index name via `sys.dm_os_buffer_descriptors` + `OBJECT_NAME(object_id, database_id)` (two-argument form resolves cross-database). `sys.indexes` is current-DB scoped — `index_name` may be NULL for pages in other databases; `object_name` still resolves correctly.

**Fix paths (in order of effectiveness):**
1. Hash partitioning with computed column (`ABS(id % N) PERSISTED`) — distributes inserts across N hot pages; 300% throughput improvement documented by Microsoft
2. `NEWSEQUENTIALID()` for UUID keys — inserts distribute across B-tree (**not** `NEWID()` — random GUIDs cause fragmentation and are worse)
3. Table partitioning by date/range — each partition has its own rightmost page
4. Fill factor reduction (70–80%) — partial relief only; does not eliminate the bottleneck

**What it does not duplicate:** D2 (`LCK_M_*` logical transaction locks — different wait type, different cause, different fix). D10 (PAGELATCH on tempdb `2:*` pages). D11 (PAGEIOLATCH — pages loading from disk). D14 is live-only.

### Detector 16 — Worker Thread Starvation (SQL Server only)

Detector 16 fires when SQL Server's worker thread pool is exhausted — new requests queue for a worker and cannot execute. The server appears "frozen": CPU is moderate, no blocking chain is visible, but queries never start, SQL Agent jobs fail at the starting stage, and logins may time out. This is reported as `THREADPOOL` in wait-type DMVs and associated with errors 17884 ("new queries not picked up by a worker thread") and 8642 ("insufficient thread resources for parallel query").

**Why D16 is separate from D8 (long-running) and D2 (blocking):**

- D8 detects sessions already executing for 30+ minutes. Worker starvation can develop and cause an outage in 60–90 seconds — tasks waiting for a worker never appear in `sys.dm_exec_requests` at all because they have not been assigned a worker yet.
- D2 detects `LCK_M_*` lock waits. Blocking can be the *cause* of starvation (workers tied up in blocked sessions), but D2 alone does not confirm the worker pool is exhausted. D16 identifies the outage state; D2 identifies the cause.

**Firing requirement — both signals required simultaneously:**

- **Signal A:** `sys.dm_os_waiting_tasks WHERE wait_type = 'THREADPOOL' AND session_id IS NOT NULL AND session_id > 50` — live user tasks queued with no worker assigned
- **Signal B:** `sys.dm_os_schedulers WHERE status = 'VISIBLE ONLINE' AND scheduler_id < 255` with `work_queue_count > 0` on at least one scheduler

Requiring both prevents false positives from transient worker ramp-up blips (millisecond THREADPOOL spikes after idle periods with no queue pressure) while still catching real starvation in seconds.

**Probable root causes surfaced in evidence:**
- `parallel_worker_count > 1` on waiting sessions → parallel query fan-out consuming the pool
- `blocking_session_id > 0` on waiting sessions → blocking chain holding workers
- High session concentration from one `program_name` → connection storm or leaked connections
- Large AG database count (`sys.availability_databases_cluster`) → AG redo thread consumption

**Fix paths (in order — do not raise `max worker threads` first):**
1. If blocking is dominant: identify and terminate the head blocker (evaluate rollback risk first)
2. If parallelism is dominant: `ALTER DATABASE SCOPED CONFIGURATION SET MAXDOP = N` (immediate, no restart). Review `Cost Threshold for Parallelism` — default of 5 is too low for most modern workloads
3. If connection storm: throttle the app tier; fix connection close/dispose hygiene
4. If AG-heavy estate: right-size the instance for AG database count and redo workload; SQL Server 2022 improves parallel redo thread pooling
5. DAC (`sqlcmd -S server -A`) is the only safe path to the server if normal connections fail — scheduler 255 is reserved for DAC and excluded from the worker pool check

**What it does not duplicate:** D6 (CPU saturation via ring buffer — historical CPU averages, not live scheduler queue state). D14 (PAGELATCH on B-tree pages — different wait type, in-buffer contention not thread exhaustion). D8 (session-centric 30-minute gate — session must already be running; D16 catches the state where no new session can run at all).

### Time-bounded blocking: why it matters

Detector 1 uses `get_blocking_for_window()` to scope blocking evidence to the job's exact execution window. A blocking chain that started *after* the job finished cannot be causal, but a naive DMV query includes it anyway. The timing verdict is injected into the AI prompt as `blocking_timing_note`:

- `"Concurrent: blocking active during job window"` → AI treats blocking as primary hypothesis
- `"Post-event: blocking N min after job completed (unrelated)"` → AI deprioritises blocking

---

## 5. Alert Quality — Phase 1 & 2

Phase 1 added suppression rules. Phase 2 added measurement. Together they answer: *are these alerts worth acting on?*

### Suppression rules (`AI_SQL_Analyzer/quality/suppression.py`)

`should_suppress(issue, recent_incidents)` is a pure function — no database calls, fully testable. Four rules evaluated in priority order:

| Rule | `.env` setting | Behaviour |
|---|---|---|
| Maintenance window | `MAINTENANCE_WINDOW_START=02:00`, `MAINTENANCE_WINDOW_END=04:00` | Suppresses non-critical alerts; supports midnight-crossing windows. Critical types (`deadlock`, `memory_pressure`, `cpu_pressure`, `tempdb_pressure`, `io_saturation`, `hot_page_latch_contention`, `worker_thread_starvation`) are exempt and always fire. |
| Known slow jobs | `SUPPRESS_JOB_NAMES=MonthEnd_Recon,Annual_Archival` | Case-insensitive; job-scoped detectors only |
| Cooldown | `SUPPRESS_COOLDOWN_MINUTES=120` | Per job+type pair; set 0 to disable |
| Minimum threshold | `D1_MIN_PCT_SLOWER=0`, `D8_MIN_SCORE=3` | Raises alert floor above detector minimum |

Every suppression is written to `ops_audit.log` with its reason and inserted into `public.alert_quality` in Neon PostgreSQL (action=`suppressed`).

### Quality report

```bash
python detect_issues.py --quality-report
python detect_issues.py --quality-report --quality-days 7
```

Reports: suppression rate, mean AI confidence per issue type, detector activity (zero activity for 14+ days raises a flag), repeat offenders (same job+type > 3 occurrences), and precision once operator feedback is recorded.

### Recording feedback

```bash
python -m AI_SQL_Analyzer.quality.feedback --list --days 7
python -m AI_SQL_Analyzer.quality.feedback --incident-id 47 --result false_positive
python -m AI_SQL_Analyzer.quality.feedback --incident-id 48 --result true_positive --notes "CDC restart fixed it"
```

Valid results: `true_positive`, `false_positive`, `noise`.

### public.alert_quality schema (Neon PostgreSQL)

| Column | Purpose |
|---|---|
| `recorded_at` | UTC timestamp |
| `incident_id` | FK to public.incidents (NULL for suppressed) |
| `issue_type` | Detector type |
| `job_name` | Job or synthetic name |
| `action` | `fired` or `suppressed` |
| `suppression_reason` | Populated when action=suppressed |
| `severity_score` | D8 score (NULL for other detectors) |
| `confidence_score` | AI confidence when action=fired |
| `operator_feedback` | `true_positive` / `false_positive` / `noise` |
| `feedback_notes` | Free text from operator |

---

## 6. The AI Analysis Pipeline

### LLM abstraction layer

All API calls go through `AI_SQL_Analyzer/ai/llm_client.py`:

```python
llm = LLMClient()                      # reads CLAUDE_PROVIDER env var (default: anthropic)
llm = LLMClient(provider="anthropic")
llm = LLMClient(provider="openai")     # zero code changes required
```

Switch provider at runtime:
```bash
CLAUDE_PROVIDER=openai CLAUDE_MODEL=gpt-4o python detect_issues.py
```

### Response validation (`_validate_ai_response`)

Every AI response is validated before `store_incident()` is called:

| Field | Rule |
|---|---|
| `root_cause` | Coerced to `str`, truncated to 500 chars |
| `confidence` | Float in [0.0, 1.0]. Values ≥ 2.0 treated as percentages (87 → 0.87). Values in (1.0, 2.0) clamped to 1.0 |
| `evidence` | Must be `list[str]`. A bare string is wrapped. Wrong type returns `[]` |
| `recommended_actions` | Same rules as evidence |

Schema violations are logged to `ops_audit.log`. `extract_json_object()` guarantees parseable JSON on every code path — prose-prefixed and code-fenced responses are handled; malformed responses produce a safe fallback and a `PARSE_FAILURE` log entry.

### Cost tracking

`llm_client.py` logs estimated cost per call:
```
API_CALL OK | provider=anthropic | model=claude-sonnet-4-20250514
  | issue=job_slowdown | job=Daily_ETL_Load
  | in_tokens=3842 | out_tokens=612 | est_cost_usd=$0.0208
```

### Prompt structure (9 sections)

```
1. ROLE + DIAGNOSTIC RULES
   "You are a senior SQL Server performance engineer..."
   10 rules: blocking-first hypothesis, memory vs CPU distinction,
   CDC as log-holder, cross-DB root cause, plan regression signals

2. REASONING ORDER
   10-step framework: what changed → blocking? → memory? → CPU? →
   CDC? → other DB? → plan regression? → data growth? → pattern? → first action?

3. INCIDENT SUMMARY
   issue_type, job_name, current/baseline, pct_slower
   Resource issues lead with the resource signal (not "0% slower")

4. TEMPORAL COHERENCE ANALYSIS  (when available)
   - Blocking timing verdict: concurrent vs post-event
   - Concurrent issues: other detectors in same time window
   - Historical patterns: recurrence data from public.incidents (Neon PG)
       Query 1 — recurring: same job + same issue type in last 30 days
       Query 2 — server-wide: same issue type across all jobs
       Query 3 — time-of-day: same job at same hour
       Query 4 — co-occurrence: which issue types appeared alongside past
                  incidents of this same type (requires migration 005).
                  Format: "blocking appeared 3/4 times (75%) alongside deadlock"
                  STRONG SIGNAL callout when co_count ≥ 2 AND ≥ 50% of past incidents.
   - CRITICAL TEMPORAL RULE instructs AI to weight high co-occurrence rates
     heavily when forming root_cause and recommended_actions.

5. QUERY REGRESSION DETAIL  (when QueryMetrics populated)
   query_id, before/after duration, plan_id before/after, plan variant count
   plan_count > 1 → labelled "POSSIBLE PARAMETER SNIFFING"

6. BLOCKING/LOCK EVIDENCE  (sanitised, ≤8 sessions)
   Cross-DB blocks explicitly flagged with instruction to investigate
   the blocker's database, not the current job's database

7. RESOURCE PRESSURE EVIDENCE  (type-specific format per detector)
   deadlock:          event timestamps, SPID pairs, contested object, truncated queries
   memory:            server RAM%, sessions waiting, requested/granted KB
   cpu:               avg/max CPU%, high-CPU sessions with wait type, CXPACKET parallelism check
   cdc:               stuck scan sessions, log I/O latency, fix path
   long_running:      pre-scored rows with severity_score + reason_flags
   query_intelligence: Signal A (missing index + cardinality_warning + table_row_count),
                       Signal B (plan instability, variance ratio),
                       Signal C (top resource queries by logical reads),
                       Signal D (unused high-cost indexes, confidence score),
                       Signal E (stale statistics: mod_pct, hours_since_update, no_recompute),
                       Signal F (implicit conversion: query_id, convert_issue, executions),
                       Signal G (sampled stats quality: table, stats_name, sample_pct, avg_range_to_eq_ratio)
   tempdb_pressure:   Signal A (spill sessions, version_store_mb),
                       Signal B (PAGELATCH waiters on '2:*'),
                       Signal C (file capacity: pct_used, free_mb, error 1101/1105 risk),
                       Signal D (net accumulation sessions: net_tempdb_mb, session_status)
   io_saturation:     Signal A (stalled data files: avg_read_stall_ms, avg_write_stall_ms, worst DB),
                       Signal B (PAGEIOLATCH waiters: session_id, wait_time, database_name)
   hot_page_latch_contention:
                       hot page count, total PAGELATCH waiters, max waiter count,
                       object/index name resolved via sys.dm_os_buffer_descriptors,
                       three-way distinction: D10 (tempdb PAGELATCH) / D11 (PAGEIOLATCH) / D14 (user-DB PAGELATCH)
   worker_thread_starvation:
                       live THREADPOOL waiter count, scheduler work_queue_count total,
                       saturated schedulers (sat_pct ≥ 0.85), max_workers_count ceiling,
                       parallel_worker_count (fan-out indicator), blocking_session_id (blocking chain indicator)
   pg_table_bloat:    dead_pct, table_size_mb, n_dead_tup, n_live_tup, last_autovacuum
   pg_vacuum_lag:     signal_type (LAG/WRAPAROUND), xid_age, hours_since_analyze, severity
   pg_horizon_blocker: Signal A (stale slot: slot_name, xmin_age, catalog_xmin_age, retained_wal_bytes),
                       Signal B (prepared xact: gid, xid_age, hours_old, owner),
                       Signal C (MXID: table, mxid_age, mxids_until_limit),
                       D13 correlation: CRITICAL prefix when D13 WRAPAROUND also active

8. SERVER CONTEXT  (cross-DB resource consumption, live mode only)
   CPU ms, logical reads, sessions with waits, avg log write ms per database
   Job's own database marked "← THIS JOB'S DATABASE"

9. RELEVANT RUNBOOKS  (pgvector cosine, 0.40 floor, top 3)
   No runbook is better than a wrong runbook — 0.40 is the floor

OUTPUT: raw JSON only — root_cause, confidence, evidence[], recommended_actions[]
```

### Issue-type to runbook mapping

```python
# SQL Server runbook mapping
ISSUE_TYPE_TO_RUNBOOK_TYPE = {
    "job_slowdown":             "job_performance",
    "contention_lock_blocking": ["blocking", "data_loading_contention"],
    "query_regression":         ["query_performance", "io_performance"],
    "plan_regression":          "plan_regression",
    "deadlock":                 "deadlock",
    "memory_pressure":          "memory_pressure",
    "cpu_pressure":             "cpu_pressure",
    "cdc_log_pressure":         "cdc_log_pressure",
    "long_running_execution":   "long_running_execution",
    "query_intelligence":       ["query_performance", "io_performance"],  # D9
    "tempdb_pressure":          ["tempdb_pressure", "io_performance"],     # D10
    "io_saturation":            "io_performance",                           # D11
    "hot_page_latch_contention": "hot_page_latch_contention",              # D14 SQL Server
    "worker_thread_starvation":  "worker_thread_starvation",               # D16 SQL Server
}

# PostgreSQL runbook mapping (engine=postgresql path)
PG_ISSUE_TYPE_TO_RUNBOOK_TYPE = {
    "contention_lock_blocking": ["blocking", "pg_query_performance"],
    "deadlock":                 "blocking",
    "memory_pressure":          "pg_memory_pressure",
    "cpu_pressure":             "pg_cpu_pressure",
    "cdc_log_pressure":         "wal_replication",
    "long_running_execution":   "long_running_execution",
    "query_intelligence":       "pg_query_performance",
    "tempdb_pressure":          "pg_temp_pressure",
    "io_saturation":            "pg_io_performance",
    "pg_table_bloat":           "pg_table_bloat",   # D12
    "pg_vacuum_lag":            "pg_vacuum_lag",    # D13
    "pg_horizon_blocker":       "pg_horizon_blocker", # D15
}
```

A list value means the vector search spans multiple categories — highest-similarity match across all listed categories wins.

---

## 7. Historical Mode — `--date` and `--date-range`

### Single date replay

```bash
python detect_issues.py --date 2026-02-11
```

Every detector switches from live DMVs to snapshot tables:

| Detector | Live source | Historical source |
|---|---|---|
| Blocking (D2) | `sys.dm_exec_requests` | `public.snapshot_blocking` (Neon PG) |
| Deadlocks (D4) | `system_health` ring buffer | `public.snapshot_deadlocks` (Neon PG) |
| Memory (D5) | `sys.dm_exec_requests` + OS ring buffer | `public.snapshot_memory_pressure` (Neon PG) |
| CPU (D6) | `RING_BUFFER_SCHEDULER_MONITOR` | `public.snapshot_cpu_pressure` (Neon PG) |
| CDC (D7) | `sys.dm_cdc_log_scan_sessions` | `public.snapshot_cdc_log_pressure` (Neon PG) |
| Long-Running (D8) | `sys.dm_exec_requests` (live only) | Returns empty silently — session state ephemeral |
| Server context | `sys.dm_exec_requests` (cross-db) | Not snapshotted — returns empty |
| Job Slowdown (D1, D3) | `public.job_history` (Neon PG) | `public.job_history` — already persisted in Neon, no switch needed |
| Query Intelligence (D9) | `sys.dm_db_missing_index_*` + `sys.dm_exec_query_stats` + Query Store | Same DMVs — plan cache + missing index state accumulates since last restart; Query Store is durable |
| tempdb Pressure (D10) | `sys.dm_db_session_space_usage` + `sys.dm_exec_requests` | Live-only — tempdb state is ephemeral; returns empty silently in historical mode |
| I/O Saturation (D11) | `sys.dm_io_virtual_file_stats` + `sys.dm_exec_requests` | Live-only — stall counters reflect current state since last restart; no snapshot table |

**Why D8 has no historical mode:** `sys.dm_exec_requests` only holds a session's state while it is running. Once it ends, the data is gone. D8 returns an empty DataFrame silently in historical mode, consistent with how `get_cross_database_pressure()` handles the same constraint.

### Date-range replay

```bash
python detect_issues.py --date-range 2026-02-11:2026-02-13
```

Runs the full detection loop for each date in the range sequentially. Results are stored to `public.incidents` (Neon PG) for each date. Useful for post-incident reviews and populating enough history for `--quality-report` to produce meaningful numbers.

### UTC offset correction

Snapshot times are stored in UTC in Neon PostgreSQL. `public.job_history.run_date` (ingested from SQL Server Agent) is SQL Server local time. On non-UTC servers these will be misaligned. Set `DB_UTC_OFFSET_HOURS` in `.env`:

```ini
DB_UTC_OFFSET_HOURS=-5    # EST: -5, CST: -6, MST: -7, PST: -8, UTC: 0
```

`get_blocking_for_window()` corrects this by shifting `event_start/end` to UTC before querying `public.snapshot_blocking` (Neon PG).

---

## 8. Demo Mode — `--demo`

Runs the full AI analysis pipeline against 7 synthetic incidents from `tests/fixtures/demo_incidents.py`. No SQL Server connection required. No API key required for prompt preview.

```bash
python detect_issues.py --demo --no-ai    # prints all 7 prompts — no API, no DB
python detect_issues.py --demo            # runs real AI analysis (requires API key)
```

Results are **not stored** to `public.incidents` — demo mode is read-only by design.

The 7 incidents cover all detector types: job slowdown with blocking and Query Store data, lock contention, trending early warning, deadlock, memory pressure, CPU saturation, and a long-running session with score=9 (CRITICAL). They use sanitised login formats (`user_a1b2c3d4`) so output matches a real run exactly.

---

## 9. Snapshot Collection — collect_snapshots.py

> **All snapshot data is written to Neon PostgreSQL (`opsinsights_kb`) — not to the monitored SQL Server.**
> `collect_snapshots.py` reads from the monitored database and writes exclusively to Neon.

| Neon PostgreSQL table | Source (SQL Server) | Source (PostgreSQL target) | What it stores |
|---|---|---|---|
| `public.snapshot_blocking` | `sys.dm_exec_requests` | `pg_stat_activity + pg_blocking_pids()` | Active blocking chains and lock waits |
| `public.snapshot_deadlocks` | `system_health` ring buffer | Mutual lock wait detection | Deadlock events (deduplicated by event timestamp) |
| `public.snapshot_memory_pressure` | `sys.dm_exec_requests` + OS ring buffer | `pg_stat_bgwriter` | Memory waiters + server RAM state |
| `public.snapshot_cpu_pressure` | `RING_BUFFER_SCHEDULER_MONITOR` | `pg_stat_activity` active sessions | CPU % history + high-CPU sessions |
| `public.snapshot_cdc_log_pressure` | `sys.dm_cdc_log_scan_sessions` + `sys.dm_io_virtual_file_stats` | N/A (SQL Server only) | CDC scan state + log I/O latency |
| `public.snapshot_replication_lag` | N/A (PostgreSQL only) | `pg_stat_replication + pg_replication_slots` | WAL replication lag + inactive slot count |

**D8 (long_running_execution) is intentionally not snapshotted** — see Section 7.

All `snapshot_time` columns are stored in UTC using `datetime.now(timezone.utc)`. This is required for `get_blocking_for_window()` to correctly align snapshot data in Neon PG with `public.job_history.run_date` when `DB_UTC_OFFSET_HOURS` is set.

**Data retention:** snapshot tables live in Neon PostgreSQL. Use Neon's built-in retention controls or schedule a periodic `DELETE FROM public.snapshot_blocking WHERE snapshot_time < NOW() - INTERVAL '30 days'` (repeat for each snapshot table). The legacy `cleanup_snapshots.sql` (SQL Server T-SQL) no longer applies — there are no snapshot tables on SQL Server.

**Engine guards:** all collectors check `@@VERSION` for "SQL Server" before running. The CDC collector additionally checks `sys.databases.is_cdc_enabled = 1`. Failures are silent — no error, no insert.

---

## 10. Knowledge Base — setup_knowledge_base.py

Run once to load 37 runbooks into PostgreSQL with semantic vector embeddings.

```bash
python setup_knowledge_base.py           # initial load
python setup_knowledge_base.py --force   # drop and rebuild
```

Embeds each runbook using `all-MiniLM-L6-v2` (384 dimensions, ~90MB download on first run). Retrieval uses pgvector cosine similarity. Minimum similarity threshold: **0.40** — if no runbook scores above this, no runbook is sent to the AI. A wrong runbook is worse than no runbook.

### Runbook categories (37 runbooks — 27 SQL Server, 10 PostgreSQL)

**Single-signal runbooks** retrieve by vector similarity against the issue description.
**Compound runbooks** (marked †) are promoted deterministically when the correlation engine
detects their specific multi-signal pattern — ensuring the AI receives "why these two
signals together mean X" guidance alongside the individual-signal runbooks.

| issue_type | Runbook title |
|---|---|
| `job_performance` | SQL Agent Job Slowdown — Triage and Resolution |
| `blocking` | Blocking and Lock Contention — Active Session Triage |
| `blocking` † | Uncommitted Transaction Blocking Log Truncation — Cascade to 9002 Risk |
| `job_performance` † | Job Slowdown Caused Entirely by Blocking — Not a Query Regression |
| `data_loading_contention` | Reports Slow During Fact Table Refresh — ETL/Read Contention |
| `query_performance` | Query Intelligence — Missing Index Signal A: Cardinality and Small Table Rules |
| `query_performance` | Query Intelligence — Signal E: Stale Statistics Causing Plan Regressions |
| `query_performance` | Query Intelligence — Signal F: Implicit Type Conversion Blocking Index Seeks |
| `query_performance` | Query Intelligence — Signal G: Low-Sample Histogram Anomaly (Structurally Misleading Statistics) |
| `query_performance` | Query Plan Regression — Plan ID Changed, Duration Spiked |
| `query_performance` | Parameter Sniffing — Multiple Plan Variants, Variable Performance |
| `query_performance` | Query Intelligence — Signal D: Unused High-Cost Indexes Causing Write Amplification |
| `query_performance` | Batch Validation Slows with Historical Data Growth |
| `io_performance` | High Logical Reads Spike — Table Scan Replacing Index Seek |
| `plan_regression` | Execution Plan Regressed After Statistics Update |
| `deadlock` | Deadlock — Circular Lock Dependency Between Sessions |
| `memory_pressure` | Memory Grant Pressure — RESOURCE_SEMAPHORE Wait |
| `memory_pressure` † | Memory Grant Undershoot Causing tempdb Spill — Fix Statistics Not RAM |
| `cpu_pressure` | CPU Saturation — Server-Wide Throughput Degradation |
| `cpu_pressure` † | CPU Spike Caused by Plan Regression — Force Good Plan Before Tuning |
| `cdc_log_pressure` | CDC Log Scan Lag — WRITELOG Pressure and Log I/O Saturation |
| `cdc_log_pressure` † | CDC Log Scan Lag Caused by Storage I/O Saturation — Fix Storage First |
| `long_running_execution` | Long-Running Execution — High-Risk Active Session Triage |
| `tempdb_pressure` | tempdb Pressure — Spills, Version Store, Allocation Contention, File Capacity, and Growth |
| `io_performance` | Storage I/O Saturation — Data File Stall and PAGEIOLATCH Pressure |
| `hot_page_latch_contention` | Hot Page / Last-Page Insert Latch Contention — PAGELATCH_EX on User Database Pages |
| `worker_thread_starvation` | Worker Thread Starvation — THREADPOOL Exhaustion and Scheduler Work Queue Pressure |
| **PostgreSQL runbooks** | |
| `wal_replication` | WAL Replication Lag — Replica Falling Behind or Inactive Slot |
| `wal_replication` † | WAL Replication Lag Driven by Table Bloat — VACUUM Before Tuning Replication |
| `pg_memory_pressure` | PostgreSQL Memory Pressure — bgwriter Saturation and shared_buffers |
| `pg_cpu_pressure` | PostgreSQL CPU Pressure — Active Sessions and Autovacuum Saturation |
| `pg_query_performance` | PostgreSQL Query Intelligence — Missing Indexes, Seq Scans, Plan Instability |
| `pg_temp_pressure` | PostgreSQL Temporary Space Pressure — work_mem Spills to Disk |
| `pg_io_performance` | PostgreSQL I/O Saturation — Cache Miss Ratio and bgwriter Write Pressure |
| `pg_table_bloat` | PostgreSQL Table Bloat — MVCC Dead Tuples Accumulating |
| `pg_vacuum_lag` | PostgreSQL Vacuum Lag — Autovacuum Behind Schedule or XID Wraparound Risk |
| `pg_horizon_blocker` | PostgreSQL Visibility Horizon Blocker — Stale Slots, Prepared Transactions, and MultiXact Exhaustion |

---

## 11. Prerequisites & Installation

| Requirement | Version | Notes |
|---|---|---|
| Python | 3.10+ | Required for `type \| None` union syntax |
| SQL Server | 2016+ | `PERCENTILE_CONT` and `system_health` XE required |
| PostgreSQL | 13+ | With `pgvector` extension installed |
| ODBC Driver | 17 or 18 | "ODBC Driver 17 for SQL Server" |

```bash
python -m venv venv
venv\Scripts\activate          # Windows
source venv/bin/activate       # Linux / macOS
pip install -r requirements.txt
```

**Dependencies:**

| Package | Purpose |
|---|---|
| `python-dotenv` | Loads `.env` credentials |
| `pyodbc` | SQL Server connectivity |
| `pandas` | DMV result processing |
| `psycopg2-binary` | PostgreSQL connectivity |
| `sentence-transformers` | Runbook embedding (all-MiniLM-L6-v2, ~90MB on first run) |
| `anthropic` | Claude API client |

---

## 12. Configuration — .env Reference

```ini
# ── SQL Server ────────────────────────────────────────────────────────────────
DB_SERVER=MYSERVER,1433           # host,port
DB_NAME=OpsInsights
DB_USER=opsinsights_svc           # dedicated login — NEVER sa
DB_PASSWORD=<strong-password>
DB_ENCRYPT=yes
# DB_TRUST_CERT: MUST be no in production — validates the server certificate.
# Set yes ONLY for local dev with a self-signed certificate.
DB_TRUST_CERT=no
DB_ODBC_DRIVER=ODBC Driver 17 for SQL Server

# ── SQL Server authentication mode ────────────────────────────────────────────
# DB_AUTH_MODE: sql (default) | windows | azuread
# sql       — standard SQL login (DB_USER + DB_PASSWORD required)
# windows   — Windows Integrated Auth (no password stored)
# azuread   — Azure AD (sub-mode in DB_AAD_MODE: password | msi | integrated)
DB_AUTH_MODE=sql
# DB_AAD_MODE=msi             # only used when DB_AUTH_MODE=azuread

# ── SQL Server timezone (for historical mode) ─────────────────────────────────
DB_UTC_OFFSET_HOURS=0             # EST=-5, CST=-6, MST=-7, PST=-8, UTC=0

# ── PostgreSQL (runbook knowledge base) ───────────────────────────────────────
PG_HOST=localhost
PG_PORT=5432
PG_DATABASE=opsinsights_kb
PG_USER=opsinsights_ro
PG_PASSWORD=<strong-password>
PG_SSLMODE=disable                # set require for non-localhost

# ── Anthropic / OpenAI ────────────────────────────────────────────────────────
ANTHROPIC_API_KEY=sk-ant-...
CLAUDE_MODEL=claude-sonnet-4-20250514
CLAUDE_PROVIDER=anthropic         # or openai (requires OPENAI_API_KEY)
# OPENAI_API_KEY=sk-...           # only needed when CLAUDE_PROVIDER=openai

# ── Cross-incident memory tuning ──────────────────────────────────────────────
INCIDENT_LOOKBACK_DAYS=7          # how far back to search for prior incidents
INCIDENT_MEMORY_TOP_N=5           # max prior incidents to include in prompt
TEMPORAL_CORRELATION_MINUTES=15   # overlap tolerance for issue time-grouping

# ── Alert suppression (Phase 1) ───────────────────────────────────────────────
SUPPRESS_COOLDOWN_MINUTES=120     # cooldown between same job+type alerts (0=disable)
SUPPRESS_JOB_NAMES=               # comma-separated job names to permanently suppress
MAINTENANCE_WINDOW_START=         # HH:MM 24h — blank = no window
MAINTENANCE_WINDOW_END=           # HH:MM 24h — supports midnight-crossing windows
D1_MIN_PCT_SLOWER=0               # extra % above 2× threshold before D1 alerts
D8_MIN_SCORE=3                    # minimum D8 severity score (3=WARNING+, 5=CRITICAL only)

# ── Security ──────────────────────────────────────────────────────────────────
MASK_DB_NAMES=false               # set true to hash database names in AI prompts

# ── Quality report (Phase 2) ──────────────────────────────────────────────────
QUALITY_INACTIVITY_DAYS=14        # days of zero activity before detector flagged
QUALITY_REPEAT_THRESHOLD=3        # recurrences before job flagged as repeat offender

# ── Notifications ─────────────────────────────────────────────────────────────
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
EMAIL_SMTP_HOST=smtp.gmail.com
EMAIL_SMTP_PORT=587
EMAIL_FROM=opsinsights@example.com
EMAIL_TO=dba-team@example.com
EMAIL_PASSWORD=<app-password>

# ── Debug ─────────────────────────────────────────────────────────────────────
DEBUG=false                       # set true to print server/DB info at startup
```

---

## 13. Database Setup

### SQL Server — service account only (no table migrations)

The monitored SQL Server is **read-only**. All data is stored in Neon PostgreSQL. The only SQL Server setup needed is granting two permissions to the service account:

```bash
# Run as sysadmin — grants what opsinsights_svc needs for base mode:
#   VIEW SERVER STATE  — all SQL Server DMV-based detectors (D1-D11, D14, D16)
#   SQLAgentReaderRole — ingest job history into Neon (D1, D3)
# For full D9 Signal E/G (stale stats + sampled stats): also grant
#   GRANT SELECT ON SCHEMA::dbo TO opsinsights_svc;
#   -- or add to db_ddladmin role for the monitored database
SQLCMD -S <server> -i SECURITY_login.sql
```

> `007_security_reference.sql` contains the GRANT statements and a verification query. Run the verification as `opsinsights_svc` to confirm both permissions in under 30 seconds. **No other SQL Server migrations are needed** — all incident, snapshot, alert, and job history tables now live in Neon PostgreSQL. Old SQL Server migration files are preserved in `database/sqlserver_archive/` for reference only.

### Neon PostgreSQL — all persistent tables live here

```bash
# Step 1 — create schema objects (runbooks table + roles)
psql -U opsinsights_admin -d opsinsights_kb -f Postgreql_object.sql

# Step 2 — apply repository migrations
#   Creates all 14 tables: incidents, alert_quality, job_history, query_metrics,
#   schema_migrations, monitored_targets, ingestion_watermarks, runbooks,
#   snapshot_blocking, snapshot_deadlocks, snapshot_memory_pressure,
#   snapshot_cpu_pressure, snapshot_cdc_log_pressure, snapshot_replication_lag
psql -U opsinsights_admin -d opsinsights_kb -f database/postgresql/001_repository_schema.sql
psql -U opsinsights_admin -d opsinsights_kb -f database/postgresql/002_fix_monitored_targets_unique_key.sql
psql -U opsinsights_admin -d opsinsights_kb -f database/postgresql/003_add_postgresql_snapshot_columns.sql
psql -U opsinsights_admin -d opsinsights_kb -f database/postgresql/004_create_snapshot_replication_lag.sql
psql -U opsinsights_admin -d opsinsights_kb -f database/postgresql/005_concurrent_issues.sql
psql -U opsinsights_admin -d opsinsights_kb -f database/postgresql/006_ai_analysis_raw.sql

# Step 3 — load 37 runbooks
python setup_knowledge_base.py

# Or let preflight handle steps 2-3 automatically:
python preflight_setup.py --apply
```

### Verify

```bash
python preflight_setup.py --check-only
# Expected green lines include:
#   ✅  PostgreSQL repository schema check passed: all required tables present.
#   ✅  incidents.concurrent_issues and ai_analysis_raw columns present (migrations 005 and 006 applied).
#   ✅  public.runbooks has 37 runbook(s)
#   ✅  All 23 runbook issue_types are present
```

### public.incidents (Neon PostgreSQL) — required columns

`validate_schema()` checks for these in Neon PostgreSQL at every startup and prints the full DDL if any are missing:

| Column | Type | Purpose |
|---|---|---|
| `id` | INT IDENTITY PK | Auto-increment row key |
| `created_at` | DATETIME2(7) DEFAULT SYSUTCDATETIME() | UTC creation time |
| `incident_type` | VARCHAR(100) NOT NULL | Detector issue type |
| `job_name` | VARCHAR(200) NULL | SQL Agent job name or synthetic name |
| `current_duration` | FLOAT NULL | Duration at incident time (seconds) |
| `baseline_duration` | FLOAT NULL | Historical baseline (seconds) |
| `root_cause` | NVARCHAR(500) NULL | AI-generated root cause |
| `confidence_score` | FLOAT NULL | AI confidence (0.0–1.0) |
| `evidence` | NVARCHAR(MAX) NULL | JSON array of evidence strings |
| `recommended_actions` | NVARCHAR(MAX) NULL | JSON array of DBA steps |
| `ai_model` | VARCHAR(100) NULL | Model identifier |
| `event_start` | DATETIME2(7) NULL | When the underlying event started |
| `event_end` | DATETIME2(7) NULL | When the underlying event ended |
| `concurrent_issues` | JSONB NOT NULL DEFAULT '[]' | Issue types co-active at detection time — JSON array of `{issue_type, job_name}` objects. Written by `store_incident()` from the correlation group. Queried by `find_historical_patterns()` Query 4 to surface co-occurrence causal patterns across past incidents. Added by migration `005_concurrent_issues.sql`. |
| `ai_analysis_raw` | TEXT NULL | Complete model response text stored verbatim alongside the structured parsed fields. Allows DBAs to review full AI reasoning across repeated incidents and use high-confidence accumulations as source material for runbook authoring — manually, not automatically. Safe: sanitization happens in `build_ai_context()` before the LLM call so this text reflects already-sanitized evidence only. Added by migration `006_ai_analysis_raw.sql`. |

---

## 14. Running the System

```bash
python detect_issues.py                           # live analysis
python detect_issues.py --date 2026-02-11         # historical replay — single date
python detect_issues.py --date-range 2026-02-11:2026-02-13  # replay date range
python detect_issues.py --no-ai                   # detection only, no API key needed
python detect_issues.py --demo                    # AI against synthetic incidents (no DB)
python detect_issues.py --demo --no-ai            # print prompts only (no API, no DB)
python detect_issues.py --quality-report          # alert quality metrics (last 30 days)
python detect_issues.py --quality-report --quality-days 7

python collect_snapshots.py                       # manual snapshot run
python setup_knowledge_base.py --force            # rebuild runbook embeddings
python preflight_setup.py --apply                 # apply pending migrations
python preflight_setup.py --check-only            # validate without changing anything
python run_tests.py                               # run all 477 unit tests

python -m AI_SQL_Analyzer.quality.feedback --list          # list recent alerts
python -m AI_SQL_Analyzer.quality.feedback --incident-id 47 --result false_positive
```

---

## 15. Scheduling

### Snapshot collector — SQL Server Agent (every 5 minutes)

```sql
EXEC sp_add_job @job_name = N'AI_SQL_Analyzer_SnapshotCollector';
EXEC sp_add_jobstep
    @job_name    = N'AI_SQL_Analyzer_SnapshotCollector',
    @step_name   = N'Collect',
    @subsystem   = N'CmdExec',
    @command     = N'C:\Python310\python.exe C:\AI_SQL_Analyzer\collect_snapshots.py';
EXEC sp_add_schedule
    @schedule_name        = N'Every5Minutes',
    @freq_type            = 4,
    @freq_interval        = 1,
    @freq_subday_type     = 4,
    @freq_subday_interval = 5;
EXEC sp_attach_schedule
    @job_name      = N'AI_SQL_Analyzer_SnapshotCollector',
    @schedule_name = N'Every5Minutes';
```

### Analysis runner — daily overnight

```
Program:   C:\Python310\python.exe
Arguments: C:\AI_SQL_Analyzer\detect_issues.py
Frequency: Daily at 07:00 (or after peak load window)
```

### Snapshot cleanup — daily

Snapshot data lives in Neon PostgreSQL. Schedule a periodic DELETE on each `public.snapshot_*` table via cron or Neon's scheduled queries to purge rows older than 30 days. The legacy `cleanup_snapshots.sql` (SQL Server T-SQL) is no longer applicable.

---

## 16. Notifications

`notify.py` sends Slack and/or email alerts. **Notifications fire automatically** after
each incident is stored — no manual wiring required. The call is in `_run_analysis_loop()`
in `detect_issues.py`, immediately after `store_incident()` succeeds.

**Notifications are sent only when:**
- An incident is stored (not in `--demo` mode or `--no-ai` placeholder mode)
- `incident_id` is not `None` (i.e. the DB write succeeded)
- At least one channel is configured in `.env`

**When no channels are configured (the default),** `send_notifications()` returns silently — no error, no output. Existing deployments with no notification config are completely unaffected.

**To enable Slack:** set `SLACK_WEBHOOK_URL` in `.env`.

**To enable email:** set `EMAIL_SMTP_HOST`, `EMAIL_FROM`, `EMAIL_TO`, and `EMAIL_PASSWORD` in `.env`.

Notification failures (bad webhook URL, SMTP timeout, missing `requests` library) are caught and printed as a non-fatal warning — they never abort an analysis run.

**Slack message format:** colour-coded by confidence (red ≥80%, orange ≥50%, blue <50%), showing issue type, job name, root cause, confidence %, duration change, and up to 3 evidence bullets.

Configure in `.env`:
```
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/YOUR/WEBHOOK/URL
EMAIL_SMTP_HOST=smtp.gmail.com
EMAIL_SMTP_PORT=587
EMAIL_FROM=opsinsights@example.com
EMAIL_TO=dba-team@example.com
EMAIL_PASSWORD=your_app_password
```

---

## 17. Security Model

The complete security reference is in **`SECURITY.md`** at the project root. It covers service account permissions, what data is sent to the AI (and what is never sent), sanitisation enforcement, credential rotation, and the OWASP A02 secrets policy — all in one place, without requiring the reader to dig through source code.

Quick reference — minimum permissions required:

| Component | Where it runs | Permission needed |
|---|---|---|
| `detect_issues.py` + `collect_snapshots.py` (SQL Server) | Monitored SQL Server | `VIEW SERVER STATE` + `SQLAgentReaderRole` in msdb (base mode — D1–D11, D14, D16). D9 Signals E/G additionally need `SELECT` on statistics columns or `db_owner`/`db_ddladmin` — without this, stale-stats and sampled-stats signals degrade silently. No table grants. Never writes to SQL Server. |
| `detect_issues.py` (PostgreSQL) | Monitored PostgreSQL | `pg_monitor` role only. No write permissions. |
| All tools (storage) | Neon `opsinsights_kb` | Read/write on `public.*` tables |

`sa` is hard-blocked at connection time regardless of `--skip-preflight`. Sanitisation is hardcoded ON — login names SHA256-hashed, host names redacted, SQL text truncated — and cannot be disabled via `.env`.

See `database/sqlserver/007_security_reference.sql` for the DBA verification query that confirms all permissions are in place.

---

## 18. Test Suite

The complete test suite guide is in **`docs/TESTING.md`**. It covers every test file, what each class tests, how to run specific files or keyword filters, and the design decisions behind the suite.

Quick reference:

```bash
# Run all tests — no database or API key required
python run_tests.py
# Expected: 532 tests, 0 failures
```

532 tests across 15 test files covering all detectors, suppression rules, AI validation, sanitisation, preflight checks, quality metrics, runbook retrieval, and correlation logic. The 11 integration tests that make real API calls are automatically skipped unless `ANTHROPIC_API_KEY` is set (466 run without credentials).

See `docs/TESTING.md` for the full per-file breakdown, keyword filter usage, and guidance on adding tests for new detectors.

---

## 19. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `Missing required environment variable: DB_PASSWORD` | `.env` missing entry | Add `DB_PASSWORD=<value>` to `.env` |
| `SQL Server connection failed (OperationalError)` | Wrong server/port/driver | Check `DB_SERVER=hostname,1433`; verify ODBC Driver 17 installed |
| `public.incidents table not found` | Neon PG migrations not run | `python preflight_setup.py --apply` — runs PostgreSQL migrations, not SQL Server |
| `public.incidents missing columns` | PostgreSQL migration not applied | `python preflight_setup.py --apply` — applies pending Neon migrations safely |
| Preflight warns `Runbook issue_type(s) in table not mapped` for `pg_horizon_blocker` or `worker_thread_starvation` | `REQUIRED_RUNBOOK_TYPES` in `preflight_setup.py` was missing these entries | Deploy the updated `preflight_setup.py`; both types are now in `REQUIRED_RUNBOOK_TYPES` and correctly mapped in both `ISSUE_TYPE_TO_RUNBOOK_TYPE` and `PG_ISSUE_TYPE_TO_RUNBOOK_TYPE` in `detect_issues.py` |
| `public.incidents is missing the ai_analysis_raw column` | Migration 006 not yet applied | `psql -U opsinsights_admin -d <neon_db> -f database/postgresql/006_ai_analysis_raw.sql` |
| `public.incidents is missing the concurrent_issues column` | Migration 005 not yet applied | `psql -U opsinsights_admin -d <neon_db> -f database/postgresql/005_concurrent_issues.sql` |
| Historical mode returns no issues for a known problem date | `DB_UTC_OFFSET_HOURS` wrong | Set correct UTC offset for server timezone in `.env` |
| CDC collector skips silently | Normal — CDC off | No action; collected only when `is_cdc_enabled = 1` on any database |
| Detector 8 always empty in `--date` mode | By design — session state ephemeral | Use live mode for D8 |
| `ops_audit.log` shows `APIConnectionError` | No network access to `api.anthropic.com` | Check firewall; system retries 3× with exponential backoff |
| `AI_SQL_Analyzer` package not found (ImportError) | Running from wrong directory | Run from the project root directory |
| `--quality-report` shows all N/A | `public.alert_quality` not populated | `python preflight_setup.py --apply` — creates Neon PostgreSQL tables |
| Cross-database blocking shows "unknown" for blocker database | Blocker session is idle — no active request in dm_exec_requests | Normal behaviour |
| Runbook retrieval skipped (Postgres not available) | PostgreSQL not running or wrong credentials | AI diagnoses still work — less targeted without runbooks |
| `--no-ai` still seems to require `ANTHROPIC_API_KEY` | `_init_ai_client()` called before flag check | Confirm `NO_AI_MODE = args.no_ai` set before the analysis loop |

---

## 20. Package Module Reference

| Module | Key functions |
|---|---|
| `detect_issues.py` | **Main entry point.** All functions are thin proxy wrappers delegating to the package. Orchestration: `_run_analysis_loop()`, `_run_demo_mode()`, `_run_date_range()`, `main()` |
| `AI_SQL_Analyzer.config.settings` | `_require_env(name, purpose)` — startup secret validation using `os.environ`; `load_runtime_config()` — builds `RuntimeConfig` dataclass including `db_auth_mode`, `db_aad_mode` |
| `AI_SQL_Analyzer.config.constants` | `ISSUE_TYPE_TO_RUNBOOK_TYPE` — 10-entry mapping dict |
| `AI_SQL_Analyzer.data_sources.connections` | `connect_to_sql_server(db_password)` — supports `sql`/`windows`/`azuread` auth modes; `_reject_sa()` — hard-blocks sa at connection time; `connect_postgres(pg_password)` — SSL auto-enforced for remote hosts |
| `AI_SQL_Analyzer.data_sources.sqlserver_live` | `get_blocking_and_lock_evidence(...)`, `get_deadlock_evidence(...)`, `get_memory_pressure_evidence(...)`, `get_cpu_pressure_evidence(...)`, `get_cdc_log_pressure_evidence(...)`, `get_cross_database_pressure(...)`, `get_long_running_execution_evidence(...)`, `get_query_context(job_name, ...)`, `is_sql_server(...)`, `is_sql_server_with_cdc_enabled(...)` |
| `AI_SQL_Analyzer.data_sources.sqlserver_snapshots` | `get_blocking_evidence_historical(...)`, `get_deadlock_evidence_historical(...)`, `get_memory_pressure_evidence_historical(...)`, `get_cpu_pressure_evidence_historical(...)`, `get_cdc_log_pressure_evidence_historical(...)` |
| `AI_SQL_Analyzer.detectors.jobs` | `find_slow_jobs(db_password)` — D1 (P50 baseline, 2× threshold, run_end_date); `find_trending_jobs(db_password)` — D3 (T-SQL linear regression) |
| `AI_SQL_Analyzer.detectors.blocking` | `detect_refresh_contention_pattern(block_df)` — D2 |
| `AI_SQL_Analyzer.detectors.deadlocks` | `detect_deadlock_pattern(deadlock_df)` — D4 |
| `AI_SQL_Analyzer.detectors.resources` | `detect_memory_pressure_pattern(memory_df)` — D5; `detect_cpu_pressure_pattern(cpu_df)` — D6 |
| `AI_SQL_Analyzer.detectors.cdc` | `detect_cdc_log_pressure_pattern(cdc_df)` — D7 |
| `AI_SQL_Analyzer.detectors.long_running` | `detect_long_running_execution_pattern(lr_df)` — D8; `_score_session(row)` → (score, severity, reason_flags) |
| `AI_SQL_Analyzer.detectors.query_intelligence` | `get_query_intelligence_evidence(db_password)` → dict with keys missing_indexes/plan_instability/top_resource/index_pressure/stale_stats/implicit_conversions/sampled_stats_quality; `detect_query_intelligence_pattern(missing_idx_df, plan_instability_df, top_resource_df, index_pressure_df, stale_stats_df, implicit_convert_df, sampled_stats_quality_df)` — D9 Signals A–G (all parameters after the first three are backward-compatible defaults=None); `build_query_intelligence_description(...)` — 7-signal description builder. Constants: `MISSING_INDEX_IMPACT_THRESHOLD=100_000`, `MIN_TABLE_ROWS_FOR_INDEX=1_000`, `STALE_STATS_MOD_PCT_THRESHOLD=10.0`, `STALE_STATS_HOURS_THRESHOLD=24`, `MIN_IMPLICIT_CONVERT_EXECUTIONS=10`, `SAMPLED_STATS_MIN_ROWS=100_000`, `SAMPLED_STATS_MAX_SAMPLE_PCT=5.0`, `SAMPLED_STATS_AVG_RANGE_RATIO=2.0`, `SAMPLED_STATS_MIN_STEPS=5` |
| `AI_SQL_Analyzer.detectors.tempdb_pressure` | `get_tempdb_pressure_evidence(db_password)` → dict with keys session_usage/page_latches/file_space/net_growth; `detect_tempdb_pressure_pattern(session_usage_df, pagelatch_df, file_space_df, net_growth_df)` — D10 Signals A/B/C/D; `build_tempdb_pressure_description(...)` — 4-signal description builder. Constants: `SESSION_TEMPDB_MB_THRESHOLD=500`, `VERSION_STORE_MB_CRITICAL=10_000`, `PAGELATCH_WAITER_THRESHOLD=3`, `TEMPDB_FILE_PCT_CRITICAL=85`, `NET_GROWTH_MB_THRESHOLD=100` |
| `AI_SQL_Analyzer.detectors.io_saturation` | `get_io_saturation_evidence(db_password)` → dict with keys file_stats/page_latches; `detect_io_saturation_pattern(file_stats_df, pageiolatch_df)` — D11 Signals A/B; `build_io_saturation_description(...)` — uses `worst.get('database_name') or worst.get('db_name', '?')` for dual-engine compatibility. Constants: `READ_STALL_MS_THRESHOLD=20`, `WRITE_STALL_MS_THRESHOLD=20`, `PAGEIOLATCH_WAITER_THRESHOLD=5`, `MIN_IO_COUNT=100` |
| `AI_SQL_Analyzer.detectors.hot_page_latch` | `get_hot_page_latch_evidence(db_password)` → dict with keys hot_pages/waiters; `detect_hot_page_latch_pattern(hot_page_df)` — D14; `build_hot_page_latch_description(hot_page_df, waiters_df)`. Constants: `HOT_PAGE_WAITER_THRESHOLD=3`, `HOT_PAGE_WAIT_MS_MIN=100`. Note: `sys.indexes` is current-DB scoped — `index_name` NULL for pages in other databases; `OBJECT_NAME(object_id, database_id)` two-arg form resolves `object_name` cross-database correctly. |
| `AI_SQL_Analyzer.detectors.worker_thread_starvation` | `get_worker_thread_starvation_evidence(db_password)` → dict with keys waiters/schedulers/sys_info; `detect_worker_thread_starvation_pattern(waiters_df, schedulers_df)` — D16, requires BOTH THREADPOOL waiters AND work_queue_count > 0; `build_worker_thread_starvation_description(waiters_df, schedulers_df, sys_info_df)`. Constants: `THREADPOOL_WAITER_THRESHOLD=1`, `SAT_WARN_PCT=0.85`, `SAT_CRIT_PCT=0.95`, `SAT_SCHEDULER_MIN_PCT=0.25`. Scheduler filter: `status = 'VISIBLE ONLINE' AND scheduler_id < 255`. |
| `AI_SQL_Analyzer.persistence.storage` | **Group A.** `extract_json_object(text)` — pure JSON parser; `_validate_ai_response(result)` — schema enforcement, confidence normalisation; `_get_severity_score(issue)` — D8 severity extractor; `store_incident(...)` — INSERT public.incidents (Neon PG), passes `concurrent_issues` JSONB and `ai_analysis_raw` TEXT through to `repository.store_incident()`; `_record_alert_quality(...)` — INSERT public.alert_quality (Neon PG); `validate_schema(...)` — validates Neon PG schema |
| `AI_SQL_Analyzer.knowledge_base.incident_memory` | **Group B.** `fetch_recent_incidents_for_job(job_name, ...)` — DB read, cross-incident memory; `summarize_job_memory(job_name, df, lookback_days)` — pure, formats history for prompt; `summarize_this_run(issues)` — pure, formats run context |
| `AI_SQL_Analyzer.quality.suppression` | `should_suppress(issue, recent_incidents)` → (bool, reason_str) — 4 rules, pure function, no DB calls. `_CRITICAL_TYPES` exempts deadlock/memory/cpu/tempdb/io/hot_page_latch/worker_thread_starvation from maintenance window suppression. |
| `AI_SQL_Analyzer.quality.metrics` | `compute_quality_report(conn, lookback_days)` → dict; `print_quality_report(conn, lookback_days)` |
| `AI_SQL_Analyzer.quality.feedback` | `record_feedback(conn, incident_id, result, notes)` — operator labelling |
| `AI_SQL_Analyzer.ai.client` | `_init_ai_client()` — validates key, creates Anthropic client (once); `call_claude_with_retries(...)` — delegates to LLMClient |
| `AI_SQL_Analyzer.ai.llm_client` | `LLMClient` — provider-agnostic (anthropic/openai); `_ensure_backend()` — OWASP A02: keys sourced from `os.environ` only with 3-option error message; retry logic, exponential backoff, cost tracking |
| `AI_SQL_Analyzer.ai.prompts` | `build_ai_context(...)` — assembles 9-section diagnostic prompt from all evidence inputs |
| `AI_SQL_Analyzer.ai.sanitization` | `sanitize_block_df(df)`, `sanitize_resource_df(df, issue_type)`, `sanitize_server_context(df)` |
| `AI_SQL_Analyzer.knowledge_base.embeddings` | `get_embedding_model()` — lazy-loads all-MiniLM-L6-v2 (384 dims, ~90MB on first run) |
| `AI_SQL_Analyzer.knowledge_base.retrieval` | `retrieve_relevant_runbooks(issue_description, issue_type, top_k, min_similarity, min_similarity_overrides, ...)` — pgvector cosine search; `min_similarity_overrides` dict raises the similarity floor per issue_type when alert_quality feedback identifies high false-positive detectors |
| `AI_SQL_Analyzer.knowledge_base.correlation` | `correlate_issues_by_time(issues, tolerance_minutes)` — union-find by time overlap; `find_historical_patterns(issue_type, job_name, event_start, ...)` — 4-query pattern search: (1) recurring same-job, (2) server-wide same-type, (3) time-of-day, (4) co-occurrence from `concurrent_issues` JSONB — returns 4-tuple, backward-safe to 3-tuple pre-migration; `build_correlation_context(issue_idx, group, all_issues)` — concurrent issue summary; `get_blocking_for_window(event_start, event_end, live_snapshot, ...)` — time-bounded with UTC correction |
| `AI_SQL_Analyzer.utils.validation` | `querymetrics_has_jobname_column(conn)` — schema guard for Query Store integration |
| `AI_SQL_Analyzer.detectors.index_pressure` | `get_index_pressure_evidence_sqlserver()`, `get_index_pressure_evidence_postgresql()`, `detect_index_pressure_pattern()`, `build_index_pressure_description()` — D9 Signal D |
| `AI_SQL_Analyzer.detectors.pg_maintenance` | `get_pg_table_bloat_evidence()`, `detect_table_bloat_pattern()`, `build_table_bloat_description()` — D12; `get_pg_vacuum_lag_evidence()`, `detect_vacuum_lag_pattern()`, `build_vacuum_lag_description()` — D13 |
| `AI_SQL_Analyzer.detectors.pg_horizon_blocker` | `get_pg_horizon_blocker_evidence(ctx)` → dict with keys stale_slots/prepared_xacts/mxid_risk_tables/settings; `detect_pg_horizon_blocker_pattern(evidence, vac_df=None)` — D15 Signals A/B/C; `build_pg_horizon_blocker_description(evidence, vac_df=None)` — D13 correlation escalation. Adaptive thresholds from `autovacuum_freeze_max_age` + `autovacuum_multixact_freeze_max_age`. Signal A suppresses active slots with `catalog_xmin IS NULL` and small WAL retention. |
| `AI_SQL_Analyzer.data_sources.postgresql_live` | `get_pg_blocking_evidence()`, `get_pg_lock_chain_evidence()`, `get_pg_memory_evidence()`, `get_pg_cpu_evidence()` (+ cpu_from_statements P5), `get_pg_wal_replication_evidence()`, `get_pg_long_running_evidence()`, `get_pg_query_intelligence_evidence()` (Signals A–E; Signal F is SQL Server only — Query Store plan XML not available in PostgreSQL), `get_pg_temp_usage_evidence()`, `get_pg_io_saturation_evidence()`, `get_pg_cross_database_pressure()` |
| `AI_SQL_Analyzer.data_sources.repository` | `ensure_target_registered_from_ctx()`, `insert_snapshot_blocking()`, `insert_snapshot_memory()`, `insert_snapshot_cpu()`, `insert_snapshot_replication_lag()`; `store_incident(target_id, ..., concurrent_issues, ...)` — INSERT public.incidents including `concurrent_issues` JSONB and `ai_analysis_raw` TEXT (migrations 005/006); `find_historical_patterns(target_id, issue_type, job_name, event_start)` — 4-tuple return: recurring/server-wide/time-of-day/co-occurrence; `validate_incidents_columns()` — checks both `concurrent_issues` and `ai_analysis_raw` are present |
| `tests/fixtures/demo_incidents.py` | `get_demo_issues()` → list[dict]; `DEMO_INCIDENTS` — 7 synthetic incidents for `--demo` and integration tests |

---

---

## 21. PostgreSQL Engine — Phase 2 & 3

### Architecture

Phase 2 added a complete second detection path for PostgreSQL targets.
Both engines share the same suppression layer, AI pipeline, runbook retrieval,
quality metrics, and incident storage. The detection evidence is collected
separately because PostgreSQL system views are structurally different from SQL Server DMVs.

```
--engine postgresql  →  _run_postgresql_detection(ctx)
                           │
                           ├── D2  get_pg_blocking_evidence()        pg_stat_activity + pg_blocking_pids()
                           ├── D4  get_pg_lock_chain_evidence()      mutual lock chain detection
                           ├── D5  get_pg_memory_evidence()          pg_stat_bgwriter (maxwritten_clean)
                           ├── D6  get_pg_cpu_evidence()             active sessions + autovacuum workers
                           ├── D7  get_pg_wal_replication_evidence() pg_stat_replication + pg_replication_slots
                           ├── D8  get_pg_long_running_evidence()    pg_stat_activity idle-in-transaction
                           ├── D9  get_pg_query_intelligence_evidence()
                           │       Signal A: seq_scan ratio (missing indexes)
                           │       Signal C: pg_stat_statements cv_exec_time (plan instability)
                           │       Signal D: index_pressure.py scored unused indexes
                           │       Signal E: stale statistics (n_mod_since_analyze)
                           │       Signal F: not applicable — Query Store plan XML is SQL Server only
                           ├── D10 get_pg_temp_usage_evidence()      pg_stat_database.temp_bytes
                           ├── D11 get_pg_io_saturation_evidence()   pg_statio_user_tables cache miss
                           ├── D12 get_pg_table_bloat_evidence()     n_dead_tup / n_live_tup bloat ratio
                           ├── D13 get_pg_vacuum_lag_evidence()      autovacuum lag + XID wraparound risk
                           └── D15 get_pg_horizon_blocker_evidence() stale slot xmin/catalog_xmin · prepared
                                                                       xacts · mxid_age(relminmxid) — adaptive
                                                                       thresholds from pg_settings · D13 correlation
```

### Two-Connection Model

| Connection | Used for | Credentials |
|---|---|---|
| Monitored target | Read-only evidence collection (all 12 detectors) | `opsinsights_monitor` with `pg_monitor` role |
| Neon repository | Write incidents, read runbooks, store snapshots | `opsinsights_ro` (read), `opsinsights_admin` (write) |

The monitored target connection is **never** used for writes. The `pg_monitor` role
grants `SELECT` on all monitoring system views without superuser.

### Running against a PostgreSQL target

```bash
python detect_issues.py \
  --engine       postgresql \
  --host         <neon-or-pg-host> \
  --port         5432 \
  --database     <database_name> \
  --user         opsinsights_monitor \
  --password-env NEON_MONITOR_PASSWORD \
  --label        "my-pg-target" \
  --no-ai
```

### PostgreSQL Detectors — Phase 3 additions (D12 + D13)

**D12 — pg_table_bloat** (`AI_SQL_Analyzer/detectors/pg_maintenance.py`)

Fires when a large table has accumulated a high ratio of MVCC dead tuples.
All four conditions must be true simultaneously (noise-suppressed):

| Threshold | Value | Rationale |
|---|---|---|
| `MIN_TABLE_ROWS` | 50,000 | Smaller tables are trivial to vacuum |
| `MIN_DEAD_PCT` | 20% | Below this, bloat has no measurable performance impact |
| `MIN_TABLE_SIZE_MB` | 50MB | Smaller tables have negligible space savings |
| `MIN_WRITE_ACTIVITY` | 10,000 | Low-write tables accumulate dead tuples slowly |

**D13 — pg_vacuum_lag** (`AI_SQL_Analyzer/detectors/pg_maintenance.py`)

Two independent sub-signals:

- **Sub-signal A (LAG):** `n_mod_since_analyze > 10%` of live rows AND `hours_since_analyze > 48h`.
  Pre-incident signal — stale statistics cause wrong planner estimates before plan instability appears.

- **Sub-signal B (WRAPAROUND):** `age(relfrozenxid) > 500M XIDs` (WARNING) or `> 1.5B XIDs` (CRITICAL).
  PostgreSQL must freeze transaction IDs to prevent the 2.1B XID limit. If a table reaches the limit,
  PostgreSQL forces `VACUUM FREEZE` which blocks all writes on that table until complete.
  This is the failure mode behind the Sentry, Mailchimp, and Figma production outages.

**D15 — pg_horizon_blocker** (`AI_SQL_Analyzer/detectors/pg_horizon_blocker.py`)

Root-cause complement to D13. D13 fires when XID age is rising. D15 fires when a separate object
is *preventing* autovacuum from resolving it — making D13's risk inevitable regardless of tuning.
When both D13 and D15 fire together, D15 is addressed first.

Three signals, all querying catalog views available to `pg_monitor`:

- **Signal A — Stale replication slot xmin/catalog_xmin pinning:** fires when `age(xmin)` exceeds
  50% of `autovacuum_freeze_max_age` OR `age(catalog_xmin)` exceeds 25% of that setting.
  `xmin` prevents dead tuple cleanup across all tables. `catalog_xmin` can hold a very old global
  horizon and worsen freeze pressure cluster-wide. Active slots with small WAL retention and no old
  `catalog_xmin` are suppressed (noise control — they are advancing normally).

- **Signal B — Forgotten prepared transaction:** fires when `pg_prepared_xacts` contains a row with
  `age(transaction)` > 25% of `autovacuum_freeze_max_age` OR waiting > 1 hour. The originating
  session is gone; the prepared xact persists silently holding its `xid`. If
  `max_prepared_transactions = 0` (the PostgreSQL default), this signal never fires.

- **Signal C — MultiXact ID (MXID) exhaustion:** fires when `mxid_age(relminmxid)` exceeds 50% of
  `autovacuum_multixact_freeze_max_age`. MXID has its own 2.1B wraparound limit separate from XID
  wraparound — common in FK-heavy and row-lock-heavy workloads. D13 does not track `relminmxid`.

Adaptive thresholds are computed from `pg_settings` at query time, not hardcoded, so clusters with
deliberately high freeze ages get proportionally later warnings rather than constant false positives.

### collect_snapshots.py — PostgreSQL support

```bash
python collect_snapshots.py \
  --engine postgresql --host <host> --port 5432 \
  --database <db> --user opsinsights_monitor --password-env NEON_MONITOR_PASSWORD
```

Snapshots collected: blocking, memory (bgwriter), CPU (active sessions), WAL replication lag,
and table health (top 20 tables by dead tuple count — enables D12/D13 historical replay).

### Preflight checks for PostgreSQL targets

`preflight_setup.py` runs these additional checks when `--engine postgresql`:

| Check | Failure type | What it validates |
|---|---|---|
| `PG_MONITORED:CONNECT` | Hard failure | Can connect to the monitored target |
| `PG_MONITORED:PG_MONITOR` | Hard failure | `pg_monitor` role granted — all 4 monitoring views accessible |
| `PG_MONITORED:PG_STAT_STATEMENTS` | Warning only | Extension installed for D9 Signals C/D |
| `PG:RUNBOOKS_ORPHANS` | Warning only | All runbook types in table are mapped in detect_issues.py |

---

*532 tests · 13 SQL Server detectors · 12 PostgreSQL detectors · 37 runbooks · dual-engine · provider-agnostic AI · alert quality measured*  
*Entry point: `python detect_issues.py --help`*  
*Executive overview: `docs/AI_SQL_Analyzer_README.docx`*

---

## Disclaimer

AI SQL Sentinel is provided for informational and diagnostic assistance only. All recommended actions produced by the tool should be reviewed and validated by a qualified database administrator before execution in any environment.

The tool has not been tested against all database configurations, versions, or production workloads. Detection thresholds, runbook guidance, and AI-generated diagnoses reflect patterns observed during development and controlled validation scenarios. They may not be accurate or appropriate for every environment.

The author accepts no responsibility for any actions taken based on the tool's output. Users are solely responsible for validating that any recommended action is safe and appropriate for their specific environment before executing it.

---

## License

MIT License — Copyright (c) 2026 Balu Rathinam

This software is provided "as is", without warranty of any kind. See the [LICENSE](LICENSE) file for full terms.
