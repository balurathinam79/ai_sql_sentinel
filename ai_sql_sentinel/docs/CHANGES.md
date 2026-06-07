## v3.9.0 — D9 Signal A: Cardinality Check and Small Table Suppression

---

### What changed

Detector 9 Signal A (missing index) extended with two new capabilities that address the gap raised in community feedback: the detector was recommending indexes on low-cardinality columns (status, gender, boolean flags) and small tables where those indexes would be ineffective or ignored by the SQL Server optimizer.

### Cardinality check (Signal A)

**Problem it solves:** A high `impact_score` in `sys.dm_db_missing_index_details` does not mean the index will be useful. If the column has low cardinality (few distinct values), SQL Server's optimizer will often choose a table scan anyway because the index is not selective enough. The previous detector had no cardinality information — it passed raw impact scores to the AI which then recommended useless indexes.

**How it works:**
- Signal A query now joins `sys.stats → sys.stats_columns → sys.dm_db_stats_properties` for the columns named in `equality_columns` and `inequality_columns`
- Calculates `max_col_density` as `rows_sampled / range_rows` — a proxy for selectivity
- High density (>= 0.10) means <= 10 distinct values per 100 rows (low cardinality)
- Surfaces as `cardinality_warning` field: `'YES — low cardinality column detected...'` or `'no'`
- AI diagnostic rules updated to check `cardinality_warning` before recommending any index
- When YES: AI recommends composite index with high-selectivity leading key, query rewrite, or filtered/partial index — not the raw missing index suggestion

### Small table suppression (Signal A)

**Problem it solves:** Missing index recommendations on tables with < 1,000 rows are noise — SQL Server table-scans small tables regardless of index presence, and the overhead of maintaining an index on a tiny table is not justified.

**How it works:**
- New constant `MIN_TABLE_ROWS_FOR_INDEX = 1_000` added
- Signal A query now joins `sys.partitions` (on `index_id IN (0,1)`) to get accurate table row count
- `WHERE p.row_count >= ?` filters at the database level before any data reaches Python
- `table_row_count` surfaced in evidence and description for AI context

### New runbook added

A new `query_performance` runbook added to `setup_knowledge_base.py` covering the `cardinality_warning` decision tree with example SQL for all three fix paths: composite index, query rewrite, and filtered/partial index. Run `python setup_knowledge_base.py --force` after deploying to reload embeddings (count goes from 22 to 23 runbooks).

### Files changed in v3.9.0

| File | Change | Reason |
|---|---|---|
| `AI_SQL_Analyzer/detectors/query_intelligence.py` | REPLACE | `MIN_TABLE_ROWS_FOR_INDEX` constant; Signal A SQL query adds `sys.partitions` join and cardinality density subquery; `build_description` updated with `table_row_count` and `cardinality_warning` flag |
| `AI_SQL_Analyzer/ai/prompts.py` | REPLACE | `_sqlserver_diagnostic_rules` extended with Signal A cardinality check rules and scope boundary (no fillfactor/compression/columnstore) |
| `setup_knowledge_base.py` | REPLACE | New `query_performance` runbook added: cardinality decision tree, composite/filtered index guidance, small table rule, scope boundary |

---

## v3.8.0 — Detector 10: Signal C (File Capacity) and Signal D (Net Growth)

---

### What changed

Detector 10 (tempdb Pressure) extended from two signals to four. No existing signals changed — Signal A and Signal B thresholds, queries, and behaviour are identical to v3.7.0. The two new signals close gaps that caused tempdb-full incidents and unexplained growth to go undetected.

### Signal C — tempdb file capacity approaching maximum

**Problem it solves:** If any tempdb data file reaches its configured maximum size and autogrowth is disabled (or the disk is full), the next allocation fails with error 1101 or 1105 — stopping ALL writes to tempdb and crashing every active query on the instance. The previous detector had no capacity check — it only detected active pressure (spills, contention), not imminent exhaustion.

**How it works:**
- Reads `sys.dm_db_file_space_usage` joined to `tempdb.sys.database_files` for file names
- Fires when any data file reaches `TEMPDB_FILE_PCT_CRITICAL = 85%` of its configured maximum
- `sys.dm_db_file_space_usage` is tempdb-specific and available from any database context without a `USE tempdb` context switch — more reliable than `FILEPROPERTY()`
- No new permissions required — covered by existing `VIEW SERVER STATE`

**AI prompt:** Structured evidence section added showing file name, size_mb, used_mb, free_mb, pct_used with escalation note about error 1101/1105 risk.

### Signal D — session net accumulation (unexplained growth)

**Problem it solves:** A session can silently accumulate tempdb space — through an open cursor, an undropped global temp table (`##name`), or an ETL process that creates staging tables and stalls mid-process — without crossing the 500MB spill threshold of Signal A. The database fills gradually with no alert firing.

**How it works:**
- Uses the NET formula: `(alloc_pages - dealloc_pages) * 8 / 1024` — measures space the session is currently holding, not peak historical allocation
- Threshold `NET_GROWTH_MB_THRESHOLD = 100MB` — lower than Signal A (500MB) to catch gradual accumulation
- Returns session_id, net_tempdb_mb, session_status, elapsed_sec, program_name so the AI can identify whether the session is idle, sleeping, or active
- No new permissions required — same `sys.dm_db_session_space_usage` already read by Signal A

**AI prompt:** Structured evidence section added distinguishing net accumulation from active spill with specific guidance on open cursor and undropped temp table root causes.

### New thresholds

| Constant | Value | Signal |
|---|---|---|
| `TEMPDB_FILE_PCT_CRITICAL` | 85 | C — fires when any data file ≥ 85% used |
| `NET_GROWTH_MB_THRESHOLD` | 100 | D — fires when session holds ≥ 100MB net |

### Files changed in v3.8.0

| File | Change | Reason |
|---|---|---|
| `AI_SQL_Analyzer/detectors/tempdb_pressure.py` | REPLACE | Signal C + D queries, thresholds, detect/describe functions — all four signals |
| `AI_SQL_Analyzer/ai/prompts.py` | REPLACE | `tempdb_pressure` resource evidence section + diagnostic rules added to `_build_resource_section_sqlserver()` and `_sqlserver_diagnostic_rules()` |
| `detect_issues.py` | REPLACE | D10 call site reads `file_space` and `net_growth` keys; proxy functions updated for 4-arg signatures; `file_pct_max`, `file_space_count`, `net_growth_count` added to `td_combined.attrs` |
| `setup_knowledge_base.py` | REPLACE | tempdb runbook extended: Scenario 4 added (4A file capacity, 4B unexplained growth); Signal C and D added to signal fingerprint; escalation notes updated |
| `tests/test_tempdb_pressure.py` | REPLACE | `TestSignalC` and `TestSignalD` added (21 new tests); `_file_space_df` and `_net_growth_df` fixtures; `TEMPDB_FILE_PCT_CRITICAL` and `NET_GROWTH_MB_THRESHOLD` imported and checked |

---

## v3.7.0 — Repository Migration: All Storage Moved to Neon PostgreSQL

---

### What changed

All persistent storage has migrated from SQL Server to Neon PostgreSQL (`opsinsights_kb`).
The monitored SQL Server (and monitored PostgreSQL targets) are now **evidence sources only** —
the tool never writes to either monitored database.

### Two roles, one Neon database

`opsinsights_kb` on Neon now serves two purposes:

1. **Log Capture Database** — stores all operational data written by the tool
2. **Knowledge Base** — stores runbooks for AI-powered RAG retrieval (unchanged)

### All 14 repository tables now in Neon PostgreSQL

| Neon PostgreSQL table | Previously | Written by |
|---|---|---|
| `public.incidents` | `dbo.Incidents` (SQL Server) | `detect_issues.py` |
| `public.alert_quality` | `dbo.AlertQuality` (SQL Server) | `detect_issues.py` |
| `public.job_history` | `dbo.JobHistory` (SQL Server) | `collect_snapshots.py` via `ingest.py` |
| `public.query_metrics` | `dbo.QueryMetrics` (SQL Server) | `collect_snapshots.py` via `ingest.py` |
| `public.schema_migrations` | `dbo.Schema_Migrations` (SQL Server) | `preflight_setup.py` |
| `public.monitored_targets` | New in Phase 2 | `repository.py` |
| `public.ingestion_watermarks` | New in Phase 2 | `ingest.py` |
| `public.runbooks` | Already in Neon | `setup_knowledge_base.py` |
| `public.snapshot_blocking` | `dbo.SnapshotBlocking` (SQL Server) | `collect_snapshots.py` |
| `public.snapshot_deadlocks` | `dbo.SnapshotDeadlocks` (SQL Server) | `collect_snapshots.py` |
| `public.snapshot_memory_pressure` | `dbo.SnapshotMemoryPressure` (SQL Server) | `collect_snapshots.py` |
| `public.snapshot_cpu_pressure` | `dbo.SnapshotCpuPressure` (SQL Server) | `collect_snapshots.py` |
| `public.snapshot_cdc_log_pressure` | `dbo.SnapshotCdcLogPressure` (SQL Server) | `collect_snapshots.py` |
| `public.snapshot_replication_lag` | New in Phase 2 | `collect_snapshots.py` |

### SQL Server permissions reduced to two

`opsinsights_svc` now requires **only**:
- `VIEW SERVER STATE` — for DMV-based detectors (D1–D11)
- `SQLAgentReaderRole` in msdb — for ingesting job history into Neon

No table grants on SQL Server are needed. All SQL Server migration files (`001_create_incidents.sql` through `009_create_alert_quality.sql`) are **archived** to `database/sqlserver_archive/` and no longer applied.

### `collect_snapshots.py` — data flow

- **Reads from**: monitored SQL Server (DMVs) or monitored PostgreSQL (`pg_stat_*`)
- **Writes to**: Neon PostgreSQL only (`public.snapshot_*`, `public.job_history`, `public.query_metrics`)
- **Never writes to**: any monitored database

### `detect_issues.py` — data flow

- **Reads evidence from**: monitored SQL Server or monitored PostgreSQL (read-only)
- **Reads runbooks from**: Neon `public.runbooks`
- **Reads history from**: Neon `public.incidents`, `public.job_history`
- **Writes to**: Neon `public.incidents`, `public.alert_quality` only
- **Never writes to**: any monitored database

### `cleanup_snapshots.sql` — obsolete

This SQL Server T-SQL script (DELETE from `dbo.Snapshot*`) no longer applies.
Snapshot data is now in Neon PostgreSQL. Use Neon's retention controls or a
scheduled `DELETE FROM public.snapshot_* WHERE snapshot_time < NOW() - INTERVAL '30 days'`.

### Files changed in v3.7.0

| File | Change |
|---|---|
| `AI_SQL_Analyzer/data_sources/repository.py` | All storage writes — incidents, snapshots, alert_quality, job_history |
| `AI_SQL_Analyzer/persistence/storage.py` | `store_incident()` and `_record_alert_quality()` now write to Neon PG |
| `AI_SQL_Analyzer/quality/metrics.py` | Reads from `public.alert_quality` (Neon PG) |
| `AI_SQL_Analyzer/knowledge_base/correlation.py` | Reads from `public.incidents` and `public.job_history` (Neon PG) |
| `collect_snapshots.py` | Writes snapshots to Neon PG via `repository.py` |
| `preflight_setup.py` | `MIGRATION_FILES = []` — no SQL Server migrations; validates Neon PG schema |
| `database/sqlserver_archive/` | Old SQL Server migration files moved here for reference |
| `database/sqlserver/007_security_reference.sql` | Only remaining SQL Server file — GRANT + verification query |

---

## v3.6.0 — Phase 3: PostgreSQL Structural Health (D12/D13 + D9 Signal E + CPU Delta)

---

### D12 — pg_table_bloat (NEW detector, PostgreSQL only)

**Why it exists:** MVCC is PostgreSQL's defining operational characteristic. Every
UPDATE/DELETE creates a dead tuple. Without aggressive VACUUM, tables bloat silently —
larger files, slower scans, slower DML. This is the single most common category of
reported PostgreSQL production problems. None of D2-D11 detected it.

**Evidence source:** `pg_stat_user_tables.n_dead_tup / (n_live_tup + n_dead_tup)`

**Four simultaneous noise-suppression conditions (all must be true):**
- `n_live_tup >= 50,000` — small tables are trivial to vacuum
- `dead_pct >= 20%` — below this, bloat has no measurable impact
- `table_size_mb >= 50` — small tables have negligible space savings
- `write_activity >= 10,000` — read-only tables accumulate dead tuples slowly

**Files:** `AI_SQL_Analyzer/detectors/pg_maintenance.py` (NEW),
`detect_issues.py` (imports + D12 wiring + pg_table_bloat in PG_ISSUE_TYPE_TO_RUNBOOK_TYPE),
`setup_knowledge_base.py` (pg_table_bloat runbook added),
`preflight_setup.py` (pg_table_bloat in REQUIRED_RUNBOOK_TYPES).

---

### D13 — pg_vacuum_lag + XID Wraparound Risk (NEW detector, PostgreSQL only)

**Why it exists:** Fires BEFORE bloat becomes critical. Two independent sub-signals:

**Sub-signal A (LAG):** `n_mod_since_analyze > 10%` of live rows AND `hours_since_analyze > 48h`.
Pre-incident signal — stale statistics cause wrong planner estimates before D9 Signal B detects
plan instability. Autovacuum is falling behind.

**Sub-signal B (WRAPAROUND):** `age(relfrozenxid) > 500,000,000 XIDs` (WARNING) or
`> 1,500,000,000 XIDs` (CRITICAL). PostgreSQL uses 32-bit transaction IDs. At 2.1B XIDs
PostgreSQL forces `VACUUM FREEZE` — an exclusive-lock operation that blocks all writes until
complete. Duration: minutes to hours on large tables. This failure mode caused production outages
at Sentry, Mailchimp, and Figma. The tool now alerts at 500M XIDs (early warning) and 1.5B XIDs
(imminent — act immediately).

**Evidence source:** `pg_stat_user_tables` (Sub-A) + `pg_class.relfrozenxid` (Sub-B).
Both readable by `pg_monitor` role — no extra grants.

**Files:** `AI_SQL_Analyzer/detectors/pg_maintenance.py` (NEW),
`detect_issues.py` (D13 wiring + pg_vacuum_lag in PG_ISSUE_TYPE_TO_RUNBOOK_TYPE),
`setup_knowledge_base.py` (pg_vacuum_lag runbook added),
`preflight_setup.py` (pg_vacuum_lag in REQUIRED_RUNBOOK_TYPES).

---

### D9 Signal E — Stale Statistics (NEW signal, PostgreSQL only)

Added as a fifth signal inside `get_pg_query_intelligence_evidence()`.

**Why it exists:** D9 Signal B (cv_exec_time) detects plan instability AFTER it appears.
Signal E detects the root cause BEFORE — tables where planner statistics are outdated.
When `n_mod_since_analyze > 10%` of live rows OR `hours_since_analyze > 48h`, the optimizer's
cardinality estimates are unreliable. Wrong estimates → wrong join order → 100x slower queries.
This is the pre-incident signal for the most-reported PostgreSQL performance problem.

**Evidence source:** `pg_stat_user_tables.n_mod_since_analyze` + `last_autoanalyze` / `last_analyze`.

**New key:** `"stale_statistics"` in the dict returned by `get_pg_query_intelligence_evidence()`.
Added to `qi_evidence` in the D9 PG invocation in `detect_issues.py`.
`stale_stat_count` added to `qi_pg_combined.attrs`.

---

### Priority 5 — CPU Detection via pg_stat_statements delta

**Why it exists:** The previous D6 PostgreSQL CPU signal inferred pressure from active
session count alone. On lightly-loaded servers a session count of 5 is high; on busy
servers it is normal. `pg_stat_statements.total_exec_time` provides a more reliable
absolute CPU signal.

**What changed:** `get_pg_cpu_evidence()` in `postgresql_live.py` now reads
`SUM(total_exec_time)` and `MAX(mean_exec_time)` from `pg_stat_statements` when
the extension is present.

**New attrs:** `cpu_from_statements=True/False`, `total_exec_ms_cumulative`, `max_mean_exec_ms`.
Graceful degradation: if `pg_stat_statements` is absent, `cpu_from_statements=False` and the
existing indirect inference is unchanged.

---

### collect_snapshots.py — Table Health Snapshot

**What changed:** `_collect_pg_snapshots()` now collects a table health snapshot after the
WAL replication snapshot. Queries top 20 tables by dead tuple count from `pg_stat_user_tables`.
Prints a summary line: `X tables sampled, Y with dead_pct >= 20%, max_dead_pct=Z%`.
Enables D12/D13 historical replay via `--date` for PostgreSQL targets.
No new repository table required — summary metrics printed to console per run.

---

### Summary of files changed in v3.6.0

| File | Action | Reason |
|---|---|---|
| `AI_SQL_Analyzer/detectors/pg_maintenance.py` | CREATE NEW | D12 + D13 detector logic |
| `AI_SQL_Analyzer/data_sources/postgresql_live.py` | REPLACE | Signal E (stale stats) in D9; CPU delta (P5) in D6 |
| `detect_issues.py` | REPLACE | D12/D13 imports + wiring; Signal E in PG D9; PG runbook map |
| `collect_snapshots.py` | REPLACE | Table health snapshot in _collect_pg_snapshots() |
| `setup_knowledge_base.py` | REPLACE | pg_table_bloat + pg_vacuum_lag runbooks; verify_load() updated |
| `preflight_setup.py` | REPLACE | REQUIRED_RUNBOOK_TYPES extended with D12/D13 types |

---

## v3.5.0 — Phase 2: PostgreSQL Dual-Engine Support

---

### Full PostgreSQL detection path

Phase 2 added complete PostgreSQL support. The tool now monitors both SQL Server and
PostgreSQL targets from the same codebase, storing all incidents in the same Neon repository.

**Architecture:** `--engine postgresql` routes to `_run_postgresql_detection(ctx)` which
runs 10 detectors (D2-D11) using PostgreSQL system views instead of SQL Server DMVs.
Both paths converge at `_run_analysis_loop()` — AI analysis, suppression, storage,
and notification are completely shared.

**Detectors added for PostgreSQL:**

| Detector | PostgreSQL evidence source | SQL Server equivalent |
|---|---|---|
| D2 Blocking | `pg_stat_activity + pg_blocking_pids()` | `sys.dm_exec_requests` |
| D4 Lock chain | Mutual lock wait detection | Deadlock history capture |
| D5 Memory pressure | `pg_stat_bgwriter.maxwritten_clean` | `RESOURCE_SEMAPHORE` |
| D6 CPU pressure | Active sessions + autovacuum workers | Ring buffer CPU % |
| D7 WAL replication | `pg_stat_replication + pg_replication_slots` | CDC log scan sessions |
| D8 Long-running | `pg_stat_activity` idle-in-transaction scoring | `sys.dm_exec_requests` |
| D9 Query intelligence | seq_scan ratio + pg_stat_statements CV | Missing index DMV + Query Store |
| D10 Temp pressure | `pg_stat_database.temp_bytes` | `sys.dm_db_session_space_usage` |
| D11 I/O saturation | `pg_statio_user_tables` cache miss ratio | `sys.dm_io_virtual_file_stats` |

**New files:** `AI_SQL_Analyzer/data_sources/postgresql_live.py`,
`AI_SQL_Analyzer/data_sources/postgresql_snapshots.py`,
`AI_SQL_Analyzer/data_sources/repository.py`,
`AI_SQL_Analyzer/data_sources/target_context.py`

**New migrations:** `database/postgresql/001_repository_schema.sql` through
`005_add_supports_replication.sql`

**6 new PostgreSQL runbooks:** `wal_replication`, `pg_memory_pressure`, `pg_cpu_pressure`,
`pg_query_performance`, `pg_temp_pressure`, `pg_io_performance`

**D9 Signal D — Index Pressure:**
`AI_SQL_Analyzer/detectors/index_pressure.py` (NEW) — scores unused indexes on write-heavy
tables using a multi-signal confidence model (table rows, index size, write volume, confidence ≥ 60).
Replaces the previous shallow `idx_scan=0` query that produced permanent noise on every server.

---

### Migration 005 — supports_replication column

`repository.py ensure_target_registered_from_ctx()` references `supports_replication` on
`monitored_targets`. The column was never added to the original schema. Migration 005 adds it:

```sql
ALTER TABLE public.monitored_targets
    ADD COLUMN IF NOT EXISTS supports_replication BOOLEAN NOT NULL DEFAULT FALSE;
```

Run `database/postgresql/005_add_supports_replication.sql` on Neon before first PostgreSQL target registration.

---

## v3.4.0 — D9 Bug Fixes · Detector 10 (tempdb Pressure) · Detector 11 (I/O Saturation)

---

### D9 Bug Fixes (v3.3.1)

Four bugs corrected in `AI_SQL_Analyzer/detectors/query_intelligence.py`:

**Bug 1 — Signal A: Cartesian join (Critical)**
`LEFT JOIN sys.dm_exec_cached_plans ON cp.usecounts > 0` had no predicate
linking a cached plan to the missing index suggestion that triggered it. On
a busy server with thousands of plan cache entries this produced a near-
Cartesian product, making the query extremely slow and returning incorrect
data. Fix: removed the join entirely. Index metadata alone is sufficient.

**Bug 2 — Signal A: Wrong impact formula (Incorrect)**
Code computed `avg_user_impact × seeks + avg_user_impact × scans`.
Correct Microsoft formula: `avg_total_user_cost × avg_user_impact × (seeks + scans) / 100`.
`avg_total_user_cost` — the optimizer's estimated cost of the query without the
index — was omitted, understating impact scores by 10–10,000×.
Fix: corrected formula; threshold recalibrated from 1,000,000 → 100,000.

**Bug 3 — Signal B: Stale interval inflation (Minor)**
Joining `query_store_runtime_stats` directly (without aggregating per plan first)
caused MIN/MAX duration to span all historical intervals, inflating variance with
stale data. Fix: inner subquery aggregates per `plan_id` for the last 7 days.

**Bug 4 — Signal C: Two bugs**
- `SELECT TOP (?)` is invalid T-SQL — TOP does not accept a `?` placeholder.
  Threw `Incorrect syntax near '?'` on every run. Fix: `SELECT TOP 10` (literal).
- `detect_query_intelligence_pattern` returned True whenever `top_resource_df`
  had ANY rows — fires on every healthy server. Fix: added
  `WHERE avg_logical_reads > HIGH_AVG_READS` in SQL + threshold check in pattern.

New constant added: `HIGH_AVG_READS = 50_000` (logical reads per execution).

---

### Detector 10 — tempdb Pressure

**Why it exists:** tempdb is a shared SQL Server resource. When it is under
pressure ALL sessions slow simultaneously — same presentation as D5 (memory) or
D6 (CPU) but completely different cause and fix. None of D1–D9 catches this.
Classic signature: every query slow, CPU moderate, no blocking.

**Two signals:**
- Signal A: sessions allocating ≥ 500MB to tempdb (sort/hash spill from wrong
  cardinality estimate), OR version store ≥ 10GB (long-running snapshot transaction
  blocking version cleanup).
- Signal B: ≥ 3 sessions waiting on PAGELATCH_EX/UP with `wait_resource LIKE '2:%'`
  (tempdb allocation pages). Structural fix: add tempdb data files (1 per CPU core, up to 8).

**Live-only.** DMVs: `sys.dm_db_session_space_usage`, `sys.dm_tran_version_store_space_usage`,
`sys.dm_exec_requests`.

**Files:** `AI_SQL_Analyzer/detectors/tempdb_pressure.py` (NEW),
`detect_issues.py` (proxy + loop wiring),
`tests/test_tempdb_pressure.py` (NEW),
`tests/fixtures/demo_incidents.py` (INCIDENT_9 added).

---

### Detector 11 — Storage I/O Saturation

**Why it exists:** When storage for SQL Server data files is saturated — failing disk,
overloaded SAN, undersized storage tier — every read and write slows. ALL queries slow
simultaneously. None of D1–D10 catches data file I/O saturation. Distinct from D7
(CDC log files only) and D10 (tempdb allocation pages only).

**Two signals:**
- Signal A: any user database data file (type=0, db_id > 4) with avg read or write
  stall > 20ms per IO (threshold: < 5ms healthy, 5–20ms degraded, > 20ms saturated).
- Signal B: ≥ 5 sessions waiting on PAGEIOLATCH_EX/SH on user database data pages —
  live confirmation that storage pressure is active right now.

**Live-only.** DMVs: `sys.dm_io_virtual_file_stats(NULL, NULL)`, `sys.master_files`,
`sys.dm_exec_requests`.

**Files:** `AI_SQL_Analyzer/detectors/io_saturation.py` (NEW),
`detect_issues.py` (proxy + loop wiring),
`tests/test_io_saturation.py` (NEW),
`tests/fixtures/demo_incidents.py` (INCIDENT_10 added).

---

### Summary of files changed in v3.4.0

| File | Action | Reason |
|---|---|---|
| `AI_SQL_Analyzer/detectors/query_intelligence.py` | REPLACE | 4 bugs fixed |
| `AI_SQL_Analyzer/detectors/tempdb_pressure.py` | CREATE NEW | D10 detector |
| `AI_SQL_Analyzer/detectors/io_saturation.py` | CREATE NEW | D11 detector |
| `detect_issues.py` | REPLACE | D9 proxy unchanged; D10/D11 proxies + loop wiring added |
| `tests/test_query_intelligence.py` | REPLACE | Updated constants + Signal C threshold gate |
| `tests/test_tempdb_pressure.py` | CREATE NEW | D10 unit tests |
| `tests/test_io_saturation.py` | CREATE NEW | D11 unit tests |
| `tests/test_detectors.py` | REPLACE | Header updated for D10/D11 test files |
| `tests/fixtures/demo_incidents.py` | REPLACE | INCIDENT_9 (D10) + INCIDENT_10 (D11) added |
| `tests/test_integration_demo.py` | REPLACE | 10 fixtures; D10/D11 incident + fixture tests |
| `README.md` | REPLACE | 11 detectors; D9 bug fix notes; D10/D11 sections |
| `docs/TESTING.md` | REPLACE | D10/D11 test file entries and sections |
| `docs/LLM_PROMPT_STRUCTURE.md` | REPLACE | D10/D11 columns + Section 7 format blocks |
| `SECURITY.md` | REPLACE | D10/D11 DMVs added to VIEW SERVER STATE row |
| `docs/CHANGES.md` | REPLACE | This v3.4.0 section prepended |

---

## v3.3.0 — Detector 9: Query Intelligence

Added in response to the question: "the picture outside the execution plan is
important — is it worth adding an index, or is the issue in the code?"

---

### Why this detector exists

The 8 existing detectors answer "what is failing right now" — slow jobs,
blocking sessions, deadlocks, memory/CPU pressure, CDC lag, long-running
sessions. They are reactive: they fire when something is already broken.

Detector 9 answers a different question: **what structural problems are causing
these failures to recur?**  It surfaces three signals that require DBA judgment:

- A high-impact missing index that SQL Server's optimizer has been asking for
  repeatedly, along with the columns involved and the estimated improvement.
  The AI can then reason about whether the index is worth adding (write cost,
  table size, update frequency) or whether the query should be rewritten instead.

- A query with an unstable execution plan — 3 or more distinct plans in the
  last 7 days where the worst plan is 10x slower than the best. This is the
  parameter sniffing / stale statistics diagnosis that no other detector reaches.

- The top 10 highest-resource queries by total logical reads in the last 24 hours,
  regardless of which job or application submitted them. These are the queries that
  eat the most I/O but may never appear in a slow-job alert because each individual
  run is fast — it is the volume that is the problem.

### What it does NOT duplicate

| Existing detector | What it covers | Why D9 is different |
|---|---|---|
| Detector 1 (job_slowdown) | Job duration vs 30-day baseline | D9 looks at query-level stats regardless of which job ran them |
| Detector 3 (trending) | Trending job duration over runs | Same — job-level, not query-level |
| Detector 2 (blocking) | Active lock contention right now | D9 looks at historical query cost, not live session state |
| Detector 8 (long_running) | A session running too long right now | D9 identifies WHY sessions run long repeatedly |

### Data sources (all read-only system DMVs)

| DMV | Used for | SQL Server version |
|---|---|---|
| `sys.dm_db_missing_index_details` | Column list per suggestion | 2005+ |
| `sys.dm_db_missing_index_group_stats` | Impact score, seek/scan counts | 2005+ |
| `sys.dm_db_missing_index_groups` | Bridge table | 2005+ |
| `sys.dm_exec_query_stats` | Top resource consumers (plan cache) | 2005+ |
| `sys.dm_exec_sql_text` | Query text via sql_handle | 2005+ |
| `sys.query_store_query` | Plan instability signal | Requires Query Store (2016+) |
| `sys.query_store_plan` | Per-plan entry | Requires Query Store |
| `sys.query_store_runtime_stats` | Per-plan runtime aggregate | Requires Query Store |

All DMVs require only `VIEW SERVER STATE` — no elevated permissions beyond
what `opsinsights_svc` already holds.

### Detection thresholds and why

| Threshold | Value | Rationale |
|---|---|---|
| `MISSING_INDEX_IMPACT_THRESHOLD` | 1,000,000 | Impact score = seeks × avg_cost × avg_improvement / 100. At 1M this represents ~50,000 seeks at moderate cost — structural and recurring, not a one-off query |
| `PLAN_COUNT_THRESHOLD` | 3 | Two plans per query is normal (cold/warm, or per parameter type). Three or more means the optimizer cannot settle — a signal worth flagging |
| `PLAN_VARIANCE_THRESHOLD` | 10.0x | 10x difference between best and worst plan. Below 10x is within normal cost-model error margin. Above 10x means something structural is wrong |
| `TOP_RESOURCE_QUERIES` | 10 | Top 10 by total logical reads. Enough context for the AI without overwhelming the prompt |
| `MIN_EXECUTIONS_FOR_STATS` | 5 | Ignore queries run fewer than 5 times — rare queries produce unreliable averages |

### Three signals and what the AI can conclude

**Signal A — High-impact missing index:**
The AI receives the table name, the equality columns (exact match predicates),
the inequality columns (range predicates), the include columns, the impact score,
the average improvement percentage, and a sample of the query text. With this,
the AI can:
- Assess whether the estimated improvement (often 80–95%) is realistic given
  the query pattern
- Flag if the suggested index duplicates an existing one
- Recommend rewriting the query instead of adding the index if the pattern
  indicates a full-scan that no index would help
- Note if the table is write-heavy, making the index maintenance cost potentially
  higher than the read gain

**Signal B — Plan instability:**
The AI receives the query hash, plan count, best/worst average duration in ms,
the variance ratio, total executions, and the first 300 characters of query text.
With this, the AI can distinguish between:
- Parameter sniffing: one cached plan optimised for one parameter value that
  performs poorly for another
- Stale statistics: the optimizer's row estimates are wrong, causing it to
  choose table scans over index seeks intermittently
- Ad-hoc plan storms: many similar but non-parameterised queries each getting
  their own plan, inflating plan cache and causing compilation overhead

**Signal C — Top resource consumers:**
The AI receives the top 10 queries by total logical reads, with per-execution
averages for reads, CPU, and elapsed time. This lets the AI identify whether
the problem is a few high-cost queries run rarely, or many medium-cost queries
run at high frequency — two different solutions (index vs. caching vs. batching).

### Graceful degradation

- If Query Store is not enabled: Signal B returns empty, detector still fires
  on Signal A or C. The AI prompt notes that Query Store was unavailable.
- If any single query fails (permissions, DMV missing on older SQL versions):
  that signal returns an empty DataFrame. The others still run.
- In historical replay mode (`--date`): plan cache and missing index DMVs
  accumulate since the last server restart, so they reflect the recent past
  even in historical mode. Query Store data is fully historical by design.

### Files added / changed

| File | Change |
|---|---|
| `AI_SQL_Analyzer/detectors/query_intelligence.py` | **NEW** — all three signal queries, detection pattern, description builder |
| `detect_issues.py` | Proxy wrappers added; D9 wired into main detection loop; runbook type mapping updated |
| `docs/CHANGES.md` | This section |

---

## v3.2.0 — Review Fixes (notify wiring · offline embeddings · scaffold cleanup · packaging)

Changes made in response to external code review (rating 7/10 → target 9/10).
Four items addressed: notification wiring, embedding model resilience, scaffold
file cleanup, and formal packaging.

---

### Fix 1 — notify.py wired into `_run_analysis_loop()` (`detect_issues.py`)

**What the reviewer said:**
> "notify.py exists but is not wired into detect_issues.py (0 references). Documented gap."

**What was wrong:**
`notify.py` was fully implemented with Slack and email support — colour-coded by
confidence, formatted with evidence and actions, graceful fallback when no webhook is
configured — but `send_notifications()` was never called anywhere. Incidents were
stored and quality-logged but no alert was ever dispatched.

**What we changed:**
Added a single call to `send_notifications(issue, parsed)` in `_run_analysis_loop()`
immediately after `store_incident()` succeeds. Placement details:

- Fires **only** when `store_results=True` — demo mode (`--demo`) does not send
  notifications because no real incident is stored.
- Fires **only** when `incident_id is not None` — if `store_incident()` fails
  (e.g. DB down) the incident was not persisted, so no notification is sent.
- Wrapped in `try/except Exception` — a notification failure (bad webhook URL,
  SMTP timeout, missing `requests` library) prints a non-fatal warning and lets the
  analysis loop continue. It will never abort a run.

**Behaviour when no channels are configured (default):**
`send_notifications()` internally checks `SLACK_WEBHOOK_URL` and `EMAIL_SMTP_HOST`.
If both are blank (the default), the function returns silently. No error, no output.
Existing deployments with no notification config are completely unaffected.

**To enable notifications** — set any of these in `.env`:
```
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/YOUR/WEBHOOK/URL
EMAIL_SMTP_HOST=smtp.gmail.com
EMAIL_FROM=opsinsights@example.com
EMAIL_TO=dba-team@example.com
EMAIL_PASSWORD=your_app_password
```

**Files changed:** `detect_issues.py`

---

### Fix 2 — `embeddings.py` offline / restricted-network fallback

**What the reviewer said:**
> "embeddings.py has no error handling for offline/ImportError on sentence-transformers.
> Could crash silently on restricted networks — a failure point if offline."

**What was wrong:**
`get_embedding_model()` did a bare `SentenceTransformer("all-MiniLM-L6-v2")` with no
error handling. On a server where the ~90MB model had never been cached and internet
was unavailable (air-gapped environments, corporate firewalls, first-run without
network), this threw an unhandled exception. Because the exception propagated through
`retrieval.py` into the AI prompt builder, it could abort an entire analysis run even
though runbook retrieval is optional.

**What we changed in `embeddings.py`:**
- Wrapped the `SentenceTransformer` import and constructor in `try/except`
- Added a module-level `_EMBEDDING_UNAVAILABLE` flag — once a load fails, subsequent
  calls return `None` immediately without re-attempting (avoids repeated error output
  on every issue in a run)
- Two distinct exception paths with specific user-facing messages:
  - `ImportError` → "sentence-transformers not installed — run pip install ..."
  - Any other error → "Could not load model — on restricted networks: set
    SENTENCE_TRANSFORMERS_HOME to your cached model directory"
- Function now returns `None` on failure instead of raising

**What we changed in `retrieval.py`:**
Added an explicit `if model is None: return []` guard immediately after
`get_embedding_model()` is called. The existing outer `except Exception` block
already returned `[]` on Postgres/pgvector errors; this guard extends that
graceful degradation to the embedding model itself.

**Net effect:** on a server where the model cannot be loaded, the system:
1. Prints one clear warning per process (not once per issue)
2. Returns empty runbook lists — AI analysis continues with no runbook context
3. Stores the incident normally — nothing is lost except the runbook section
   of the prompt

**Files changed:** `AI_SQL_Analyzer/knowledge_base/embeddings.py`,
`AI_SQL_Analyzer/knowledge_base/retrieval.py`

---

### Fix 3 — Scaffold files replaced with documented placeholders

**What the reviewer said:**
> "cli.py raises SystemExit. models/detection.py and models/incident.py contain
> only a docstring. utils/text_utils.py and utils/time_utils.py are empty stubs.
> Confuses new contributors — looks like unfinished work."

**What was wrong:**
Five files had minimal content that gave no indication of what they were for or
when they would be implemented:
- `AI_SQL_Analyzer/cli.py` — 8 lines, raised `SystemExit("CLI not enabled yet")`
- `AI_SQL_Analyzer/models/detection.py` — 1 line: `"""Dataclasses for detections (scaffold)."""`
- `AI_SQL_Analyzer/models/incident.py` — 1 line: `"""Dataclasses for persisted incidents (scaffold)."""`
- `AI_SQL_Analyzer/utils/text_utils.py` — 1 line: `"""Text helpers (scaffold)."""`
- `AI_SQL_Analyzer/utils/time_utils.py` — 1 line: `"""Time/date helpers (scaffold)."""`

**What we changed:**
Each file now contains a full module docstring explaining:
- Current status ("planned for a future release")
- Why it will exist (what problem it solves)
- Planned function signatures or dataclass fields with types and docstrings
- What currently handles the functionality in the interim (so a developer
  knows exactly where to look today)
- A `# TODO:` comment pointing to the planned implementation

`cli.py` now also has a working `main()` that prints a helpful usage message
pointing to `detect_issues.py` instead of raising `SystemExit`.

**Files changed:** `AI_SQL_Analyzer/cli.py`, `AI_SQL_Analyzer/models/detection.py`,
`AI_SQL_Analyzer/models/incident.py`, `AI_SQL_Analyzer/utils/text_utils.py`,
`AI_SQL_Analyzer/utils/time_utils.py`

---

### Fix 4 — `pyproject.toml` added (formal packaging)

**What the reviewer said:**
> "package/setup.py — Missing. No pip-style packaging file."
> Listed in the missing-files table; cited as a reason for the 7/10 rating.

**What was added:**
A complete `pyproject.toml` at the project root with:

| Field | Value |
|---|---|
| `name` | `ai-sql-analyzer` |
| `version` | `3.1.0` |
| `requires-python` | `>=3.10` |
| `dependencies` | All packages from `requirements.txt` |
| `[project.optional-dependencies]` | `openai` extra for OpenAI provider; `dev` extra for pytest |
| `[project.scripts]` | `ai-sql-analyzer = "AI_SQL_Analyzer.cli:main"` |
| `[tool.setuptools.packages.find]` | Includes `AI_SQL_Analyzer*`, excludes `tests*`, `docs*`, `database*` |

**To install in development mode (editable install):**
```bash
pip install -e .
# ai-sql-analyzer is now on PATH as an alias for detect_issues.py
```

**To install with OpenAI support:**
```bash
pip install -e ".[openai]"
```

Note: `requirements.txt` is retained unchanged. Teams already using
`pip install -r requirements.txt` can continue doing so — `pyproject.toml`
is additive and does not change the existing workflow.

**Files changed:** `pyproject.toml` (new file)

---

### Summary of files changed in v3.2.0

| File | Change |
|---|---|
| `detect_issues.py` | `send_notifications()` wired in `_run_analysis_loop()` after `store_incident()` |
| `AI_SQL_Analyzer/knowledge_base/embeddings.py` | Offline fallback — returns `None` on load failure instead of raising |
| `AI_SQL_Analyzer/knowledge_base/retrieval.py` | `None` guard added after `get_embedding_model()` — returns `[]` gracefully |
| `AI_SQL_Analyzer/cli.py` | Replaced SystemExit stub with documented placeholder + helpful message |
| `AI_SQL_Analyzer/models/detection.py` | Replaced 1-line docstring with full planned-API documentation |
| `AI_SQL_Analyzer/models/incident.py` | Replaced 1-line docstring with full planned-schema documentation |
| `AI_SQL_Analyzer/utils/text_utils.py` | Replaced 1-line docstring with planned function signatures |
| `AI_SQL_Analyzer/utils/time_utils.py` | Replaced 1-line docstring with planned function signatures |
| `pyproject.toml` | **NEW** — formal packaging metadata, entry point, optional dependencies |
| `docs/CHANGES.md` | This section |

---

# OpsInsights — AI Pipeline Improvements

Changes made in response to the AI Usage & Tool Integration review (rating 3/5 → target 5/5).

---

## Change 1 — LLM Provider Abstraction (`AI_SQL_Analyzer/ai/llm_client.py` — NEW FILE)

**What the reviewer said:**
> "Currently uses the anthropic Python client directly. Could benefit from abstraction so another model or provider could be swapped."

**What was wrong:**
`client.py` called `anthropic.Anthropic()` directly. To switch to OpenAI or any other provider you would have to edit every call site in the codebase.

**What we changed:**
Created `AI_SQL_Analyzer/ai/llm_client.py` — a new `LLMClient` class that:
- Takes a `provider` argument ("anthropic" or "openai")
- Reads the provider from `CLAUDE_PROVIDER` env var (default: "anthropic" — **zero behaviour change for existing deployments**)
- All retry logic, back-off, and audit logging now live once inside `LLMClient`
- `client.py` is now a thin wrapper that keeps the original public interface unchanged

**To switch provider at runtime (no code change):**
```bash
CLAUDE_PROVIDER=openai CLAUDE_MODEL=gpt-4o python detect_issues.py
```

**To add a new provider in the future:**
1. Add a `_complete_<provider>()` method to `LLMClient`
2. Register it in the `dispatch` dict
3. Done — nothing else changes

---

## Change 2 — `client.py` Updated to Delegate to `LLMClient`

**What we changed:**
`client.py` now instantiates `LLMClient()` and delegates `call_claude_with_retries()` to it. The function signature is **identical** — `detect_issues.py` required zero changes.

---

## Change 3 — Robust AI Response Validation (`detect_issues.py`)

**What the reviewer said:**
> "Check for invalid JSON or unexpected schema in the AI output. The code currently trusts the format."

**What was wrong:**
Two problems:
1. `extract_json_object()` returned raw text as a last resort. If Claude returned an apology or truncated response, `json.loads()` would throw in `store_incident()` and the incident would be **silently lost**.
2. `store_incident()` called `result.get("confidence", 0.0)` directly — if the model returned `"confidence": 87` (integer percentage instead of 0.87 float), `float()` would store `87.0` in the database, corrupting the confidence_score column.

**What we changed:**

### `extract_json_object()` — always returns valid JSON
- Added `json.loads()` validation before returning any candidate string
- Last resort now returns a **valid fallback JSON** with a clear `root_cause` message instead of raw text
- Logs a `PARSE_FAILURE` entry in `ops_audit.log` when this happens

### New `_validate_ai_response(result: dict) -> dict`
Enforces the expected schema after parsing:
| Field | Rule |
|---|---|
| `root_cause` | Coerced to str, truncated to 500 chars |
| `confidence` | Must be float in [0.0, 1.0]. Values >1 treated as percentage (87 → 0.87) |
| `evidence` | Must be list[str]. If str, wrapped in list. If wrong type, returns [] |
| `recommended_actions` | Same as evidence |

All schema violations are logged to `ops_audit.log` with field name and actual type.

### `store_incident()` — uses validated result
Now calls `_validate_ai_response()` before building the INSERT params. No more raw `.get()` calls that trust the model's output format.

---

## Change 4 — Token Usage & Cost Tracking (`AI_SQL_Analyzer/ai/llm_client.py`)

**What the reviewer said:**
> "Monitor usage/cost of the AI calls. Each analysis can generate significant token usage."

**What was wrong:**
The audit log recorded token counts but not estimated cost. Operators had to manually calculate spend from the log.

**What we changed:**
`llm_client.py` now calculates and logs estimated cost per API call:

```
2026-03-11 07:14:22 API_CALL OK | provider=anthropic | model=claude-sonnet-4-20250514
  | issue=job_slowdown | job=Daily_ETL_Load
  | in_tokens=3842 | out_tokens=612
  | est_cost_usd=$0.0208
```

Rates are stored in `_COST_PER_1M` dict inside `llm_client.py` — update them if your pricing tier or model changes. Defaults to Sonnet rates if model is not in the table.

---

## What Was NOT Changed (and Why)

### sklearn/k-means — the reviewer was incorrect
The review stated: *"the code uses sklearn.cluster for k-means to pick similar docs, which is unusual."*

sklearn is **not used anywhere** in this codebase. `retrieval.py` uses **native pgvector cosine similarity** (`embedding <=> %s::vector`) directly in SQL — exactly what the reviewer recommended. No change needed.

### MCP Integration — deferred by design
The review raised MCP as a long-term enhancement. The recommendation is sound:
> "MCP is best used for enrichment after core issues are found. Not for mission-critical tasks like schema changes or snapshot collection."

We agree with this framing. MCP integration is the right **next** architectural increment, not an immediate fix. When implemented:
- `retrieve_relevant_runbooks()` → exposed as an MCP tool (`search_runbooks`)
- `get_cross_database_pressure()` → exposed as an MCP tool (`query_server_context`)
- Core detection and schema migration remain local Python — not MCP

This is tracked as a future enhancement. The provider abstraction added in Change 1 makes MCP integration easier because the AI call layer is already isolated.

---

## Files Changed

| File | Change |
|---|---|
| `AI_SQL_Analyzer/ai/llm_client.py` | **NEW** — LLMClient abstraction |
| `AI_SQL_Analyzer/ai/client.py` | Updated to delegate to LLMClient |
| `detect_issues.py` | `extract_json_object()` hardened; `_validate_ai_response()` added; `store_incident()` uses validated result |
| `requirements.txt` | Documented optional openai dependency |
| `CHANGES.md` | This file |

---

## Security Hardening (OWASP A02 — Credentials & Secure Configuration)

### Embedded Secrets Removed

All live credential values were removed from `.env`. The file is now blank on every key and serves as the deployment template. Two plaintext secret files (`API_Key_Copy.txt`, `Pwd_saved.txt`) were deleted permanently and added to `.gitignore` by name and by pattern (`*_secret*.txt`, `*_password*.txt`).

`.env.example` was added as a committed blank template. The `.gitignore` entry `!.env.example` explicitly allows it through the `*.env` exclusion rule.

### Credential Sourcing Made Explicit

`settings.py` and `llm_client.py` now use `os.environ.get()` instead of `os.getenv()`. This makes it unambiguous that values come from the process environment, not from Python defaults. The error message when a key is missing now lists all three valid sourcing options (`.env` file, shell export, secrets manager) rather than pointing only at `.env`.

### DB_TRUST_CERT Default Changed

`DB_TRUST_CERT` was previously `yes` in the live `.env`. This silently disabled certificate validation for all SQL Server connections, making TLS traffic vulnerable to interception even though it was encrypted. The new default is `no` in both `.env` and `.env.example`. `connections.py` emits a `warnings.warn()` at runtime if `DB_TRUST_CERT=yes` is set for a non-localhost server.

### sa Hard-Blocked at Connection Layer

`connections.py` now calls `_reject_sa(db_user)` immediately when a connection is requested. Previously, the sa check was documented as a rule but not enforced in code — it was only checked by preflight. The new check fires even when `--skip-preflight` is passed, providing defence-in-depth.

### Windows Auth and Azure AD Support Added

`DB_AUTH_MODE` env variable added to `connections.py` and `settings.py`. Three modes supported:

| Mode | How it works |
|---|---|
| `sql` (default) | Standard SQL login — no change to existing deployments |
| `windows` | `Trusted_Connection=yes` — no password stored or transmitted |
| `azuread` | AAD with sub-modes: `password`, `msi` (Managed Identity), `integrated` |

MSI mode requires no credentials at all — ideal for Azure VM, App Service, and AKS workloads.

### MIT License Added

`LICENSE` file added at project root. The project now has explicit legal terms for review, sharing, and auditing by stakeholders.

### Files changed

| File | Change |
|---|---|
| `.env` | All live secret values removed — blank template |
| `.env.example` | **NEW** — committed blank template with all variables documented |
| `.gitignore` | Added `API_Key_Copy.txt`, `Pwd_saved.txt`, pattern rules, `!.env.example` |
| `LICENSE` | **NEW** — MIT license |
| `AI_SQL_Analyzer/config/settings.py` | `os.environ.get()`, OWASP policy comment, `db_auth_mode`/`db_aad_mode` fields in `RuntimeConfig` |
| `AI_SQL_Analyzer/data_sources/connections.py` | `_reject_sa()`, `_sql_encrypt_params()` with remote-trust warning, `_build_sql_conn_str()` with auth mode dispatch, SSL auto-enforcement for PostgreSQL remote hosts |
| `AI_SQL_Analyzer/ai/llm_client.py` | `os.environ.get()`, OWASP A02 comment, 3-option error messages for both providers |

---

## Architecture Refactor — Group A & Group B (detect_issues.py)

`detect_issues.py` was reduced from 1,910 lines to 1,582 lines. Nine functions with real logic were extracted into package modules. Each was replaced with a thin proxy wrapper that preserves the original public signature so all call sites, tests, and import paths remain unchanged.

### Group A — moved to `AI_SQL_Analyzer/persistence/storage.py`

| Function | Type | Why moved |
|---|---|---|
| `extract_json_object(text)` | Pure | JSON parsing — no DB, no globals |
| `_validate_ai_response(result)` | Pure | Schema validation — no DB, no globals |
| `_get_severity_score(issue)` | Pure | D8 score extractor — no DB, no globals |
| `store_incident(...)` | DB write | Belongs in storage layer |
| `_record_alert_quality(...)` | DB write | Belongs in storage layer |
| `validate_schema(...)` | DB read | Belongs in storage layer |

`_REQUIRED_INCIDENTS_COLS` and `_INCIDENTS_DDL` constants also moved to `storage.py` and are re-exported by the proxy block in `detect_issues.py`.

### Group B — moved to `AI_SQL_Analyzer/knowledge_base/incident_memory.py` (new file)

| Function | Type | Why moved |
|---|---|---|
| `fetch_recent_incidents_for_job(job_name, ...)` | DB read | Cross-incident memory layer |
| `summarize_job_memory(job_name, df, lookback_days)` | Pure | Prompt formatting |
| `summarize_this_run(issues)` | Pure | Prompt formatting |

### Circular import prevention

`storage.py` and `incident_memory.py` must not import `detect_issues.py`. Functions that previously read module-level globals (`CLAUDE_MODEL`, `connect_to_sql_server`, `INCIDENT_MEMORY_TOP_N`, `INCIDENT_LOOKBACK_DAYS`) now receive them as injected callable arguments. The proxy wrappers supply these from the existing module globals at call time.

### Files changed

| File | Change |
|---|---|
| `detect_issues.py` | 9 function bodies replaced with proxy wrappers. 328 lines removed. |
| `AI_SQL_Analyzer/persistence/storage.py` | **NEW (replacing scaffold)** — Group A functions with injected dependencies |
| `AI_SQL_Analyzer/knowledge_base/incident_memory.py` | **NEW** — Group B functions with injected dependencies |
