# LLM Prompt Structure — AI SQL Analyzer

> **Audience:** DBAs and engineers who need to understand, tune, or audit what  
> the system sends to the language model.  
> **Source of truth:** `AI_SQL_Analyzer/ai/prompts.py` — `build_ai_context()`

---

## Overview

Every AI call uses a single structured prompt assembled by `build_ai_context()`.
The prompt has nine logical sections, always in the same order. Sections that have
no data for a given incident are either omitted or replaced with a "none active" line.

The model is instructed to return **raw JSON only** — no markdown, no backticks,
no prose preamble. The `extract_json_object()` function handles the four real-world
response shapes that occur in practice.

---

## The Nine Sections

### Section 1 — Role + Diagnostic Rules

**Always present.** Sets the model's persona and 10 hard diagnostic rules.

```
You are a senior SQL Server performance engineer and production DBA.
Diagnose real database incidents using evidence only — never invent causes.

NOTE: Sensitive metadata (login names, host names) has been anonymized for security.
user_XXXXXXXX = consistent hash of actual login. host_[REDACTED] = actual hostname masked.

DIAGNOSTIC RULES:
- Prioritize objective signals: duration change, plan change, blocking, wait types.
- If blocking/lock waits exist, treat contention as the primary hypothesis first.
...
```

**Key rules the model must follow:**
- Never suggest actions not supported by observed signals
- If another database has significantly higher cpu_ms → root cause is external
- `RESOURCE_SEMAPHORE` = memory starvation (low cpu_time + high elapsed_time)
- `SOS_SCHEDULER_YIELD` + high avg CPU = CPU saturation (server-wide, not per-query)
- CDC `STUCK_ACTIVE` with `command_count=0` = primary CDC signal

---

### Section 2 — Reasoning Order

**Always present.** 10-step framework the model must work through before writing output.

```
REASONING ORDER:
1. What changed vs baseline? (duration, plan, data volume)
2. Is blocking or lock contention the cause?
3. Is memory grant starvation (RESOURCE_SEMAPHORE) the cause?
4. Is CPU saturation (SOS_SCHEDULER_YIELD, high avg CPU) the cause?
5. Is CDC log scan lag holding the log open (WRITELOG pressure)?
6. Is an OTHER DATABASE causing shared server resource pressure?
7. Is this a plan regression or parameter sniffing?
8. Is this data growth / missing index / plan instability (Query Intelligence signals)?
9. Is this a recurring pattern (check memory)?
10. What is the fastest safe first action?
```

This ordering is deliberate: blocking and resource pressure are checked before
plan regression and data growth because they are faster to resolve and more common.

---

### Section 3 — Incident Summary

**Always present.** The issue-type-specific opening statement.

**For job slowdown (Detectors 1, 3):**
```
INCIDENT SUMMARY:
SQL Agent job 'Daily_ETL_Load' ran 340% slower than baseline.
Current=1420s Baseline=240s.
Query regressions: Query 1042: 890ms→4200ms, plan_id 88→112, 3 plan variants ← POSSIBLE PARAMETER SNIFFING
```

**For resource pressure detectors (Detectors 4–8):**
The description is driven by the resource signal, not duration delta.
This is a deliberate fix — before this, memory/CPU/CDC issues were described as
"0% slower than baseline" which biased the model toward ignoring the resource signal.

```
INCIDENT SUMMARY:
Memory Pressure detected. 4 session(s) waiting on RESOURCE_SEMAPHORE.
Server memory 94% used, 820MB available. Queries waiting for RAM grant
before execution — low cpu_time, high elapsed_time signature.
```

**For Detector 8 (long-running execution):**
```
INCIDENT SUMMARY:
Long Running Execution detected. 2 high-risk active session(s) — 1 CRITICAL, 1 WARNING.
Longest running: 87.0 min elapsed. 1 session(s) blocking others.
Signals: elapsed_gt_60m, blocking_other_sessions, critical_wait_LCK_M_X.
```

The `reason_flags` from `_score_session()` are surfaced here so the model
receives the pre-computed risk signals alongside the raw evidence.

---

### Section 4 — Temporal Coherence Analysis

**Present when:** any of blocking_timing_note, correlation_context, or pattern_context is non-empty.

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TEMPORAL COHERENCE ANALYSIS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Blocking timing verdict:
Concurrent: blocking active during job execution window (2026-03-13 06:41 – 06:45)

Concurrent issues this run:
  - deadlock | job=DEADLOCK_EVENT | at 2026-03-13 06:42

Historical patterns:
  Job 'Daily_ETL_Load' appeared 4 time(s) as job_slowdown in last 30d.
  Same hour-of-day (06:xx) pattern detected — possible scheduled workload conflict.
```

**Why the blocking timing verdict matters:**  
A blocking chain that started *after* the job completed cannot be causal.
`get_blocking_for_window()` scopes the evidence and stamps it with either
`"Concurrent: ..."` or `"Post-event: ... (unrelated)"`. The prompt instructs
the model to treat post-event blocking as non-causal.

```
CRITICAL TEMPORAL RULE:
- Only treat blocking/waits as causal if they occurred DURING the job window.
- If timing note says 'post-event', the blocking is NOT the cause.
```

---

### Section 5 — Query Regression Detail

**Present when:** `dbo.QueryMetrics` is populated and the job has Query Store data.

```
Query-level regression detail:
  Query 1042:
    Duration: 890ms → 4200ms
    Plan ID:  88 → 112
    Plan stability: 1 baseline variant(s), 3 current variant(s) ← POSSIBLE PARAMETER SNIFFING
```

**Fields:**

| Field | Source | What it means |
|---|---|---|
| `query_id` | `dbo.QueryMetrics` | Query Store `query_id` |
| `baseline_duration_ms` | `dbo.QueryMetrics` | Avg duration in baseline window |
| `current_duration_ms` | `dbo.QueryMetrics` | Avg duration in recent window |
| `baseline_plan` | `dbo.QueryMetrics` | Plan ID used in baseline |
| `current_plan` | `dbo.QueryMetrics` | Plan ID used recently |
| `baseline_plan_count` | `dbo.QueryMetrics` | Number of plan variants in baseline |
| `current_plan_count` | `dbo.QueryMetrics` | Number of plan variants recently (`> 1` → parameter sniffing label) |

**Absent when:** `dbo.QueryMetrics` is empty or `querymetrics_has_jobname_column()` returns False.
The model still functions without this section — blocking/resource evidence alone
is sufficient for most diagnoses.

---

### Section 6 — Blocking / Lock Evidence

**Present when:** `block_df` has rows after `get_blocking_for_window()` scoping.

```
Real-time blocking/lock-wait (DMV snapshot):
  session=72 db=OpsInsights blocked_by=55 wait=LCK_M_X wait_ms=124000
    login=user_a1b2c3d4 host=host_[REDACTED] program=[SERVER]_SSMS

  ⚠️  CROSS-DATABASE BLOCKING DETECTED:
  CROSS-DB BLOCK: session 55 in [ReportDB] is blocking session 72 in [OpsInsights]
  The root cause lock holder is in a DIFFERENT database.
```

**Sanitisation applied:**
- `login_name` → `user_{sha256[:8]}` (consistent hash — same login always same token)
- `host_name` → `host_[REDACTED]`
- `program_name` → server identifiers replaced with `[SERVER]`

**Cross-database block detection:**  
The prompt builder scans the block_df for cases where the blocker's `db_name`
differs from the blocked session's `db_name`. When found, a prominent warning
is added and the model is instructed to investigate the blocker's database,
not the current job's database.

**Capped at 8 sessions** to keep prompt within token budget.

---

### Section 7 — Resource Pressure Evidence

**Present when:** `resource_df` has rows (Detectors 4–8).

Format varies by detector type:

#### Detector 4 — Deadlock
```
DEADLOCK EVENTS (2 in last 2 hours):
  time=2026-03-13 06:42:11  victim_pid=72  spid1=72 vs spid2=55
  object=dbo.Orders
    query1: UPDATE dbo.Orders SET status='P' WHERE order_id= [TRUNCATED]
    query2: SELECT o.order_id FROM dbo.Orders o WHERE o.status= [TRUNCATED]
```

Queries are truncated to **80 characters** before transmission.

#### Detector 5 — Memory Pressure
```
MEMORY PRESSURE — server at 94%, available=820MB
Sessions waiting for memory grants (4):
  session=72  wait=RESOURCE_SEMAPHORE  wait_ms=34000  cpu_ms=120
    elapsed_ms=180000  requested_kb=524288  granted_kb=0
  NOTE: cpu_time << elapsed_time = waiting not working.
```

#### Detector 6 — CPU Saturation
```
CPU PRESSURE — SQL Server avg=88% max=97% (across 28 samples)
High-CPU sessions (5):
  session=72  wait=SOS_SCHEDULER_YIELD  cpu_ms=280000  elapsed_ms=310000
    logical_reads=48200000
  NOTE: cpu_time ~= elapsed_time = genuinely working hard.
```

#### Detector 7 — CDC Log Pressure
```
CDC LOG PRESSURE — log write latency 18.3ms avg (threshold: 5ms),
  top stall db='OpsInsights' cumulative_stall=420s
CDC scan sessions (3 total, 1 stuck/idle):
  start=2026-03-13 06:30:00  end=             duration=420s
    commands=0  transactions=0  status=STUCK_ACTIVE
Top log file I/O stalls:
  db=OpsInsights  avg_write_ms=18.3  total_writes=84200
  NOTE: scan open for minutes with 0 commands holds the log open...
```

#### Detector 8 — Long-Running Execution
Evidence is the `resource_df` rows that passed severity filtering (WARNING/CRITICAL only).
Standard session columns are shown — same format as Section 6 but with
`severity_score`, `severity`, and `reason_flags` additional columns.

#### Detector 9 — Query Intelligence
Three sub-sections rendered based on which signals fired. Each sub-section is only
included when the corresponding DataFrame has rows.

```
QUERY INTELLIGENCE ANALYSIS:

SIGNAL A — HIGH-IMPACT MISSING INDEXES (2 found):
  table='dbo.OrderLines'  table_row_count=4,820,000  impact_score=4,820,000  avg_improvement=87%
    equality_columns: [CustomerID, OrderDate]
    inequality_columns: [Status]
    include_columns: [OrderTotal, LineCount]
    last_sought: 2026-03-15 06:42:11
    max_col_density: 0.003200  cardinality_warning: no
    sample_query: SELECT ol.OrderTotal FROM dbo.OrderLines ol WHERE ol.Customer

  table='dbo.Sessions'  table_row_count=18,400  impact_score=1,240,000  avg_improvement=74%
    equality_columns: [IsActive]
    inequality_columns: (none)
    include_columns: [SessionToken, UserID]
    last_sought: 2026-03-15 07:01:44
    max_col_density: 0.500000  cardinality_warning: YES — low cardinality column detected.
                                Index may be ignored by optimizer.

  NOTE: Impact score = seeks × avg_cost × avg_improvement. A high score means the
  optimizer has been asking for this index repeatedly at significant estimated cost.
  Check cardinality_warning FIRST — if YES, do NOT add the index as-is.
  Low-cardinality columns (boolean, status, type flags) produce indexes SQL Server ignores.
  Instead: composite index with high-selectivity leading key, query rewrite, or filtered index.
  Tables < 1,000 rows are suppressed by the detector — all rows shown have >= 1,000 rows.

SIGNAL B — PLAN INSTABILITY (1 query with unstable plans):
  query_hash=0xA3F2...  plan_count=4  executions=1,842 (last 7 days)
  best_plan_avg_ms=120  worst_plan_avg_ms=4800  variance_ratio=40×
  sample_query: SELECT o.OrderID, o.CustomerID FROM dbo.Orders o WHERE o.Status=

  NOTE: 40× variance between best and worst plan suggests parameter sniffing or
  stale statistics. Consider: UPDATE STATISTICS, OPTIMIZE FOR UNKNOWN hint,
  or forced parameterisation.

SIGNAL C — TOP RESOURCE CONSUMERS (last 24h):
  #1  total_logical_reads=92,400,000  executions=18,420
      avg_reads=5,016 per exec  avg_cpu_ms=38  avg_elapsed_ms=44
      db=OpsInsights
      query: SELECT c.CustomerID, c.Name FROM dbo.Customers c WHERE c.Region=
  ...
```

`qi_combined.attrs` carries `missing_index_count`, `plan_instability_count`, `top_resource_count`,
`index_pressure_count` (Signal D), `stale_stats_count` (Signal E), `implicit_convert_count` (Signal F),
and `sampled_stats_count` (Signal G) so `build_ai_context()` can render only the sub-sections that
fired. The `MIN_TABLE_ROWS_FOR_INDEX = 1_000` filter is applied at the SQL level —
rows in `missing_indexes` DataFrame are guaranteed to have `table_row_count >= 1_000`.
The `cardinality_warning` field is `'no'` for high-selectivity columns and
`'YES — low cardinality column detected...'` for columns with density >= 0.10.

**Signals D, E, F, G** (added to D9 in v3.9.0, wired through proxy fix):

- **Signal D — Unused high-cost indexes causing write amplification:**
  Fires when `index_pressure.py` returns `confidence_score >= 60` for an index
  with `table_row_count >= 100k`, `index_size_mb >= 100`, `write_overhead >= 50k`,
  and zero reads. Rendered as:
  ```
  SIGNAL D — WRITE-AMPLIFYING UNUSED INDEXES (1 found):
    table='dbo.Orders'  index='IX_Orders_Status'  size_mb=420  write_overhead=840,000
    confidence=78  is_primary_key=False  is_unique_constraint=False
    NOTE: This index is maintained on every INSERT/UPDATE/DELETE but never used for reads.
    DISABLE before DROP to validate. Check stats age >= 30 days before acting.
  ```

- **Signal E — Stale statistics on large tables:**
  Fires when `mod_pct >= 10%` AND `hours_since_analyze > 24` AND `table_rows >= 10k`.
  Rendered as:
  ```
  SIGNAL E — STALE STATISTICS (1 table):
    table='dbo.OrderLines'  rows=4,820,000  mod_pct=18.4%  hours_since_analyze=72
    NOTE: Outdated statistics cause plan regressions. Run UPDATE STATISTICS WITH FULLSCAN.
  ```

- **Signal F — Implicit type conversions causing index scans:**
  Fires when Query Store plan XML contains `PlanAffectingConvert` with `ConvertIssue=ImplicitConversion`.
  Rendered as:
  ```
  SIGNAL F — IMPLICIT TYPE CONVERSIONS (1 query):
    query_id=1042  expression='CONVERT_IMPLICIT(nvarchar, CustomerID)'
    NOTE: Type mismatch prevents index seek. Fix column type or cast in query.
  ```

- **Signal G — Sampled statistics with histogram anomalies:**
  Fires when `sample_pct < 5%` AND `avg_range_to_eq_ratio > 2.0` (KB3204804, SQL 2016 SP1 CU2+).
  Proxy bug fixed in v3.9.0 — Signal G was collected but silently dropped before this fix.
  Rendered as:
  ```
  SIGNAL G — SAMPLED STATISTICS ANOMALY (1 object):
    table='dbo.Sessions'  stat='_WA_Sys_UserID'  sample_pct=1.2%  avg_range_to_eq_ratio=4.8
    NOTE: Low sample rate with high range/equality skew — optimizer underestimates rows.
    Fix: UPDATE STATISTICS dbo.Sessions WITH FULLSCAN (KB3204804).
  ```
have data.

#### Detector 10 — tempdb Pressure

```
TEMPDB PRESSURE — evidence summary:

  Signal A — Sort/hash spill: 2 session(s) using >=500MB
    session=72  total_tempdb_mb=1,820  internal_obj_mb=1,600
      login=user_a1b2c3d4  elapsed_ms=420,000  command=SELECT  db=OpsInsights
    version_store_mb=0

  Signal B — Allocation contention: 4 session(s) on PAGELATCH_EX/UP (wait_resource '2:*')
    session=91  wait=PAGELATCH_EX  wait_ms=850  resource=2:1:1
    NOTE: wait_resource '2:*' = tempdb. Fix: add tempdb data files (one per CPU core, up to 8).

  Signal C — File capacity: 1 data file(s) >=87.3% used
    file='tempdev'  size_mb=8192  used_mb=7147  free_mb=1045  pct_used=87.3%
    RISK: if autogrowth is disabled or disk is full, next allocation fails with
    error 1101 or 1105 — ALL writes to tempdb will fail.
    Check: EXEC tempdb..sp_spaceused; and disk free space immediately.

  Signal D — Net accumulation: 1 session(s) holding >=100MB net
    session=103  net_tempdb_mb=412  user_obj_alloc_mb=412  internal_obj_alloc_mb=0
      status=sleeping  elapsed_sec=3614  db=OpsInsights
    NOTE: net accumulation without active spill = session holding space it allocated
    but has not released. Common causes: open cursor, global temp table (#table not
    dropped), ETL that creates staging tables and abandons them mid-process.
```

`td_combined.attrs` carries `session_count`, `pagelatch_count`, `version_store_mb`, `file_space_count`, `net_growth_count`, `file_pct_max`.

#### Detector 11 — Storage I/O Saturation

```
STORAGE I/O SATURATION:

SIGNAL A — DATA FILE STALL TIMES (2 file(s) exceeding 20ms threshold):
  db=ReportDB     file=ReportDB_data     read_stall=62ms  write_stall=31ms
  db=OpsInsights  file=OpsInsights_data  read_stall=48ms  write_stall=22ms
  NOTE: Healthy < 5ms. Above 20ms = saturated. Causes: failing disk, overloaded SAN.

SIGNAL B — ACTIVE PAGEIOLATCH WAITERS (5 session(s)):
  session=55  wait_type=PAGEIOLATCH_EX  wait_resource=5:1:8842  wait_time=4200ms
  NOTE: PAGEIOLATCH on user data pages confirms I/O pressure is active right now.
```

`io_combined.attrs` carries `stalled_file_count` and `pagelatch_count`.

#### Detector 14 — Hot Page / Last-Page Insert Latch Contention

```
HOT PAGE LATCH CONTENTION:

SIGNAL A — PAGELATCH_EX/SH ON USER DATABASE PAGES (2 hot page(s)):
  page=5:1:84729  db=OpsInsights  object='dbo.Orders'  index='CIX_Orders'
    index_type=CLUSTERED  page_type=DATA_PAGE  waiter_count=7  max_wait_ms=320
    NOTE: Sequential-key clustered index — all inserts compete for rightmost leaf page.
  page=5:1:84730  db=OpsInsights  object='dbo.Orders'  index='CIX_Orders'
    index_type=CLUSTERED  page_type=DATA_PAGE  waiter_count=4  max_wait_ms=180

TOTAL PAGELATCH WAITERS: 11 across 2 hot page(s).
NOTE: wait_resource NOT LIKE '2:%' confirms this is NOT tempdb (D10).
      PAGELATCH (no IO prefix) confirms pages are already in buffer pool (not D11).
      Root cause: sequential IDENTITY/datetime key causing last-page insert contention.
Fix paths (in order): OPTIMIZE_FOR_SEQUENTIAL_KEY (SQL 2019+, least invasive),
  hash partitioning computed column, NEWSEQUENTIALID(), table partitioning, fill factor.
```

`hpl_combined.attrs` carries `hot_page_count`, `total_waiters`, and `max_waiter_count`.

The critical three-way PAGELATCH distinction surfaced in the prompt:
- **D10 Signal B**: `PAGELATCH_*` on `wait_resource LIKE '2:%'` — tempdb allocation pages
- **D11 Signal B**: `PAGEIOLATCH_*` — pages being loaded from disk (I/O bound)
- **D14**: `PAGELATCH_*` on user database pages (`wait_resource NOT LIKE '2:%'`, `database_id > 4`) — B-tree pages already in buffer pool

Live-only. Not present in historical mode — `sys.dm_os_waiting_tasks` reflects the current instant only.

---

### Section 8 — Server Context

**Present when:** `get_cross_database_pressure()` returns rows (live mode only).

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SERVER CONTEXT — Resource consumption by database
(Aggregated metrics only. No query text or schema details.)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  db=OpsInsights ← THIS JOB'S DATABASE
    sessions=3  cpu_ms=12400  logical_reads=4820000
    sessions_with_significant_waits=2  avg_log_write_ms=18.3

  db=ReportDB
    sessions=12  cpu_ms=1840000  logical_reads=92000000
    sessions_with_significant_waits=9  avg_log_write_ms=0.1
```

**Sanitisation applied by `sanitize_server_context()`:**
Only the six allowed columns are passed through. All other columns are stripped.
Database names are optionally hashed if `MASK_DB_NAMES=true` in `.env`.

**What this section enables:**  
The model can identify when another database is consuming 10× the CPU or I/O
of the job being analysed. In that case, the root cause is external — a noisy
neighbour — and the recommendation should target that database, not the current job.

**Not present in historical mode** — `get_cross_database_pressure()` has no snapshot table.

---

### Section 9 — Relevant Runbooks

**Present when:** pgvector similarity search returns matches above 0.40 threshold.

```
RELEVANT RUNBOOKS (from your knowledge base):

--- SQL Agent Job Slowdown — Triage and Resolution (similarity: 0.81) ---
[full runbook text]

--- Blocking and Lock Contention — Active Session Triage (similarity: 0.72) ---
[full runbook text]
```

**How runbooks are selected:**
1. `issue_description` string (Section 3 content) is embedded using `all-MiniLM-L6-v2` (384 dims)
2. pgvector cosine similarity search against `public.runbooks`
3. Pre-filtered by `ISSUE_TYPE_TO_RUNBOOK_TYPE` mapping — wrong-type runbooks are never retrieved
4. Minimum similarity: 0.40 — **no runbook is better than a wrong runbook**
5. Maximum: top 3

**Absent when:** PostgreSQL is unavailable or no runbook scores above 0.40.
The model still produces a diagnosis — just without runbook-specific step guidance.

---

### Output Requirements (always appended)

```
OUTPUT REQUIREMENTS:
- root_cause: specific, evidence-based string (not generic)
- confidence: float 0-1 reflecting actual certainty
- evidence: JSON array of strings citing observed signals only
- recommended_actions: JSON array of executable DBA steps
- Return RAW JSON ONLY. No markdown, no backticks, no ```json fences.

Respond ONLY in JSON with keys: root_cause, confidence, evidence, recommended_actions.
```

---

## Section presence by detector type

| Section | D1 Job Slow | D2 Contention | D3 Trending | D4 Deadlock | D5 Memory | D6 CPU | D7 CDC | D8 LR | D9 QI | D10 TD | D11 IO | D14 HPL |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| 1 Role + Rules | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 2 Reasoning Order | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 3 Incident Summary | job delta | contention | trend | resource | resource | resource | resource | resource | resource | resource | resource | resource |
| 4 Temporal | if available | if available | if available | if available | if available | if available | if available | if available | if available | if available | if available | if available |
| 5 Query Regression | if QS data | — | if QS data | — | — | — | — | — | — | — | — | — |
| 6 Blocking Evidence | scoped | full snapshot | empty | empty | empty | empty | empty | empty | empty | empty | empty | empty |
| 7 Resource Evidence | — | — | — | deadlock fmt | memory fmt | cpu fmt | cdc fmt | lr fmt | qi fmt | tempdb fmt | io fmt | hpl fmt |
| 8 Server Context | if live | if live | if live | if live | if live | if live | if live | if live | if live | — | — | — |
| 9 Runbooks | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |

---

## AI response validation (`_validate_ai_response`)

Every response is validated before storage:

| Field | Rule |
|---|---|
| `root_cause` | Coerced to `str`, truncated to 500 characters |
| `confidence` | Float in `[0.0, 1.0]`. Values ≥ 2.0 treated as percentages (`87` → `0.87`). Values in `(1.0, 2.0)` clamped to `1.0`. |
| `evidence` | Must be `list[str]`. A bare string is wrapped in a list. Wrong type returns `[]`. |
| `recommended_actions` | Same rules as `evidence`. |

Schema violations are logged to `ops_audit.log` with the field name and actual type.
`extract_json_object()` guarantees a parseable JSON string on every code path —
if the model returns prose or truncated output, a safe fallback JSON is returned
and a `PARSE_FAILURE` entry is written to the audit log.

---

## Tuning the prompt

**To change diagnostic rules** (Section 1):  
Edit the `DIAGNOSTIC RULES:` block in `build_ai_context()` in `AI_SQL_Analyzer/ai/prompts.py`.  
Test the change with `python detect_issues.py --demo --no-ai` to preview the full prompt
without an API call or database connection.

**To change the reasoning order** (Section 2):  
Edit the `REASONING ORDER:` numbered list. The order matters — the model works through
steps in sequence. CDC and cross-database checks are lower priority than blocking
and memory because they are less common root causes in most environments.

**To change runbook retrieval sensitivity:**  
Adjust `min_similarity` in `retrieve_relevant_runbooks()` (default `0.40`).
Lower values retrieve more runbooks but risk off-topic content. Higher values
improve precision but may retrieve nothing for unusual issues.

**To verify prompt quality end-to-end:**  
```bash
python detect_issues.py --demo --no-ai > demo_prompts.txt
# Review the 7 prompts — each shows exactly what would be sent to the API
```
