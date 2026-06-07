# AI SQL Analyzer — Security Reference

> **Audience:** Security reviewers, auditors, DBAs onboarding to this system.  
> **Purpose:** Answer the four questions every security review asks, in one place,  
> without requiring the reader to read source code.

---

## 1. What database permissions does the service account require?

### SQL Server — `opsinsights_svc`

This is a dedicated SQL login created by `SECURITY_login.sql`.  
It is **never** `sa` — `_reject_sa()` in `connections.py` raises `EnvironmentError`
immediately at connection time if `DB_USER=sa`. This check fires at every connection
call regardless of how the script is started — it cannot be bypassed by `--skip-preflight`
or any other CLI flag.

| Permission | Scope | Required by | Why |
|---|---|---|---|
| `VIEW SERVER STATE` | Server-level | All DMV detectors (D1–D11) | Reads `sys.dm_exec_requests`, `sys.dm_exec_sessions`, `sys.dm_os_ring_buffers`, `sys.dm_cdc_log_scan_sessions`, `sys.dm_io_virtual_file_stats`, `sys.dm_db_missing_index_*`, `sys.dm_exec_query_stats`, `sys.query_store_*` (D9), `sys.dm_db_session_space_usage`, `sys.dm_tran_version_store_space_usage`, `sys.dm_db_file_space_usage` (D10), `sys.master_files` (D11) |
| `SQLAgentReaderRole` | msdb database | `ingest.py` (via `collect_snapshots.py`) | Reads SQL Agent job history — ingested into `public.job_history` on Neon PostgreSQL |

> **That is the complete list.** `opsinsights_svc` requires **no table grants** on SQL Server. All storage — incidents, snapshots, alert quality, job history, query metrics — now lives in Neon PostgreSQL (`opsinsights_kb`). The tool **never writes to SQL Server**.

The following tables, previously on SQL Server, have **moved to Neon PostgreSQL**:

| Old SQL Server table | New Neon PostgreSQL table | Written by |
|---|---|---|
| `dbo.Incidents` | `public.incidents` | `detect_issues.py` |
| `dbo.AlertQuality` | `public.alert_quality` | `detect_issues.py` |
| `dbo.JobHistory` | `public.job_history` | `collect_snapshots.py` (via `ingest.py`) |
| `dbo.QueryMetrics` | `public.query_metrics` | `collect_snapshots.py` (via `ingest.py`) |
| `dbo.Schema_Migrations` | `public.schema_migrations` | `preflight_setup.py` |
| `dbo.SnapshotBlocking` | `public.snapshot_blocking` | `collect_snapshots.py` |
| `dbo.SnapshotDeadlocks` | `public.snapshot_deadlocks` | `collect_snapshots.py` |
| `dbo.SnapshotMemoryPressure` | `public.snapshot_memory_pressure` | `collect_snapshots.py` |
| `dbo.SnapshotCpuPressure` | `public.snapshot_cpu_pressure` | `collect_snapshots.py` |
| `dbo.SnapshotCdcLogPressure` | `public.snapshot_cdc_log_pressure` | `collect_snapshots.py` |

**Authentication modes (`DB_AUTH_MODE`)**

Three authentication modes are supported. The default (`sql`) is unchanged for existing
deployments. The other modes eliminate stored passwords entirely.

| `DB_AUTH_MODE` | How it works | Password in `.env`? |
|---|---|---|
| `sql` (default) | SQL login — `DB_USER` + `DB_PASSWORD` | Yes |
| `windows` | Windows Integrated Auth (`Trusted_Connection=yes`) — process runs under a domain account | No |
| `azuread` + `DB_AAD_MODE=msi` | Azure Managed Identity — no credentials at all | No |
| `azuread` + `DB_AAD_MODE=password` | AAD username + password | Yes |
| `azuread` + `DB_AAD_MODE=integrated` | AAD Kerberos — domain-joined machine | No |

For `windows` and `azuread` MSI/integrated modes, `DB_PASSWORD` is not read from `.env`
and is not required to be set. `DB_USER` is also not required for MSI mode.

**What `opsinsights_svc` does NOT need:**
- `sysadmin` or `db_owner`
- `ALTER DATABASE` or `CREATE TABLE` — no schema changes on SQL Server at runtime
- `SELECT`, `INSERT`, or `UPDATE` on **any** SQL Server table — all storage is in Neon PostgreSQL
- `EXECUTE` on any stored procedure (ingestion reads via `SQLAgentReaderRole`, not a stored procedure)
- Any permission on user application tables or schemas

**Verification:** Run the query in `database/sqlserver/007_security_reference.sql`
as `opsinsights_svc` to confirm all permissions are in place in under 30 seconds.

---

### PostgreSQL — `opsinsights_ro`

This role connects to `opsinsights_kb` — the runbook knowledge base only.
It has no connection to the monitored SQL Server database.

| Permission | Scope | Required by | Why |
|---|---|---|---|
| `SELECT` on `public.runbooks` | Table | `retrieval.py` | Vector similarity search for relevant runbooks |

---

### PostgreSQL — `opsinsights_monitor` (monitored target — read-only)

This role connects to the **monitored PostgreSQL database** for evidence collection only — not the repository.
It has no connection to `opsinsights_kb`. **The tool never writes to any monitored PostgreSQL database.**

| Permission | Scope | Required by | Why |
|---|---|---|---|
| `pg_monitor` role membership | Server-level | All PG detectors (D2-D13) | Grants `SELECT` on all monitoring system views without superuser |
| `CONNECT` on monitored database | Database | All PG detectors | Allows connection |
| `USAGE` on `public` schema | Schema | D9 index analysis | Access tables for seq_scan and index stats |
| `SELECT` on all tables | Schema | D9 Signal A/D | `pg_stat_user_tables`, `pg_stat_user_indexes` |

The `pg_monitor` role (built-in since PostgreSQL 10) specifically grants:

| View | Detector | What it provides |
|---|---|---|
| `pg_stat_activity` | D2, D4, D5, D6, D8, D9, D10, D11 | Session state, wait events, query text |
| `pg_stat_bgwriter` | D5 (memory) | `maxwritten_clean`, `buffers_backend_fsync` |
| `pg_stat_replication` | D7 (WAL lag) | Replica lag bytes and seconds |
| `pg_statio_user_tables` | D11 (I/O) | Cache miss ratio |
| `pg_stat_user_tables` | D9, D12, D13 | seq_scan, n_dead_tup, n_mod_since_analyze |
| `pg_class` (via pg_monitor) | D13 (XID wraparound) | `relfrozenxid` age |

**Preflight hard failure:** `preflight_setup.py` checks `has_table_privilege(current_user, view, 'SELECT')`
for all four critical views. Missing `pg_monitor` is a hard failure — detection cannot run without it.

**What `opsinsights_monitor` does NOT need:**
- Superuser or any elevated role
- Any write permission on the monitored database
- Access to `opsinsights_kb` (the repository — that is a separate connection)

**Grant command (run as superuser on the monitored PostgreSQL database):**
```sql
CREATE ROLE opsinsights_monitor WITH LOGIN PASSWORD '<password>';
GRANT pg_monitor TO opsinsights_monitor;
GRANT CONNECT ON DATABASE <dbname> TO opsinsights_monitor;
GRANT USAGE ON SCHEMA public TO opsinsights_monitor;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO opsinsights_monitor;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO opsinsights_monitor;
```

---

### PostgreSQL — `opsinsights_admin`

Used only by `setup_knowledge_base.py` to load runbooks. Not used at runtime.

| Permission | Scope | Required by | Why |
|---|---|---|---|
| `ALL` on `public.runbooks` | Table | `setup_knowledge_base.py` | INSERT + DELETE during `--force` rebuild |

---

## 2. What data leaves this server and goes to the LLM?

### What IS sent (always sanitised — see Section 3)

| Category | Field(s) | Sanitisation applied before transmission |
|---|---|---|
| Session identity | `login_name` | SHA-256 hashed → `user_a1b2c3d4` (deterministic, anonymous) |
| Session identity | `host_name` | Replaced with `host_[REDACTED]` |
| Session identity | `program_name` | Server identifiers replaced with `[SERVER]` (regex: `[A-Z]{2,}\d{2,}`) |
| Deadlock evidence | `query_1`, `query_2` | Truncated to **80 characters** — literals in `WHERE` clauses never transmitted |
| Long-running SQL | `sql_text_prefix` | Truncated to **120 characters at the SQL level** — literals never fetched from the database |
| Deadlock logins | `login_1`, `login_2` | SHA-256 hashed |
| Database names | `db_name` | Sent as-is unless `MASK_DB_NAMES=true`, in which case SHA-256 hashed |
| Wait types | `wait_type` | Sent as-is — not sensitive |
| Timing metrics | `elapsed_time`, `cpu_time`, `wait_time` | Sent as-is — not sensitive |
| Resource counters | `logical_reads`, `writes`, `open_transaction_count` | Sent as-is — not sensitive |
| Aggregates (server context) | `total_cpu_ms`, `total_logical_reads`, `avg_log_write_ms` | Per-database aggregates only — no per-session or per-query data |
| Runbook text | `content` from `public.runbooks` | Internal knowledge base content — reviewed by your team |
| Severity flags | `reason_flags` (D8) | Computed labels like `elapsed_gt_60m`, `blocking_others` — not raw data |

### What is NEVER sent

- Passwords, connection strings, or API keys
- Row data or column values from any user application table
- Query text beyond 80–120 characters (any `WHERE` clause literals are excluded by truncation)
- Full stored procedure text
- SQL Server error messages — only `type(e).__name__` is logged, never `str(exc)`
- Output of `ops_audit.log` — the audit log is local-only
- Any data from user application schemas — all queries target system DMVs on the monitored server only — operational tables (incidents, snapshots) are in Neon PostgreSQL

### Sanitisation enforcement

Sanitisation is hardcoded `ON` in `detect_issues.py`:

```python
SANITIZE_SENSITIVE_FIELDS = True  # always True — not overridable via .env
```

The sanitise functions live in `AI_SQL_Analyzer/ai/sanitization.py`.
They are called inside `analyze_with_ai()` before `build_ai_context()` receives
any data. There is no code path that bypasses sanitisation.

The three sanitisation functions and what they protect:

| Function | Called for | Protects |
|---|---|---|
| `sanitize_block_df()` | Detectors 1, 2, 3 (blocking evidence) | `login_name`, `host_name`, `program_name` |
| `sanitize_resource_df()` | Detectors 4–8 (resource evidence) | `login_1/2`, `query_1/2` (deadlock); `login_name`, `host_name` (memory/CPU/LR) |
| `sanitize_server_context()` | All detectors (cross-DB context) | Strips all columns except the six allowed aggregates; optionally hashes `db_name` |

---

## 3. What is logged locally?

### `ops_audit.log` — written for every API call and suppression decision

```
2026-03-13 07:14:22 API_CALL OK | provider=anthropic | model=claude-sonnet-4-20250514
  | issue=job_slowdown | job=Daily_ETL_Load | in_tokens=3842 | out_tokens=612 | est_cost_usd=$0.0208

2026-03-13 07:16:05 SUPPRESSED | issue=job_slowdown | job=Daily_ETL_Load
  | reason=cooldown | last_fired=2026-03-13 05:12:44 | cooldown_minutes=120

2026-03-13 07:18:11 PARSE_FAILURE | extract_json_object received unparseable text (len=44)
```

**Fields logged per API call:**

| Field | Example | Sensitive? |
|---|---|---|
| Timestamp | `2026-03-13 07:14:22` | No |
| Action | `API_CALL OK` / `SUPPRESSED` / `PARSE_FAILURE` | No |
| Provider | `anthropic` | No |
| Model identifier | `claude-sonnet-4-20250514` | No |
| Issue type | `job_slowdown` | No |
| Job name | `Daily_ETL_Load` | **Yes** — job names may identify business processes |
| Token counts | `in=3842 out=612` | No |
| Estimated cost | `$0.0208` | No |
| Error type | `APIConnectionError` — never the message | No |

**What `ops_audit.log` never contains:**
- AI response text
- Evidence content (blocking rows, deadlock XML, session data)
- Login names (even hashed form)
- SQL text
- Passwords or connection strings

### `public.incidents` (Neon PostgreSQL) — AI diagnoses

Stores: `incident_type`, `job_name`, `root_cause` (AI-generated, max 500 chars),
`confidence_score`, `evidence` (JSON array), `recommended_actions` (JSON array),
`ai_model`, `event_start`, `event_end`.

No raw DMV data is stored here. All evidence is AI-summarised natural language.

### `public.alert_quality` (Neon PostgreSQL) — alert outcomes

Stores: `issue_type`, `job_name`, `action` (fired/suppressed), `suppression_reason`,
`confidence_score`, `severity_score`, `operator_feedback`.

No session data, no login names, no query text stored here.

---

## 4. How do I rotate credentials?

Update the relevant `.env` variable and restart `detect_issues.py`.
No code changes required. Credentials are validated at startup — a missing or
wrong credential causes an immediate clean exit with a specific remediation
message, never a silent failure.

**Rotation checklist:**

| Credential | `.env` variable | Notes |
|---|---|---|
| SQL Server service account password | `DB_PASSWORD` | Also update the SQL login password: `ALTER LOGIN opsinsights_svc WITH PASSWORD = '...'` |
| PostgreSQL read-only role password | `PG_PASSWORD` | Also update: `ALTER ROLE opsinsights_ro WITH PASSWORD '...'` |
| Claude API key | `ANTHROPIC_API_KEY` | New key from console.anthropic.com — old key can be revoked immediately |
| OpenAI API key (if `CLAUDE_PROVIDER=openai`) | `OPENAI_API_KEY` | New key from platform.openai.com |

**After rotation, verify:**
```bash
python preflight_setup.py --check-only
# Expected: all ✅ — no ❌ for credentials
```

---

## 5. Credential and transport security

### Secret sourcing policy (OWASP A02)

All credentials are read exclusively from the process environment.
`python-dotenv` loads `.env` into `os.environ` at startup. `settings.py` and
`llm_client.py` use `os.environ.get()` — not `os.getenv()` — to make it
unambiguous that values come from the process environment, not from Python
code defaults.

Three valid sourcing methods, in priority order:

1. **Shell environment** — `export ANTHROPIC_API_KEY=sk-ant-...` (highest priority, overrides `.env`)
2. **`.env` file** — git-ignored, for local and server deployments
3. **Secrets manager injection** — set variables before the process starts (Azure Key Vault, AWS Secrets Manager, HashiCorp Vault)

What is never acceptable:
- A real credential as a default value anywhere in source code
- A key or password committed to git, even in a private repository
- `API_Key_Copy.txt`, `Pwd_saved.txt`, or any plaintext credential file in the project folder

### `.env` file policy

| File | Committed to git? | Contains secrets? |
|---|---|---|
| `.env` | **Never** — blocked by `.gitignore` | Yes — your real credentials |
| `.env.example` | Yes — explicitly allowed with `!.env.example` in `.gitignore` | No — all values blank |

`.env` must never appear in any zip, email, or shared archive.
`.env.example` is the blank template that ships with the project.

### `DB_TRUST_CERT` — certificate validation

`DB_TRUST_CERT` controls whether the SQL Server TLS certificate is validated.

| Value | Effect | When to use |
|---|---|---|
| `no` (default) | Certificate is validated — TLS traffic is protected end-to-end | Always in production |
| `yes` | Certificate validation is **disabled** — traffic is encrypted but vulnerable to interception | Local dev with self-signed cert only |

The default was changed from `yes` to `no` in v3.1. Setting `yes` for a
non-localhost server now emits a `warnings.warn()` at runtime via `_sql_encrypt_params()`
in `connections.py`.

---

## Appendix: Security design decisions

**Why is sanitisation hardcoded ON with no env var to disable it?**  
An operator under pressure during an incident might set `SANITIZE=false` to get
faster context. The risk is that login names, host names, or truncated query text
that happens to contain a literal value would then reach an external API.
Making sanitisation unconditional removes this attack surface entirely.

**Why is `sa` rejected at connection time, not just checked in preflight?**  
Preflight can be skipped with `--skip-preflight`. The `sa` rejection is in
`_reject_sa()` inside `connections.py`, which is called by every function that
opens a connection — `connect_to_sql_server()` in the main flow and the same
function injected into `storage.py` and `incident_memory.py` via the proxy layer.
It is structurally impossible to bypass through any CLI flag or import path.

**Why was `DB_TRUST_CERT` changed from `yes` to `no` as the default?**  
`yes` disables server certificate validation. Even though the connection is
encrypted, a man-in-the-middle can present a forged certificate and the driver
accepts it silently. `no` validates the certificate chain, giving TLS the
protection it was designed to provide. The change is in `.env.example` and
all documentation — existing deployments that explicitly set `yes` are not
broken, but the new default for any fresh setup is `no`.

**Why use `os.environ.get()` instead of `os.getenv()`?**  
They behave identically at runtime but `os.environ.get()` is explicit — it
signals to code reviewers that the value must come from the process environment.
`os.getenv()` accepts a `default=` parameter which could mask a missing variable
by silently substituting a hardcoded string. Using `os.environ.get()` throughout
`settings.py` and `llm_client.py` makes it easy to grep-verify that no credential
has an inline default.

**Why does `ops_audit.log` record job names but not session data?**  
Job names are needed to investigate cost anomalies (e.g., "which job is generating
the most API calls?"). Session data (login, host, SQL text) adds no operational
value to cost tracking and creates unnecessary retention risk.

**Why truncate deadlock query text to 80 characters?**  
80 characters is sufficient to identify the table and operation being performed
(`UPDATE dbo.Orders SET status = ...`) but excludes the `WHERE` clause which
typically contains literal customer IDs, amounts, or dates. The truncation
happens in Python after the DMV query returns — the full text is never held
in memory beyond the sanitisation call.
